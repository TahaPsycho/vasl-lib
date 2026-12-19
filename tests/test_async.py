from __future__ import annotations

import asyncio
import base64
import inspect
import json
import time

import pytest

from vasl.async_api import AsyncDevClient, AsyncSessionClient
from vasl.async_bot import AsyncVaslBot
from vasl.async_http import AsyncTransport
from vasl.async_realtime import AsyncRealtime
from vasl.errors import TransportError
from vasl.http import BearerAuth
from vasl.session import SessionClient


class AsyncFakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None, text=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        if text is not None:
            self._text = text
        elif payload is not None:
            import json

            self._text = json.dumps(payload)
        else:
            self._text = ""
        self.content = self._text.encode()

    @property
    def text(self):
        return self._text

    def json(self):
        import json

        return json.loads(self._text)

    def close(self):
        pass

    async def aclose(self):
        pass


class AsyncFakeClient:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []
        self.put_calls = []
        self.put_responses = []

    async def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if not self.responses:
            raise AssertionError(f"unexpected request {method} {url}")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def put(self, url, **kwargs):
        content = kwargs.get("content")
        if content is not None and not isinstance(content, (bytes, bytearray)):
            chunks = []
            async for chunk in content:
                chunks.append(chunk)
            kwargs["content"] = b"".join(chunks)
        self.put_calls.append({"url": url, **kwargs})
        if self.put_responses:
            item = self.put_responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return AsyncFakeResponse(200, {})

    async def aclose(self):
        pass


class FakeSyncSession:
    def __init__(self):
        self.token = None
        self.closed = False

    def set_token(self, token):
        self.token = token

    def public_rooms(self, **params):
        return [{"roomId": "room_1"}]

    def close(self):
        self.closed = True


def run(coro):
    return asyncio.run(coro)


def test_async_transport_retries_get_on_5xx_but_not_post():
    fake = AsyncFakeClient(
        [
            AsyncFakeResponse(503, {"error": "busy"}),
            AsyncFakeResponse(200, {"ok": True}),
        ]
    )
    transport = AsyncTransport(
        "https://api.example/api", auth=BearerAuth("tok"), client=fake, backoff=0
    )
    result = run(transport.get("/x"))
    assert result == {"ok": True}
    assert len(fake.calls) == 2
    assert fake.calls[0]["headers"]["Authorization"] == "Bearer tok"

    fake2 = AsyncFakeClient([AsyncFakeResponse(503, {"error": "busy"})])
    transport2 = AsyncTransport(
        "https://api.example/api", auth=BearerAuth("tok"), client=fake2, backoff=0
    )
    with pytest.raises(Exception):
        run(transport2.post("/x", json_body={"a": 1}))
    assert len(fake2.calls) == 1


def test_async_transport_network_error_is_transport_error():
    fake = AsyncFakeClient([ConnectionError("down")])
    transport = AsyncTransport(
        "https://api.example/api", client=fake, retries=0, backoff=0
    )
    with pytest.raises(TransportError):
        run(transport.get("/x"))


def test_async_session_login_and_native_core():
    fake = AsyncFakeClient(
        [
            AsyncFakeResponse(200, {"token": "new-token", "user": {"userId": "7"}}),
            AsyncFakeResponse(200, {"ok": True, "user": {"userId": "7"}}),
            AsyncFakeResponse(200, {"data": {"displayName": "alice"}}),
            AsyncFakeResponse(200, {"rooms": [{"roomId": "room_1"}]}),
        ]
    )
    sync = FakeSyncSession()
    client = AsyncSessionClient(client=fake, sync_client=sync)
    assert run(client.login("alice", "pw"))["token"] == "new-token"
    assert client.token == "new-token"
    assert sync.token == "new-token"
    assert run(client.auth_session())["ok"] is True
    assert run(client.me()) == {"displayName": "alice"}
    assert run(client.public_rooms()) == [{"roomId": "room_1"}]
    assert client.transport.auth.token == "new-token"
    assert "/chat/rooms/public" in fake.calls[-1]["url"]


