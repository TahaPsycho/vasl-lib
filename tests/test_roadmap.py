from __future__ import annotations

import base64
import json

import pytest
from conftest import FakeResponse, FakeSession

from vasl import cli
from vasl.async_api import AsyncSessionClient
from vasl.http import put_object
from vasl.session import SessionClient


def _token(claims):
    raw = json.dumps(claims, separators=(",", ":")).encode()
    part = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"x.{part}.y"


# -- streaming upload ------------------------------------------------------


def test_put_object_streams_a_path_with_content_length(monkeypatch, tmp_path):
    source = tmp_path / "big.bin"
    source.write_bytes(b"abcdefghij")
    responses = [
        FakeResponse(503, {}, headers={"Retry-After": "0"}),
        FakeResponse(200, {}),
    ]
    attempts = []

    class Sender:
        def put(self, url, **kwargs):
            chunks = list(kwargs["data"])
            attempts.append((kwargs["headers"], chunks))
            return responses.pop(0)

    monkeypatch.setattr("vasl.http.time.sleep", lambda delay: None)
    progress = []
    assert (
        put_object(
            "https://storage.example/x",
            source,
            "application/octet-stream",
            session=Sender(),
            chunk_size=4,
            progress=lambda sent, total: progress.append((sent, total)),
        )
        == 200
    )
    assert len(attempts) == 2
    for headers, chunks in attempts:
        assert headers["Content-Length"] == "10"
        assert b"".join(chunks) == b"abcdefghij"
        assert max(len(chunk) for chunk in chunks) <= 4
    assert progress[0] == (0, 10)
    assert progress[-1] == (10, 10)
    assert progress.count((0, 10)) == 2


def test_sync_upload_reads_file_metadata_without_loading(monkeypatch, tmp_path):
    source = tmp_path / "song.mp3"
    source.write_bytes(b"x" * 12)

    def boom(*args, **kwargs):
        raise AssertionError("upload must not read the whole file")

    monkeypatch.setattr("vasl.uploads.read_source", boom)
    session = FakeSession(
        [
            FakeResponse(200, {"uploadUrl": "https://s.example/put", "key": "k1"}),
            FakeResponse(200, {"id": "f1"}),
        ]
    )
    captured = {}
    real_put = session.put

    def put(url, **kwargs):
        body = kwargs.get("data")
        if body is not None and not isinstance(body, (bytes, bytearray)):
            captured["body"] = b"".join(body)
        captured["headers"] = kwargs.get("headers")
        return real_put(url, **kwargs)

    session.put = put  # type: ignore[method-assign]
    client = SessionClient("tok", session=session)
    result = client.upload(source)
    assert result.size == 12
    assert captured["body"] == b"x" * 12
    assert captured["headers"]["Content-Length"] == "12"
    presign = json.loads(session.calls[0]["data"])
    assert presign["fileSize"] == 12


# -- auto relogin ----------------------------------------------------------


def test_sync_auto_relogin_replays_after_401():
    session = FakeSession(
        [
            FakeResponse(401, {"error": "token expired"}),
            FakeResponse(200, {"token": "fresh-token"}),
            FakeResponse(200, {"displayName": "bot"}),
        ]
    )
    client = SessionClient(
        "old-token",
        session=session,
        retries=0,
        auto_relogin=True,
        display_name="bot",
        password="secret",
    )
    assert client.me() == {"displayName": "bot"}
    assert client.token == "fresh-token"
    assert session.calls[0]["url"].endswith("/user/profile")
    assert session.calls[0]["headers"]["Authorization"] == "Bearer old-token"
    assert session.calls[1]["url"].endswith("/auth/login")
    assert "Authorization" not in session.calls[1]["headers"]
    assert session.calls[2]["headers"]["Authorization"] == "Bearer fresh-token"


def test_sync_auto_relogin_refreshes_expiring_jwt_before_request():
    token = _token({"id": "42", "exp": 1})
    session = FakeSession(
        [
            FakeResponse(200, {"token": "fresh-token"}),
            FakeResponse(200, {"displayName": "bot"}),
        ]
    )
    client = SessionClient(
        token,
        session=session,
        auto_relogin=True,
        display_name="bot",
        password="secret",
    )
    assert client.me() == {"displayName": "bot"}
    assert session.calls[0]["url"].endswith("/auth/login")
    assert session.calls[1]["headers"]["Authorization"] == "Bearer fresh-token"


def test_sync_auto_relogin_is_off_by_default():
    session = FakeSession([FakeResponse(401, {"error": "token expired"})])
    client = SessionClient("old-token", session=session, retries=0)
    from vasl.errors import AuthenticationError

    with pytest.raises(AuthenticationError):
        client.me()
    assert len(session.calls) == 1


