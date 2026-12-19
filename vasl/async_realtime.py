"""Async Socket.IO realtime client on ``socketio.AsyncClient``.

Drop-in async counterpart of :class:`vasl.realtime.Realtime`: same events,
room replay, per-room send pacing, token provider and voice signalling calls,
with coroutine methods and an injectable ``sio=`` for tests.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Literal,
    Optional,
    Set,
    Union,
    overload,
)

from .config import REALTIME_URL, USER_AGENT
from .errors import RealtimeUnavailableError, TransportError
from .moderation import normalize_media_kind, normalize_media_policy
from .types import (
    AckDict,
    MessageEventDict,
    MessagesInitAckDict,
    RoomModerationEventDict,
    SendMessageAckDict,
    TypingEventDict,
    VcJoinAckDict,
    VoiceEventDict,
)
from .utils import inject_stereo_fmtp, jwt_claims

__all__ = ["AsyncRealtime"]

Handler = Callable[..., Any]
TokenProvider = Union[
    Callable[[], Optional[str]], Callable[[], Awaitable[Optional[str]]]
]
_INTERNAL_EVENTS = {"connect", "disconnect", "connect_error", "__disconnect"}


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class AsyncRealtime:
    """Thin wrapper around ``socketio.AsyncClient`` with Vasl's chat semantics."""

    def __init__(
        self,
        token: Optional[str] = None,
        *,
        token_provider: Optional[TokenProvider] = None,
        url: str = REALTIME_URL,
        connect_timeout: float = 20.0,
        send_gap: float = 1.5,
        logger: Optional[Callable[..., Any]] = None,
        sio: Any = None,
    ) -> None:
        if not token and token_provider is None:
            raise ValueError("Realtime needs a session token")
        if sio is None:
            try:
                import socketio
            except ImportError as exc:  # pragma: no cover - depends on extras
                raise RealtimeUnavailableError(
                    'realtime support needs python-socketio: pip install "vasl-sdk[realtime]"'
                ) from exc
            sio = socketio.AsyncClient(
                reconnection=True,
                reconnection_delay=1,
                reconnection_delay_max=15,
                logger=False,
                engineio_logger=False,
            )
        self.token = token or ""
        self.token_provider = token_provider
        self.url = (url or REALTIME_URL).rstrip("/")
        self.send_gap = max(0.0, float(send_gap))
        self.connect_timeout = connect_timeout
        self.log = logger or (lambda *args, **kwargs: None)
        self.frozen = False

        self._sio = sio
        self._handlers: Dict[str, List[Handler]] = {}
        self._ready_hooks: List[Handler] = []
        self._rooms: Set[str] = set()
        self._send_lock: Optional[asyncio.Lock] = None
        self._room_locks: Dict[Any, asyncio.Lock] = {}
        self._last_send_by_room: Dict[str, float] = {}
        self._ready_event: Optional[asyncio.Event] = None

        sio.on("connect", self._handle_connect)
        sio.on("disconnect", self._handle_disconnect)
        sio.on("connect_error", self._handle_connect_error)
        sio.on("*", self._dispatch)

    # -- lazy asyncio primitives ------------------------------------------

    def _lock(self) -> asyncio.Lock:
        if self._send_lock is None:
            self._send_lock = asyncio.Lock()
        return self._send_lock

    @property
    def ready(self) -> asyncio.Event:
        if self._ready_event is None:
            self._ready_event = asyncio.Event()
        return self._ready_event

    def _lock_for_room(self, room_id: Any) -> asyncio.Lock:
        lock = self._room_locks.get(room_id)
        if lock is None:
            lock = asyncio.Lock()
            self._room_locks[room_id] = lock
        return lock

    # -- identity ----------------------------------------------------------

    def _current_token(self) -> str:
        provider = self.token_provider
        if provider is not None and not inspect.iscoroutinefunction(provider):
            try:
                fresh = provider()
            except Exception as exc:  # pragma: no cover - user callback
                self.log(f"[realtime] token provider failed: {exc}")
                fresh = None
            if fresh and not inspect.isawaitable(fresh):
                self.token = str(fresh)
        return self.token or ""

    async def _current_token_async(self) -> str:
        provider = self.token_provider
        if provider is not None:
            try:
                fresh = provider()
                if inspect.isawaitable(fresh):
                    fresh = await fresh
            except Exception as exc:  # pragma: no cover - user callback
                self.log(f"[realtime] token provider failed: {exc}")
                fresh = None
            if fresh:
                self.token = str(fresh)
        return self.token or ""

    def auth_payload(self) -> Dict[str, str]:
        token = self._current_token()
        return {"token": f"Bearer {token}"} if token else {}

    async def async_auth_payload(self) -> Dict[str, str]:
        """Async handshake ``auth``: the provider may be sync or a coroutine."""

        token = await self._current_token_async()
        return {"token": f"Bearer {token}"} if token else {}

    @property
    def user_id(self) -> Optional[str]:
        claims = jwt_claims(self._current_token())
        value = claims.get("id") or claims.get("userId") or claims.get("sub")
        return str(value) if value is not None else None

    @property
    def sid(self) -> Optional[str]:
        return getattr(self._sio, "sid", None)

    @property
    def connected(self) -> bool:
        return bool(getattr(self._sio, "connected", False))

    @property
    def rooms(self) -> Set[str]:
        return set(self._rooms)

    # -- handlers ----------------------------------------------------------

    @overload
    def on(
        self, event: Literal["new-message"]
    ) -> Callable[
        [Callable[[MessageEventDict], Any]], Callable[[MessageEventDict], Any]
    ]: ...

    @overload
    def on(
        self,
        event: Literal["typing", "typing-start", "typing-stop", "peer-typing"],
    ) -> Callable[
        [Callable[[TypingEventDict], Any]], Callable[[TypingEventDict], Any]
    ]: ...

    @overload
    def on(
        self,
        event: Literal[
            "room-banned",
            "you-were-removed",
            "room-deleted",
            "vc:kicked",
            "vc:force-muted",
            "vc:media-forced-off",
        ],
    ) -> Callable[
        [Callable[[RoomModerationEventDict], Any]],
        Callable[[RoomModerationEventDict], Any],
    ]: ...

    @overload
    def on(
        self, event: Literal["vc:join"]
    ) -> Callable[[Callable[[VcJoinAckDict], Any]], Callable[[VcJoinAckDict], Any]]: ...

    @overload
    def on(
        self,
        event: Literal[
            "vc:leave",
            "rtc:offer",
            "rtc:answer",
            "rtc:ice-candidate",
        ],
    ) -> Callable[
        [Callable[[VoiceEventDict], Any]], Callable[[VoiceEventDict], Any]
    ]: ...

    @overload
    def on(self, event: str) -> Callable[[Handler], Handler]: ...

    def on(self, event: str) -> Callable[[Handler], Handler]:
        def register(fn: Handler) -> Handler:
            self.add_handler(event, fn)
            return fn

        return register

    def add_handler(self, event: str, fn: Handler) -> None:
        self._handlers.setdefault(event, []).append(fn)

    def on_ready(self) -> Callable[[Handler], Handler]:
        def register(fn: Handler) -> Handler:
            self._ready_hooks.append(fn)
            return fn

        return register

    async def _dispatch(self, event: str, *args: Any) -> None:
        if event in _INTERNAL_EVENTS:
            return
        data: Any
        if len(args) == 0:
            data = None
        elif len(args) == 1:
            data = args[0]
        else:
            data = list(args)
        handlers = list(self._handlers.get(event, ())) + list(
            self._handlers.get("*", ())
        )
        for handler in handlers:
            try:
                await _maybe_await(handler(data))
            except Exception as exc:  # pragma: no cover - user handler errors
                self.log(f"[realtime] handler for {event!r} failed: {exc}")

    # -- connection --------------------------------------------------------

    async def connect(
        self, *, wait: bool = True, timeout: Optional[float] = None
    ) -> "AsyncRealtime":
        limit = timeout if timeout is not None else self.connect_timeout
        try:
            auth = (
                self.async_auth_payload
                if self.token_provider is not None
                else self.auth_payload
            )
            await _maybe_await(
                self._sio.connect(
                    self.url,
                    auth=auth,
                    headers={"User-Agent": USER_AGENT},
                    transports=["websocket"],
                    wait_timeout=limit,
                )
            )
        except Exception as exc:
            raise TransportError(
                f"realtime connect failed: {type(exc).__name__}: {exc}"
            ) from exc
        if wait and not await self.wait_ready(limit):
            raise TransportError("timed out waiting for realtime ready")
        return self

    async def wait_ready(self, timeout: Optional[float] = None) -> bool:
        try:
            await asyncio.wait_for(
                self.ready.wait(),
                timeout if timeout is not None else self.connect_timeout,
            )
        except asyncio.TimeoutError:
            return False
        return True

    async def _handle_connect(self) -> None:
        self.log(f"[realtime] connected ({self.sid})")
        try:
            payload = {"userId": self.user_id} if self.user_id else {}
            await _maybe_await(self._sio.emit("join-chat", payload))
        except Exception as exc:  # pragma: no cover - defensive
            self.log(f"[realtime] join-chat failed: {exc}")
        await self._replay_rooms()
        self.ready.set()
        for hook in list(self._ready_hooks):
            try:
                await _maybe_await(hook())
            except Exception as exc:  # pragma: no cover
                self.log(f"[realtime] ready hook failed: {exc}")

    async def _handle_disconnect(self, *args: Any) -> None:
        self.ready.clear()
        reason = args[0] if args else ""
        self.log(f"[realtime] disconnected: {reason}")

    async def _handle_connect_error(self, data: Any = None) -> None:
        self.ready.clear()
        self.log(f"[realtime] connect_error: {data}")

    async def _replay_rooms(self) -> None:
        for room_id in list(self._rooms):
            try:
                ack = await self._call(
                    "chat:room:messages-init", {"roomId": room_id}, timeout=8
                )
            except Exception as exc:  # pragma: no cover - reconnect path
                self.log(f"[realtime] resubscribe {room_id} failed: {exc}")
                continue
            if isinstance(ack, dict) and ack.get("ok") is False:
                self.log(f"[realtime] resubscribe {room_id} rejected: {ack}")

    # -- chat --------------------------------------------------------------

    async def subscribe(
        self, room_id: str, *, timeout: float = 8.0
    ) -> MessagesInitAckDict:
        ack = await self._call(
            "chat:room:messages-init", {"roomId": room_id}, timeout=timeout
        )
        if not isinstance(ack, dict) or ack.get("ok") is not False:
            self._rooms.add(room_id)
        return ack

    async def send_message(
        self,
        room_id: str,
        content: str,
        *,
        message_type: str = "text",
        timeout: float = 8.0,
        extra: Optional[Dict[str, Any]] = None,
        reply_to: Optional[Any] = None,
    ) -> SendMessageAckDict:
        payload: Dict[str, Any] = {
            key: value
            for key, value in (extra or {}).items()
            if key not in ("roomId", "messageType", "content", "replyTo")
        }
        payload["roomId"] = room_id
        payload["messageType"] = message_type
        payload["content"] = content
        if reply_to is not None:
            if isinstance(reply_to, str):
                payload["replyTo"] = {"messageId": reply_to}
            else:
                payload["replyTo"] = dict(reply_to)
        async with self._lock_for_room(room_id):
            async with self._lock():
                last = self._last_send_by_room.get(room_id)
            wait = 0.0 if last is None else last + self.send_gap - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                ack = await self._call("send-message", payload, timeout=timeout)
            finally:
                now = time.monotonic()
                async with self._lock():
                    self._last_send_by_room[room_id] = now
        self._note_ack(ack)
        return ack

    def _note_ack(self, ack: Any) -> None:
        if not isinstance(ack, dict):
            return
        if ack.get("ok") is not False and not ack.get("error"):
            return
        detail = " ".join(
            str(ack.get(key) or "") for key in ("error", "message", "reason")
        ).strip()
        lowered = detail.lower()
        frozen = "فریز" in detail or any(
            word in lowered for word in ("frozen", "banned", "ban")
        )
        if frozen:
            self.frozen = True
            self.log(f"[realtime] account looks frozen/banned: {detail[:200]}")
        else:
            self.log(f"[realtime] send rejected: {detail[:200] or ack!r}")

    async def typing(self, room_id: str, *, timeout: float = 4.0) -> AckDict:
        """Signal ``typing-start`` like the web app (no ACK is waited for)."""

        engine_state = getattr(getattr(self._sio, "eio", None), "state", None)
        if not self.connected and engine_state != "connected":
            raise TransportError("realtime socket is not connected")
        try:
            await _maybe_await(self._sio.emit("typing-start", {"roomId": room_id}))
        except Exception as exc:
            raise TransportError(
                f"typing-start failed: {type(exc).__name__}: {exc}"
            ) from exc
        return {"ok": True}

    # -- voice signalling --------------------------------------------------

    async def vc_join(
        self, room_id: str, *, mic_muted: bool = False, timeout: float = 8.0
    ) -> VcJoinAckDict:
        return await self._call(
            "vc:join",
            {"roomId": room_id, "micMuted": bool(mic_muted)},
            timeout=timeout,
        )

    async def vc_leave(self, room_id: str, *, timeout: float = 4.0) -> AckDict:
        return await self._call("vc:leave", {"roomId": room_id}, timeout=timeout)

    async def rtc_offer(
        self,
        room_id: str,
        to: Any,
        sdp: str,
        *,
        stereo: bool = True,
        timeout: float = 8.0,
    ) -> AckDict:
        body = inject_stereo_fmtp(sdp) if stereo else sdp
        return await self._call(
            "rtc:offer",
            {"to": str(to), "roomId": room_id, "data": {"type": "offer", "sdp": body}},
            timeout=timeout,
        )

    async def rtc_answer(
        self,
        room_id: str,
        to: Any,
        sdp: str,
        *,
        stereo: bool = True,
        timeout: float = 8.0,
    ) -> AckDict:
        body = inject_stereo_fmtp(sdp) if stereo else sdp
        return await self._call(
            "rtc:answer",
            {
                "to": str(to),
                "roomId": room_id,
                "data": {"type": "answer", "sdp": body},
            },
            timeout=timeout,
        )

    async def rtc_ice_candidate(
        self,
        room_id: str,
        to: Any,
        candidate: Any,
        *,
        timeout: float = 8.0,
    ) -> AckDict:
        to_dict = getattr(candidate, "to_dict", None)
        data = to_dict() if callable(to_dict) else candidate
        return await self._call(
            "rtc:ice-candidate",
            {"to": str(to), "roomId": room_id, "data": data},
            timeout=timeout,
        )

    # -- voice moderation --------------------------------------------------

    @staticmethod
    def _room_target(room_id: Any) -> str:
        room = str(room_id or "").strip()
        if not room:
            raise ValueError("room_id cannot be empty")
        return room

    @classmethod
    def _moderation_target(cls, room_id: Any, user_id: Any) -> Any:
        room = cls._room_target(room_id)
        user = str(user_id or "").strip()
        if not user:
            raise ValueError("user_id cannot be empty")
        return room, user

    async def vc_mod_mute(
        self,
        room_id: str,
        user_id: str,
        mute: bool = True,
        *,
        timeout: float = 8.0,
    ) -> AckDict:
        room, target = self._moderation_target(room_id, user_id)
        return await self._call(
            "vc:mod-mute",
            {"roomId": room, "targetUserId": target, "mute": bool(mute)},
            timeout=timeout,
        )

    async def vc_mod_kick(
        self, room_id: str, user_id: str, *, timeout: float = 8.0
    ) -> AckDict:
        room, target = self._moderation_target(room_id, user_id)
        return await self._call(
            "vc:mod-kick",
            {"roomId": room, "targetUserId": target},
            timeout=timeout,
        )

    async def vc_mod_media_off(
        self,
        room_id: str,
        user_id: str,
        kind: str = "camera",
        *,
        timeout: float = 8.0,
    ) -> AckDict:
        room, target = self._moderation_target(room_id, user_id)
        return await self._call(
            "vc:mod-media-off",
            {
                "roomId": room,
                "targetUserId": target,
                "kind": normalize_media_kind(kind),
            },
            timeout=timeout,
        )

    async def vc_mute_all(self, room_id: str, *, timeout: float = 8.0) -> AckDict:
        return await self._call(
            "vc:mute-all", {"roomId": self._room_target(room_id)}, timeout=timeout
        )

    async def vc_unmute_all(self, room_id: str, *, timeout: float = 8.0) -> AckDict:
        return await self._call(
            "vc:unmute-all", {"roomId": self._room_target(room_id)}, timeout=timeout
        )

    async def vc_set_mute_newcomers(
        self, room_id: str, on: bool = True, *, timeout: float = 8.0
    ) -> AckDict:
        return await self._call(
            "vc:set-mute-newcomers",
            {"roomId": self._room_target(room_id), "on": bool(on)},
            timeout=timeout,
        )

    async def vc_set_media_policy(
        self,
        room_id: str,
        *,
        cam_policy: Optional[str] = None,
        scr_policy: Optional[str] = None,
        timeout: float = 8.0,
    ) -> AckDict:
        camera = normalize_media_policy(cam_policy)
        screen = normalize_media_policy(scr_policy)
        if camera is None and screen is None:
            raise ValueError("pass cam_policy and/or scr_policy")
        payload: Dict[str, Any] = {"roomId": self._room_target(room_id)}
        if camera is not None:
            payload["camPolicy"] = camera
        if screen is not None:
            payload["scrPolicy"] = screen
        return await self._call("vc:set-media-policy", payload, timeout=timeout)

    async def _call(self, event: str, data: Any, *, timeout: float) -> Any:
        engine_state = getattr(getattr(self._sio, "eio", None), "state", None)
        if not self.connected and engine_state != "connected":
            raise TransportError("realtime socket is not connected")
        try:
            return await _maybe_await(self._sio.call(event, data, timeout=timeout))
        except Exception as exc:
            raise TransportError(
                f"{event} failed: {type(exc).__name__}: {exc}"
            ) from exc

    # -- lifecycle ---------------------------------------------------------

    async def run_forever(self) -> None:
        if not self.connected:
            raise TransportError("realtime socket is not connected")
        await _maybe_await(self._sio.wait())

    async def close(self) -> None:
        self.ready.clear()
        shutdown = getattr(self._sio, "shutdown", None)
        if callable(shutdown):
            try:
                await _maybe_await(shutdown())
            except Exception:  # pragma: no cover - defensive
                pass
        engine = getattr(self._sio, "eio", None)
        if engine is not None and getattr(engine, "state", None) == "connected":
            try:
                await _maybe_await(engine.disconnect())
            except Exception:  # pragma: no cover - defensive
                pass

    async def __aenter__(self) -> "AsyncRealtime":
        return await self.connect()

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()