def test_async_session_common_methods_use_native_transport():
    fake = AsyncFakeClient(
        [
            AsyncFakeResponse(200, {"data": {"ok": True}}),
            AsyncFakeResponse(200, {"_id": "m1"}),
            AsyncFakeResponse(200, {"files": [{"_id": "f1"}]}),
            AsyncFakeResponse(200, {"songs": [{"name": "song"}]}),
            AsyncFakeResponse(200, {"data": {"roomId": "r1", "myRole": "admin"}}),
        ]
    )
    sync = FakeSyncSession()
    claims = base64.urlsafe_b64encode(b'{"id":"7"}').rstrip(b"=").decode()
    client = AsyncSessionClient(token=f"h.{claims}.s", client=fake, sync_client=sync)

    assert run(client.send_message("room_1", "hello")) == {"ok": True}
    body = json.loads(fake.calls[-1]["content"])
    assert fake.calls[-1]["method"] == "POST"
    assert fake.calls[-1]["url"].endswith("/chat/messages")
    assert body["roomId"] == "room_1" and body["content"] == "hello"
    assert body["clientMessageId"]

    assert run(client.edit_message("m1", "edited")) == {"_id": "m1"}
    assert fake.calls[-1]["method"] == "PUT"
    assert json.loads(fake.calls[-1]["content"]) == {
        "messageId": "m1",
        "newText": "edited",
    }

    assert run(client.feed(limit=2)) == [{"_id": "f1"}]
    assert fake.calls[-1]["url"].startswith("https://api2.vasl.social/api/files")
    assert "limit=2" in fake.calls[-1]["url"]

    assert run(client.music_search("song", limit=3)) == [{"name": "song"}]
    assert "/music/browse" in fake.calls[-1]["url"]
    assert "search=song" in fake.calls[-1]["url"]

    assert run(client.room_role("room_1")) == "admin"
    assert "/chat/rooms/room_1/init" in fake.calls[-1]["url"]