def test_async_auto_relogin_replays_after_401():
    from test_async import AsyncFakeClient, AsyncFakeResponse, run

    fake = AsyncFakeClient(
        [
            AsyncFakeResponse(401, {"error": "token expired"}),
            AsyncFakeResponse(200, {"token": "fresh-token"}),
            AsyncFakeResponse(200, {"displayName": "bot"}),
        ]
    )
    client = AsyncSessionClient(
        "old-token",
        client=fake,
        retries=0,
        auto_relogin=True,
        display_name="bot",
        password="secret",
    )

    async def go():
        try:
            return await client.me()
        finally:
            await client.close()

    assert run(go()) == {"displayName": "bot"}
    assert client.token == "fresh-token"
    assert fake.calls[0]["url"].endswith("/user/profile")
    assert fake.calls[0]["headers"]["Authorization"] == "Bearer old-token"
    assert fake.calls[1]["url"].endswith("/auth/login")
    assert "Authorization" not in fake.calls[1]["headers"]
    assert fake.calls[2]["headers"]["Authorization"] == "Bearer fresh-token"


def test_async_native_blob_helpers_use_transport():
    from test_async import AsyncFakeClient, AsyncFakeResponse, run

    source = AsyncFakeResponse(200, {})
    source.content = b"RIFFdata"
    image = AsyncFakeResponse(200, {})
    image.content = b"IMG"
    fake = AsyncFakeClient([source, image])
    client = AsyncSessionClient("tok", client=fake)

    async def go():
        try:
            a = await client.file_source("f1", slide=2)
            b = await client.chat_image_copy("https://cdn.example/a.png")
            return a, b
        finally:
            await client.close()

    assert run(go()) == (b"RIFFdata", b"IMG")
    assert "/files/f1/source?slide=2" in fake.calls[0]["url"]
    assert "/chat/image-copy?u=" in fake.calls[1]["url"]


# -- CLI -------------------------------------------------------------------


def test_cli_profiles_json_and_completion(tmp_path, monkeypatch, capsys):
    path = tmp_path / "credentials.json"
    monkeypatch.setattr("vasl.cli.CREDENTIALS_PATH", path)
    monkeypatch.setattr("vasl.cli._keyring", lambda: None)
    seen_tokens = []

    class FakeSessionClient:
        def __init__(self, token=None, **kwargs):
            self.token = token
            self.user_id = "1"
            seen_tokens.append(token)

        def login(self, user, password):
            self.token = f"token-{user}"
            return {"token": self.token, "userId": "1"}

        def me(self):
            return {"displayName": "who", "token": self.token}

    monkeypatch.setattr("vasl.cli.SessionClient", FakeSessionClient)
    assert (
        cli.main(["login", "--user", "work", "--password", "pw", "--profile", "work"])
        == 0
    )
    capsys.readouterr()
    assert (
        cli.main(["login", "--user", "home", "--password", "pw", "--profile", "home"])
        == 0
    )
    capsys.readouterr()

    assert cli.main(["profiles", "list", "--json"]) == 0
    listing = json.loads(capsys.readouterr().out)
    names = {item["name"] for item in listing["profiles"]}
    assert names == {"work", "home"}
    assert listing["active"] == "home"

    assert cli.main(["--json", "--profile", "work", "me"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["token"] == "token-work"

    assert cli.main(["profiles", "use", "work"]) == 0
    capsys.readouterr()
    assert cli.main(["me", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["token"] == "token-work"

    assert cli.main(["profiles", "remove", "home", "--json"]) == 0
    removed = json.loads(capsys.readouterr().out)
    assert removed == {"ok": True, "removed": "home"}

    # Unknown profile is a JSON error in --json mode.
    assert cli.main(["profiles", "use", "missing", "--json"]) == 1
    missing = json.loads(capsys.readouterr().out)
    assert missing["ok"] is False and "unknown profile" in missing["error"]["message"]

    assert cli.main(["completion", "bash"]) == 0
    script = capsys.readouterr().out
    assert "complete -F _vasl_completions vasl" in script
    assert "login" in script and "completion" in script
    for shell in ("zsh", "fish"):
        assert cli.main(["completion", shell]) == 0
        assert "vasl" in capsys.readouterr().out.lower()
    assert cli.main(["completion", "bash", "--json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["shell"] == "bash" and "vasl" in parsed["script"]


def test_cli_json_outputs_and_errors(monkeypatch, capsys, tmp_path):
    class FakeClient:
        token = "tok"

        def music_search(self, query, limit=8):
            return [{"_id": "s1", "name": "song"}]

        def my_rooms(self, **params):
            return [{"roomId": "r1", "name": "room"}]

        def iter_messages(self, room, **kwargs):
            return iter([{"_id": "m1", "content": "hi", "userId": "u1"}])

        def download(self, url, dest):
            return dest

        def upload(self, path, **kwargs):
            raise OSError("missing file")

    monkeypatch.setattr("vasl.cli._client", lambda args: FakeClient())
    assert cli.main(["search", "x", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["results"][0]["_id"] == "s1"
    assert cli.main(["rooms", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["rooms"][0]["roomId"] == "r1"
    assert cli.main(["messages", "r1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["messages"][0]["_id"] == "m1"
    dest = str(tmp_path / "a.bin")
    assert (
        cli.main(["download", "https://cdn.example/a", "--dest", dest, "--json"]) == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["path"] == dest

    assert cli.main(["upload", "missing.mp3", "--json"]) == 1
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False
    assert err["error"]["type"] == "OSError"
