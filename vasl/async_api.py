"""Async clients: :class:`AsyncSessionClient` and :class:`AsyncDevClient`.

Common :class:`AsyncSessionClient` methods (auth, profile/social, rooms and
roles, chat, feed/files, music, notifications, uploads and pagination) and all
:class:`AsyncDevClient` resource methods (search, vasls, music, users, chat and
rooms, uploads, notifications, plus health/limits/pagination) run directly on
:class:`AsyncTransport` (``httpx.AsyncClient``) without blocking the event loop.
Every ``AsyncSessionClient`` method runs natively on the async transport
(``httpx.AsyncClient``); no public method falls back to a worker thread for
its HTTP call.
"""

from __future__ import annotations

import asyncio
import inspect
import os
from datetime import datetime
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Union,
    cast,
)
from urllib.parse import urlencode
from uuid import uuid4

from ._session.common import _form_fields, _ids
from .async_http import AsyncTransport, put_object_async
from .captcha import solve_captcha as _solve_captcha
from .config import (
    API_ORIGIN,
    CAPTCHA_BASE,
    CDN_BASE,
    DEV_API_BASE,
    SESSION_API_BASE,
)
from .devapi import _id_list
from .errors import APIError, AuthenticationError, ValidationError
from .http import BearerAuth, SignedAuth
from .models import UploadResult
from .moderation import (
    MUTED_ALL,
    duration_seconds,
    is_admin_role,
    normalize_permissions,
    normalize_restrictions,
    role_of,
)
from .session import SessionClient, _needs_captcha
from .signing import quote_segment
from .types import (
    AckDict,
    AuthLoginDict,
    AuthSessionDict,
    ChatFolderDict,
    ChatFoldersDict,
    ChatTabOrderDict,
    CommentDict,
    DevHealthDict,
    DevLimitsDict,
    DevMeDict,
    FileDict,
    GameActionDict,
    GifListDict,
    JsonDict,
    ListeningStateDict,
    MessageDict,
    MusicSearchExtendedDict,
    NotificationDict,
    PinnedVaslsDict,
    PlaylistDict,
    PollStatesDict,
    PollVoteDict,
    ReactionDict,
    RoomDict,
    RoomEnvelopeDict,
    RoomInitDict,
    SessionDict,
    StickerListDict,
    TrackDict,
    UnseenCountDict,
    UploadBatchDict,
    UploadFinalizeDict,
    UploadPresignDict,
    UploadQuotaDict,
    UserDict,
    VaslDict,
)
from .uploads import read_source
from .utils import (
    clean_params,
    data_of,
    extract_items,
    guess_mime,
    guess_name,
    jwt_claims,
    parse_file_id,
    parse_presign,
    token_expiring_soon,
)

__all__ = ["AsyncSessionClient", "AsyncDevClient"]

_SENTINEL = object()