def test_async_session_remaining_common_methods_use_native_transport():
    fake = AsyncFakeClient(
        [
            AsyncFakeResponse(200, {"data": [{"emoji": "x"}]}),
            AsyncFakeResponse(200, {"data": {"_id": "mfile"}}),
            AsyncFakeResponse(200, {"data": {"_id": "mvoice"}}),
            AsyncFakeResponse(200, {"data": {"_id": "mnote"}}),
            AsyncFakeResponse(200, {"data": {"ok": True}}),
            AsyncFakeResponse(200, {"ok": True}),
            AsyncFakeResponse(200, {"data": [{"_id": "s1"}]}),
            AsyncFakeResponse(200, {"ok": True}),
            AsyncFakeResponse(200, {"ok": True}),
            AsyncFakeResponse(200, {"ok": True}),
            AsyncFakeResponse(200, {"data": {"displayName": "x"}}),
            AsyncFakeResponse(200, {"data": {"count": 1}}),
        ]
    )
    client = AsyncSessionClient(token="tok", client=fake, sync_client=FakeSyncSession())

    assert run(client.reactions("m1", emoji="x")) == [{"emoji": "x"}]
    assert "/chat/messages/m1/reactions" in fake.calls[-1]["url"]

    assert run(
        client.send_file(b"abc", room_id="r1", filename="a.txt", description="hi")
    ) == {"_id": "mfile"}
    call = fake.calls[-1]
    assert call["method"] == "POST"
    assert call["url"].endswith("/chat/send-file")
    assert "content" not in call
    assert call["files"]["file"] == ("a.txt", b"abc", "text/plain")
    assert call["data"]["roomId"] == "r1"
    assert call["data"]["description"] == "hi"

    assert run(client.send_voice(b"voice", room_id="r1")) == {"_id": "mvoice"}
    call = fake.calls[-1]
    assert call["url"].endswith("/chat/send-voice")
    assert call["files"]["file"] == ("voice-message.webm", b"voice", "audio/webm")
    assert call["data"]["roomId"] == "r1"
    assert call["data"]["clientMessageId"]

    assert run(client.send_video_note(b"note", room_id="r1")) == {"_id": "mnote"}
    call = fake.calls[-1]
    assert call["url"].endswith("/chat/send-video-note")
    assert call["files"]["file"] == ("video-note.webm", b"note", "video/webm")

    assert run(client.upload_room_avatar("r1", b"img", filename="a.png")) == {
        "ok": True
    }
    call = fake.calls[-1]
    assert call["method"] == "PUT"
    assert call["url"].endswith("/chat/rooms/r1/avatar")
    assert call["files"]["avatar"][1] == b"img"
    assert "content" not in call

    assert run(client.like_file("f1")) == {"ok": True}
    assert fake.calls[-1]["url"].endswith("/files/f1/like")

    assert run(client.stories()) == [{"_id": "s1"}]
    assert fake.calls[-1]["url"].endswith("/files/stories")

    assert run(client.ban_user("r1", "u1")) == {"ok": True}
    assert fake.calls[-1]["method"] == "POST"
    assert "/chat/rooms/r1" in fake.calls[-1]["url"]

    assert run(client.set_room_music("r1", "song1")) == {"ok": True}
    assert fake.calls[-1]["method"] == "PUT"
    assert fake.calls[-1]["url"].endswith("/chat/rooms/r1/music")
    assert json.loads(fake.calls[-1]["content"]) == {"fileId": "song1"}

    assert run(client.block_user("u1")) == {"ok": True}
    assert fake.calls[-1]["method"] == "POST"
    assert fake.calls[-1]["url"].endswith("/user/u1/block")
    assert json.loads(fake.calls[-1]["content"]) == {"block": True}

    assert run(client.set_chat_display_name("x")) == {"displayName": "x"}
    assert fake.calls[-1]["url"].endswith("/chat/profile/display-name")

    assert run(client.scheduled_counts()) == {"count": 1}
    assert fake.calls[-1]["url"].endswith("/chat/scheduled/counts")

    reg_fake = AsyncFakeClient(
        [AsyncFakeResponse(200, {"token": "reg-token", "user": {"userId": "7"}})]
    )
    reg_client = AsyncSessionClient(token="old", client=reg_fake)
    assert (
        run(reg_client.register("alice", "pw", cap_token="cap", referral_code="ref"))[
            "token"
        ]
        == "reg-token"
    )
    assert reg_client.token == "reg-token"
    call = reg_fake.calls[-1]
    assert call["url"].endswith("/auth/register")
    assert "Authorization" not in call["headers"]
    assert json.loads(call["content"]) == {
        "displayName": "alice",
        "password": "pw",
        "referralCode": "ref",
        "capToken": "cap",
    }


def test_async_session_iter_messages_paginates():
    fake = AsyncFakeClient(
        [
            AsyncFakeResponse(200, {"messages": [{"_id": "m1"}, {"_id": "m2"}]}),
            AsyncFakeResponse(200, {"messages": [{"_id": "m3"}]}),
        ]
    )
    client = AsyncSessionClient(token="tok", client=fake)

    async def collect():
        return [m async for m in client.iter_messages("room_1", limit=2)]

    messages = run(collect())
    assert [m["_id"] for m in messages] == ["m1", "m2", "m3"]
    assert "/chat/rooms/room_1/messages-init" in fake.calls[0]["url"]
    assert len(fake.calls) == 2


def test_async_session_upload_with_progress():
    fake = AsyncFakeClient(
        [
            AsyncFakeResponse(
                200,
                {
                    "uploadUrl": "https://storage.example/put",
                    "key": "uploads/a.txt",
                },
            ),
            AsyncFakeResponse(200, {"data": {"_id": "file_1"}}),
        ]
    )
    client = AsyncSessionClient(token="tok", client=fake)
    progress = []

    async def go():
        return await client.upload(
            b"abcdef",
            filename="a.txt",
            progress=lambda sent, total: progress.append((sent, total)),
        )

    result = run(go())
    assert result.file_id == "file_1"
    assert result.key == "uploads/a.txt"
    assert progress[0] == (0, 6) and progress[-1] == (6, 6)
    assert fake.put_calls[0]["url"] == "https://storage.example/put"
    assert fake.put_calls[0]["content"] == b"abcdef"
    assert fake.put_calls[0]["headers"]["Content-Length"] == "6"


