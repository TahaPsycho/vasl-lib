"""Async clients: :class:`AsyncSessionClient` and :class:`AsyncDevClient`.

Common :class:`AsyncSessionClient` methods (auth, profile/social, rooms and
roles, chat, feed/files, music, notifications, uploads and pagination) and all
:class:`AsyncDevClient` resource methods (search, vasls, music, users, chat and
rooms, uploads, notifications, plus health/limits/pagination) run directly on
:class:`AsyncTransport` (``httpx.AsyncClient``) without blocking the event loop.
Rare unported methods remain worker-thread coroutines, so every method stays
reachable with ``await``.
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
    Iterator,
    List,
    Optional,
    Union,
    cast,
)
from uuid import uuid4

from ._session.common import _ids
from .async_http import AsyncTransport, put_object_async
from .captcha import solve_captcha as _solve_captcha
from .config import (
    API_ORIGIN,
    CAPTCHA_BASE,
    CDN_BASE,
    DEV_API_BASE,
    SESSION_API_BASE,
)
from .devapi import DevClient, _id_list
from .errors import APIError, AuthenticationError, ValidationError
from .http import BearerAuth, SignedAuth
from .models import UploadResult
from .moderation import is_admin_role, role_of
from .session import SessionClient, _needs_captcha
from .signing import quote_segment
from .types import (
    AckDict,
    AuthLoginDict,
    AuthSessionDict,
    CommentDict,
    DevHealthDict,
    DevLimitsDict,
    DevMeDict,
    JsonDict,
    MessageDict,
    NotificationDict,
    PlaylistDict,
    RoomDict,
    SessionDict,
    TrackDict,
    UnseenCountDict,
    UserDict,
    VaslDict,
)
from .utils import (
    clean_params,
    data_of,
    extract_items,
    guess_mime,
    guess_name,
    jwt_claims,
    parse_file_id,
    parse_presign,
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
    ) -> None:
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

    def _require_token(self) -> None:
        self.require_token()

    def set_token(self, token: Optional[str]) -> None:
        self.token = token or None
        auth = self.transport.auth
        if isinstance(auth, BearerAuth):
            auth.token = self.token
        else:
            self.transport.auth = BearerAuth(self.token)
        self._sync.set_token(self.token)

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
        return cast(
            AuthLoginDict, payload if isinstance(payload, dict) else {"token": token}
        )

    async def auth_session(self) -> AuthSessionDict:
        return await self.transport.get("/auth/session")

    async def me(self) -> UserDict:
        """``GET /user/profile`` unwrapped from its ``data`` envelope."""

        return data_of(await self.transport.get("/user/profile"))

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

    async def user_profile(self, identifier: str) -> JsonDict:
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

    async def upload_limits(self) -> JsonDict:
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

    async def join_room(self, room_id: str) -> JsonDict:
        return await self.transport.post(
            f"/chat/rooms/{quote_segment(room_id)}/join", json_body={}
        )

    async def leave_room(
        self,
        room_id: str,
        *,
        dry_run: bool = False,
        successor_id: Optional[str] = None,
    ) -> JsonDict:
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

    async def create_room(self, name: str, **fields: Any) -> JsonDict:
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

    async def room_init(self, room_id: str, *, members_limit: int = 10) -> JsonDict:
        payload = data_of(
            await self.transport.get(
                self._room_path(room_id, "/init"),
                params={"membersLimit": max(1, int(members_limit))},
            )
        )
        return payload or {}

    async def room_state(self, room_id: str, *, members_limit: int = 10) -> JsonDict:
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
        offset = 0
        effective_limit: Optional[int] = None
        for _ in range(max(1, int(max_pages))):
            query = dict(params or {})
            query.setdefault("limit", limit)
            query[cursor] = offset
            payload = await self.transport.get(path, params=query)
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

    async def edit_message(self, message_id: str, new_text: str) -> JsonDict:
        return await self.transport.request_json(
            "PUT",
            "/chat/messages",
            json_body={"messageId": str(message_id), "newText": str(new_text)},
        )

    async def delete_message(self, message_id: str) -> JsonDict:
        return await self.transport.delete(
            f"/chat/messages/{quote_segment(message_id)}"
        )

    async def react(self, message_id: str, emoji: str) -> JsonDict:
        return await self.transport.post(
            f"/chat/messages/{quote_segment(message_id)}/reactions",
            json_body={"emoji": str(emoji)},
        )

    async def unreact(self, message_id: str) -> JsonDict:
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

    async def stickers(self, page: int = 1, limit: int = 20) -> JsonDict:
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
    ) -> JsonDict:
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

    async def vote_poll(self, message_id: str, options: Any) -> JsonDict:
        if isinstance(options, (str, int)):
            options = [options]
        return await self.transport.post(
            f"/chat/polls/{quote_segment(message_id)}/vote",
            json_body={"options": list(options)},
        )

    async def close_poll(self, message_id: str) -> JsonDict:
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

    async def file(self, file_id: str) -> JsonDict:
        return data_of(await self.transport.get(f"/files/{quote_segment(file_id)}"))

    async def delete_file(self, file_id: str) -> JsonDict:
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

    async def music_search_extended(self, query: str, **params: Any) -> JsonDict:
        return data_of(
            await self.transport.get(
                "/music/search", params=clean_params({**params, "q": query})
            )
        )

    async def play_event(self, song_id: str, **fields: Any) -> JsonDict:
        body = {**fields, "songId": str(song_id)}
        return await self.transport.post("/music/play-event", json_body=body)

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


class _AsyncResourceProxy:
    """Base for async DevClient resources with sync fallback for rare calls."""

    def __init__(self, client: "AsyncDevClient", resource: Any) -> None:
        self._client = client
        self._resource = resource

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        value = getattr(self._resource, name)
        if not callable(value):
            return value

        async def call(*args: Any, **kwargs: Any) -> Any:
            return await asyncio.to_thread(value, *args, **kwargs)

        call.__name__ = name
        call.__doc__ = getattr(value, "__doc__", None)
        return call


class _AsyncSearchResource(_AsyncResourceProxy):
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


class _AsyncVaslsResource(_AsyncResourceProxy):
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


class _AsyncMusicResource(_AsyncResourceProxy):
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

    async def lyrics_bulk(self, track_ids: Any) -> JsonDict:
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


class _AsyncUsersResource(_AsyncResourceProxy):
    """``/users`` profiles, vpoints and follow graph."""

    async def me(self) -> JsonDict:
        return await self._client.transport.get("/users/me")

    async def update_me(self, **fields: Any) -> JsonDict:
        return await self._client.transport.patch("/users/me", json_body=fields)

    async def vpoints(self) -> JsonDict:
        return await self._client.transport.get("/users/me/vpoints")

    async def blocked(self) -> List[JsonDict]:
        payload = await self._client.transport.get("/users/me/blocked")
        return extract_items(payload, "users")

    async def get(self, identifier: str) -> JsonDict:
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


class _AsyncChatResource(_AsyncResourceProxy):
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


class _AsyncNotificationsResource(_AsyncResourceProxy):
    """``/notifications`` read and mark-seen calls."""

    async def list(self, **params: Any) -> List[NotificationDict]:
        payload = await self._client.transport.get(
            "/notifications", params=clean_params(params)
        )
        return extract_items(payload, "notifications")

    async def unseen_count(self) -> UnseenCountDict:
        return await self._client.transport.get("/notifications/unseen-count")

    async def mark_seen(self, ids: Optional[Any] = None) -> AckDict:
        body: Dict[str, Any] = {"ids": _id_list(ids)} if ids is not None else {}
        return await self._client.transport.post(
            "/notifications/mark-seen", json_body=body
        )


class _AsyncUploadsProxy(_AsyncResourceProxy):
    """Async uploads namespace (native presign/finalize/batch/quota/upload)."""

    async def quota(self) -> JsonDict:
        return await self._client.transport.get("/uploads/quota")

    async def presign(self, filename: str, mime_type: str, file_size: int) -> JsonDict:
        return await self._client.transport.post(
            "/uploads/presign",
            json_body={
                "filename": filename,
                "mime_type": mime_type,
                "file_size": int(file_size),
            },
        )

    async def finalize(self, key: str, **fields: Any) -> JsonDict:
        body: Dict[str, Any] = {**fields, "storage_key": key}
        return await self._client.transport.post("/uploads/finalize", json_body=body)

    async def batch(self, files: Any, **extra: Any) -> JsonDict:
        body: Dict[str, Any] = {**extra, "files": list(files)}
        return await self._client.transport.post("/uploads/batch", json_body=body)

    async def upload(
        self,
        path_or_bytes: Any,
        *,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
        name: Optional[str] = None,
        tags: Optional[Any] = None,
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
    ``limits()``, ``health()``, ``paginate()`` and all public resource methods
    (``search``, ``vasls``, ``music`` including playlists, ``users``, ``chat``
    and rooms, ``uploads`` including streaming upload, ``notifications``) call
    :class:`AsyncTransport` directly. The proxy fallback to the sync client is
    kept only for rare future methods not implemented natively yet.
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
        self._sync = DevClient(
            self.api_key,
            signed=signed,
            base_url=base_url,
            timeout=timeout,
            retries=retries,
            user_agent=user_agent,
            min_interval=min_interval,
            jitter=jitter,
            log=log,
        )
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
        self.search = _AsyncSearchResource(self, self._sync.search)
        self.vasls = _AsyncVaslsResource(self, self._sync.vasls)
        self.music = _AsyncMusicResource(self, self._sync.music)
        self.users = _AsyncUsersResource(self, self._sync.users)
        self.chat = _AsyncChatResource(self, self._sync.chat)
        self.uploads = _AsyncUploadsProxy(self, self._sync.uploads)
        self.notifications = _AsyncNotificationsResource(self, self._sync.notifications)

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
        offset = 0
        effective_limit: Optional[int] = None
        for _ in range(max(1, int(max_pages))):
            query = dict(params or {})
            query.setdefault("limit", limit)
            query[cursor] = offset
            payload = await self.transport.get(path, params=query)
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

    async def me(self) -> DevMeDict:
        return await self.transport.get("/me")

    async def limits(self) -> DevLimitsDict:
        return await self.transport.get("/meta/limits")

    async def health(self) -> DevHealthDict:
        return await self.transport.get("/meta/health")

    async def close(self) -> None:
        await self.transport.close()
        self._sync.close()

    async def __aenter__(self) -> "AsyncDevClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return f"AsyncDevClient(key={'set' if self.api_key else None!r}, signed={self.signed})"


_install_delegates(AsyncSessionClient, SessionClient)
_install_delegates(AsyncDevClient, DevClient)
