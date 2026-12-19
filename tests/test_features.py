from __future__ import annotations

import json

import pytest
from conftest import FakeResponse, FakeSession

from vasl import cli
from vasl.http import put_object
from vasl.session import SessionClient


def test_put_object_retries_transient_status_and_reports_progress(monkeypatch):
    responses = [
        FakeResponse(503, {"error": "busy"}, headers={"Retry-After": "0"}),
        FakeResponse(200, {}),
    ]

    class Sender:
        def __init__(self):
            self.calls = []

        def put(self, url, **kwargs):
            body = kwargs.get("data")
            if body is not None and not isinstance(body, (bytes, bytearray)):
                kwargs["data"] = b"".join(body)
            self.calls.append(kwargs)
            return responses.pop(0)

    monkeypatch.setattr("vasl.http.time.sleep", lambda delay: None)
    sender = Sender()
    progress = []
    assert (
        put_object(
            "https://storage.example/x",
            b"abcdef",
            "text/plain",
            session=sender,
            chunk_size=2,
            progress=lambda sent, total: progress.append((sent, total)),
        )
        == 200
    )
    assert len(sender.calls) == 2
    assert progress[0] == (0, 6)
    assert progress[-1] == (6, 6)
    # Every retry restarts from byte zero.
    assert any(sent == 2 for sent, _ in progress)


def test_put_object_raises_after_exhausting_retries(monkeypatch):
    from vasl.errors import APIError

    class Sender:
        def put(self, url, **kwargs):
            return FakeResponse(500, {"error": "boom"})

    monkeypatch.setattr("vasl.http.time.sleep", lambda delay: None)
    with pytest.raises(APIError):
        put_object(
            "https://storage.example/x",
            b"data",
            "text/plain",
            session=Sender(),
            retries=1,
        )


def _query(url):
    from urllib.parse import parse_qs, urlsplit

    return urlsplit(url).path, {
        k: v[0] for k, v in parse_qs(urlsplit(url).query).items()
    }


def test_session_paginate_and_iter_helpers():
    session = FakeSession(
        [
            FakeResponse(200, {"rooms": [{"roomId": "r1"}, {"roomId": "r2"}]}),
            FakeResponse(200, {"rooms": [{"roomId": "r3"}]}),
        ]
    )
    client = SessionClient(token="tok", session=session)
    assert [r["roomId"] for r in client.iter_rooms(limit=2)] == ["r1", "r2", "r3"]
    assert session.calls[0]["method"] == "GET"
    path, query = _query(session.calls[0]["url"])
    assert path.endswith("/chat/rooms")
    assert query["offset"] == "0"
    _, query2 = _query(session.calls[1]["url"])
    assert query2["offset"] == "2"


def test_session_iter_messages_uses_messages_init():
    session = FakeSession(
        [
            FakeResponse(200, {"messages": [{"_id": "m1"}]}),
            FakeResponse(200, {"messages": []}),
        ]
    )
    client = SessionClient(token="tok", session=session)
    messages = list(client.iter_messages("room_1", limit=10))
    assert messages == [{"_id": "m1"}]
    path, _ = _query(session.calls[0]["url"])
    assert path.endswith("/chat/rooms/room_1/messages-init")


def test_cli_keyring_path_skips_file_and_falls_back(tmp_path, monkeypatch):
    path = tmp_path / "credentials.json"
    monkeypatch.setattr("vasl.cli.CREDENTIALS_PATH", path)
    store = {}

    class FakeKeyring:
        def get_password(self, service, account):
            return store.get((service, account))

        def set_password(self, service, account, value):
            store[(service, account)] = value

        def delete_password(self, service, account):
            store.pop((service, account), None)

    monkeypatch.setattr(cli, "_keyring", lambda: FakeKeyring())
    cli.save_credentials({"token": "t1", "user_id": "1"})
    assert not path.exists()
    assert json.loads(store[("vasl-lib", "session")])["token"] == "t1"
    assert cli.load_credentials()["token"] == "t1"
    cli._delete_keyring()
    assert store == {}

    # Without a working keyring the 0600 file fallback is used.
    monkeypatch.setattr(cli, "_keyring", lambda: None)
    cli.save_credentials({"token": "t2"})
    assert json.loads(path.read_text(encoding="utf-8"))["token"] == "t2"


def test_cli_upload_download_and_messages(monkeypatch, tmp_path, capsys):
    calls = {}

    class FakeClient:
        token = "tok"
        user_id = "1"

        def upload(self, path, **kwargs):
            calls["upload"] = (path, kwargs)
            from vasl.models import UploadResult

            return UploadResult(
                file_id="f1",
                public_url="https://cdn.example/f1.txt",
                key="k1",
                content_type="text/plain",
                size=3,
            )

        def file(self, ref):
            return {"_id": ref, "url": "https://cdn.example/f1.txt"}

        def resolve_file_url(self, path, name=""):
            return path

        def download(self, url, dest):
            calls["download"] = (url, dest)
            return dest

        def iter_messages(self, room, **kwargs):
            calls["messages"] = (room, kwargs)
            return iter([{"_id": "m1", "_id2": "x", "content": "hi", "userId": "u1"}])

    fake = FakeClient()
    monkeypatch.setattr(cli, "_client", lambda args: fake)
    assert cli.main(["upload", "song.mp3"]) == 0
    assert json.loads(capsys.readouterr().out)["file_id"] == "f1"
    assert calls["upload"][0] == "song.mp3"

    dest = tmp_path / "out.txt"
    assert cli.main(["download", "f1", "--dest", str(dest)]) == 0
    assert calls["download"][0] == "https://cdn.example/f1.txt"

    assert cli.main(["messages", "room_1", "--limit", "5", "--pages", "2"]) == 0
    output = capsys.readouterr().out
    assert "m1" in output and "hi" in output
    assert calls["messages"][0] == "room_1"
    assert calls["messages"][1]["max_pages"] == 2


def test_cli_handles_missing_file_cleanly(monkeypatch, capsys):
    class FakeClient:
        token = "tok"

        def upload(self, path, **kwargs):
            raise FileNotFoundError(path)

    monkeypatch.setattr(cli, "_client", lambda args: FakeClient())
    assert cli.main(["upload", "missing.mp3"]) == 1
    assert "missing.mp3" in capsys.readouterr().err


def test_version_sources_match():
    from pathlib import Path

    from vasl.config import __version__

    pyproject = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    assert f'version = "{__version__}"' in pyproject