def test_async_dev_client_health_and_native_search():
    fake = AsyncFakeClient(
        [
            AsyncFakeResponse(200, {"ok": True}),
            AsyncFakeResponse(200, {"tracks": [{"name": "song"}]}),
            AsyncFakeResponse(200, {"items": [1, 2]}),
            AsyncFakeResponse(200, {"items": [3]}),
        ]
    )
    api = AsyncDevClient("vsk_live_id_secret", client=fake)
    assert run(api.health()) == {"ok": True}
    assert run(api.search.tracks(artist="x")) == [{"name": "song"}]
    assert "/search/tracks" in fake.calls[-1]["url"]
    assert "artist=x" in fake.calls[-1]["url"]

    async def pages():
        return [item async for item in api.paginate("/vasls", limit=2)]

    assert run(pages()) == [1, 2, 3]


def test_async_dev_resources_use_native_transport():
    fake = AsyncFakeClient(
        [
            AsyncFakeResponse(200, {"vasls": [{"id": 1}]}),
            AsyncFakeResponse(200, {"genres": ["pop"]}),
            AsyncFakeResponse(200, {"id": "u1"}),
            AsyncFakeResponse(200, {"rooms": [{"_id": "r1"}]}),
            AsyncFakeResponse(200, {"_id": "room_1", "title": "R"}),
            AsyncFakeResponse(200, {"members": [{"_id": "u1"}]}),
            AsyncFakeResponse(200, {"messages": [{"_id": "m1"}]}),
            AsyncFakeResponse(200, {"_id": "m2", "content": "hi"}),
            AsyncFakeResponse(200, {"_id": "t1", "title": "Song"}),
            AsyncFakeResponse(200, {"lyrics": "la"}),
            AsyncFakeResponse(200, {"tracks": [{"_id": "t2"}]}),
            AsyncFakeResponse(200, {"songs": [{"_id": "t3"}]}),
            AsyncFakeResponse(200, {"playlists": [{"_id": "p1"}]}),
            AsyncFakeResponse(200, {"_id": "p1", "name": "P"}),
            AsyncFakeResponse(200, {"ok": True}),
            AsyncFakeResponse(200, {"limit": 5, "used": 1}),
            AsyncFakeResponse(
                200, {"data": {"upload": {"url": "https://s.example/put"}}}
            ),
            AsyncFakeResponse(200, {"data": {"_id": "f1"}}),
            AsyncFakeResponse(200, {"results": [{"ok": True}]}),
            AsyncFakeResponse(200, {"notifications": [{"id": "n1"}]}),
        ]
    )
    api = AsyncDevClient("vsk_live_id_secret", client=fake)

    assert run(api.vasls.feed(limit=1)) == [{"id": 1}]
    assert "/feed" in fake.calls[-1]["url"] and fake.calls[-1]["method"] == "GET"

    assert run(api.music.genres()) == ["pop"]
    assert fake.calls[-1]["url"].endswith("/music/genres")

    assert run(api.users.get("alice")) == {"id": "u1"}
    assert fake.calls[-1]["url"].endswith("/users/alice")

    assert run(api.chat.rooms(public=True)) == [{"_id": "r1"}]
    assert fake.calls[-1]["url"].endswith("/chat/rooms/public")
    assert run(api.chat.room("room_1")) == {"_id": "room_1", "title": "R"}
    assert fake.calls[-1]["url"].endswith("/chat/rooms/room_1")
    assert run(api.chat.members("room_1")) == [{"_id": "u1"}]
    assert fake.calls[-1]["url"].endswith("/chat/rooms/room_1/members")
    assert run(api.chat.messages("room_1")) == [{"_id": "m1"}]
    assert fake.calls[-1]["url"].endswith("/chat/rooms/room_1/messages")
    assert run(api.chat.send("room_1", "hi")) == {"_id": "m2", "content": "hi"}
    assert fake.calls[-1]["method"] == "POST"
    assert fake.calls[-1]["url"].endswith("/chat/rooms/room_1/messages")
    assert json.loads(fake.calls[-1]["content"]) == {"content": "hi"}

    assert run(api.music.track("t1")) == {"_id": "t1", "title": "Song"}
    assert fake.calls[-1]["url"].endswith("/music/tracks/t1")
    assert run(api.music.lyrics("t1")) == {"lyrics": "la"}
    assert fake.calls[-1]["url"].endswith("/music/tracks/t1/lyrics")
    assert run(api.music.similar("t1")) == [{"_id": "t2"}]
    assert fake.calls[-1]["url"].endswith("/music/tracks/t1/similar")
    assert run(api.music.liked()) == [{"_id": "t3"}]
    assert fake.calls[-1]["url"].endswith("/music/liked")
    assert run(api.music.playlists()) == [{"_id": "p1"}]
    assert fake.calls[-1]["url"].endswith("/music/playlists")
    assert run(api.music.playlist("p1")) == {"_id": "p1", "name": "P"}
    assert fake.calls[-1]["url"].endswith("/music/playlists/p1")
    assert run(api.music.play_event("t1", duration=30)) == {"ok": True}
    assert fake.calls[-1]["method"] == "POST"
    assert fake.calls[-1]["url"].endswith("/music/play-events")
    assert json.loads(fake.calls[-1]["content"]) == {
        "duration": 30,
        "trackId": "t1",
    }

    assert run(api.uploads.quota()) == {"limit": 5, "used": 1}
    assert fake.calls[-1]["url"].endswith("/uploads/quota")
    assert run(api.uploads.presign("a.txt", "text/plain", 2)) == {
        "data": {"upload": {"url": "https://s.example/put"}}
    }
    assert fake.calls[-1]["method"] == "POST"
    assert json.loads(fake.calls[-1]["content"]) == {
        "filename": "a.txt",
        "mime_type": "text/plain",
        "file_size": 2,
    }
    assert run(api.uploads.finalize("key_1", name="A")) == {"data": {"_id": "f1"}}
    assert fake.calls[-1]["method"] == "POST"
    assert fake.calls[-1]["url"].endswith("/uploads/finalize")
    assert json.loads(fake.calls[-1]["content"]) == {
        "name": "A",
        "storage_key": "key_1",
    }
    assert run(api.uploads.batch([{"filename": "b.txt"}])) == {
        "results": [{"ok": True}]
    }
    assert fake.calls[-1]["method"] == "POST"
    assert fake.calls[-1]["url"].endswith("/uploads/batch")
    assert json.loads(fake.calls[-1]["content"]) == {"files": [{"filename": "b.txt"}]}

    assert run(api.notifications.list()) == [{"id": "n1"}]
    assert fake.calls[-1]["url"].endswith("/notifications")


