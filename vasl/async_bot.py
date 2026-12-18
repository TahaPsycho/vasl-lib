"""Async bot framework on :class:`vasl.async_api.AsyncSessionClient` and
:class:`vasl.async_realtime.AsyncRealtime`.

Same command model as :class:`vasl.bot.VaslBot` (prefix, aliases, cooldowns,
admin/owner gates, room filters, exception isolation), with coroutine handlers
and an async event loop::

    from vasl import AsyncVaslBot

    bot = AsyncVaslBot(display_name="my_bot", password="...", rooms="auto")

    @bot.command("ping")
    async def ping(ctx):
        await ctx.reply("pong")

    async def main():
        await bot.start()
        await bot.realtime.run_forever()

    asyncio.run(main())
"""

from __future__ import annotations

import asyncio
import inspect
import time
import traceback
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, cast

from .async_api import AsyncSessionClient
from .async_realtime import AsyncRealtime
from .bot import Command, Message, VaslBot
from .config import REALTIME_URL
from .errors import AuthenticationError, PermissionDeniedError
from .moderation import is_admin_role, is_owner_role
from .utils import data_of, normalize_digits, token_expiring_soon

__all__ = ["AsyncVaslBot", "AsyncContext"]

Handler = Callable[[Any], Any]
Logger = Callable[..., Any]


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


@dataclass
class AsyncContext:
    """Everything an async command handler needs (mirror of ``Context``)."""

    bot: "AsyncVaslBot"
    message: Message
    command: str
    args: List[str]

    @property
    def room_id(self) -> str:
        return self.message.room_id

    @property
    def sender_id(self) -> str:
        return self.message.sender_id

    @property
    def text(self) -> str:
        return " ".join(self.args)

    @property
    def client(self) -> Any:
        return self.bot.client

    async def role(self) -> Optional[str]:
        return await self.bot.room_role(
            self.room_id, self.sender_id, name=self.message.sender_name
        )

    async def require_admin(self) -> str:
        role = await self.role()
        if not is_admin_role(role):
            raise PermissionDeniedError(
                f"room {self.room_id!r} requires an admin "
                f"(current role: {role or 'unknown'})"
            )
        return role or "admin"

    async def _moderate(self, method: str, *args: Any, **kwargs: Any) -> Any:
        if not self.room_id:
            raise ValueError("moderation needs a command that came from a room")
        action = getattr(self.client, method, None)
        if not callable(action):
            raise NotImplementedError(f"this client does not support {method}()")
        return await _maybe_await(action(self.room_id, *args, **kwargs))

    async def kick(self, user_id: str) -> Any:
        return await self._moderate("kick_user", user_id)

    async def ban(self, user_id: str, reason: str = "") -> Any:
        return await self._moderate("ban_user", user_id, reason)

    async def unban(self, user_id: str) -> Any:
        return await self._moderate("unban_user", user_id)

    async def mute(self, user_id: str, duration: Any = None) -> Any:
        return await self._moderate("mute_user", user_id, duration)

    async def unmute(self, user_id: str) -> Any:
        return await self._moderate("unmute_user", user_id)

    async def restrict(
        self, user_id: str, restrictions: Any, duration: Any = None
    ) -> Any:
        return await self._moderate("restrict_user", user_id, restrictions, duration)

    async def unrestrict(self, user_id: str) -> Any:
        return await self._moderate("unrestrict_user", user_id)

    async def promote(self, user_id: str, permissions: Any = None) -> Any:
        return await self._moderate("promote_admin", user_id, permissions)

    async def demote(self, user_id: str) -> Any:
        return await self._moderate("demote_admin", user_id)

    async def pin(self, message_id: str) -> Any:
        return await self._moderate("pin_message", message_id)

    async def unpin(self, message_id: Optional[str] = None) -> Any:
        return await self._moderate("unpin_message", message_id)

    async def reply(
        self,
        text: str,
        *,
        mention_reply: bool = False,
        ttl: Optional[float] = None,
        **kwargs: Any,
    ) -> Any:
        if mention_reply and self.message.message_id:
            kwargs.setdefault("reply_to", self.message.message_id)
        ack = await self.bot.send(self.room_id, text, **kwargs)
        if ttl is not None and ttl > 0:
            message_id = self.bot.message_id_from_ack(ack)
            if message_id:
                self.bot.schedule_delete(message_id, ttl)
        return ack