def _async_generator_delegate(name: str) -> Any:
    async def stream(self: Any, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        iterator: Iterator[Any] = getattr(self._sync, name)(*args, **kwargs)
        while True:
            item = await asyncio.to_thread(next, iterator, _SENTINEL)
            if item is _SENTINEL:
                break
            yield item

    stream.__name__ = name
    stream.__qualname__ = name
    stream.__doc__ = f"Async wrapper for ``{name}`` (runs in a worker thread)."
    return stream


def _coroutine_delegate(name: str) -> Any:
    async def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(getattr(self._sync, name), *args, **kwargs)

    method.__name__ = name
    method.__qualname__ = name
    method.__doc__ = f"Async wrapper for ``{name}`` (runs in a worker thread)."
    return method


def _is_generator_method(cls: type, name: str) -> bool:
    attr = inspect.getattr_static(cls, name, None)
    if isinstance(attr, (staticmethod, classmethod)):
        attr = attr.__func__
    return inspect.isgeneratorfunction(attr)


def _install_delegates(target: type, source: type) -> None:
    for name, member in inspect.getmembers(source):
        if name.startswith("_") or not callable(member):
            continue
        if name == "from_token" or name in target.__dict__:
            continue
        if _is_generator_method(source, name):
            setattr(target, name, _async_generator_delegate(name))
        else:
            setattr(target, name, _coroutine_delegate(name))


async def _paginate_async(
    transport: AsyncTransport,
    path: str,
    *,
    params: Optional[Dict[str, Any]],
    items_key: Optional[str],
    limit: int,
    max_pages: int,
    cursor: str,
) -> AsyncIterator[JsonDict]:
    offset = 0
    effective_limit: Optional[int] = None
    for _ in range(max(1, int(max_pages))):
        query = dict(params or {})
        query.setdefault("limit", limit)
        query[cursor] = offset
        payload = await transport.get(path, params=query)
        items = extract_items(payload, *([items_key] if items_key else []))
        if not items:
            return
        for item in items:
            yield item
        if effective_limit is None:
            effective_limit = max(1, min(max(1, int(limit)), len(items)))
        if len(items) < effective_limit:
            return
        offset += len(items)


async def _upload_multipart_async(
    transport: AsyncTransport,
    method: str,
    path: str,
    field: str,
    source: Any,
    *,
    filename: Optional[str] = None,
    mime_type: Optional[str] = None,
    form: Optional[Dict[str, Any]] = None,
    timeout: float = 90,
) -> Any:
    data, name, detected = await asyncio.to_thread(read_source, source, filename)
    kwargs: Dict[str, Any] = {
        "files": {field: (name, data, mime_type or detected)},
        "timeout": timeout,
    }
    if form is not None:
        kwargs["data"] = _form_fields(form)
    return data_of(await transport.request_json(method, path, **kwargs))


class AsyncSessionClient:
    """Async session API client.

    Accepts the same options as :class:`vasl.session.SessionClient` plus an
    injectable ``httpx``-like ``client=`` for tests. Use as::

        async with AsyncSessionClient(token=...) as client:
            me = await client.me()
            async for message in client.iter_messages("room_id"):
                ...
    """

    def __init__(
        self,
        token: Optional[str] = None,
        *,
        base_url: str = SESSION_API_BASE,
        cdn_base: str = CDN_BASE,
        captcha_base: str = CAPTCHA_BASE,
        origin: str = API_ORIGIN,
        timeout: float = 20.0,
        retries: int = 2,
        client: Any = None,
        captcha_workers: int = 1,
        min_interval: float = 0.0,
        jitter: float = 0.25,
        log: Optional[Callable[[Dict[str, Any]], Any]] = None,
        sync_client: Optional[SessionClient] = None,
        auto_relogin: bool = False,
        display_name: Optional[str] = None,
        password: Optional[str] = None,
        token_refresh_margin: float = 60.0,
    ) -> None:
        self.auto_relogin = bool(auto_relogin)
        self.token_refresh_margin = max(0.0, float(token_refresh_margin))
        self._display_name: Optional[str] = display_name
        self._password: Optional[str] = password
        self._auth_lock: Optional[asyncio.Lock] = None
        self.base_url = (base_url or SESSION_API_BASE).rstrip("/")
        self.cdn_base = (cdn_base or CDN_BASE).rstrip("/")
        self.captcha_base = captcha_base
        self.origin = (origin or API_ORIGIN).rstrip("/")
        self.captcha_workers = captcha_workers
        self._sync = sync_client or SessionClient(
            token=token,
            base_url=base_url,
            cdn_base=cdn_base,
            captcha_base=captcha_base,
            origin=origin,
            timeout=timeout,
            retries=retries,
            captcha_workers=captcha_workers,
            min_interval=min_interval,
            jitter=jitter,
            log=log,
        )
        self.token = (
            token or os.environ.get("VASL_TOKEN") or self._sync.token or ""
        ).strip() or None
        self.transport = AsyncTransport(
            self.base_url,
            auth=BearerAuth(self.token),
            timeout=timeout,
            retries=retries,
            client=client,
            require_auth=self._require_token,
            min_interval=min_interval,
            jitter=jitter,
            log=log,
        )
        self._sync.set_token(self.token)
        if (
            self.auto_relogin
            and getattr(self.transport, "on_auth_error", None) is None
            and hasattr(self.transport, "on_auth_error")
        ):
            self.transport.on_auth_error = self._refresh_after_auth_error

    # -- identity ----------------------------------------------------------

    @property
    def user_id(self) -> Optional[str]:
        claims = jwt_claims(self.token)
        value = claims.get("id") or claims.get("userId") or claims.get("sub")
        return str(value) if value is not None else None

    def require_token(self) -> str:
        if not self.token:
            raise AuthenticationError("no session token: pass token= or call login()")
        return self.token

    def _auth_guard(self) -> asyncio.Lock:
        if self._auth_lock is None:
            self._auth_lock = asyncio.Lock()
        return self._auth_lock

    async def _require_token(self) -> None:
        self.require_token()
        if (
            self.auto_relogin
            and self._display_name
            and self._password
            and token_expiring_soon(self.token, self.token_refresh_margin)
        ):
            try:
                await self.refresh_token()
            except Exception:
                pass
        if not self.token:
            raise AuthenticationError("no session token: pass token= or call login()")

    def set_credentials(self, display_name: str, password: str) -> None:
        """Store credentials in memory for :attr:`auto_relogin`."""

        self._display_name = display_name
        self._password = password

    def _remember_credentials(self, display_name: str, password: str) -> None:
        if self.auto_relogin:
            self._display_name = display_name
            self._password = password

    async def refresh_token(
        self, *, force: bool = False, stale_token: Optional[str] = None
    ) -> Optional[str]:
        """Return a usable token, re-logging in with stored credentials when needed.

        The async counterpart of :meth:`SessionClient.refresh_token`. One lock
        makes concurrent callers share a single password login.
        """

        async with self._auth_guard():
            token = self.token
            if token and stale_token is not None and token != stale_token:
                return token
            if (
                token
                and not force
                and not token_expiring_soon(token, self.token_refresh_margin)
            ):
                return token
            if not (self._display_name and self._password):
                return token
            await self.login(
                self._display_name,
                self._password,
                workers=self.captcha_workers,
            )
            return self.token

    async def _refresh_after_auth_error(
        self, stale_token: Optional[str] = None
    ) -> bool:
        """Re-login after a rejected request; True when a token is available."""

        if not (self.auto_relogin and self._display_name and self._password):
            return False
        try:
            token = await self.refresh_token(force=True, stale_token=stale_token)
        except Exception:
            return False
        return bool(token)

    def set_token(self, token: Optional[str]) -> None:
        self.token = token or None
        auth = self.transport.auth
        if isinstance(auth, BearerAuth):
            auth.token = self.token
        else:
            self.transport.auth = BearerAuth(self.token)
        self._sync.set_token(self.token)

    async def resolve_file_url(self, path: Any, name: str = "") -> Optional[str]:
        """Mirror of the web client's file-URL resolution."""

        value = str(path or "").strip()
        if not value:
            return None
        lowered = value.lower()
        if lowered.startswith("http://") or lowered.startswith("https://"):
            return value
        if lowered.startswith("/uploads/") or lowered.startswith("uploads/"):
            key = (
                value[len("/uploads/") :]
                if lowered.startswith("/uploads/")
                else value[len("uploads/") :]
            )
            return f"{self.cdn_base}/{key.lstrip('/')}"
        if value.startswith("/"):
            return f"{self.origin}{value}"
        query = urlencode({"u": value, **({"name": name[:200]} if name else {})})
        return f"{self.base_url}/chat/download?{query}"

    async def playable_url(self, file: Any) -> Optional[str]:
        """Best playable/downloadable URL for a message file or music item."""

        if not isinstance(file, dict):
            return None
        title = ""
        meta = file.get("audioMetadata")
        if isinstance(meta, dict):
            title = str(meta.get("title") or "")
        title = str(file.get("name") or title)
        for candidate in (file.get("filename"), file.get("url"), file.get("path")):
            url = await self.resolve_file_url(candidate, title)
            if url:
                return url
        file_id = file.get("fileId") or file.get("_id") or file.get("id")
        if file_id:
            try:
                inner = await self.file(str(file_id))
            except Exception:
                return None
            if isinstance(inner, dict):
                return await self.resolve_file_url(inner.get("filename"), title)
        return None

    # -- authentication ----------------------------------------------------

    async def login(
        self,
        display_name: str,
        password: str,
        *,
        cap_token: Optional[str] = None,
        solve_captcha: bool = True,
        workers: Optional[int] = None,
    ) -> AuthLoginDict:
        body: Dict[str, Any] = {"displayName": display_name, "password": password}
        if cap_token:
            body["capToken"] = cap_token
        try:
            payload = await self.transport.post(
                "/auth/login", json_body=body, auth=False
            )
        except APIError as exc:
            if not solve_captcha or not _needs_captcha(exc):
                raise
            body["capToken"] = await asyncio.to_thread(
                _solve_captcha,
                self.captcha_base,
                workers=workers or self.captcha_workers,
                timeout=self.transport.timeout,
            )
            payload = await self.transport.post(
                "/auth/login", json_body=body, auth=False
            )
        token = SessionClient._extract_token(payload)
        if not token:
            raise AuthenticationError(
                "login response did not contain a token", payload=payload
            )
        self.set_token(token)
        self._remember_credentials(display_name, password)
        return cast(
            AuthLoginDict, payload if isinstance(payload, dict) else {"token": token}
        )

    async def register(
        self,
        display_name: str,
        password: str,
        *,
        referral_code: Optional[str] = None,
        cap_token: Optional[str] = None,
        workers: Optional[int] = None,
    ) -> AuthLoginDict:
        """Create an account (captcha solved locally) and store the token."""

        body: Dict[str, Any] = {"displayName": display_name, "password": password}
        if referral_code:
            body["referralCode"] = referral_code
        body["capToken"] = cap_token or await asyncio.to_thread(
            _solve_captcha,
            self.captcha_base,
            workers=workers or self.captcha_workers,
            timeout=self.transport.timeout,
        )
        payload = await self.transport.post(
            "/auth/register", json_body=body, auth=False
        )
        token = SessionClient._extract_token(payload)
        if token:
            self.set_token(token)
            self._remember_credentials(display_name, password)
        return cast(AuthLoginDict, payload) if isinstance(payload, dict) else {}

    async def auth_session(self) -> AuthSessionDict:
        return await self.transport.get("/auth/session")

    async def me(self) -> UserDict:
        """``GET /user/profile`` unwrapped from its ``data`` envelope."""

        return data_of(await self.transport.get("/user/profile"))

    @staticmethod
    async def _blob_bytes(response: Any) -> bytes:
        try:
            content = getattr(response, "content", None)
            if content is None:
                content = getattr(response, "text", "")
            if isinstance(content, str):
                content = content.encode("utf-8")
            return bytes(content or b"")
        finally:
            close = getattr(response, "aclose", None) or getattr(
                response, "close", None
            )
            if callable(close):
                result = close()
                if hasattr(result, "__await__"):
                    await result

    async def file_source(self, file_id: str, slide: int = 0) -> bytes:
        """Download the original source bytes (native ``AsyncTransport``)."""

        response = await self.transport.request(
            "GET",
            f"/files/{quote_segment(file_id)}/source",
            params={"slide": slide},
        )
        return await self._blob_bytes(response)

    async def chat_image_copy(self, url: str) -> bytes:
        """Download a chat attachment image as raw bytes (native ``AsyncTransport``)."""

        response = await self.transport.request(
            "GET", "/chat/image-copy", params={"u": str(url)}
        )
        return await self._blob_bytes(response)

    async def is_authenticated(self) -> bool:
        if not self.token:
            return False
        try:
            await self.auth_session()
        except AuthenticationError:
            return False
        return True

    async def sessions(self) -> List[SessionDict]:
        payload = await self.transport.get("/auth/sessions")
        return extract_items(payload, "sessions")

    async def revoke_session(self, session_id: str) -> JsonDict:
        return await self.transport.delete(
            f"/auth/sessions/{quote_segment(session_id)}"
        )

    async def change_password(
        self,
        new_password: str,
        current_password: Optional[str] = None,
        *,
        sign_out_others: bool = True,
        old_password: Optional[str] = None,
    ) -> JsonDict:
        if old_password is not None:
            if current_password is not None and current_password != old_password:
                raise TypeError("pass current_password or old_password, not both")
            current_password = old_password
        body: Dict[str, Any] = {"newPassword": new_password}
        if current_password:
            body["currentPassword"] = current_password
        body["signOutOthers"] = bool(sign_out_others)
        return await self.transport.request_json(
            "PUT", "/user/profile/password", json_body=body
        )

    # -- profile, social and notifications ---------------------------------

    async def update_profile(self, **fields: Any) -> JsonDict:
        return data_of(
            await self.transport.request_json("PUT", "/user/profile", json_body=fields)
        )

    async def update_activity(self) -> JsonDict:
        return data_of(await self.transport.request_json("PUT", "/user/activity"))

    async def set_profile_emoji(self, emoji: str) -> JsonDict:
        return data_of(
            await self.transport.request_json(
                "PUT", "/user/profile/emoji", json_body={"profileEmoji": emoji}
            )
        )

    async def user_profile(self, identifier: str) -> UserDict:
        return data_of(
            await self.transport.get(f"/user/profile/{quote_segment(identifier)}")
        )

    async def set_display_name(self, name: str) -> JsonDict:
        return data_of(
            await self.transport.request_json(
                "PUT",
                "/user/profile/display-name",
                json_body={"displayName": name},
            )
        )

    async def toggle_vasler(self, user_id: str, follow: bool) -> JsonDict:
        return data_of(
            await self.transport.post(
                f"/user/{quote_segment(user_id)}/vasler",
                json_body={"follow": bool(follow)},
            )
        )

    async def upload_limits(self) -> UploadQuotaDict:
        return await self.transport.get("/app/upload-limits")

    async def user_by_mention(self, display_name: str) -> JsonDict:
        wanted = str(display_name or "").strip().lstrip("@")
        payload = await self.transport.get(
            "/chat/users/mention-search", params={"q": wanted}
        )
        items = extract_items(payload, "users")
        if items:
            for item in items:
                if isinstance(item, dict) and (
                    str(item.get("displayName", "")).lower() == wanted.lower()
                ):
                    return item
            return items[0]
        return data_of(payload)

    async def app_config(self) -> JsonDict:
        return await self.transport.get("/app/config")

    async def vpoints_balance(self) -> JsonDict:
        return await self.transport.get("/vpoints/balance")

    async def notifications(self, **params: Any) -> List[NotificationDict]:
        payload = await self.transport.get(
            "/notifications", params=clean_params(params)
        )
        return extract_items(payload, "notifications")

    async def notification_tab_counts(self) -> JsonDict:
        return data_of(await self.transport.get("/notifications/tab-counts"))

    # -- rooms -------------------------------------------------------------

    async def public_rooms(self, **params: Any) -> List[RoomDict]:
        payload = await self.transport.get(
            "/chat/rooms/public", params=clean_params(params)
        )
        return extract_items(payload, "rooms")

    async def my_rooms(self, **params: Any) -> List[RoomDict]:
        payload = await self.transport.get("/chat/rooms", params=clean_params(params))
        return extract_items(payload, "rooms")

    async def join_room(self, room_id: str) -> RoomEnvelopeDict:
        return await self.transport.post(
            f"/chat/rooms/{quote_segment(room_id)}/join", json_body={}
        )

    async def leave_room(
        self,
        room_id: str,
        *,
        dry_run: bool = False,
        successor_id: Optional[str] = None,
    ) -> AckDict:
        body = {"successorId": str(successor_id)} if successor_id else {}
        return await self.transport.request_json(
            "POST",
            self._room_path(room_id, "/leave"),
            params={"dryRun": 1} if dry_run else None,
            json_body=body,
        )

    async def room_messages(self, room_id: str, **params: Any) -> List[MessageDict]:
        payload = await self.transport.get(
            f"/chat/rooms/{quote_segment(room_id)}/messages-init",
            params=clean_params(params),
        )
        return extract_items(payload, "messages")

    async def create_room(self, name: str, **fields: Any) -> RoomEnvelopeDict:
        body = {**fields, "name": name}
        return data_of(await self.transport.post("/chat/rooms", json_body=body))

    async def room(
        self,
        room_id: str,
        *,
        members_page: Optional[int] = None,
        members_limit: Optional[int] = None,
    ) -> RoomDict:
        payload = await self.transport.get(
            self._room_path(room_id, "/info"),
            params=clean_params(
                {"membersPage": members_page, "membersLimit": members_limit}
            ),
        )
        data = data_of(payload)
        if isinstance(data, dict) and isinstance(data.get("room"), dict):
            return data["room"]
        return data

    async def room_init(self, room_id: str, *, members_limit: int = 10) -> RoomInitDict:
        payload = data_of(
            await self.transport.get(
                self._room_path(room_id, "/init"),
                params={"membersLimit": max(1, int(members_limit))},
            )
        )
        return cast(RoomInitDict, payload or {})

    async def room_state(self, room_id: str, *, members_limit: int = 10) -> RoomDict:
        payload = await self.room_init(room_id, members_limit=members_limit)
        if isinstance(payload, dict) and isinstance(payload.get("room"), dict):
            return payload["room"]
        return payload

    async def search_room_members(
        self, room_id: str, query: str = "", **params: Any
    ) -> List[JsonDict]:
        query_params: Dict[str, Any] = {**params, "q": str(query or "")}
        payload = await self.transport.get(
            self._room_path(room_id, "/members/search"),
            params=clean_params(query_params),
        )
        return extract_items(payload, "members", "users")

    async def room_role(
        self,
        room_id: str,
        user_id: Optional[str] = None,
        *,
        query: Optional[str] = None,
    ) -> Optional[str]:
        target = (
            str(user_id).strip()
            if user_id is not None
            else (str(self.user_id) if self.user_id else "")
        )
        if not target:
            return None
        members: Any = []
        if self.user_id and target == str(self.user_id):
            state = await self.room_state(room_id, members_limit=1)
            if isinstance(state, dict):
                role = role_of(state)
                if role:
                    return role
                if isinstance(state.get("members"), list):
                    members = state["members"]
        if not members:
            members = await self.search_room_members(room_id, "")
        for member in members:
            if self._member_matches(member, target):
                return role_of(member)
        wanted = str(query or "").strip()
        if wanted:
            for member in await self.search_room_members(room_id, wanted):
                if self._member_matches(member, target):
                    return role_of(member)
        return None

    async def is_room_admin(self, room_id: str, user_id: Optional[str] = None) -> bool:
        return is_admin_role(await self.room_role(room_id, user_id))

    # -- pagination --------------------------------------------------------

    async def paginate(
        self,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        items_key: Optional[str] = None,
        limit: int = 50,
        max_pages: int = 100,
        cursor: str = "offset",
    ) -> AsyncIterator[JsonDict]:
        async for item in _paginate_async(
            self.transport,
            path,
            params=params,
            items_key=items_key,
            limit=limit,
            max_pages=max_pages,
            cursor=cursor,
        ):
            yield item

    async def iter_rooms(
        self,
        *,
        public: bool = False,
        limit: int = 50,
        max_pages: int = 100,
        **params: Any,
    ) -> AsyncIterator[RoomDict]:
        path = "/chat/rooms/public" if public else "/chat/rooms"
        async for room in self.paginate(
            path,
            params=params,
            items_key="rooms",
            limit=limit,
            max_pages=max_pages,
        ):
            yield cast(RoomDict, room)

    async def iter_messages(
        self,
        room_id: str,
        *,
        limit: int = 50,
        max_pages: int = 100,
        **params: Any,
    ) -> AsyncIterator[MessageDict]:
        room = quote_segment(self._require_ref(room_id, "room_id"))
        async for message in self.paginate(
            f"/chat/rooms/{room}/messages-init",
            params=params,
            items_key="messages",
            limit=limit,
            max_pages=max_pages,
        ):
            yield cast(MessageDict, message)

    # -- chat --------------------------------------------------------------

    async def send_message(
        self,
        room_id: str,
        content: str = "",
        *,
        client_message_id: Optional[str] = None,
        **fields: Any,
    ) -> MessageDict:
        body: Dict[str, Any] = {"content": content, "roomId": str(room_id)}
        body.update(fields)
        body["content"] = content
        body["roomId"] = str(room_id)
        body["clientMessageId"] = (
            client_message_id or body.get("clientMessageId") or str(uuid4())
        )
        return data_of(await self.transport.post("/chat/messages", json_body=body))

    async def edit_message(self, message_id: str, new_text: str) -> MessageDict:
        return await self.transport.request_json(
            "PUT",
            "/chat/messages",
            json_body={"messageId": str(message_id), "newText": str(new_text)},
        )

    async def delete_message(self, message_id: str) -> AckDict:
        return await self.transport.delete(
            f"/chat/messages/{quote_segment(message_id)}"
        )

    async def react(self, message_id: str, emoji: str) -> AckDict:
        return await self.transport.post(
            f"/chat/messages/{quote_segment(message_id)}/reactions",
            json_body={"emoji": str(emoji)},
        )

    async def unreact(self, message_id: str) -> AckDict:
        return await self.transport.delete(
            f"/chat/messages/{quote_segment(message_id)}/reactions"
        )

    async def mark_messages_seen(self, message_ids: Any, room_id: str) -> JsonDict:
        return data_of(
            await self.transport.post(
                "/chat/messages/mark-seen",
                json_body={"messageIds": _ids(message_ids), "roomId": str(room_id)},
            )
        )

    async def search_chat_users(self, query: str) -> JsonDict:
        return data_of(
            await self.transport.get("/chat/users/search", params={"q": str(query)})
        )

    async def stickers(self, page: int = 1, limit: int = 20) -> StickerListDict:
        return data_of(
            await self.transport.get(
                "/chat/stickers", params={"page": page, "limit": limit}
            )
        )

    async def send_gif(
        self,
        room_id: str,
        gif_id: str,
        *,
        reply_to: Optional[Any] = None,
        temp_id: Optional[str] = None,
        caption: Optional[str] = None,
        client_message_id: Optional[str] = None,
    ) -> MessageDict:
        body: Dict[str, Any] = {
            "roomId": str(room_id),
            "gifId": str(gif_id),
            "clientMessageId": str(client_message_id or temp_id or uuid4()),
        }
        if reply_to:
            body["replyTo"] = reply_to
        if temp_id:
            body["tempId"] = str(temp_id)
        if caption:
            body["caption"] = caption
        return data_of(await self.transport.post("/chat/gifs/send", json_body=body))

    async def vote_poll(self, message_id: str, options: Any) -> PollVoteDict:
        """Vote with zero-based option index/indices (``{"options": [...]}``)."""

        if isinstance(options, (str, int)):
            options = [options]
        return await self.transport.post(
            f"/chat/polls/{quote_segment(message_id)}/vote",
            json_body={"options": list(options)},
        )

    async def close_poll(self, message_id: str) -> PollVoteDict:
        return await self.transport.post(
            f"/chat/polls/{quote_segment(message_id)}/close"
        )

    async def schedule_message(
        self,
        room_id: str,
        *,
        send_at: Any,
        content: str = "",
        client_id: Optional[str] = None,
        reply_to: Optional[Any] = None,
        attachments: Optional[Any] = None,
        location: Optional[Any] = None,
        **extra: Any,
    ) -> JsonDict:
        reserved = {
            "roomId",
            "sendAt",
            "clientId",
            "content",
            "replyTo",
            "attachments",
            "location",
        }
        clashing = reserved.intersection(extra)
        if clashing:
            names = ", ".join(sorted(clashing))
            raise TypeError(f"reserved schedule field(s) passed via extra: {names}")
        when = send_at.isoformat() if isinstance(send_at, datetime) else str(send_at)
        body: Dict[str, Any] = {
            "roomId": str(room_id),
            "sendAt": when,
            "clientId": client_id or str(uuid4()),
            "content": content,
        }
        if reply_to is not None:
            body["replyTo"] = reply_to
        if attachments is not None:
            body["attachments"] = list(attachments)
        if location is not None:
            body["location"] = location
        body.update(extra)
        return data_of(await self.transport.post("/chat/scheduled", json_body=body))

    # -- files -------------------------------------------------------------

    async def feed(self, **params: Any) -> List[VaslDict]:
        payload = await self.transport.get("/files", params=clean_params(params))
        return extract_items(payload, "files")

    async def liked_files(self, **params: Any) -> List[VaslDict]:
        payload = await self.transport.get("/files/liked", params=clean_params(params))
        return extract_items(payload, "files")

    async def file(self, file_id: str) -> FileDict:
        return data_of(await self.transport.get(f"/files/{quote_segment(file_id)}"))

    async def delete_file(self, file_id: str) -> AckDict:
        return await self.transport.delete(f"/files/{quote_segment(file_id)}")

    async def share_link(self, file_id: str) -> JsonDict:
        return await self.transport.get(f"/files/{quote_segment(file_id)}/share-link")

    async def file_comments(self, file_id: str, **params: Any) -> List[CommentDict]:
        payload = await self.transport.get(
            f"/files/{quote_segment(file_id)}/comments",
            params=clean_params(params),
        )
        return extract_items(payload, "comments")

    async def comment_file(self, file_id: str, text: str, **extra: Any) -> JsonDict:
        body = {"content": text}
        body.update(extra)
        body["content"] = text
        return await self.transport.post(
            f"/files/{quote_segment(file_id)}/comments", json_body=body
        )

    # -- music -------------------------------------------------------------

    async def music_search(
        self,
        query: Optional[str] = None,
        *,
        sort_by: Optional[str] = None,
        page: int = 1,
        limit: int = 8,
    ) -> List[TrackDict]:
        payload = await self.transport.get(
            "/music/browse",
            params={
                "search": query or "",
                "sortBy": sort_by or ("relevance" if query else "popular"),
                "page": page,
                "limit": limit,
            },
        )
        return extract_items(payload, "songs")

    async def music_discover(self, **params: Any) -> JsonDict:
        return await self.transport.get("/music/discover", params=clean_params(params))

    async def music_playlists(self, **params: Any) -> List[PlaylistDict]:
        payload = await self.transport.get(
            "/music/playlists", params=clean_params(params)
        )
        return extract_items(payload, "playlists")

    async def music_liked(self, **params: Any) -> List[TrackDict]:
        payload = await self.transport.get("/music/liked", params=clean_params(params))
        return extract_items(payload, "songs")

    async def music_queue(self) -> JsonDict:
        return data_of(await self.transport.get("/music/queue"))

    async def music_search_instant(
        self, query: str, page: int = 1, limit: int = 30
    ) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/music/search/instant",
                params={"q": query, "page": page, "limit": limit},
            )
        )

    async def music_search_extended(
        self, query: str, **params: Any
    ) -> MusicSearchExtendedDict:
        return data_of(
            await self.transport.get(
                "/music/search", params=clean_params({**params, "q": query})
            )
        )

    async def play_event(self, song_id: str, **fields: Any) -> JsonDict:
        body = {**fields, "songId": str(song_id)}
        return await self.transport.post("/music/play-event", json_body=body)

    async def _send_multipart(
        self,
        path: str,
        payload: Any,
        *,
        filename: Optional[str],
        mime_type: Optional[str],
        fields: Dict[str, Any],
    ) -> MessageDict:
        return await _upload_multipart_async(
            self.transport,
            "POST",
            path,
            "file",
            payload,
            filename=filename,
            mime_type=mime_type,
            form=fields,
            timeout=120,
        )

    async def send_file(
        self,
        payload: Any,
        *,
        room_id: str,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
        description: str = "",
        reply_to: Optional[Any] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        spoiler: bool = False,
        silent: bool = False,
    ) -> MessageDict:
        body: Dict[str, Any] = {
            "roomId": str(room_id),
            "description": description,
            "replyTo": reply_to,
            "width": width,
            "height": height,
            "spoiler": spoiler,
            "silent": silent,
        }
        return await self._send_multipart(
            "/chat/send-file",
            payload,
            filename=filename,
            mime_type=mime_type,
            fields=body,
        )

    async def send_voice(
        self,
        payload: Any,
        *,
        room_id: str,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
        description: str = "Voice message",
        duration: Optional[int] = None,
        reply_to: Optional[Any] = None,
        client_message_id: Optional[str] = None,
    ) -> MessageDict:
        if filename is None and isinstance(payload, (bytes, bytearray)):
            filename = "voice-message.webm"
        if mime_type is None and str(filename or payload).lower().endswith(".webm"):
            mime_type = "audio/webm"
        body: Dict[str, Any] = {
            "roomId": str(room_id),
            "description": description,
            "duration": duration,
            "replyTo": reply_to,
            "clientMessageId": client_message_id or str(uuid4()),
        }
        return await self._send_multipart(
            "/chat/send-voice",
            payload,
            filename=filename,
            mime_type=mime_type,
            fields=body,
        )

    async def send_video_note(
        self,
        payload: Any,
        *,
        room_id: str,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
        duration: Optional[int] = None,
        reply_to: Optional[Any] = None,
        client_message_id: Optional[str] = None,
    ) -> MessageDict:
        if filename is None and isinstance(payload, (bytes, bytearray)):
            filename = "video-note.webm"
            mime_type = mime_type or "video/webm"
        body: Dict[str, Any] = {
            "roomId": str(room_id),
            "duration": duration,
            "replyTo": reply_to,
            "clientMessageId": client_message_id or str(uuid4()),
        }
        return await self._send_multipart(
            "/chat/send-video-note",
            payload,
            filename=filename,
            mime_type=mime_type,
            fields=body,
        )

    async def upload_gif(
        self,
        payload: Any,
        *,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
    ) -> JsonDict:
        return await _upload_multipart_async(
            self.transport,
            "POST",
            "/chat/gifs/upload",
            "file",
            payload,
            filename=filename,
            mime_type=mime_type,
            timeout=120,
        )

    async def message_date_anchor(self, room_id: str, at: Any) -> JsonDict:
        when = at.isoformat() if hasattr(at, "isoformat") else str(at)
        return data_of(
            await self.transport.get(
                f"/chat/messages/{quote_segment(room_id)}/date-anchor",
                params={"at": when},
            )
        )

    async def song_detect(
        self, clip: Any, *, filename: Optional[str] = None
    ) -> JsonDict:
        if filename is None and isinstance(clip, (bytes, bytearray)):
            filename = "clip.wav"
        return await _upload_multipart_async(
            self.transport,
            "POST",
            "/files/song-detect",
            "clip",
            clip,
            filename=filename,
            timeout=30,
        )

    async def upload_room_avatar(
        self,
        room_id: str,
        payload: Any,
        *,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
    ) -> JsonDict:
        return await _upload_multipart_async(
            self.transport,
            "PUT",
            self._room_path(room_id, "/avatar"),
            "avatar",
            payload,
            filename=filename,
            mime_type=mime_type,
        )

    async def upload_room_banner(
        self,
        room_id: str,
        payload: Any,
        *,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
    ) -> JsonDict:
        return await _upload_multipart_async(
            self.transport,
            "PUT",
            self._room_path(room_id, "/banner"),
            "banner",
            payload,
            filename=filename,
            mime_type=mime_type,
        )

    async def set_room_music(self, room_id: str, file_id: str) -> JsonDict:
        return await self.transport.request_json(
            "PUT",
            self._room_path(room_id, "/music"),
            json_body={"fileId": str(file_id)},
        )

    async def remove_room_music(self, room_id: str) -> JsonDict:
        return await self.transport.delete(self._room_path(room_id, "/music"))

    async def upload_profile_avatar(
        self,
        payload: Any,
        *,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
    ) -> JsonDict:
        return await _upload_multipart_async(
            self.transport,
            "PUT",
            "/user/profile/avatar",
            "avatar",
            payload,
            filename=filename,
            mime_type=mime_type,
        )

    async def upload_profile_background(
        self,
        payload: Any,
        *,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
    ) -> JsonDict:
        return await _upload_multipart_async(
            self.transport,
            "PUT",
            "/user/profile/background",
            "background",
            payload,
            filename=filename,
            mime_type=mime_type,
        )

    async def invite_game(
        self,
        room_id: str,
        game_type: str = "chess",
        *,
        time_control: Optional[Any] = None,
    ) -> MessageDict:
        """Send a game invitation card into a room (optional time control)."""

        body: Dict[str, Any] = {"roomId": str(room_id), "gameType": str(game_type)}
        if time_control is not None:
            body["timeControl"] = time_control
        return data_of(await self.transport.post("/chat/games/invite", json_body=body))

    async def accept_game(self, message_id: str) -> GameActionDict:
        """Accept an invitation, advertising the games this SDK supports."""

        return data_of(
            await self.transport.post(
                f"/chat/games/{quote_segment(message_id)}/accept",
                json_body={
                    "supports": [
                        "xo",
                        "rps",
                        "connect4",
                        "memory",
                        "chess",
                        "chess-clock",
                    ]
                },
            )
        )

    async def decline_game(self, message_id: str) -> GameActionDict:
        """Decline an invite as the invited opponent (empty object body).

        The challenger cannot decline: the API answers ``403`` asking them to
        delete the invite message instead (see :meth:`delete_message`).
        """

        return data_of(
            await self.transport.post(
                f"/chat/games/{quote_segment(message_id)}/decline",
                json_body={},
            )
        )

    async def game_move(self, message_id: str, move: Any) -> GameActionDict:
        """Play a move; ``move`` is the game-specific object the app sends.

        Shapes the app sends: xo ``{"cell": n}``, connect4 ``{"col": n}``,
        memory ``{"flip": n}`` (all zero-based), rps ``{"choice": id}`` and
        chess ``{"from": …, "to": …}`` with an optional ``promotion``. The
        REST call posts ``{"move": …}`` only (the message id is in the path);
        the socket payload carries ``messageId`` separately.
        """

        return data_of(
            await self.transport.post(
                f"/chat/games/{quote_segment(message_id)}/move",
                json_body={"move": move},
            )
        )

    async def resign_game(self, message_id: str) -> GameActionDict:
        """Resign a game; the REST fallback posts an empty object."""

        return data_of(
            await self.transport.post(
                f"/chat/games/{quote_segment(message_id)}/resign",
                json_body={},
            )
        )

    async def game(self, message_id: str) -> GameActionDict:
        """Current board/state for a game message."""

        return data_of(
            await self.transport.get(f"/chat/games/{quote_segment(message_id)}")
        )

    async def yt_import(self, video_id: str) -> JsonDict:
        return data_of(
            await self.transport.post(
                "/music/yt/import", json_body={"videoId": video_id}
            )
        )

    async def yt_import_status(self, job_id: str) -> JsonDict:
        return data_of(
            await self.transport.get(f"/music/yt/import/{quote_segment(job_id)}")
        )

    async def music_store_job(self, job_id: str) -> JsonDict:
        return data_of(
            await self.transport.get(f"/music-store/jobs/{quote_segment(job_id)}")
        )

    async def yt_search(self, query: str, limit: int = 20) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/music/yt/search", params={"q": query, "limit": limit}
            )
        )

    async def music_store_status(self) -> JsonDict:
        return data_of(await self.transport.get("/music-store/status"))

    async def music_store_search(self, query: str) -> JsonDict:
        return data_of(
            await self.transport.get("/music-store/search", params={"q": query})
        )

    async def profile_music_browse(self, query: str = "", page: int = 1) -> JsonDict:
        """Songs selectable for the profile music card."""

        return data_of(
            await self.transport.get(
                "/user/profile/music/browse", params={"q": query, "page": page}
            )
        )

    async def ai_playlist(self, prompt: str) -> JsonDict:
        """Ask the server to build a playlist from a prompt (slow call)."""

        return data_of(
            await self.transport.post(
                "/music-mixes/ai-playlist", json_body={"prompt": prompt}, timeout=45
            )
        )

    async def ai_playlist_status(self) -> JsonDict:
        return data_of(await self.transport.get("/music-mixes/ai-status"))

    async def chat_folders(self) -> ChatFoldersDict:
        return data_of(await self.transport.get("/user/chat-folders"))

    async def set_chat_pins(self, room_ids: Any) -> AckDict:
        """Replace the pinned chat list (``PUT /user/chat-pins``)."""

        return data_of(
            await self.transport.request_json(
                "PUT",
                "/user/chat-pins",
                json_body={"pinnedChatRoomIds": _ids(room_ids)},
            )
        )

    async def reorder_chat_tabs(self, tab_ids: Any) -> ChatTabOrderDict:
        return data_of(
            await self.transport.request_json(
                "PUT",
                "/user/chat-tabs/reorder",
                json_body={"orderedTabIds": _ids(tab_ids)},
            )
        )

    async def create_chat_folder(self, name: str) -> ChatFolderDict:
        return data_of(
            await self.transport.post("/user/chat-folders", json_body={"name": name})
        )

    async def update_chat_folder(
        self,
        folder_id: str,
        name: Optional[str] = None,
        *,
        room_ids: Any = None,
    ) -> ChatFolderDict:
        """Rename a chat folder and/or replace its rooms.

        The app's ``PUT /user/chat-folders/:id`` accepts ``name`` and
        ``roomIds``; send whichever fields are supplied.
        """

        body: Dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if room_ids is not None:
            body["roomIds"] = _ids(room_ids)
        if not body:
            raise ValueError("update_chat_folder requires name or room_ids")
        return data_of(
            await self.transport.request_json(
                "PUT",
                f"/user/chat-folders/{quote_segment(folder_id)}",
                json_body=body,
            )
        )

    async def reorder_chat_folders(self, folder_ids: Any) -> ChatFoldersDict:
        return data_of(
            await self.transport.request_json(
                "PUT",
                "/user/chat-folders/reorder",
                json_body={"orderedFolderIds": _ids(folder_ids)},
            )
        )

    async def delete_chat_folder(self, folder_id: str) -> AckDict:
        return await self.transport.delete(
            f"/user/chat-folders/{quote_segment(folder_id)}"
        )

    async def referral(self) -> JsonDict:
        return data_of(await self.transport.get("/user/referral"))

    async def regenerate_referral(self) -> JsonDict:
        return data_of(await self.transport.post("/user/referral/regenerate"))

    async def report_context(self, user_id: str) -> JsonDict:
        """Context the report dialog shows for a user."""

        return data_of(
            await self.transport.get(f"/user/{quote_segment(user_id)}/report-context")
        )

    async def themes_mine(self) -> JsonDict:
        """Themes created by this account (``GET /themes/mine``)."""

        return data_of(await self.transport.get("/themes/mine"))

    async def theme_by_code(self, code: str) -> JsonDict:
        return data_of(await self.transport.get(f"/themes/code/{quote_segment(code)}"))

    async def delete_theme(self, theme_id: str) -> JsonDict:
        return await self.transport.delete(f"/themes/{quote_segment(theme_id)}")

    async def share_theme(self, theme_id: str) -> JsonDict:
        return await self.transport.post(f"/themes/{quote_segment(theme_id)}/share")

    async def unshare_theme(self, theme_id: str) -> JsonDict:
        return await self.transport.delete(f"/themes/{quote_segment(theme_id)}/share")

    async def set_active_theme(self, theme_id: str) -> JsonDict:
        return data_of(
            await self.transport.request_json(
                "PUT", "/themes/active", json_body={"id": str(theme_id)}
            )
        )

    def _user_path(self, room_id: str, user_id: Any, suffix: str) -> str:
        user = quote_segment(self._require_ref(user_id, "user_id"))
        return self._room_path(room_id, f"{suffix}/{user}")

    async def _notification_list(self, path: str, **params: Any) -> List[Any]:
        payload = await self.transport.get(path, params=clean_params(params))
        return extract_items(payload, "notifications")

    async def _set_blocked(self, user_id: str, blocked: bool) -> JsonDict:
        return await self.transport.post(
            f"/user/{quote_segment(user_id)}/block", json_body={"block": blocked}
        )

    async def send_sticker(
        self, client_message_id: Optional[str] = None, **fields: Any
    ) -> MessageDict:
        """Send a sticker (``POST /chat/send-sticker``).

        The app forwards the sticker payload and adds a ``clientMessageId``,
        preferring the caller's explicit value or the payload's
        ``clientMessageId``/``tempId`` before generating a UUID.
        """

        body: Dict[str, Any] = dict(fields)
        body["clientMessageId"] = str(
            client_message_id
            or body.get("clientMessageId")
            or body.get("tempId")
            or uuid4()
        )
        return data_of(await self.transport.post("/chat/send-sticker", json_body=body))

    async def delete_message_for_me(self, message_ids: Any) -> AckDict:
        """Hide messages from this account only (they stay for everyone else)."""

        return await self.transport.post(
            "/chat/messages/delete-for-me", json_body={"messageIds": _ids(message_ids)}
        )

    async def forward_messages(
        self, message_ids: Any, target_room_id: str, **extra: Any
    ) -> AckDict:
        ids = _ids(message_ids)
        body = {"messageIds": ids, "targetRoomId": str(target_room_id)}
        body.update(extra)
        body["messageIds"] = ids
        body["targetRoomId"] = str(target_room_id)
        return await self.transport.post("/chat/messages/forward", json_body=body)

    async def reactions(
        self,
        message_id: str,
        *,
        emoji: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: int = 50,
    ) -> List[ReactionDict]:
        """Reactors of a message (``GET …/reactions``, the app's defaults)."""

        return data_of(
            await self.transport.get(
                f"/chat/messages/{quote_segment(message_id)}/reactions",
                params=clean_params({"emoji": emoji, "cursor": cursor, "limit": limit}),
            )
        )

    async def seen_by(self, message_id: str, cursor: Optional[str] = None) -> AckDict:
        return data_of(
            await self.transport.get(
                f"/chat/seen-by/{quote_segment(message_id)}",
                params=clean_params({"cursor": cursor}),
            )
        )

    async def presign_chat_media(
        self,
        filename: str,
        mime_type: str,
        file_size: int,
        *,
        as_file: bool = False,
    ) -> UploadPresignDict:
        """Presign a chat attachment (``POST /chat/media/presign``)."""

        body: Dict[str, Any] = {
            "filename": filename,
            "mimeType": mime_type,
            "fileSize": int(file_size),
        }
        if as_file:
            body["asFile"] = True
        return data_of(await self.transport.post("/chat/media/presign", json_body=body))

    async def discover_rooms(self, query: Optional[str] = None) -> JsonDict:
        """Search public rooms/channels (``GET /chat/discover``)."""

        return data_of(
            await self.transport.get(
                "/chat/discover", params=clean_params({"q": query})
            )
        )

    async def recommended_rooms(self) -> JsonDict:
        return data_of(await self.transport.get("/chat/recommendations"))

    async def global_top(self) -> JsonDict:
        return data_of(await self.transport.get("/chat/global-top"))

    async def chat_profile(self) -> JsonDict:
        """The chat-side profile (``GET /chat/profile``)."""

        return data_of(await self.transport.get("/chat/profile"))

    async def check_chat_display_name(self, name: str) -> JsonDict:
        """Availability check for the chat display name."""

        return data_of(
            await self.transport.get(f"/chat/profile/check-name/{quote_segment(name)}")
        )

    async def common_rooms(
        self, user_id: str, cursor: Optional[str] = None, limit: int = 30
    ) -> JsonDict:
        """Rooms shared with another account (``GET /chat/common-rooms/:id``)."""

        return data_of(
            await self.transport.get(
                f"/chat/common-rooms/{quote_segment(user_id)}",
                params=clean_params({"limit": limit, "cursor": cursor}),
            )
        )

    async def private_chat_summary(self, user_id: str) -> JsonDict:
        """Shared media/links summary for the DM with ``user_id``."""

        return data_of(
            await self.transport.get(
                f"/chat/private-with/{quote_segment(user_id)}/shared-summary"
            )
        )

    async def notification_settings(self) -> JsonDict:
        return data_of(await self.transport.get("/chat/notifications/settings"))

    async def general_online_users(self) -> JsonDict:
        return data_of(await self.transport.get("/chat/online-general-users"))

    async def newer_messages(
        self, room_id: str, after_id: str, limit: int = 30
    ) -> JsonDict:
        """Messages after a known id (``GET …/newer``)."""

        return data_of(
            await self.transport.get(
                f"/chat/messages/{quote_segment(room_id)}/newer",
                params={"afterId": str(after_id), "limit": limit},
            )
        )

    async def messages_around(
        self, message_id: str, around_id: str, limit: int = 25
    ) -> JsonDict:
        """A window of messages around another message."""

        return data_of(
            await self.transport.get(
                f"/chat/messages/{quote_segment(message_id)}/around/"
                f"{quote_segment(around_id)}",
                params={"limit": limit},
            )
        )

    async def search_room_messages(
        self,
        room_id: str,
        query: str,
        *,
        sender: Optional[str] = None,
        mentions_me: bool = False,
        before: Optional[str] = None,
        since: Optional[str] = None,
        until: Optional[str] = None,
        resume: Optional[str] = None,
    ) -> JsonDict:
        """Search inside one room with the app's filter names.

        ``sender`` is sent as ``from`` and ``mentions_me`` as
        ``mentions=me``, matching the web client's mapping.
        """

        return data_of(
            await self.transport.get(
                f"/chat/messages/{quote_segment(room_id)}/search",
                params=clean_params(
                    {
                        "q": query,
                        "from": sender,
                        "mentions": "me" if mentions_me else None,
                        "before": before,
                        "since": since,
                        "until": until,
                        "resume": resume,
                    }
                ),
            )
        )

    async def open_private_chat(self, user_id: str) -> JsonDict:
        """Get or create the one-to-one room with ``user_id``."""

        return data_of(
            await self.transport.post(
                "/chat/private-chat", json_body={"targetUserId": str(user_id)}
            )
        )

    async def saved_messages_room(self) -> JsonDict:
        """Get or create the personal saved-messages room (no body)."""

        return data_of(await self.transport.post("/chat/saved-messages-room"))

    async def set_chat_display_name(self, name: str) -> JsonDict:
        """Set the display name shown in chat (a chat-specific route)."""

        return data_of(
            await self.transport.post(
                "/chat/profile/display-name", json_body={"displayName": name}
            )
        )

    async def delete_private_chat(
        self, room_id: str, delete_for_both: bool = False
    ) -> JsonDict:
        return await self.transport.delete(
            f"/chat/private/{quote_segment(room_id)}",
            params={"deleteForBoth": bool(delete_for_both)},
        )

    async def remove_attachment(self, message_id: str, url: str) -> JsonDict:
        """Remove one album item from a message (``{url}``)."""

        return data_of(
            await self.transport.post(
                f"/chat/messages/{quote_segment(message_id)}/attachments/remove",
                json_body={"url": url},
            )
        )

    async def presign_chat_thumbnail(
        self, filename: str, mime_type: str, file_size: int
    ) -> UploadPresignDict:
        """Presign a chat media thumbnail (``filename/mimeType/fileSize``)."""

        return data_of(
            await self.transport.post(
                "/chat/media/presign-thumbnail",
                json_body={
                    "filename": filename,
                    "mimeType": mime_type,
                    "fileSize": int(file_size),
                },
            )
        )

    async def room_mentions(
        self, room_id: str, after: Optional[str] = None, limit: int = 100
    ) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/chat/rooms/{quote_segment(room_id)}/mentions",
                params=clean_params({"after": after, "limit": limit}),
            )
        )

    async def check_mentions(self, room_id: str, message_ids: Any) -> JsonDict:
        return data_of(
            await self.transport.post(
                f"/chat/rooms/{quote_segment(room_id)}/mentions/check",
                json_body={"messageIds": _ids(message_ids)},
            )
        )

    async def room_hidden_from(self, room_id: str) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/chat/rooms/{quote_segment(room_id)}/hidden-from"
            )
        )

    async def check_room_custom_id(self, room_id: str, value: str) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/chat/rooms/{quote_segment(room_id)}/custom-id-available",
                params={"value": value},
            )
        )

    async def unread_rooms(self) -> JsonDict:
        return data_of(await self.transport.get("/chat/rooms/unread-only"))

    async def rooms_with_unread(
        self,
        since: Optional[str] = None,
        full: bool = False,
        limit: Optional[int] = None,
        before: Optional[str] = None,
    ) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/chat/rooms/with-unread",
                params=clean_params(
                    {
                        "since": since,
                        "full": "1" if full else None,
                        "limit": limit,
                        "before": before,
                    }
                ),
            )
        )

    async def mark_rooms_read(
        self,
        room_ids: Any,
        scope: Optional[str] = None,
        folder_id: Optional[str] = None,
    ) -> JsonDict:
        return data_of(
            await self.transport.post(
                "/chat/rooms/mark-read",
                json_body=clean_params(
                    {
                        "roomIds": _ids(room_ids),
                        "scope": scope,
                        "folderId": folder_id,
                    }
                ),
            )
        )

    async def create_room_check(self, **params: Any) -> JsonDict:
        """Check a room name/id before creating it."""

        return data_of(
            await self.transport.get(
                "/chat/rooms/create-check", params=clean_params(params)
            )
        )

    async def frequent_stickers(self) -> StickerListDict:
        return data_of(await self.transport.get("/chat/stickers/frequent"))

    async def popular_stickers(self, page: int = 1, limit: int = 20) -> StickerListDict:
        return data_of(
            await self.transport.get(
                "/chat/stickers/popular", params={"page": page, "limit": limit}
            )
        )

    async def search_stickers(
        self, query: str, page: int = 1, limit: int = 20
    ) -> StickerListDict:
        return data_of(
            await self.transport.get(
                "/chat/stickers/search",
                params={"q": query, "page": page, "limit": limit},
            )
        )

    async def use_sticker(self, **fields: Any) -> AckDict:
        """Record a sticker use; ``fields`` is the app's payload unchanged."""

        return data_of(
            await self.transport.post("/chat/stickers/use", json_body=fields)
        )

    async def save_sticker_url(self, url: str) -> AckDict:
        """Save a sticker from a URL (``{url}``)."""

        return data_of(
            await self.transport.post("/chat/stickers/save-url", json_body={"url": url})
        )

    async def save_gif(self, gif_id: str) -> AckDict:
        return data_of(
            await self.transport.post(
                "/chat/gifs/saved", json_body={"gifId": str(gif_id)}
            )
        )

    async def unsave_gif(self, gif_id: str) -> AckDict:
        return await self.transport.delete(f"/chat/gifs/saved/{quote_segment(gif_id)}")

    async def report_gif(
        self, gif_id: str, reason: str, note: Optional[str] = None
    ) -> JsonDict:
        return data_of(
            await self.transport.post(
                "/chat/gifs/report",
                json_body=clean_params(
                    {"gifId": str(gif_id), "reason": reason, "note": note}
                ),
            )
        )

    async def gif_status(self) -> JsonDict:
        return data_of(await self.transport.get("/chat/gifs/status"))

    async def trending_gifs(
        self, pos: Optional[str] = None, limit: int = 24
    ) -> GifListDict:
        return data_of(
            await self.transport.get(
                "/chat/gifs/trending",
                params=clean_params({"limit": limit, "pos": pos}),
            )
        )

    async def search_gifs(
        self, query: str, pos: Optional[str] = None, limit: int = 24
    ) -> GifListDict:
        return data_of(
            await self.transport.get(
                "/chat/gifs/search",
                params=clean_params({"q": query, "limit": limit, "pos": pos}),
            )
        )

    async def saved_gifs(self, offset: int = 0, limit: int = 100) -> GifListDict:
        return data_of(
            await self.transport.get(
                "/chat/gifs/saved",
                params=clean_params({"limit": limit, "offset": offset or None}),
            )
        )

    async def retract_poll_vote(self, message_id: str) -> PollVoteDict:
        return await self.transport.delete(
            f"/chat/polls/{quote_segment(message_id)}/vote"
        )

    async def poll_states(self, message_ids: Any) -> PollStatesDict:
        """Current tally for several poll messages in one request."""

        return data_of(
            await self.transport.post(
                "/chat/polls/state", json_body={"messageIds": _ids(message_ids)}
            )
        )

    async def poll_voters(
        self,
        message_id: str,
        option: Optional[str] = None,
        cursor: Optional[str] = None,
    ) -> JsonDict:
        """Voters for a zero-based poll option index (``option="0"``).

        Anonymous polls answer ``403 POLL_ANONYMOUS`` (the default when a
        poll is created without ``anonymous: false``), so only non-anonymous
        polls expose their voters.
        """

        return data_of(
            await self.transport.get(
                f"/chat/polls/{quote_segment(message_id)}/voters",
                params=clean_params({"option": option, "cursor": cursor}),
            )
        )

    async def scheduled_counts(self) -> JsonDict:
        return data_of(await self.transport.get("/chat/scheduled/counts"))

    async def scheduled_in_room(self, room_id: str) -> JsonDict:
        return data_of(
            await self.transport.get(f"/chat/scheduled/room/{quote_segment(room_id)}")
        )

    async def update_scheduled(self, scheduled_id: str, **fields: Any) -> JsonDict:
        return data_of(
            await self.transport.request_json(
                "PATCH",
                f"/chat/scheduled/{quote_segment(scheduled_id)}",
                json_body=fields,
            )
        )

    async def send_scheduled_now(self, scheduled_id: str) -> JsonDict:
        """Publish a scheduled message immediately (no request body)."""

        return await self.transport.post(
            f"/chat/scheduled/{quote_segment(scheduled_id)}/send-now"
        )

    async def delete_scheduled(self, scheduled_id: str) -> JsonDict:
        return await self.transport.delete(
            f"/chat/scheduled/{quote_segment(scheduled_id)}"
        )

    async def scheduled_files(self, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get("/files/scheduled", params=clean_params(params))
        )

    async def update_scheduled_file(self, file_id: str, **fields: Any) -> JsonDict:
        return data_of(
            await self.transport.request_json(
                "PATCH", f"/files/scheduled/{quote_segment(file_id)}", json_body=fields
            )
        )

    async def publish_scheduled_file(self, file_id: str) -> JsonDict:
        return await self.transport.post(
            f"/files/scheduled/{quote_segment(file_id)}/publish-now"
        )

    async def delete_scheduled_file(self, file_id: str) -> JsonDict:
        return await self.transport.delete(f"/files/scheduled/{quote_segment(file_id)}")

    async def activity(
        self, kind: Optional[str] = None, cursor: Optional[str] = None
    ) -> JsonDict:
        """``GET /files/activity`` — follow/like activity, newest first."""

        return data_of(
            await self.transport.get(
                "/files/activity",
                params=clean_params({"type": kind, "cursor": cursor}),
            )
        )

    async def mark_files_seen(self, file_ids: Any) -> AckDict:
        """Mark feed posts as viewed (drives the unseen badge)."""

        return await self.transport.post(
            "/files/seen", json_body={"fileIds": _ids(file_ids)}
        )

    async def mark_following_seen(self, user_ids: Any) -> AckDict:
        return await self.transport.post(
            "/files/following/seen", json_body={"userIds": _ids(user_ids)}
        )

    async def post_text(self, **fields: Any) -> VaslDict:
        """Create a text vasl (``POST /files/text``) with an opaque body.

        The web client forwards the object it already assembled
        (``createTextPost: (body) => POST /files/text``), so the field names
        are chosen by the caller and never validated or renamed here. Pass
        exactly the keys the server should receive; nothing is added.
        """

        return await self.transport.post("/files/text", json_body=fields)

    async def refresh_feed(self) -> JsonDict:
        """Ask the server to refresh the feed cache (no body)."""

        return await self.transport.post("/files/refresh-feed")

    async def presign_thumbnail(self, **fields: Any) -> UploadPresignDict:
        """Presign a thumbnail upload; the app's fields are sent unchanged."""

        return data_of(
            await self.transport.post("/files/presign-thumbnail", json_body=fields)
        )

    async def cover_frames(self, file_id: str, slide: int = 0) -> JsonDict:
        """Candidate cover frames for a video slide (``GET …/cover-frames``)."""

        return data_of(
            await self.transport.get(
                f"/files/{quote_segment(file_id)}/cover-frames",
                params={"slide": slide},
            )
        )

    async def cover_frame(self, file_id: str, slide_index: int, at_ms: int) -> JsonDict:
        """Pick a video cover (``{slideIndex, atMs}``)."""

        return data_of(
            await self.transport.post(
                f"/files/{quote_segment(file_id)}/cover-frame",
                json_body={"slideIndex": slide_index, "atMs": at_ms},
            )
        )

    async def set_feed_pref(self, file_id: str, pref: str) -> JsonDict:
        return data_of(
            await self.transport.post(
                f"/feed-prefs/files/{quote_segment(file_id)}",
                json_body={"pref": pref},
            )
        )

    async def clear_file_feed_pref(self, file_id: str) -> JsonDict:
        """Remove the preference set on one file (``DELETE …/files/:id``)."""

        return await self.transport.delete(
            f"/feed-prefs/files/{quote_segment(file_id)}"
        )

    async def mute_author(
        self, author_id: str, file_id: Optional[str] = None
    ) -> JsonDict:
        return data_of(
            await self.transport.post(
                f"/feed-prefs/authors/{quote_segment(author_id)}",
                json_body=clean_params({"fileId": file_id}),
            )
        )

    async def unmute_author(self, author_id: str) -> JsonDict:
        return await self.transport.delete(
            f"/feed-prefs/authors/{quote_segment(author_id)}"
        )

    async def feed_prefs(
        self,
        kind: Optional[str] = None,
        before: Optional[str] = None,
        limit: int = 30,
    ) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/feed-prefs",
                params=clean_params({"type": kind, "limit": limit, "before": before}),
            )
        )

    async def delete_feed_pref_entry(self, pref_id: str) -> JsonDict:
        """Delete one stored feed-pref entry by its own id (``DELETE /feed-prefs/:id``)."""

        return await self.transport.delete(f"/feed-prefs/{quote_segment(pref_id)}")

    async def clear_feed_prefs(self, types: Any) -> JsonDict:
        return await self.transport.delete(
            "/feed-prefs", params={"types": ",".join(_ids(types))}
        )

    async def start_video_edit(self, key: str, edit: Any) -> JsonDict:
        return data_of(
            await self.transport.post(
                "/files/video-edit", json_body={"key": key, "edit": edit}
            )
        )

    async def video_edit_status(self, job_id: str) -> JsonDict:
        return data_of(
            await self.transport.get(f"/files/video-edit/{quote_segment(job_id)}")
        )

    async def cancel_video_edit(self, job_id: str) -> JsonDict:
        return await self.transport.delete(f"/files/video-edit/{quote_segment(job_id)}")

    async def replace_file_media(self, file_id: str, **fields: Any) -> JsonDict:
        """Replace a post's media record (``PUT /files/:id/media``, JSON).

        The app sends ``mimeType``, ``originalName`` and ``slideIndex`` plus:

        * ``reason="replace"``/``"crop"`` and the new storage ``key``;
        * ``reason="cover"`` and the ``thumbnailKey`` (optional ``coverAtMs``).

        The payload is forwarded unchanged. Replace/crop require a non-empty
        ``key`` and fail before the request when it is missing.
        """

        reason = fields.get("reason")
        if reason in {"replace", "crop"} and not fields.get("key"):
            raise ValueError(f"replace_file_media requires key when reason={reason!r}")
        return data_of(
            await self.transport.request_json(
                "PUT", f"/files/{quote_segment(file_id)}/media", json_body=fields
            )
        )

    async def like_file(self, file_id: str) -> AckDict:
        """Toggle a like on a vasl (``POST /files/:id/like``)."""

        return await self.transport.post(
            f"/files/{quote_segment(file_id)}/like", json_body={}
        )

    async def unlike_file(self, file_id: str) -> AckDict:
        """Remove the like (idempotent ``DELETE``)."""

        return await self.transport.delete(f"/files/{quote_segment(file_id)}/like")

    async def upvote_file(self, file_id: str) -> AckDict:
        return await self.transport.post(
            f"/files/{quote_segment(file_id)}/upvote", json_body={}
        )

    async def downvote_file(self, file_id: str) -> AckDict:
        return await self.transport.post(
            f"/files/{quote_segment(file_id)}/downvote", json_body={}
        )

    async def file_voters(self, file_id: str, **params: Any) -> List[JsonDict]:
        payload = await self.transport.get(
            f"/files/{quote_segment(file_id)}/voters", params=clean_params(params)
        )
        return extract_items(payload, "users", "voters")

    async def vote_file_poll(self, file_id: str, option_index: int) -> AckDict:
        """Vote on a post's poll; the app sends the zero-based option index."""

        return await self.transport.post(
            f"/files/{quote_segment(file_id)}/poll/vote",
            json_body={"optionIndex": option_index},
        )

    async def file_revasls(self, file_id: str, **params: Any) -> List[JsonDict]:
        payload = await self.transport.get(
            f"/files/{quote_segment(file_id)}/revasls", params=clean_params(params)
        )
        return extract_items(payload, "files", "vasls")

    async def revasl_quick(self, file_id: str, **fields: Any) -> VaslDict:
        """Re-vasl a post with no extra text (the app's one-tap button)."""

        return await self.transport.post(
            f"/files/{quote_segment(file_id)}/revasl-quick", json_body=fields
        )

    async def delete_comment(self, file_id: str, comment_id: str) -> JsonDict:
        return await self.transport.delete(
            f"/files/{quote_segment(file_id)}/comments/{quote_segment(comment_id)}"
        )

    async def like_comment(self, file_id: str, comment_id: str) -> JsonDict:
        return await self.transport.post(
            f"/files/{quote_segment(file_id)}/comments/"
            f"{quote_segment(comment_id)}/like",
            json_body={},
        )

    async def pin_comment(self, file_id: str, comment_id: str) -> JsonDict:
        return await self.transport.post(
            f"/files/{quote_segment(file_id)}/comments/{quote_segment(comment_id)}/pin",
            json_body={},
        )

    async def unpin_comment(self, file_id: str, comment_id: str) -> JsonDict:
        return await self.transport.delete(
            f"/files/{quote_segment(file_id)}/comments/{quote_segment(comment_id)}/pin"
        )

    async def set_comment_reaction(
        self, file_id: str, comment_id: str, reaction: str
    ) -> JsonDict:
        return await self.transport.request_json(
            "PUT",
            f"/files/{quote_segment(file_id)}/comments/"
            f"{quote_segment(comment_id)}/reaction",
            json_body={"reaction": str(reaction)},
        )

    async def set_comments_closed(self, file_id: str, closed: bool = True) -> JsonDict:
        return await self.transport.request_json(
            "PUT",
            f"/files/{quote_segment(file_id)}/comments-closed",
            json_body={"closed": bool(closed)},
        )

    async def comment_media_presign(self, file_id: str, **fields: Any) -> JsonDict:
        """Presign a comment attachment (pass the app's presign fields).

        The response is passed through unchanged; this route differs from the
        file upload route, so keep the raw payload.
        """

        return await self.transport.post(
            f"/files/{quote_segment(file_id)}/comments/media/presign",
            json_body=fields,
        )

    async def stories(self) -> JsonDict:
        """``GET /files/stories`` — the stories rail for the current user."""

        return data_of(await self.transport.get("/files/stories"))

    async def user_stories(self, user_id: str) -> JsonDict:
        return data_of(
            await self.transport.get(f"/files/stories/user/{quote_segment(user_id)}")
        )

    async def story_archive(self, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/files/stories/archive", params=clean_params(params)
            )
        )

    async def mark_stories_seen(self, file_ids: Any) -> JsonDict:
        return await self.transport.post(
            "/files/stories/seen", json_body={"fileIds": _ids(file_ids)}
        )

    async def story_viewers(self, story_id: str, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/files/stories/{quote_segment(story_id)}/viewers",
                params=clean_params(params),
            )
        )

    async def story_poll(
        self, story_id: str, sticker_id: str, before: Optional[str] = None
    ) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/files/stories/{quote_segment(story_id)}/polls/"
                f"{quote_segment(sticker_id)}",
                params=clean_params({"before": before}),
            )
        )

    async def vote_story_poll(
        self, story_id: str, sticker_id: str, option: Any
    ) -> JsonDict:
        return await self.transport.post(
            f"/files/stories/{quote_segment(story_id)}/polls/"
            f"{quote_segment(sticker_id)}/vote",
            json_body={"option": option},
        )

    async def story_question(
        self, story_id: str, question_id: str, before: Optional[str] = None
    ) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/files/stories/{quote_segment(story_id)}/questions/"
                f"{quote_segment(question_id)}",
                params=clean_params({"before": before}),
            )
        )

    async def answer_story_question(
        self, story_id: str, question_id: str, text: str
    ) -> JsonDict:
        """Answer a story question; the client sends exactly ``{"text": …}``."""

        return await self.transport.post(
            f"/files/stories/{quote_segment(story_id)}/questions/"
            f"{quote_segment(question_id)}/answer",
            json_body={"text": str(text)},
        )

    async def story_comments(self, story_id: str, **params: Any) -> List[JsonDict]:
        payload = await self.transport.get(
            f"/files/stories/{quote_segment(story_id)}/comments",
            params=clean_params(params),
        )
        return extract_items(payload, "comments")

    async def comment_story(self, story_id: str, text: str, **extra: Any) -> JsonDict:
        body = {"content": text}
        body.update(extra)
        body["content"] = text
        return await self.transport.post(
            f"/files/stories/{quote_segment(story_id)}/comments", json_body=body
        )

    async def delete_story_comment(self, story_id: str, comment_id: str) -> JsonDict:
        return await self.transport.delete(
            f"/files/stories/{quote_segment(story_id)}/comments/"
            f"{quote_segment(comment_id)}"
        )

    async def story_sticker_results(self, story_id: str, sticker_id: str) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/files/stories/{quote_segment(story_id)}/stickers/"
                f"{quote_segment(sticker_id)}/results"
            )
        )

    async def tap_story_sticker(
        self, story_id: str, sticker_id: str, **fields: Any
    ) -> JsonDict:
        return await self.transport.post(
            f"/files/stories/{quote_segment(story_id)}/stickers/"
            f"{quote_segment(sticker_id)}/tap",
            json_body=fields,
        )

    async def remind_story_countdown(
        self, story_id: str, countdown_id: str
    ) -> JsonDict:
        return await self.transport.post(
            f"/files/stories/{quote_segment(story_id)}/countdowns/"
            f"{quote_segment(countdown_id)}/remind",
            json_body={},
        )

    async def invite_collab(self, file_id: str, user_id: str) -> JsonDict:
        """Invite a co-author to a post (``POST /files/:id/collab``)."""

        return await self.transport.post(
            f"/files/{quote_segment(file_id)}/collab",
            json_body={"userId": str(user_id)},
        )

    async def accept_collab(self, file_id: str) -> JsonDict:
        return await self.transport.post(
            f"/files/{quote_segment(file_id)}/collab/accept", json_body={}
        )

    async def decline_collab(self, file_id: str) -> JsonDict:
        return await self.transport.post(
            f"/files/{quote_segment(file_id)}/collab/decline", json_body={}
        )

    async def remove_collab(self, file_id: str) -> JsonDict:
        return await self.transport.delete(f"/files/{quote_segment(file_id)}/collab")

    async def collab_invites(self, before: Optional[str] = None) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/files/collab/invites", params=clean_params({"before": before})
            )
        )

    async def song_detect_status(self, job_id: str) -> JsonDict:
        return data_of(
            await self.transport.get(f"/files/song-detect/{quote_segment(job_id)}")
        )

    async def resolve_room(self, slug_or_id: str) -> Optional[str]:
        """Resolve a room slug (``music-lovers``) to its ``room_...`` id.

        Ids that already start with ``room_`` are returned untouched, so this
        is safe to call for any room reference a user or config supplies.
        """

        value = str(slug_or_id or "").strip()
        if not value:
            return None
        if value.startswith("room_"):
            return value
        payload = await self.transport.get(
            f"/chat/rooms/resolve/{quote_segment(value)}"
        )
        for container in (payload, data_of(payload)):
            if not isinstance(container, dict):
                continue
            room_id = container.get("roomId")
            if room_id:
                return str(room_id)
            room = container.get("room")
            if isinstance(room, dict):
                room_id = room.get("_id") or room.get("id")
                if room_id:
                    return str(room_id)
        return None

    async def room_preview(self, slug_or_id: str) -> JsonDict:
        """Public preview of a room before joining (``GET …/preview``)."""

        return data_of(
            await self.transport.get(f"/chat/rooms/preview/{quote_segment(slug_or_id)}")
        )

    async def delete_room(self, room_id: str) -> AckDict:
        return await self.transport.delete(self._room_path(room_id))

    async def room_media(self, room_id: str, **params: Any) -> List[FileDict]:
        """Shared media gallery of a room (``GET …/media``)."""

        payload = await self.transport.get(
            self._room_path(room_id, "/media"), params=clean_params(params)
        )
        return extract_items(payload, "media", "files")

    async def room_photos(self, room_id: str, **params: Any) -> List[FileDict]:
        payload = await self.transport.get(
            self._room_path(room_id, "/photos"), params=clean_params(params)
        )
        return extract_items(payload, "photos")

    async def delete_room_photo(self, room_id: str, photo_id: str) -> JsonDict:
        return await self.transport.delete(
            self._room_path(room_id, f"/photos/{quote_segment(photo_id)}")
        )

    async def set_main_room_photo(self, room_id: str, photo_id: str) -> JsonDict:
        return await self.transport.post(
            self._room_path(room_id, f"/photos/{quote_segment(photo_id)}/main")
        )

    async def remove_room_avatar(self, room_id: str) -> JsonDict:
        return await self.transport.delete(self._room_path(room_id, "/avatar"))

    async def remove_room_banner(self, room_id: str) -> JsonDict:
        return await self.transport.delete(self._room_path(room_id, "/banner"))

    async def set_room_hidden_from(
        self,
        room_id: str,
        user_id: str,
        mode: str,
        *,
        from_: Optional[str] = None,
        to: Optional[str] = None,
    ) -> JsonDict:
        """Hide messages from a member (``PUT …/hidden-from/:user``).

        ``mode`` is ``none``, ``all`` or ``range``. A range carries ISO
        ``from_``/``to`` bounds; ``to=None`` means through the present.
        """

        body: Dict[str, Any] = {"mode": mode}
        if mode == "range":
            body["from"] = from_
            body["to"] = to
        return data_of(
            await self.transport.request_json(
                "PUT",
                self._user_path(room_id, user_id, "/hidden-from"),
                json_body=body,
            )
        )

    async def room_summary(self, room_id: str, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get(
                self._room_path(room_id, "/summary"), params=clean_params(params)
            )
        )

    async def room_unread(self, room_id: str) -> UnseenCountDict:
        return data_of(await self.transport.get(self._room_path(room_id, "/unread")))

    async def mark_room_read(self, room_id: str) -> AckDict:
        return await self.transport.post(
            self._room_path(room_id, "/update-last-read"), json_body={}
        )

    async def mark_all_seen(self, room_id: str) -> AckDict:
        return await self.transport.post(
            self._room_path(room_id, "/mark-all-seen"), json_body={}
        )

    async def active_members(self, room_id: str, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get(
                self._room_path(room_id, "/active-members"),
                params=clean_params(params),
            )
        )

    async def room_type(self, room_id: str) -> Optional[str]:
        """``"group"``, ``"channel"`` … (``None`` when the API omits it)."""

        room = await self.room(room_id)
        if not isinstance(room, dict):
            return None
        value = room.get("roomType") or room.get("type")
        return str(value).strip().lower() if value else None

    async def is_channel(self, room_id: str) -> bool:
        return await self.room_type(room_id) == "channel"

    async def set_profile_music(self, file_id: str) -> JsonDict:
        return data_of(
            await self.transport.request_json(
                "PUT", "/user/profile/music", json_body={"fileId": str(file_id)}
            )
        )

    async def remove_profile_music(self) -> JsonDict:
        return await self.transport.delete("/user/profile/music")

    async def profile_photos(self, user_id: str) -> List[FileDict]:
        payload = await self.transport.get(
            f"/user/profile/{quote_segment(user_id)}/photos"
        )
        return extract_items(payload, "photos")

    async def delete_profile_photo(self, photo_id: str) -> JsonDict:
        return await self.transport.delete(
            f"/user/profile/photos/{quote_segment(photo_id)}"
        )

    async def set_main_profile_photo(self, photo_id: str) -> JsonDict:
        return await self.transport.post(
            f"/user/profile/photos/{quote_segment(photo_id)}/main"
        )

    async def remove_profile_avatar(self) -> JsonDict:
        return await self.transport.delete("/user/profile/avatar")

    async def remove_profile_background(self) -> JsonDict:
        return await self.transport.delete("/user/profile/background")

    async def pinned_vasls(self, user_id: str) -> List[VaslDict]:
        payload = await self.transport.get(
            f"/user/{quote_segment(user_id)}/pinned-vasls"
        )
        return extract_items(payload, "files", "vasls")

    async def set_pinned_vasls(self, file_ids: Any) -> PinnedVaslsDict:
        """Pin vasls on the profile; the server keeps the order."""

        return await self.transport.request_json(
            "PUT", "/user/profile/pinned-vasls", json_body={"vaslIds": _ids(file_ids)}
        )

    async def check_display_name(self, name: str) -> JsonDict:
        """Availability check for an account display name."""

        return data_of(
            await self.transport.get(f"/user/profile/check-name/{quote_segment(name)}")
        )

    async def vaslers(self, user_id: str, page: int = 1) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/user/{quote_segment(user_id)}/vaslers", params={"page": page}
            )
        )

    async def vasling(self, user_id: str, page: int = 1) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/user/{quote_segment(user_id)}/vasling", params={"page": page}
            )
        )

    async def user_vasls(
        self, user_id: str, page: int = 1, kind: Optional[str] = None
    ) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/user/{quote_segment(user_id)}/vasls",
                params=clean_params({"page": page, "type": kind}),
            )
        )

    async def remove_vasler(self, user_id: str) -> JsonDict:
        return await self.transport.delete(f"/user/vaslers/{quote_segment(user_id)}")

    async def message_exceptions(self) -> JsonDict:
        return data_of(await self.transport.get("/user/privacy/message-exceptions"))

    async def clear_message_exceptions(self, list_name: str) -> JsonDict:
        return await self.transport.delete(
            "/user/privacy/message-exceptions", params={"list": list_name}
        )

    async def report_room(self, room_id: str, reason: str) -> JsonDict:
        return data_of(
            await self.transport.post(
                f"/user/report-room/{quote_segment(room_id)}",
                json_body={"reason": reason},
            )
        )

    async def report_user(
        self,
        user_id: str,
        reason: str = "",
        *,
        category: Optional[str] = None,
        message_ids: Any = None,
        room_id: Optional[str] = None,
        attach_recent_dm: bool = False,
        source: Optional[str] = None,
    ) -> JsonDict:
        """Report an account (``POST /user/:id/report``).

        ``message_ids``/``room_id`` attach reported messages; the room id is
        only sent when messages are attached, matching the report dialog.
        """

        body: Dict[str, Any] = {"reason": str(reason)}
        if category:
            body["category"] = category
        ids = _ids(message_ids) if message_ids is not None else []
        if ids:
            body["messageIds"] = ids
            if room_id:
                body["roomId"] = str(room_id)
        if attach_recent_dm:
            body["attachRecentDm"] = True
        if source:
            body["source"] = source
        return data_of(
            await self.transport.post(
                f"/user/{quote_segment(user_id)}/report", json_body=body
            )
        )

    async def leaderboard(self, **params: Any) -> JsonDict:
        """``GET /user/leaderboard/score``."""

        payload = await self.transport.get(
            "/user/leaderboard/score", params=clean_params(params)
        )
        return data_of(payload)

    async def search_uploaders(self, query: str, **params: Any) -> List[JsonDict]:
        payload = await self.transport.get(
            "/user/search-uploaders", params=clean_params({**params, "q": query})
        )
        return extract_items(payload, "users")

    async def block_user(self, user_id: str) -> JsonDict:
        """Block a user (``{"block": true}``)."""

        return await self._set_blocked(user_id, True)

    async def unblock_user(self, user_id: str) -> JsonDict:
        """Unblock a user.

        The server exposes one toggle route, not two: unblocking is the same
        ``POST`` with ``{"block": false}`` (the web client's ``toggleBlock``),
        so this does not use ``DELETE``.
        """

        return await self._set_blocked(user_id, False)

    async def blocked_users(self, **params: Any) -> List[JsonDict]:
        payload = await self.transport.get("/user/blocked", params=clean_params(params))
        return extract_items(payload, "users")

    async def vpoints_config(self) -> JsonDict:
        return data_of(await self.transport.get("/vpoints/config"))

    async def vpoints_transactions(self, page: int = 1, limit: int = 20) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/vpoints/transactions", params={"page": page, "limit": limit}
            )
        )

    async def vpoints_top_buyers(self) -> JsonDict:
        return data_of(await self.transport.get("/vpoints/top-buyers"))

    async def topup_vpoints(self, vpoints: int) -> JsonDict:
        """Start a top-up request for ``vpoints`` credits."""

        return await self.transport.post(
            "/vpoints/topup", json_body={"vpoints": int(vpoints)}
        )

    async def active_topup(self) -> JsonDict:
        return data_of(await self.transport.get("/vpoints/topup/active"))

    async def cancel_topup(self, topup_id: str) -> JsonDict:
        return await self.transport.post(
            f"/vpoints/topup/{quote_segment(topup_id)}/cancel", json_body={}
        )

    async def transfer_vpoints(self, display_name: str, amount: int) -> JsonDict:
        """Send credits to another account by display name."""

        return await self.transport.post(
            "/vpoints/transfer",
            json_body={"displayName": display_name, "amount": int(amount)},
        )

    async def mentions_and_comments(self, **params: Any) -> List[NotificationDict]:
        return await self._notification_list(
            "/notifications/mentions_comments", **params
        )

    async def votes_and_likes(self, **params: Any) -> List[NotificationDict]:
        return await self._notification_list("/notifications/votes_likes", **params)

    async def new_vaslers(self, **params: Any) -> List[NotificationDict]:
        return await self._notification_list("/notifications/new_vasler", **params)

    async def clear_notifications(self) -> JsonDict:
        return await self.transport.post("/notifications/clear-all", json_body={})

    async def delete_notifications(self, ids: Any) -> JsonDict:
        return await self.transport.post(
            "/notifications/delete", json_body={"ids": _ids(ids)}
        )

    async def restore_notifications(self, ids: Any) -> JsonDict:
        return await self.transport.post(
            "/notifications/restore", json_body={"ids": _ids(ids)}
        )

    async def music_search_history(self) -> JsonDict:
        return data_of(await self.transport.get("/music/search/history"))

    async def add_music_search(self, **fields: Any) -> JsonDict:
        return await self.transport.post("/music/search/history", json_body=fields)

    async def delete_music_search(self, entry_id: str) -> JsonDict:
        return await self.transport.delete(
            f"/music/search/history/{quote_segment(entry_id)}"
        )

    async def clear_music_search(self) -> JsonDict:
        return await self.transport.delete("/music/search/history")

    async def search_artists(self, query: str, limit: int = 20) -> JsonDict:
        """Artist search (``GET /music/artists/search``)."""

        return data_of(
            await self.transport.get(
                "/music/artists/search", params={"q": query, "limit": limit}
            )
        )

    async def artist(self, artist_id: str) -> JsonDict:
        return data_of(
            await self.transport.get(f"/music/artists/{quote_segment(artist_id)}")
        )

    async def artist_album(self, artist_id: str, album: str) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/music/artists/{quote_segment(artist_id)}/albums/"
                f"{quote_segment(album)}"
            )
        )

    async def music_rec_shelves(self, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get("/music-rec/shelves", params=clean_params(params))
        )

    async def followed_artists(self, cursor: Optional[str] = None) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/music/artists/following", params=clean_params({"cursor": cursor})
            )
        )

    async def my_artists(self, limit: int = 12) -> JsonDict:
        return data_of(
            await self.transport.get("/music/artists/mine", params={"limit": limit})
        )

    async def liked_status(self, song_id: str) -> JsonDict:
        return data_of(
            await self.transport.get(f"/music/liked/{quote_segment(song_id)}/status")
        )

    async def download_links(self, file_ids: Any) -> JsonDict:
        return data_of(
            await self.transport.post(
                "/music/download-links", json_body={"fileIds": _ids(file_ids)}
            )
        )

    async def friends_listening(self, friend_ids: Any) -> JsonDict:
        return data_of(
            await self.transport.post(
                "/music/friends-listening", json_body={"friendIds": _ids(friend_ids)}
            )
        )

    async def mutual_vaslers_listening(self) -> JsonDict:
        return data_of(await self.transport.get("/music/mutual-vaslers-listening"))

    async def listen_along(self, user_id: str) -> ListeningStateDict:
        """Live listening state (``GET …/listen-along/:userId``).

        Pass a numeric user id. On the live server only the caller's own id
        returns state; other ids answer ``404 User not found`` even when the
        target has a listening status or is a vasler.
        """

        return data_of(
            await self.transport.get(f"/music/listen-along/{quote_segment(user_id)}")
        )

    async def my_lyrics_submissions(self, song_id: str) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/music/lyrics/{quote_segment(song_id)}/submissions/mine"
            )
        )

    async def withdraw_lyrics_submission(self, submission_id: str) -> JsonDict:
        return await self.transport.delete(
            f"/music/lyrics/submissions/{quote_segment(submission_id)}"
        )

    async def artist_songs_by_name(
        self, name: str, page: int = 1, limit: int = 30
    ) -> JsonDict:
        """Songs by artist *name*; see :meth:`artist_songs` for the id route."""

        return data_of(
            await self.transport.get(
                "/music/songs-by-artist",
                params={"name": name, "page": page, "limit": limit},
            )
        )

    async def music_play_counts(self, song_ids: Any) -> JsonDict:
        """Play counts for several songs; ids are sent comma-joined."""

        return data_of(
            await self.transport.get(
                "/music/play-counts", params={"ids": ",".join(_ids(song_ids))}
            )
        )

    async def follow_artist(self, artist_id: str) -> JsonDict:
        return await self.transport.post(
            f"/music/artists/{quote_segment(artist_id)}/follow"
        )

    async def unfollow_artist(self, artist_id: str) -> JsonDict:
        return await self.transport.delete(
            f"/music/artists/{quote_segment(artist_id)}/follow"
        )

    async def artist_songs(self, artist_id: str, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/music/artists/{quote_segment(artist_id)}/songs",
                params=clean_params(params),
            )
        )

    async def similar_songs(self, song_id: str, limit: int = 20) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/music/similar/{quote_segment(song_id)}", params={"limit": limit}
            )
        )

    async def discover_shelves(self, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/music/discover-shelves", params=clean_params(params)
            )
        )

    async def music_charts(self, period: str = "week") -> JsonDict:
        """Charts for ``day``, ``week`` or ``month``."""

        return data_of(
            await self.transport.get("/music-mixes/charts", params={"range": period})
        )

    async def daily_mixes(self) -> JsonDict:
        return data_of(await self.transport.get("/music-mixes/daily-mixes"))

    async def artist_radio(self, name: str) -> JsonDict:
        return data_of(
            await self.transport.get("/music-mixes/artist-radio", params={"name": name})
        )

    async def set_music_queue(self, queue: Mapping[str, Any]) -> JsonDict:
        """Replace the playback queue (``PUT /music/queue``)."""

        return data_of(
            await self.transport.request_json(
                "PUT", "/music/queue", json_body=dict(queue)
            )
        )

    async def clear_music_queue(self) -> JsonDict:
        return await self.transport.delete("/music/queue")

    async def queue_related(self, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/music/queue-related", params=clean_params(params)
            )
        )

    async def resong(self, payload: Mapping[str, Any]) -> JsonDict:
        """Share what you are listening to (music resong)."""

        return data_of(
            await self.transport.post("/music/resong", json_body=dict(payload))
        )

    async def delete_resong(self) -> JsonDict:
        return await self.transport.delete("/music/resong")

    async def resongs_feed(self, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get("/music/resongs-feed", params=clean_params(params))
        )

    async def like_resong(self, resong_id: str) -> JsonDict:
        return await self.transport.request_json(
            "PUT", f"/music/resong/{quote_segment(resong_id)}/like", json_body={}
        )

    async def unlike_resong(self, resong_id: str) -> JsonDict:
        return await self.transport.delete(
            f"/music/resong/{quote_segment(resong_id)}/like"
        )

    async def resong_likes(self, resong_id: str, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/music/resong/{quote_segment(resong_id)}/likes",
                params=clean_params(params),
            )
        )

    async def music_playlists_discover(self, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/music/playlists/discover", params=clean_params(params)
            )
        )

    async def music_playlists_search(self, query: str, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/music/playlists/search",
                params=clean_params({**params, "q": query}),
            )
        )

    async def saved_playlists(self) -> JsonDict:
        return data_of(await self.transport.get("/music/playlists/saved"))

    async def public_playlist(self, owner_user_id: str, playlist_id: str) -> JsonDict:
        """A public playlist by owner and id (``GET …/playlists/public``)."""

        return data_of(
            await self.transport.get(
                f"/music/playlists/public/{quote_segment(owner_user_id)}/"
                f"{quote_segment(playlist_id)}"
            )
        )

    async def playlist_collaborators(self, playlist_id: str) -> JsonDict:
        return data_of(
            await self.transport.get(
                f"/music/playlists/{quote_segment(playlist_id)}/collaborators"
            )
        )

    async def add_playlist_collaborators(
        self, playlist_id: str, user_ids: Any, *, silent: bool = False
    ) -> JsonDict:
        body: Dict[str, Any] = {"userIds": _ids(user_ids)}
        if silent:
            body["silent"] = True
        return await self.transport.post(
            f"/music/playlists/{quote_segment(playlist_id)}/collaborators",
            json_body=body,
        )

    async def remove_playlist_collaborator(
        self, playlist_id: str, user_id: str
    ) -> JsonDict:
        return await self.transport.delete(
            f"/music/playlists/{quote_segment(playlist_id)}/collaborators/"
            f"{quote_segment(user_id)}"
        )

    async def search_collaborators(self, query: str) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/music/collaborators/search", params={"q": str(query)}
            )
        )

    async def reorder_playlist(self, playlist_id: str, song_ids: Any) -> JsonDict:
        return await self.transport.request_json(
            "PUT",
            f"/music/playlists/{quote_segment(playlist_id)}/reorder",
            json_body={"songIds": _ids(song_ids)},
        )

    async def add_playlist_song(self, playlist_id: str, song_id: str) -> JsonDict:
        return await self.transport.post(
            f"/music/playlists/{quote_segment(playlist_id)}/songs",
            json_body={"songId": str(song_id)},
        )

    async def remove_playlist_song(self, playlist_id: str, song_id: str) -> JsonDict:
        return await self.transport.delete(
            f"/music/playlists/{quote_segment(playlist_id)}/songs/"
            f"{quote_segment(song_id)}"
        )

    async def upvote_playlist(self, playlist_id: str) -> JsonDict:
        return await self.transport.post(
            f"/music/playlists/{quote_segment(playlist_id)}/upvote",
            json_body={},
        )

    async def open_playlist(self, playlist_id: str, owner_user_id: str) -> JsonDict:
        """Tell the server a playlist was opened (play-count analytics)."""

        return await self.transport.post(
            f"/music/playlists/{quote_segment(playlist_id)}/open",
            json_body={"ownerUserId": str(owner_user_id)},
        )

    async def music_lyrics(self, song_id: str) -> JsonDict:
        return data_of(
            await self.transport.get(f"/music/lyrics/{quote_segment(song_id)}")
        )

    async def set_music_lyrics(self, song_id: str, lyrics: str) -> JsonDict:
        return await self.transport.request_json(
            "PUT",
            f"/music/lyrics/{quote_segment(song_id)}",
            json_body={"lyrics": lyrics},
        )

    async def report_music_lyrics(self, song_id: str, reason: str = "") -> JsonDict:
        body = {"reason": reason} if reason else {}
        return await self.transport.post(
            f"/music/lyrics/{quote_segment(song_id)}/report", json_body=body
        )

    async def listening_status(self, payload: Mapping[str, Any]) -> JsonDict:
        return await self.transport.request_json(
            "PUT", "/music/listening-status", json_body=dict(payload)
        )

    async def listening_stats(self, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/music/listening-stats", params=clean_params(params)
            )
        )

    async def ice_servers(self) -> List[JsonDict]:
        """TURN/STUN servers handed to voice clients."""

        payload = data_of(await self.transport.get("/calls/ice-servers"))
        if isinstance(payload, dict):
            servers = payload.get("iceServers")
            if isinstance(servers, list):
                return servers
        return extract_items(payload, "iceServers")

    async def room_call(self, room_id: str) -> JsonDict:
        """Voice-session state and ICE data for a room."""

        return data_of(
            await self.transport.get(f"/calls/room/{quote_segment(room_id)}/vc")
        )

    async def kick_user(self, room_id: str, user_id: str) -> JsonDict:
        """Remove a member from the room. The key here is ``targetUserId``."""

        return await self.transport.post(
            self._room_path(room_id, "/kick"),
            json_body={"targetUserId": self._require_ref(user_id, "user_id")},
        )

    async def ban_user(self, room_id: str, user_id: str, reason: str = "") -> JsonDict:
        """Ban a member (they cannot rejoin until unbanned)."""

        return await self.transport.post(
            self._room_path(room_id, "/ban"),
            json_body={
                "userId": self._require_ref(user_id, "user_id"),
                "reason": str(reason or ""),
            },
        )

    async def unban_user(self, room_id: str, user_id: str) -> JsonDict:
        return await self.transport.delete(self._user_path(room_id, user_id, "/ban"))

    async def banned_users(self, room_id: str) -> List[UserDict]:
        payload = await self.transport.get(self._room_path(room_id, "/banned"))
        return extract_items(payload, "banned", "users")

    async def restrict_user(
        self,
        room_id: str,
        user_id: str,
        restrictions: Any,
        duration: Any = None,
    ) -> JsonDict:
        """Restrict specific content types, optionally for ``duration``.

        ``restrictions`` accepts the shapes :func:`vasl.moderation.
        normalize_restrictions` understands (dict, list, ``"text, images"``
        or ``True`` for a full mute). ``duration`` is omitted when permanent:
        the server distinguishes "missing" from an explicit zero.
        """

        body: Dict[str, Any] = {
            "restrictions": normalize_restrictions(restrictions),
        }
        seconds = duration_seconds(duration)
        if seconds is not None:
            body["durationSec"] = seconds
        return await self.transport.post(
            self._user_path(room_id, user_id, "/restrict"), json_body=body
        )

    async def unrestrict_user(self, room_id: str, user_id: str) -> JsonDict:
        """Remove every restriction from a member (also lifts a mute)."""

        return await self.transport.delete(
            self._user_path(room_id, user_id, "/restrict")
        )

    async def restricted_users(self, room_id: str) -> List[UserDict]:
        payload = await self.transport.get(self._room_path(room_id, "/restricted"))
        return extract_items(payload, "restricted", "users")

    async def mute_user(
        self, room_id: str, user_id: str, duration: Any = None
    ) -> JsonDict:
        """Full mute (``mutedAll``) — the app's own mute button."""

        return await self.restrict_user(
            room_id, user_id, {MUTED_ALL: True}, duration=duration
        )

    async def unmute_user(self, room_id: str, user_id: str) -> JsonDict:
        """Lift a mute. Removes any other restriction on the member too."""

        return await self.unrestrict_user(room_id, user_id)

    async def promote_admin(
        self,
        room_id: str,
        user_id: str,
        permissions: Any = None,
    ) -> JsonDict:
        """Grant admin. ``permissions=None`` keeps the server's default set."""

        body: Dict[str, Any] = {
            "userId": self._require_ref(user_id, "user_id"),
        }
        validated = normalize_permissions(permissions)
        if validated is not None:
            body["permissions"] = validated
        return await self.transport.post(
            self._room_path(room_id, "/admin"), json_body=body
        )

    async def demote_admin(self, room_id: str, user_id: str) -> JsonDict:
        return await self.transport.delete(self._user_path(room_id, user_id, "/admin"))

    async def update_admin_permissions(
        self, room_id: str, user_id: str, permissions: Any
    ) -> JsonDict:
        validated = normalize_permissions(permissions)
        if validated is None:
            raise ValueError(
                "permissions is required; pass a dict ({} removes every extra "
                "permission)"
            )
        return await self.transport.patch(
            self._user_path(room_id, user_id, "/admin"),
            json_body={"permissions": validated},
        )

    async def set_member_title(
        self,
        room_id: str,
        user_id: str,
        title: str,
        color: Optional[str] = None,
    ) -> JsonDict:
        """Set (or clear, with ``""``) the colored title shown next to a name."""

        body: Dict[str, Any] = {"title": str(title or "").strip()}
        if color is not None:
            body["titleColor"] = str(color)
        return await self.transport.patch(
            self._user_path(room_id, user_id, "/members") + "/title",
            json_body=body,
        )

    async def transfer_owner(
        self, room_id: str, user_id: str, password: str
    ) -> JsonDict:
        """Hand the room to another member; the server re-checks the password."""

        secret = str(password or "")
        if not secret:
            raise ValueError("transfer_owner needs the account password")
        return await self.transport.post(
            self._room_path(room_id, "/transfer-owner"),
            json_body={
                "userId": self._require_ref(user_id, "user_id"),
                "password": secret,
            },
        )

    async def update_room_settings(
        self, room_id: str, settings: Optional[Mapping[str, Any]] = None, **fields: Any
    ) -> JsonDict:
        """``PATCH /chat/rooms/:id/settings`` with any moderation switches.

        Known switches include ``readOnly`` (admins-only posting, the shape a
        channel uses) and ``defaultRestrictions`` (constraints new members
        inherit). Other server switches pass through untouched.
        """

        body: Dict[str, Any] = {}
        if settings is not None:
            if not isinstance(settings, Mapping):
                raise ValueError("settings must be a mapping")
            body.update(settings)
        body.update(fields)
        if not body:
            raise ValueError("no settings to update")
        if "readOnly" in body:
            body["readOnly"] = bool(body["readOnly"])
        if "defaultRestrictions" in body:
            body["defaultRestrictions"] = normalize_restrictions(
                body["defaultRestrictions"]
            )
        return await self.transport.patch(
            self._room_path(room_id, "/settings"), json_body=body
        )

    async def set_room_read_only(self, room_id: str, enabled: bool = True) -> JsonDict:
        """Only admins may post (what a broadcast channel looks like)."""

        return await self.update_room_settings(room_id, readOnly=bool(enabled))

    async def set_default_restrictions(
        self, room_id: str, restrictions: Any
    ) -> JsonDict:
        return await self.update_room_settings(
            room_id, defaultRestrictions=normalize_restrictions(restrictions)
        )

    async def pin_message(self, room_id: str, message_id: str) -> JsonDict:
        return await self.transport.post(
            self._room_path(room_id, "/pin"),
            json_body={"messageId": self._require_ref(message_id, "message_id")},
        )

    async def unpin_message(
        self, room_id: str, message_id: Optional[str] = None
    ) -> JsonDict:
        """Unpin one message, or the current one when no id is given."""

        params = (
            {"messageId": self._require_ref(message_id, "message_id")}
            if message_id is not None
            else None
        )
        return await self.transport.delete(
            self._room_path(room_id, "/pin"), params=params
        )

    async def unpin_all_messages(self, room_id: str) -> JsonDict:
        return await self.transport.delete(self._room_path(room_id, "/pins"))

    async def pinned_messages(self, room_id: str) -> List[MessageDict]:
        """Pinned messages, read from the room record (``/info``).

        There is no ``GET /pins`` (it answers 404); the room payload carries
        ``pinnedMessages`` and the legacy single ``pinnedMessage``.
        """

        room = await self.room(room_id)
        if not isinstance(room, dict):
            return []
        pins = room.get("pinnedMessages")
        if isinstance(pins, list):
            return cast(List[MessageDict], pins)
        single = room.get("pinnedMessage")
        if isinstance(single, dict):
            return [cast(MessageDict, single)]
        return []

    async def room_actions(
        self,
        room_id: str,
        *,
        types: Any = None,
        actor: Optional[str] = None,
        cursor: Optional[str] = None,
    ) -> JsonDict:
        """Moderation audit feed (``GET …/actions``, ``v=2``)."""

        if isinstance(types, str):
            types = [types]
        kinds = [str(item).strip() for item in (types or []) if str(item).strip()]
        payload = await self.transport.get(
            self._room_path(room_id, "/actions"),
            params=clean_params(
                {
                    "v": 2,
                    "types": ",".join(kinds) or None,
                    "actor": actor,
                    "cursor": cursor,
                }
            ),
        )
        return data_of(payload)

    async def room_action_message(
        self, room_id: str, action_id: str, message_id: Optional[str] = None
    ) -> JsonDict:
        action = quote_segment(self._require_ref(action_id, "action_id"))
        payload = await self.transport.get(
            self._room_path(room_id, f"/actions/{action}/message"),
            params=clean_params({"messageId": message_id}),
        )
        return data_of(payload)

    async def purge_member_messages(
        self, room_id: str, user_id: str, *, ban: bool = False, reason: str = ""
    ) -> JsonDict:
        """Delete every message a member sent; optionally ban in the same call."""

        params: Dict[str, Any] = {"ban": 1 if ban else 0}
        if reason:
            params["reason"] = str(reason)
        return await self.transport.delete(
            self._room_path(
                room_id,
                f"/messages/from/{quote_segment(self._require_ref(user_id, 'user_id'))}",
            ),
            params=params,
        )

    async def batch_delete_messages(self, room_id: str, message_ids: Any) -> JsonDict:
        """Delete many messages in one request (the id list travels in the body)."""

        ids = _ids(message_ids)
        if not ids:
            raise ValueError("message_ids cannot be empty")
        return await self.transport.request_json(
            "DELETE",
            self._room_path(room_id, "/messages/batch"),
            json_body={"messageIds": ids},
        )

    async def clear_room_messages(self, room_id: str) -> JsonDict:
        """Delete the room's whole message history (owner only, server-checked)."""

        return await self.transport.delete(self._room_path(room_id, "/messages"))

    @staticmethod
    def _require_ref(value: Any, label: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError(f"{label} cannot be empty")
        return text

    def _room_path(self, room_id: str, suffix: str = "") -> str:
        room = quote_segment(self._require_ref(room_id, "room_id"))
        return f"/chat/rooms/{room}{suffix}"

    @staticmethod
    def _member_matches(member: Any, target: str) -> bool:
        if not isinstance(member, dict):
            return False
        user = member.get("user")
        nested = user if isinstance(user, dict) else {}
        member_id = (
            member.get("userId")
            or member.get("_id")
            or member.get("id")
            or nested.get("userId")
            or nested.get("_id")
            or nested.get("id")
        )
        return member_id is not None and str(member_id) == target

    # -- upload / download -------------------------------------------------

    async def upload(
        self,
        path_or_bytes: Any,
        *,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
        progress: Optional[Callable[[int, int], Any]] = None,
        retries: int = 3,
    ) -> UploadResult:
        """Presign → chunked PUT → finalize an upload.

        Files are read from disk in chunks inside a worker thread, so a large
        upload neither blocks the event loop nor loads the file into memory.
        ``progress`` is called as ``progress(sent, total)`` for every chunk;
        the storage PUT is retried from byte zero on transient failures.
        """

        return await upload_file_async(
            self.transport,
            path_or_bytes,
            presign_path="/files/presign-upload",
            finalize_path="/files/finalize-upload",
            filename=filename,
            mime_type=mime_type,
            progress=progress,
            retries=retries,
        )

    async def download(
        self,
        url: str,
        dest: Optional[str] = None,
        *,
        chunk_size: int = 65536,
        timeout: float = 120.0,
    ) -> Union[str, bytes]:
        return await asyncio.to_thread(
            self._sync.download,
            url,
            dest,
            chunk_size=chunk_size,
            timeout=timeout,
        )

    # -- lifecycle ---------------------------------------------------------

    async def close(self) -> None:
        await self.transport.close()
        self._sync.close()

    async def __aenter__(self) -> "AsyncSessionClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        user = self.user_id
        token = "set" if self.token else "none"
        return f"AsyncSessionClient(user_id={user!r}, token={token})"


async def _source_metadata(source: Any, filename: Optional[str]) -> Any:
    """Return ``(payload_or_path, name, detected_mime, size)`` without reading."""

    if isinstance(source, (bytes, bytearray)):
        payload = bytes(source)
        name = guess_name(filename or "upload.bin")
        return payload, name, guess_mime(name), len(payload)
    path = os.fspath(source)
    name = guess_name(filename or str(source))
    size = await asyncio.to_thread(lambda: os.stat(path).st_size)
    return path, name, guess_mime(name), size


async def _post_with_fallback(
    transport: AsyncTransport,
    path: str,
    body: Dict[str, Any],
    legacy: Optional[Dict[str, Any]] = None,
) -> Any:
    try:
        return await transport.post(path, json_body=body)
    except ValidationError:
        if legacy is None:
            raise
        return await transport.post(path, json_body=legacy)


async def upload_file_async(
    transport: AsyncTransport,
    source: Any,
    *,
    presign_path: str,
    finalize_path: str,
    filename: Optional[str] = None,
    mime_type: Optional[str] = None,
    snake_case: bool = False,
    metadata: Optional[Dict[str, Any]] = None,
    progress: Optional[Callable[[int, int], Any]] = None,
    retries: int = 3,
) -> UploadResult:
    """Async counterpart of :func:`vasl.uploads.upload_file`."""

    payload_source, name, detected, size = await _source_metadata(source, filename)
    content_type = mime_type or detected
    camel = {"filename": name, "mimeType": content_type, "fileSize": size}
    if snake_case:
        primary = {"filename": name, "mime_type": content_type, "file_size": size}
        presign = await _post_with_fallback(transport, presign_path, primary, camel)
    else:
        presign = await _post_with_fallback(transport, presign_path, camel)
    upload_url, key, public_url = parse_presign(presign)
    if not upload_url or not key:
        raise APIError(
            "presign response had no upload URL/key "
            "(expected uploadUrl/key, upload.url, or storage_key)",
            payload=presign,
        )
    await put_object_async(
        upload_url,
        payload_source,
        content_type,
        client=transport.client,
        retries=retries,
        progress=progress,
    )
    extra = {k: v for k, v in (metadata or {}).items() if v is not None}
    if snake_case:
        finalize = await _post_with_fallback(
            transport,
            finalize_path,
            {**extra, "storage_key": key},
            {**extra, "key": key},
        )
    else:
        finalize = await _post_with_fallback(
            transport, finalize_path, {**extra, "key": key}
        )
    final = data_of(finalize)
    if public_url is None and isinstance(final, dict):
        public_url = (
            final.get("publicUrl") or final.get("public_url") or final.get("url")
        )
    return UploadResult(
        file_id=parse_file_id(finalize),
        public_url=public_url,
        key=key,
        content_type=content_type,
        size=size,
        presign=presign,
        finalize=finalize,
    )


class _AsyncResource:
    """Base for native AsyncDevClient resource namespaces."""

    def __init__(self, client: "AsyncDevClient") -> None:
        self._client = client


class _AsyncSearchResource(_AsyncResource):
    """``/search/*`` on the async transport."""

    async def _search(self, kind: str, **params: Any) -> List[Any]:
        payload = await self._client.transport.get(
            f"/search/{kind}", params=clean_params(params)
        )
        return extract_items(payload, kind)

    async def tracks(self, **params: Any) -> List[TrackDict]:
        return await self._search("tracks", **params)

    async def vasls(self, **params: Any) -> List[VaslDict]:
        return await self._search("vasls", **params)

    async def users(self, **params: Any) -> List[UserDict]:
        return await self._search("users", **params)

    async def rooms(self, **params: Any) -> List[RoomDict]:
        return await self._search("rooms", **params)

    async def playlists(self, **params: Any) -> List[PlaylistDict]:
        return await self._search("playlists", **params)

    async def export(self, **params: Any) -> JsonDict:
        return await self._client.transport.get(
            "/search/export", params=clean_params(params)
        )


class _AsyncVaslsResource(_AsyncResource):
    """``/vasls`` and ``/feed`` on the async transport."""

    async def list(self, **params: Any) -> List[VaslDict]:
        payload = await self._client.transport.get(
            "/vasls", params=clean_params(params)
        )
        return extract_items(payload, "vasls")

    async def get(self, vasl_id: str) -> VaslDict:
        return await self._client.transport.get(f"/vasls/{quote_segment(vasl_id)}")

    async def like(self, vasl_id: str) -> JsonDict:
        return await self._client.transport.post(
            f"/vasls/{quote_segment(vasl_id)}/like", json_body={}
        )

    async def unlike(self, vasl_id: str) -> JsonDict:
        return await self._client.transport.delete(
            f"/vasls/{quote_segment(vasl_id)}/like"
        )

    async def upvote(self, vasl_id: str) -> JsonDict:
        return await self._client.transport.post(
            f"/vasls/{quote_segment(vasl_id)}/upvote", json_body={}
        )

    async def downvote(self, vasl_id: str) -> JsonDict:
        return await self._client.transport.post(
            f"/vasls/{quote_segment(vasl_id)}/downvote", json_body={}
        )

    async def comments(self, vasl_id: str, **params: Any) -> List[CommentDict]:
        payload = await self._client.transport.get(
            f"/vasls/{quote_segment(vasl_id)}/comments",
            params=clean_params(params),
        )
        return extract_items(payload, "comments")

    async def comment(self, vasl_id: str, text: str, **extra: Any) -> JsonDict:
        body = {**extra, "content": text}
        return await self._client.transport.post(
            f"/vasls/{quote_segment(vasl_id)}/comments", json_body=body
        )

    async def revasls(self, vasl_id: str, **params: Any) -> List[VaslDict]:
        payload = await self._client.transport.get(
            f"/vasls/{quote_segment(vasl_id)}/revasls",
            params=clean_params(params),
        )
        return extract_items(payload, "vasls")

    async def feed(self, **params: Any) -> List[VaslDict]:
        payload = await self._client.transport.get("/feed", params=clean_params(params))
        return extract_items(payload, "vasls")


class _AsyncMusicResource(_AsyncResource):
    """``/music`` catalogue, likes, plays and playlists."""

    async def track(self, track_id: str) -> TrackDict:
        return await self._client.transport.get(
            f"/music/tracks/{quote_segment(track_id)}"
        )

    async def lyrics(self, track_id: str) -> JsonDict:
        return await self._client.transport.get(
            f"/music/tracks/{quote_segment(track_id)}/lyrics"
        )

    async def similar(self, track_id: str, **params: Any) -> List[TrackDict]:
        payload = await self._client.transport.get(
            f"/music/tracks/{quote_segment(track_id)}/similar",
            params=clean_params(params),
        )
        return extract_items(payload, "tracks")

    async def lyrics_bulk(self, track_ids: Iterable[str]) -> JsonDict:
        return await self._client.transport.get(
            "/music/lyrics/bulk", params={"ids": ",".join(_id_list(track_ids))}
        )

    async def artist(self, name: str) -> JsonDict:
        return await self._client.transport.get(f"/music/artists/{quote_segment(name)}")

    async def album(self, name: str) -> JsonDict:
        return await self._client.transport.get(f"/music/albums/{quote_segment(name)}")

    async def genres(self) -> List[str]:
        payload = await self._client.transport.get("/music/genres")
        return extract_items(payload, "genres")

    async def liked(self, **params: Any) -> List[TrackDict]:
        payload = await self._client.transport.get(
            "/music/liked", params=clean_params(params)
        )
        return extract_items(payload, "tracks")

    async def like(self, track_id: str) -> JsonDict:
        return await self._client.transport.post(
            f"/music/liked/{quote_segment(track_id)}", json_body={}
        )

    async def unlike(self, track_id: str) -> JsonDict:
        return await self._client.transport.delete(
            f"/music/liked/{quote_segment(track_id)}"
        )

    async def play_event(self, track_id: str, **payload: Any) -> JsonDict:
        body = {**payload, "trackId": track_id}
        return await self._client.transport.post("/music/play-events", json_body=body)

    async def playlists(self, **params: Any) -> List[PlaylistDict]:
        payload = await self._client.transport.get(
            "/music/playlists", params=clean_params(params)
        )
        return extract_items(payload, "playlists")

    async def playlist(self, playlist_id: str) -> PlaylistDict:
        return await self._client.transport.get(
            f"/music/playlists/{quote_segment(playlist_id)}"
        )

    async def create_playlist(self, name: str, **extra: Any) -> JsonDict:
        body = {**extra, "name": name}
        return await self._client.transport.post("/music/playlists", json_body=body)

    async def update_playlist(self, playlist_id: str, **fields: Any) -> JsonDict:
        return await self._client.transport.patch(
            f"/music/playlists/{quote_segment(playlist_id)}", json_body=fields
        )

    async def delete_playlist(self, playlist_id: str) -> JsonDict:
        return await self._client.transport.delete(
            f"/music/playlists/{quote_segment(playlist_id)}"
        )

    async def playlist_tracks(self, playlist_id: str) -> List[TrackDict]:
        payload = await self._client.transport.get(
            f"/music/playlists/{quote_segment(playlist_id)}/tracks"
        )
        return extract_items(payload, "tracks")

    async def add_track(
        self, playlist_id: str, track_id: str, **extra: Any
    ) -> JsonDict:
        body = {**extra, "trackId": track_id}
        return await self._client.transport.post(
            f"/music/playlists/{quote_segment(playlist_id)}/tracks", json_body=body
        )

    async def remove_track(self, playlist_id: str, track_id: str) -> JsonDict:
        return await self._client.transport.delete(
            f"/music/playlists/{quote_segment(playlist_id)}/tracks/"
            f"{quote_segment(track_id)}"
        )


class _AsyncUsersResource(_AsyncResource):
    """``/users`` profiles, vpoints and follow graph."""

    async def me(self) -> UserDict:
        return await self._client.transport.get("/users/me")

    async def update_me(self, **fields: Any) -> JsonDict:
        return await self._client.transport.patch("/users/me", json_body=fields)

    async def vpoints(self) -> JsonDict:
        return await self._client.transport.get("/users/me/vpoints")

    async def blocked(self) -> List[JsonDict]:
        payload = await self._client.transport.get("/users/me/blocked")
        return extract_items(payload, "users")

    async def get(self, identifier: str) -> UserDict:
        return await self._client.transport.get(f"/users/{quote_segment(identifier)}")

    async def vasls(self, user_id: str, **params: Any) -> List[VaslDict]:
        payload = await self._client.transport.get(
            f"/users/{quote_segment(user_id)}/vasls",
            params=clean_params(params),
        )
        return extract_items(payload, "vasls")

    async def vaslers(self, user_id: str, **params: Any) -> List[UserDict]:
        payload = await self._client.transport.get(
            f"/users/{quote_segment(user_id)}/vaslers",
            params=clean_params(params),
        )
        return extract_items(payload, "users")

    async def vasling(self, user_id: str, **params: Any) -> List[UserDict]:
        payload = await self._client.transport.get(
            f"/users/{quote_segment(user_id)}/vasling",
            params=clean_params(params),
        )
        return extract_items(payload, "users")

    async def vasler(self, user_id: str) -> JsonDict:
        return await self._client.transport.post(
            f"/users/{quote_segment(user_id)}/vasler", json_body={}
        )

    async def unvasler(self, user_id: str) -> JsonDict:
        return await self._client.transport.delete(
            f"/users/{quote_segment(user_id)}/vasler"
        )


class _AsyncChatResource(_AsyncResource):
    """``/chat`` rooms and bot messages."""

    async def rooms(self, public: bool = False, **params: Any) -> List[RoomDict]:
        path = "/chat/rooms/public" if public else "/chat/rooms"
        payload = await self._client.transport.get(path, params=clean_params(params))
        return extract_items(payload, "rooms")

    async def room(self, room_id: str) -> RoomDict:
        return await self._client.transport.get(f"/chat/rooms/{quote_segment(room_id)}")

    async def members(self, room_id: str, **params: Any) -> List[UserDict]:
        payload = await self._client.transport.get(
            f"/chat/rooms/{quote_segment(room_id)}/members",
            params=clean_params(params),
        )
        return extract_items(payload, "members")

    async def messages(self, room_id: str, **params: Any) -> List[MessageDict]:
        payload = await self._client.transport.get(
            f"/chat/rooms/{quote_segment(room_id)}/messages",
            params=clean_params(params),
        )
        return extract_items(payload, "messages")

    async def send(self, room_id: str, content: str, **extra: Any) -> MessageDict:
        body = {**extra, "content": content}
        return await self._client.transport.post(
            f"/chat/rooms/{quote_segment(room_id)}/messages", json_body=body
        )


class _AsyncNotificationsResource(_AsyncResource):
    """``/notifications`` read and mark-seen calls."""

    async def list(self, **params: Any) -> List[NotificationDict]:
        payload = await self._client.transport.get(
            "/notifications", params=clean_params(params)
        )
        return extract_items(payload, "notifications")

    async def unseen_count(self) -> UnseenCountDict:
        return await self._client.transport.get("/notifications/unseen-count")

    async def mark_seen(self, ids: Optional[Iterable[str]] = None) -> AckDict:
        body: Dict[str, Any] = {"ids": _id_list(ids)} if ids is not None else {}
        return await self._client.transport.post(
            "/notifications/mark-seen", json_body=body
        )


class _AsyncUploadsProxy(_AsyncResource):
    """Async uploads namespace (native presign/finalize/batch/quota/upload)."""

    async def quota(self) -> UploadQuotaDict:
        return await self._client.transport.get("/uploads/quota")

    async def presign(
        self, filename: str, mime_type: str, file_size: int
    ) -> UploadPresignDict:
        return await self._client.transport.post(
            "/uploads/presign",
            json_body={
                "filename": filename,
                "mime_type": mime_type,
                "file_size": int(file_size),
            },
        )

    async def finalize(self, key: str, **fields: Any) -> UploadFinalizeDict:
        body: Dict[str, Any] = {**fields, "storage_key": key}
        return await self._client.transport.post("/uploads/finalize", json_body=body)

    async def batch(
        self, files: Iterable[Dict[str, Any]], **extra: Any
    ) -> UploadBatchDict:
        body: Dict[str, Any] = {**extra, "files": list(files)}
        return await self._client.transport.post("/uploads/batch", json_body=body)

    async def upload(
        self,
        path_or_bytes: Any,
        *,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
        name: Optional[str] = None,
        tags: Optional[Iterable[str]] = None,
        progress: Optional[Callable[[int, int], Any]] = None,
        retries: int = 3,
        **finalize_fields: Any,
    ) -> UploadResult:
        metadata: Dict[str, Any] = dict(finalize_fields)
        if name is not None:
            metadata["name"] = name
        if tags is not None:
            metadata["tags"] = list(tags)
        return await upload_file_async(
            self._client.transport,
            path_or_bytes,
            presign_path="/uploads/presign",
            finalize_path="/uploads/finalize",
            filename=filename,
            mime_type=mime_type,
            snake_case=True,
            metadata=metadata,
            progress=progress,
            retries=retries,
        )


class AsyncDevClient:
    """Async developer API client.

    Same constructor options as :class:`vasl.devapi.DevClient`. ``me()``,
    ``limits()``, ``health()``, ``paginate()`` and every resource method
    (``search``, ``vasls``, ``music`` including playlists, ``users``, ``chat``
    and rooms, ``uploads`` including streaming upload, ``notifications``) call
    :class:`AsyncTransport` directly.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        signed: bool = False,
        base_url: str = DEV_API_BASE,
        timeout: float = 20.0,
        retries: int = 2,
        client: Any = None,
        user_agent: Optional[str] = None,
        min_interval: float = 0.0,
        jitter: float = 0.25,
        log: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> None:
        self.api_key = (api_key or os.environ.get("VASL_API_KEY") or "").strip() or None
        self.signed = bool(signed)
        auth: Any = None
        if self.api_key:
            auth = SignedAuth(self.api_key) if self.signed else BearerAuth(self.api_key)
        kwargs: Dict[str, Any] = {}
        if user_agent:
            kwargs["user_agent"] = user_agent
        self.transport = AsyncTransport(
            base_url,
            auth=auth,
            timeout=timeout,
            retries=retries,
            client=client,
            require_auth=self._require_key,
            min_interval=min_interval,
            jitter=jitter,
            log=log,
            **kwargs,
        )
        self.search = _AsyncSearchResource(self)
        self.vasls = _AsyncVaslsResource(self)
        self.music = _AsyncMusicResource(self)
        self.users = _AsyncUsersResource(self)
        self.chat = _AsyncChatResource(self)
        self.uploads = _AsyncUploadsProxy(self)
        self.notifications = _AsyncNotificationsResource(self)

    def _require_key(self) -> None:
        if not self.api_key:
            raise AuthenticationError(
                "no API key: pass api_key=, set VASL_API_KEY, or create one at "
                "https://vasl.social/developers"
            )

    async def paginate(
        self,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        items_key: Optional[str] = None,
        limit: int = 50,
        max_pages: int = 100,
        cursor: str = "offset",
    ) -> AsyncIterator[JsonDict]:
        async for item in _paginate_async(
            self.transport,
            path,
            params=params,
            items_key=items_key,
            limit=limit,
            max_pages=max_pages,
            cursor=cursor,
        ):
            yield item

    async def me(self) -> DevMeDict:
        return await self.transport.get("/me")

    async def limits(self) -> DevLimitsDict:
        return await self.transport.get("/meta/limits")

    async def health(self) -> DevHealthDict:
        return await self.transport.get("/meta/health")

    async def close(self) -> None:
        await self.transport.close()

    async def __aenter__(self) -> "AsyncDevClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return f"AsyncDevClient(key={'set' if self.api_key else None!r}, signed={self.signed})"


_install_delegates(AsyncSessionClient, SessionClient)