class FakeAsyncSio:
    def __init__(self):
        self.handlers = {}
        self.emitted = []
        self.calls = []
        self.connected = False
        self.sid = "sid-1"
        self.acks = {}

    def on(self, event, handler=None):
        if handler is None:
            return lambda fn: self.on(event, fn)
        self.handlers[event] = handler
        return handler

    async def connect(self, url, **kwargs):
        auth = kwargs["auth"]
        if callable(auth):
            auth = auth()
            if inspect.isawaitable(auth):
                auth = await auth
        self.auth = auth
        self.connected = True
        await self.handlers["connect"]()

    async def emit(self, event, data):
        self.emitted.append((event, data))

    async def call(self, event, data, timeout=None):
        self.calls.append((event, data))
        return self.acks.get(event, {"ok": True})

    async def wait(self):
        return None

    async def shutdown(self):
        pass


def test_async_realtime_connects_subscribes_and_sends():
    fake = FakeAsyncSio()
    tokens = iter(["tok-1", "tok-2"])
    rt = AsyncRealtime(
        token="tok-1",
        token_provider=lambda: next(tokens),
        send_gap=0,
        sio=fake,
    )
    received = []

    @rt.on("new-message")
    async def on_message(data):
        received.append(data["content"])

    run(rt.connect())
    assert fake.auth == {"token": "Bearer tok-1"}
    assert fake.emitted[0][0] == "join-chat"

    async def go():
        await rt.subscribe("room_1")
        ack = await rt.send_message("room_1", "hi")
        await rt._dispatch("new-message", {"content": "hello"})
        return ack

    assert run(go()) == {"ok": True}
    assert fake.calls[0][0] == "chat:room:messages-init"
    assert fake.calls[1] == (
        "send-message",
        {"roomId": "room_1", "messageType": "text", "content": "hi"},
    )
    assert received == ["hello"]