class AsyncVaslBot:
    """Async command-driven chat bot for one Vasl account."""

    def __init__(
        self,
        token: Optional[str] = None,
        *,
        display_name: Optional[str] = None,
        password: Optional[str] = None,
        prefix: str = ".",
        rooms: Optional[Iterable[str]] = None,
        self_commands: bool = False,
        cooldown: float = 0.0,
        send_gap: float = 1.5,
        client: Any = None,
        realtime: Any = None,
        socket_url: str = REALTIME_URL,
        logger: Optional[Logger] = None,
        captcha_workers: int = 1,
        role_cache_ttl: float = 60.0,
        token_refresh_margin: float = 60.0,
    ) -> None:
        if not prefix:
            raise ValueError("prefix cannot be empty")
        self.prefix = prefix
        rooms_auto = isinstance(rooms, str) and rooms.strip().lower() == "auto"
        self.auto_rooms = rooms_auto
        if rooms_auto:
            self.rooms: List[str] = []
        elif isinstance(rooms, str):
            self.rooms = [rooms.strip()] if rooms.strip() else []
        else:
            self.rooms = [str(r) for r in (rooms or []) if str(r).strip()]
        self.self_commands = self_commands
        self.default_cooldown = max(0.0, float(cooldown))
        self.send_gap = send_gap
        self.socket_url = socket_url
        self.log: Logger = logger or (lambda *args, **kwargs: None)
        self.captcha_workers = captcha_workers
        self.display_name = display_name
        self.password = password
        self.token_refresh_margin = max(0.0, float(token_refresh_margin))
        self.client = client or AsyncSessionClient(
            token=token, captcha_workers=captcha_workers
        )
        self.realtime = realtime
        self._bound_realtime: Any = None
        self.user_id: Optional[str] = getattr(self.client, "user_id", None)
        self._running = False
        self._ready = False

        self._commands: Dict[str, Command] = {}
        self._aliases: Dict[str, str] = {}
        self._message_hooks: List[Callable[[Message], Any]] = []
        self._event_handlers: Dict[str, List[Callable[..., Any]]] = {}
        self._cooldowns: Dict[tuple, float] = {}
        self.role_cache_ttl = max(0.0, float(role_cache_ttl))
        self._roles: Dict[tuple, tuple] = {}
        self._tasks: set = set()
        self._auth_lock: Optional[asyncio.Lock] = None
        self._auth_loop: Optional[asyncio.AbstractEventLoop] = None
        self._auth_hook: Any = None
        self._auth_hook_transport: Any = None
        self._sync_auth_hook: Any = None
        self._sync_auth_hook_transport: Any = None

    # -- registration ------------------------------------------------------

    @property
    def commands(self) -> Dict[str, Command]:
        return dict(self._commands)

    def add_command(
        self,
        name: str,
        handler: Handler,
        *,
        aliases: Iterable[str] = (),
        cooldown: Optional[float] = None,
        description: str = "",
        admin_only: bool = False,
        owner_only: bool = False,
        deny_message: Optional[str] = None,
    ) -> Command:
        command = Command(
            name=normalize_digits(name).lower(),
            handler=handler,
            aliases=tuple(normalize_digits(alias) for alias in aliases),
            cooldown=cooldown,
            description=description,
            admin_only=admin_only,
            owner_only=owner_only,
            deny_message=deny_message,
        )
        previous = self._commands.get(command.name)
        if previous is not None:
            for alias in previous.aliases:
                if self._aliases.get(alias) == command.name:
                    self._aliases.pop(alias, None)
        self._commands[command.name] = command
        for alias in command.aliases:
            self._aliases[alias] = command.name
        return command

    def command(
        self,
        name: Optional[Any] = None,
        handler: Optional[Handler] = None,
        *,
        aliases: Iterable[str] = (),
        cooldown: Optional[float] = None,
        description: str = "",
        admin_only: bool = False,
        owner_only: bool = False,
        deny_message: Optional[str] = None,
    ) -> Any:
        if callable(name):
            callback = name
            self.add_command(callback.__name__, callback)
            return callback
        if handler is not None:
            self.add_command(
                name or handler.__name__,
                handler,
                aliases=aliases,
                cooldown=cooldown,
                description=description,
                admin_only=admin_only,
                owner_only=owner_only,
                deny_message=deny_message,
            )
            return handler

        def decorator(callback: Handler) -> Handler:
            self.add_command(
                name or callback.__name__,
                callback,
                aliases=aliases,
                cooldown=cooldown,
                description=description,
                admin_only=admin_only,
                owner_only=owner_only,
                deny_message=deny_message,
            )
            return callback

        return decorator

    def on_message(self, handler: Optional[Callable[[Message], Any]] = None) -> Any:
        if handler is None:
            return lambda fn: self.on_message(fn)
        self._message_hooks.append(handler)
        return handler

    def event(self, name: str, handler: Optional[Callable[..., Any]] = None) -> Any:
        def register(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._event_handlers.setdefault(name, []).append(fn)
            return fn

        if handler is None:
            return register
        return register(handler)

    # -- lifecycle ---------------------------------------------------------

    async def _ensure_auth(self) -> None:
        token = getattr(self.client, "token", None)
        if token:
            try:
                info = await _maybe_await(self.client.auth_session())
                data = data_of(info)
                payload = data if isinstance(data, dict) else {}
                user_raw = payload.get("user")
                user = user_raw if isinstance(user_raw, dict) else {}
                self.user_id = (
                    self.user_id
                    or payload.get("userId")
                    or user.get("userId")
                    or user.get("id")
                )
                self.log(f"[auth] token ok (user_id={self.user_id})")
                return
            except AuthenticationError:
                self.log("[auth] session token rejected — trying password login")
        if not (self.display_name and self.password):
            raise AuthenticationError(
                "no usable credentials: pass token=, or display_name= and password="
            )
        await self._password_login()
        self.log(f"[auth] logged in as {self.display_name} (user_id={self.user_id})")

    def _get_auth_lock(self) -> asyncio.Lock:
        if self._auth_lock is None:
            self._auth_lock = asyncio.Lock()
        return self._auth_lock

    async def _password_login(self) -> Optional[str]:
        payload = await _maybe_await(
            self.client.login(
                self.display_name or "",
                self.password or "",
                workers=self.captcha_workers,
            )
        )
        data = data_of(payload)
        if isinstance(data, dict):
            user_raw = data.get("user")
            user = user_raw if isinstance(user_raw, dict) else {}
            self.user_id = (
                getattr(self.client, "user_id", None)
                or data.get("userId")
                or user.get("userId")
                or user.get("id")
                or self.user_id
            )
        return getattr(self.client, "token", None)

    async def refresh_token(
        self, *, force: bool = False, stale_token: Optional[str] = None
    ) -> Optional[str]:
        """Return a usable token, logging in again when needed.

        Refreshes when the JWT ``exp`` is inside ``token_refresh_margin`` or
        when ``force=True`` (after a rejected request). A lock makes concurrent
        callers share one password login; if ``stale_token`` is no longer the
        current token, another caller already refreshed it.
        """

        async with self._get_auth_lock():
            token = getattr(self.client, "token", None)
            if token and stale_token is not None and token != stale_token:
                return token
            if (
                token
                and not force
                and not token_expiring_soon(token, self.token_refresh_margin)
            ):
                return token
            if not (self.display_name and self.password):
                return token
            fresh = await self._password_login()
            self.log("[auth] session refreshed")
            return fresh or token

    async def _refresh_after_auth_error(
        self, stale_token: Optional[str] = None
    ) -> bool:
        """Re-login after a rejected request; True when a token is available."""

        if not (self.display_name and self.password):
            return False
        try:
            token = await self.refresh_token(force=True, stale_token=stale_token)
        except Exception as exc:
            self.log(f"[auth] re-login failed: {exc}")
            return False
        if not token:
            self.log("[auth] re-login produced no token")
            return False
        return True

    async def _provide_token(self) -> str:
        """Realtime ``token_provider``: keep the handshake JWT fresh."""

        try:
            return await self.refresh_token() or ""
        except Exception as exc:
            self.log(f"[auth] token refresh failed: {exc}")
            return getattr(self.client, "token", None) or ""

    def _refresh_after_auth_error_sync(self, stale_token: Optional[str] = None) -> bool:
        """Sync bridge for delegated calls that run in a worker thread."""

        if not (self.display_name and self.password):
            return False
        loop = self._auth_loop
        if loop is None or loop.is_closed() or not loop.is_running():
            return False
        try:
            if asyncio.get_running_loop() is loop:
                self.log("[auth] re-login skipped: sync hook ran on the loop thread")
                return False
        except RuntimeError:
            pass
        coro = self._refresh_after_auth_error(stale_token)
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        except Exception as exc:
            coro.close()
            self.log(f"[auth] re-login failed: {exc}")
            return False
        try:
            return bool(future.result(timeout=30))
        except Exception as exc:
            self.log(f"[auth] re-login failed: {exc}")
            return False

    def _bind_auth_hook(self) -> None:
        transport = getattr(self.client, "transport", None)
        if (
            transport is not None
            and hasattr(transport, "on_auth_error")
            and self._auth_hook_transport is None
            and getattr(transport, "on_auth_error", None) is None
        ):
            self._auth_hook = self._refresh_after_auth_error
            transport.on_auth_error = self._auth_hook
            self._auth_hook_transport = transport
        sync_client = getattr(self.client, "_sync", None)
        sync_transport = getattr(sync_client, "transport", None)
        if (
            sync_transport is not None
            and hasattr(sync_transport, "on_auth_error")
            and self._sync_auth_hook_transport is None
            and getattr(sync_transport, "on_auth_error", None) is None
            and self._auth_loop is not None
        ):
            self._sync_auth_hook = self._refresh_after_auth_error_sync
            sync_transport.on_auth_error = self._sync_auth_hook
            self._sync_auth_hook_transport = sync_transport

    def _build_realtime(self) -> Any:
        return AsyncRealtime(
            token=getattr(self.client, "token", None) or "",
            token_provider=self._provide_token,
            url=self.socket_url,
            send_gap=self.send_gap,
            logger=self.log,
        )

    async def _resolve_rooms(self) -> None:
        resolved: List[str] = []
        if self.auto_rooms:
            fetch = getattr(self.client, "my_rooms", None)
            if callable(fetch):
                try:
                    for room in list(await _maybe_await(fetch()) or []):
                        if isinstance(room, dict):
                            room_id = (
                                room.get("roomId") or room.get("id") or room.get("_id")
                            )
                        else:
                            room_id = room
                        if room_id:
                            resolved.append(str(room_id))
                except Exception as exc:
                    self.log(f"[room] rooms='auto' discovery failed: {exc}")
        for room_id in self.rooms:
            resolve = getattr(self.client, "resolve_room", None)
            text = str(room_id)
            if not text.startswith("room_") and callable(resolve):
                try:
                    found = await _maybe_await(resolve(text))
                    if found:
                        text = str(found)
                except Exception as exc:
                    self.log(f"[room] resolve {text} failed: {exc}")
            if text:
                resolved.append(text)
        self.rooms = list(dict.fromkeys(resolved))

    async def start(
        self, *, block: bool = False, timeout: float = 20.0
    ) -> "AsyncVaslBot":
        """Authenticate, join rooms, connect the socket and bind handlers.

        With ``block=True`` it also waits until the socket closes.
        """
        if self._running:
            return self
        await self._ensure_auth()
        if not getattr(self.client, "token", None):
            raise AuthenticationError("authentication produced no token")
        self._auth_loop = asyncio.get_running_loop()
        self._bind_auth_hook()
        await self.refresh_token()
        if self.realtime is None:
            self.realtime = self._build_realtime()
        await self._resolve_rooms()
        if self.realtime is not self._bound_realtime:
            self.realtime.on("new-message")(self._handle_socket_message)
            for event, handlers in self._event_handlers.items():
                for handler in handlers:
                    self.realtime.on(event)(handler)
            on_ready = getattr(self.realtime, "on_ready", None)
            if callable(on_ready):
                on_ready()(self._handle_ready)
            self._bound_realtime = self.realtime
        for room_id in self.rooms:
            try:
                await _maybe_await(self.client.join_room(room_id))
            except Exception as exc:
                self.log(f"[room] join {room_id} failed (already a member?): {exc}")
        await _maybe_await(self.realtime.connect(timeout=timeout))
        self._running = True
        await self._handle_ready()
        if block:
            await self.realtime.run_forever()
        return self

    async def run(self) -> "AsyncVaslBot":
        """Connect and block until the socket closes."""
        return await self.start(block=True)

    async def stop(self) -> None:
        if self.realtime is not None:
            close = getattr(self.realtime, "close", None)
            if callable(close):
                await _maybe_await(close())
        self.realtime = None
        self._bound_realtime = None
        self._running = False
        self._ready = False
        self._roles.clear()
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        if self._auth_hook_transport is not None:
            try:
                if (
                    getattr(self._auth_hook_transport, "on_auth_error", None)
                    is self._auth_hook
                ):
                    self._auth_hook_transport.on_auth_error = None
            except Exception:  # pragma: no cover - defensive
                pass
            self._auth_hook_transport = None
            self._auth_hook = None
        if self._sync_auth_hook_transport is not None:
            try:
                if (
                    getattr(self._sync_auth_hook_transport, "on_auth_error", None)
                    is self._sync_auth_hook
                ):
                    self._sync_auth_hook_transport.on_auth_error = None
            except Exception:  # pragma: no cover - defensive
                pass
            self._sync_auth_hook_transport = None
            self._sync_auth_hook = None
        self._auth_loop = None
        self._auth_lock = None

    async def __aenter__(self) -> "AsyncVaslBot":
        await self.start()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.stop()

    # -- runtime -----------------------------------------------------------

    async def _subscribe_rooms(self) -> None:
        if self.realtime is None:
            return
        subscribed = set(getattr(self.realtime, "rooms", set()) or set())
        for room_id in self.rooms:
            if room_id in subscribed:
                continue
            try:
                await _maybe_await(self.realtime.subscribe(room_id))
            except Exception as exc:
                self.log(f"[room] subscribe {room_id} failed: {exc}")

    async def _handle_ready(self) -> None:
        await self._subscribe_rooms()
        if self._ready:
            return
        self._ready = True
        self.log(
            "[bot] ready"
            + (f" — rooms: {', '.join(self.rooms)}" if self.rooms else " — all rooms")
        )

    async def room_role(
        self,
        room_id: str,
        user_id: Optional[str] = None,
        *,
        name: Optional[str] = None,
        refresh: bool = False,
    ) -> Optional[str]:
        fetch = getattr(self.client, "room_role", None)
        if not callable(fetch):
            return None
        room = str(room_id or "").strip()
        target = (
            str(user_id).strip()
            if user_id is not None
            else (str(self.user_id) if self.user_id else "")
        )
        if not room or not target:
            return None
        key = (room, target)
        ttl = self.role_cache_ttl
        now = time.monotonic()
        if ttl > 0 and not refresh:
            cached = self._roles.get(key)
            if cached is not None and now - cached[1] < ttl:
                return cached[0]
        try:
            try:
                role = await _maybe_await(fetch(room, target, query=name))
            except TypeError:
                role = await _maybe_await(fetch(room, target))
        except Exception as exc:
            self.log(f"[mod] role lookup for {target} in {room} failed: {exc}")
            return None
        value = str(role).strip().lower() if role else None
        if value and ttl > 0:
            if len(self._roles) >= 256:
                cutoff = time.monotonic() - ttl
                self._roles = {
                    k: entry for k, entry in self._roles.items() if entry[1] >= cutoff
                }
            self._roles[key] = (value, time.monotonic())
        return value

    async def is_admin(self, room_id: str, user_id: Optional[str] = None) -> bool:
        return is_admin_role(await self.room_role(room_id, user_id))

    async def is_owner(self, room_id: str, user_id: Optional[str] = None) -> bool:
        return is_owner_role(await self.room_role(room_id, user_id))

    async def send(self, room_id: str, text: str, **kwargs: Any) -> Any:
        if self.realtime is None:
            raise RuntimeError("bot is not connected")
        if len(text) > 4000:
            raise ValueError("message is longer than 4000 characters")
        ack = await _maybe_await(self.realtime.send_message(room_id, text, **kwargs))
        if isinstance(ack, dict) and ack.get("ok") is False:
            self.log(f"[chat] send rejected: {ack}")
        return ack

    async def _handle_socket_message(self, payload: Any) -> None:
        message = Message.from_socket(payload)
        if not message.room_id:
            return
        if self.rooms and message.room_id not in self.rooms:
            return
        if (
            self.user_id
            and message.sender_id == str(self.user_id)
            and not self.self_commands
        ):
            return
        for hook in list(self._message_hooks):
            try:
                await _maybe_await(hook(message))
            except Exception:
                self.log("[bot] on_message handler failed:\n" + traceback.format_exc())
        await self._dispatch_command(message)

    async def _dispatch_command(self, message: Message) -> None:
        if not message.is_text:
            return
        text = message.content.strip()
        if not text.startswith(self.prefix):
            return
        body = normalize_digits(text[len(self.prefix) :].strip())
        if not body:
            return
        parts = body.split(None, 1)
        name = parts[0].lower()
        rest = parts[1] if len(parts) > 1 else ""
        command = self._commands.get(name)
        if command is None:
            alias = self._aliases.get(name)
            if alias:
                command = self._commands.get(alias)
        if command is None:
            return

        if command.admin_only or command.owner_only:
            role = await self.room_role(
                message.room_id, message.sender_id, name=message.sender_name
            )
            allowed = is_owner_role(role) if command.owner_only else is_admin_role(role)
            if not allowed:
                self.log(
                    f"[mod] denied {command.name!r} to {message.sender_id} "
                    f"in {message.room_id} (role={role!r})"
                )
                if command.deny_message:
                    try:
                        await self.send(message.room_id, command.deny_message)
                    except Exception as exc:  # pragma: no cover
                        self.log(f"[mod] deny reply failed: {exc}")
                return

        cooldown = (
            self.default_cooldown if command.cooldown is None else command.cooldown
        )
        if cooldown > 0:
            key = (message.sender_id, command.name)
            now = time.monotonic()
            seen = self._cooldowns.get(key)
            if seen is not None and now - seen < cooldown:
                return
            self._cooldowns[key] = now
            if len(self._cooldowns) > 1024:
                cutoff = now - max(300.0, float(cooldown))
                self._cooldowns = {
                    entry: ts for entry, ts in self._cooldowns.items() if ts >= cutoff
                }

        args = rest.split() if rest else []
        ctx = AsyncContext(bot=self, message=message, command=command.name, args=args)
        try:
            await _maybe_await(cast(Any, command.handler)(ctx))
        except Exception:
            self.log(
                f"[bot] command {command.name!r} failed:\n" + traceback.format_exc()
            )

    # -- transient messages ------------------------------------------------

    @staticmethod
    def message_id_from_ack(ack: Any) -> Optional[str]:
        return VaslBot.message_id_from_ack(ack)

    def schedule_delete(self, message_id: str, ttl: float) -> Optional[Any]:
        try:
            delay = float(ttl)
        except (TypeError, ValueError):
            return None
        if not message_id or delay <= 0:
            return None
        task = asyncio.ensure_future(self._delete_later(str(message_id), delay))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _delete_later(self, message_id: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            delete = getattr(self.client, "delete_message", None)
            if callable(delete):
                await _maybe_await(delete(message_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - best-effort cleanup
            self.log(f"[chat] delete {message_id} failed: {exc}")

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return (
            f"AsyncVaslBot(user_id={self.user_id!r}, prefix={self.prefix!r}, "
            f"commands={sorted(self._commands)})"
        )