class FakeAsyncRealtime:
    def __init__(self):
        self.handlers = {}
        self.ready_hooks = []
        self.sent = []
        self.subscribed = []
        self.connected = False
        self.rooms = set()

    def on(self, event):
        def register(fn):
            self.handlers.setdefault(event, []).append(fn)
            return fn

        return register

    def on_ready(self):
        def register(fn):
            self.ready_hooks.append(fn)
            return fn

        return register

    async def connect(self, timeout=20.0):
        self.connected = True
        for hook in self.ready_hooks:
            await hook()
        return self

    async def subscribe(self, room_id):
        self.subscribed.append(room_id)
        self.rooms.add(room_id)
        return {"ok": True}

    async def send_message(self, room_id, content, **kwargs):
        self.sent.append({"room_id": room_id, "content": content, **kwargs})
        return {"ok": True}

    async def close(self):
        self.connected = False


class FakeAsyncVaslClient:
    def __init__(self, role="member", token="tok"):
        self.token = token
        self.user_id = "bot"
        self.role = role
        self.joined = []
        self.deleted = []
        self.login_calls = 0

    async def login(self, display_name, password, **kwargs):
        self.login_calls += 1
        self.token = "fresh-token"
        return {"token": "fresh-token", "user": {"userId": "bot"}}

    async def auth_session(self):
        return {"ok": True, "user": {"userId": "bot"}}

    async def join_room(self, room_id):
        self.joined.append(room_id)
        return {"ok": True}

    async def room_role(self, room_id, user_id=None, **kwargs):
        return self.role

    async def my_rooms(self):
        return [{"roomId": "room_auto"}]

    async def delete_message(self, message_id):
        self.deleted.append(message_id)
        return {"ok": True}


def test_async_bot_dispatches_commands_and_admin_gate():
    client = FakeAsyncVaslClient(role="member")
    realtime = FakeAsyncRealtime()
    bot = AsyncVaslBot(client=client, realtime=realtime, rooms="auto")
    replies = []

    @bot.command("ping")
    async def ping(ctx):
        await ctx.reply("pong")

    @bot.command("ban", admin_only=True, deny_message="no")
    async def ban(ctx):
        await ctx.reply("banned")

    run(bot.start())
    assert client.joined == ["room_auto"]
    assert realtime.subscribed == ["room_auto"]

    async def go():
        await bot._handle_socket_message(
            {
                "roomId": "room_auto",
                "userId": "u1",
                "sender": {"displayName": "U"},
                "content": ".ping",
            }
        )
        await bot._handle_socket_message(
            {
                "roomId": "room_auto",
                "userId": "u1",
                "sender": {"displayName": "U"},
                "content": ".ban x",
            }
        )
        await bot.stop()

    run(go())
    assert replies == []
    assert realtime.sent == [
        {"room_id": "room_auto", "content": "pong"},
        {"room_id": "room_auto", "content": "no"},
    ]
    assert not realtime.connected

    client.role = "owner"
    bot2 = AsyncVaslBot(
        client=client, realtime=FakeAsyncRealtime(), rooms=["room_auto"]
    )

    @bot2.command("ban", admin_only=True)
    async def ban2(ctx):
        await ctx.reply("banned")

    run(bot2.start())

    async def go2():
        await bot2._handle_socket_message(
            {
                "roomId": "room_auto",
                "userId": "u1",
                "sender": {"displayName": "U"},
                "content": ".ban x",
            }
        )

    realtime2 = bot2.realtime
    run(go2())
    assert realtime2.sent == [{"room_id": "room_auto", "content": "banned"}]


def _make_jwt(exp):
    def part(payload):
        raw = json.dumps(payload).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{part({'alg': 'HS256'})}.{part({'id': 'bot', 'exp': exp})}.sig"


def test_async_bot_refreshes_expiring_token_and_shares_login():
    expired = _make_jwt(time.time() + 10)
    client = FakeAsyncVaslClient(token=expired)
    bot = AsyncVaslBot(
        client=client,
        display_name="bot",
        password="pw",
        realtime=FakeAsyncRealtime(),
        token_refresh_margin=60,
    )

    async def go():
        fresh = await bot.refresh_token()
        again = await bot.refresh_token()
        stale = await bot.refresh_token(force=True, stale_token=expired)
        forced = await bot.refresh_token(force=True)
        provided = await bot._provide_token()
        return fresh, again, stale, forced, provided

    fresh, again, stale, forced, provided = run(go())
    assert fresh == "fresh-token"
    assert again == "fresh-token"
    assert stale == "fresh-token"
    assert forced == "fresh-token"
    assert provided == "fresh-token"
    assert client.login_calls == 2


def test_async_realtime_accepts_async_token_provider():
    fake = FakeAsyncSio()
    calls = []

    async def provider():
        calls.append(True)
        return "async-token"

    rt = AsyncRealtime(token="old", token_provider=provider, sio=fake)
    run(rt.connect())
    assert calls == [True]
    assert fake.auth == {"token": "Bearer async-token"}
    assert rt.token == "async-token"


def test_async_bot_relogins_on_401_and_replays_the_request():
    fake = AsyncFakeClient(
        [
            AsyncFakeResponse(200, {"ok": True, "user": {"userId": "bot"}}),
            AsyncFakeResponse(
                401, {"error": {"code": "session_expired", "message": "expired"}}
            ),
            AsyncFakeResponse(200, {"token": "fresh-token", "user": {"userId": "bot"}}),
            AsyncFakeResponse(200, {"data": {"displayName": "bot"}}),
        ]
    )
    session = AsyncSessionClient(token="old-token", client=fake)
    bot = AsyncVaslBot(
        client=session,
        realtime=FakeAsyncRealtime(),
        display_name="bot",
        password="pw",
    )

    async def go():
        await bot.start()
        bound = session.transport.on_auth_error is bot._auth_hook
        result = await session.me()
        await bot.stop()
        return result, bound

    result, bound = run(go())
    assert result == {"displayName": "bot"}
    assert bound
    assert session.token == "fresh-token"
    assert fake.calls[1]["headers"]["Authorization"] == "Bearer old-token"
    assert fake.calls[2]["url"].endswith("/auth/login")
    assert fake.calls[3]["headers"]["Authorization"] == "Bearer fresh-token"
    assert session.transport.on_auth_error is None


def test_async_bot_relogins_for_delegated_sync_calls_from_worker_thread():
    from conftest import FakeResponse, FakeSession

    async_fake = AsyncFakeClient(
        [
            AsyncFakeResponse(200, {"ok": True, "user": {"userId": "bot"}}),
            AsyncFakeResponse(200, {"token": "fresh-token", "user": {"userId": "bot"}}),
        ]
    )
    sync_session = SessionClient(
        token="old-token",
        session=FakeSession(
            [
                FakeResponse(
                    401,
                    {"error": {"code": "session_expired", "message": "expired"}},
                ),
                FakeResponse(200, {"rooms": [{"roomId": "room_1"}]}),
            ]
        ),
    )
    session = AsyncSessionClient(
        token="old-token", client=async_fake, sync_client=sync_session
    )
    bot = AsyncVaslBot(
        client=session,
        realtime=FakeAsyncRealtime(),
        display_name="bot",
        password="pw",
    )

    async def go():
        await bot.start()
        rooms = await asyncio.to_thread(sync_session.public_rooms)
        await bot.stop()
        return rooms

    rooms = run(go())
    assert rooms == [{"roomId": "room_1"}]
    assert sync_session.token == "fresh-token"
    calls = sync_session.transport.session.calls
    assert calls[0]["headers"]["Authorization"] == "Bearer old-token"
    assert calls[1]["headers"]["Authorization"] == "Bearer fresh-token"
    assert sync_session.transport.on_auth_error is None
    assert session.transport.on_auth_error is None


def test_put_object_async_streams_chunks_with_real_progress():
    from vasl.async_http import put_object_async

    fake = AsyncFakeClient()
    progress = []

    async def go():
        return await put_object_async(
            "https://storage.example/put",
            b"abcdef",
            "text/plain",
            client=fake,
            chunk_size=2,
            progress=lambda sent, total: progress.append((sent, total)),
        )

    assert run(go()) == 200
    assert progress[:4] == [(0, 6), (2, 6), (4, 6), (6, 6)]
    assert progress[-1] == (6, 6)
    assert fake.put_calls[0]["content"] == b"abcdef"
    assert fake.put_calls[0]["headers"]["Content-Length"] == "6"
    assert fake.put_calls[0]["timeout"] == 120.0


def test_async_session_upload_streams_file_and_retries(tmp_path):
    path = tmp_path / "big.bin"
    path.write_bytes(b"0123456789")
    fake = AsyncFakeClient(
        [
            AsyncFakeResponse(
                200,
                {"uploadUrl": "https://storage.example/put", "key": "uploads/big.bin"},
            ),
            AsyncFakeResponse(200, {"data": {"_id": "file_2"}}),
        ]
    )
    fake.put_responses = [ConnectionError("dropped"), AsyncFakeResponse(200, {})]
    client = AsyncSessionClient(token="tok", client=fake)
    progress = []

    async def go():
        return await client.upload(
            path,
            progress=lambda sent, total: progress.append((sent, total)),
            retries=1,
        )

    result = run(go())
    assert result.file_id == "file_2"
    assert result.size == 10
    assert len(fake.put_calls) == 2
    assert fake.put_calls[0]["content"] == b"0123456789"
    assert fake.put_calls[1]["content"] == b"0123456789"
    assert fake.put_calls[0]["headers"]["Content-Length"] == "10"
    # Each attempt reports progress from the start again.
    assert progress.count((0, 10)) == 2
    assert progress[-1] == (10, 10)


def test_async_dev_upload_uses_snake_case_and_streams():
    fake = AsyncFakeClient(
        [
            AsyncFakeResponse(
                200,
                {
                    "upload": {
                        "uploadUrl": "https://storage.example/put",
                        "key": "stor_key",
                    },
                    "storage_key": "stor_key",
                },
            ),
            AsyncFakeResponse(200, {"data": {"id": "file_9"}}),
        ]
    )
    api = AsyncDevClient("vsk_live_id_secret", client=fake)
    progress = []

    async def go():
        return await api.uploads.upload(
            b"xy",
            filename="a.txt",
            name="A",
            tags=["t"],
            progress=lambda sent, total: progress.append((sent, total)),
        )

    result = run(go())
    assert result.file_id == "file_9"
    assert result.size == 2
    assert fake.put_calls[0]["content"] == b"xy"
    assert fake.put_calls[0]["headers"]["Content-Type"] == "text/plain"
    assert json.loads(fake.calls[0]["content"]) == {
        "filename": "a.txt",
        "mime_type": "text/plain",
        "file_size": 2,
    }
    assert json.loads(fake.calls[1]["content"]) == {
        "name": "A",
        "tags": ["t"],
        "storage_key": "stor_key",
    }
    assert progress[0] == (0, 2) and progress[-1] == (2, 2)
