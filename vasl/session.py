"""Session client for the internal API the web and mobile apps use.

Authenticate with a session JWT (from the browser's ``vasl_jwt_token`` local
storage entry) or with ``login()``, which solves the Cap proof-of-work captcha
when the server asks for it.

This surface powers everything a *user* can do: profile, feed, chat rooms,
uploads and the music store. Bot developers combine it with
:class:`vasl.realtime.Realtime` for live chat.

The vendor's official API-key surface lives in :mod:`vasl.devapi` and is the
more stable choice when a key is available.
"""

from __future__ import annotations

import io
import os
from typing import Any, Dict, List, Mapping, Optional
from urllib.parse import urlencode, urlsplit

import requests

from .captcha import solve_captcha as _solve_captcha
from .config import API_ORIGIN, CAPTCHA_BASE, CDN_BASE, SESSION_API_BASE
from .errors import APIError, AuthenticationError, TransportError
from .http import BearerAuth, Transport
from .models import UploadResult
from .moderation import (
    MUTED_ALL,
    duration_seconds,
    is_admin_role,
    normalize_permissions,
    normalize_restrictions,
    role_of,
)
from .signing import quote_segment
from .uploads import upload_file
from .utils import clean_params, data_of, extract_items, jwt_claims

__all__ = ["SessionClient"]


def _needs_captcha(error: Exception) -> bool:
    text = " ".join(
        str(part or "")
        for part in (
            getattr(error, "code", ""),
            getattr(error, "message", ""),
            getattr(error, "text", ""),
        )
    ).lower()
    return "captcha" in text


class SessionClient:
    """REST client for ``/api`` with a session JWT.

    >>> from vasl import SessionClient
    >>> client = SessionClient("eyJhbGciOi...")          # token from the browser
    >>> client.me()["displayName"]
    >>> client = SessionClient()
    >>> client.login("my_name", "my_password")           # solves the captcha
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
        session: Any = None,
        transport: Optional[Transport] = None,
        captcha_workers: int = 1,
    ) -> None:
        self.base_url = (base_url or SESSION_API_BASE).rstrip("/")
        self.cdn_base = (cdn_base or CDN_BASE).rstrip("/")
        self.captcha_base = captcha_base
        self.origin = (origin or API_ORIGIN).rstrip("/")
        self.captcha_workers = captcha_workers
        self.token = (token or os.environ.get("VASL_TOKEN") or "").strip() or None
        if transport is None:
            transport = Transport(
                self.base_url,
                auth=BearerAuth(self.token),
                timeout=timeout,
                retries=retries,
                session=session,
                require_auth=self._require_token,
            )
        self.transport = transport
        self._raw_session = session

    # -- identity ----------------------------------------------------------

    @classmethod
    def from_token(cls, token: str, **kwargs: Any) -> "SessionClient":
        return cls(token, **kwargs)

    def set_token(self, token: Optional[str]) -> None:
        self.token = token or None
        auth = getattr(self.transport, "auth", None)
        if isinstance(auth, BearerAuth):
            auth.token = self.token
        else:
            self.transport.auth = BearerAuth(self.token)

    @property
    def user_id(self) -> Optional[str]:
        """``id`` claim of the current JWT (``None`` when signed out)."""

        claims = jwt_claims(self.token)
        value = claims.get("id") or claims.get("userId") or claims.get("sub")
        return str(value) if value is not None else None

    def require_token(self) -> str:
        if not self.token:
            raise AuthenticationError("no session token: pass token= or call login()")
        return self.token

    def _require_token(self) -> None:
        self.require_token()

    # -- authentication ----------------------------------------------------

    def login(
        self,
        display_name: str,
        password: str,
        *,
        cap_token: Optional[str] = None,
        solve_captcha: bool = True,
        workers: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Log in and store the session JWT on this client.

        The server may answer ``CAPTCHA_REQUIRED``; unless ``solve_captcha`` is
        false, a Cap challenge is solved and the login retried once.
        """

        body: Dict[str, Any] = {"displayName": display_name, "password": password}
        if cap_token:
            body["capToken"] = cap_token

        try:
            payload = self.transport.post("/auth/login", json_body=body, auth=False)
        except APIError as exc:
            if not solve_captcha or not _needs_captcha(exc):
                raise
            body["capToken"] = _solve_captcha(
                self.captcha_base,
                workers=workers or self.captcha_workers,
                timeout=self.transport.timeout,
            )
            payload = self.transport.post("/auth/login", json_body=body, auth=False)

        token = self._extract_token(payload)
        if not token:
            raise AuthenticationError(
                "login response did not contain a token", payload=payload
            )
        self.set_token(token)
        return payload if isinstance(payload, dict) else {"token": token}

    def register(
        self,
        display_name: str,
        password: str,
        *,
        referral_code: Optional[str] = None,
        cap_token: Optional[str] = None,
        workers: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Create an account (captcha solved locally) and store the token."""

        body: Dict[str, Any] = {"displayName": display_name, "password": password}
        if referral_code:
            body["referralCode"] = referral_code
        body["capToken"] = cap_token or _solve_captcha(
            self.captcha_base,
            workers=workers or self.captcha_workers,
            timeout=self.transport.timeout,
        )
        payload = self.transport.post("/auth/register", json_body=body, auth=False)
        token = self._extract_token(payload)
        if token:
            self.set_token(token)
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _extract_token(payload: Any) -> Optional[str]:
        if not isinstance(payload, dict):
            return None
        token = payload.get("token") or payload.get("accessToken")
        if not token:
            inner = payload.get("data")
            if isinstance(inner, dict):
                token = inner.get("token") or inner.get("accessToken")
        return str(token) if token else None

    def auth_session(self) -> Any:
        """``GET /auth/session`` — cheap token validity check."""

        return self.transport.get("/auth/session")

    def is_authenticated(self) -> bool:
        """Whether the stored token is still accepted.

        Only a rejected credential means "not authenticated". A timeout or a
        5xx says nothing about the token, so those propagate to the caller
        (rather than silently logging the bot out mid-session).
        """

        if not self.token:
            return False
        try:
            self.auth_session()
        except AuthenticationError:
            return False
        return True

    def sessions(self) -> List[Any]:
        payload = self.transport.get("/auth/sessions")
        return extract_items(payload, "sessions")

    def revoke_session(self, session_id: str) -> Any:
        return self.transport.delete(f"/auth/sessions/{quote_segment(session_id)}")

    def change_password(
        self, new_password: str, old_password: Optional[str] = None
    ) -> Any:
        body: Dict[str, Any] = {"newPassword": new_password}
        if old_password:
            body["oldPassword"] = old_password
        return self.transport.request_json(
            "PUT", "/user/profile/password", json_body=body
        )

    # -- profile and social ------------------------------------------------

    def me(self) -> Any:
        return self.transport.get("/user/profile")

    def user_by_mention(self, display_name: str) -> Any:
        """Resolve ``@name`` exactly like the chat mention picker."""

        wanted = str(display_name or "").lstrip("@")
        payload = self.transport.get("/chat/users/mention-search", params={"q": wanted})
        items = extract_items(payload, "users")
        if items:
            for item in items:
                if str(item.get("displayName", "")).lower() == wanted.lower():
                    return item
            return items[0]
        return data_of(payload)

    def app_config(self) -> Any:
        return self.transport.get("/app/config")

    def vpoints_balance(self) -> Any:
        return self.transport.get("/vpoints/balance")

    def notifications(self, **params: Any) -> List[Any]:
        payload = self.transport.get("/notifications", params=clean_params(params))
        return extract_items(payload, "notifications")

    # -- feed and files ----------------------------------------------------

    def feed(self, **params: Any) -> List[Any]:
        """Global feed (``GET /files``)."""

        payload = self.transport.get("/files", params=clean_params(params))
        return extract_items(payload, "files")

    def liked_files(self, **params: Any) -> List[Any]:
        payload = self.transport.get("/files/liked", params=clean_params(params))
        return extract_items(payload, "files")

    def file(self, file_id: str) -> Any:
        return data_of(self.transport.get(f"/files/{quote_segment(file_id)}"))

    def delete_file(self, file_id: str) -> Any:
        return self.transport.delete(f"/files/{quote_segment(file_id)}")

    def share_link(self, file_id: str) -> Any:
        return self.transport.get(f"/files/{quote_segment(file_id)}/share-link")

    def upload(
        self,
        path_or_bytes: Any,
        *,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
    ) -> UploadResult:
        """Presign → PUT → finalize an upload and return its file id and URL.

        The server throttles media finalization (~one per three minutes); a
        ``429`` here means the object reached storage but has no file record.
        """

        return upload_file(
            self.transport,
            path_or_bytes,
            presign_path="/files/presign-upload",
            finalize_path="/files/finalize-upload",
            filename=filename,
            mime_type=mime_type,
        )

    # -- URL resolution ----------------------------------------------------

    def resolve_file_url(self, path: Any, name: str = "") -> Optional[str]:
        """Mirror of the web client's file-URL resolution.

        * absolute ``http(s)`` → unchanged
        * ``/uploads/...`` → CDN
        * other ``/...`` → API origin
        * bare storage key → ``/api/chat/download?u=...``
        """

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

    def playable_url(self, file: Any) -> Optional[str]:
        """Best playable/downloadable URL for a message file or music item."""

        if not isinstance(file, dict):
            return None
        title = ""
        meta = file.get("audioMetadata")
        if isinstance(meta, dict):
            title = str(meta.get("title") or "")
        title = str(file.get("name") or title)
        for candidate in (file.get("filename"), file.get("url"), file.get("path")):
            url = self.resolve_file_url(candidate, title)
            if url:
                return url
        file_id = file.get("fileId") or file.get("_id") or file.get("id")
        if file_id:
            try:
                inner = self.file(str(file_id))
            except Exception:
                return None
            if isinstance(inner, dict):
                return self.resolve_file_url(inner.get("filename"), title)
        return None

    def download(
        self,
        url: str,
        dest: Optional[str] = None,
        *,
        chunk_size: int = 65536,
        timeout: float = 120.0,
    ) -> Any:
        """Download a URL (adds the session token only for the API origin).

        Returns the destination path when ``dest`` is given, else the bytes.
        """

        headers = {"User-Agent": "vasl-sdk"}
        if self.token and self._is_api_origin(url):
            headers["Authorization"] = f"Bearer {self.token}"
        sender = self._raw_session if self._raw_session is not None else requests
        response = None
        try:
            response = sender.get(url, headers=headers, stream=True, timeout=timeout)
            status = int(getattr(response, "status_code", 0) or 0)
            if status >= 400:
                raise APIError(
                    f"download failed (HTTP {status}) for {url}", status=status
                )

            if dest:
                directory = os.path.dirname(os.path.abspath(dest))
                if directory:
                    os.makedirs(directory, exist_ok=True)
                # Write beside the target first: a dropped connection must not
                # leave a truncated file that looks complete.
                part = f"{dest}.part"
                try:
                    with open(part, "wb") as handle:
                        for chunk in response.iter_content(chunk_size):
                            if chunk:
                                handle.write(chunk)
                    os.replace(part, dest)
                except BaseException:
                    try:
                        os.unlink(part)
                    except OSError:
                        pass
                    raise
                return dest

            buffer = io.BytesIO()
            for chunk in response.iter_content(chunk_size):
                if chunk:
                    buffer.write(chunk)
            return buffer.getvalue()
        except requests.RequestException as exc:
            raise TransportError(
                f"download failed: {type(exc).__name__}: {exc}"
            ) from exc
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()

    def _is_api_origin(self, url: str) -> bool:
        try:
            api_host = urlsplit(self.base_url).netloc.lower()
            target_host = urlsplit(url).netloc.lower()
        except ValueError:
            return False
        return bool(api_host) and api_host == target_host

    # -- chat --------------------------------------------------------------

    def public_rooms(self, **params: Any) -> List[Any]:
        payload = self.transport.get("/chat/rooms/public", params=clean_params(params))
        return extract_items(payload, "rooms")

    def my_rooms(self, **params: Any) -> List[Any]:
        payload = self.transport.get("/chat/rooms", params=clean_params(params))
        return extract_items(payload, "rooms")

    def join_room(self, room_id: str) -> Any:
        """Membership is required before a socket can receive room messages."""

        return self.transport.post(
            f"/chat/rooms/{quote_segment(room_id)}/join", json_body={}
        )

    def room_messages(self, room_id: str, **params: Any) -> List[Any]:
        payload = self.transport.get(
            f"/chat/rooms/{quote_segment(room_id)}/messages-init",
            params=clean_params(params),
        )
        return extract_items(payload, "messages")

    def resolve_room(self, slug_or_id: str) -> Optional[str]:
        """Resolve a room slug (``music-lovers``) to its ``room_...`` id.

        Ids that already start with ``room_`` are returned untouched, so this
        is safe to call for any room reference a user or config supplies.
        """

        value = str(slug_or_id or "").strip()
        if not value:
            return None
        if value.startswith("room_"):
            return value
        payload = self.transport.get(f"/chat/rooms/resolve/{quote_segment(value)}")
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

    def edit_message(self, message_id: str, new_text: str) -> Any:
        """Edit a message body (same ``PUT /chat/messages`` the web app uses)."""

        return self.transport.request_json(
            "PUT",
            "/chat/messages",
            json_body={"messageId": str(message_id), "newText": str(new_text)},
        )

    def delete_message(self, message_id: str) -> Any:
        """Delete one chat message (bot cleanup, TTL notices)."""

        return self.transport.delete(f"/chat/messages/{quote_segment(message_id)}")

    # -- room/channel moderation ------------------------------------------
    #
    # Every method below calls the same endpoint the web/mobile moderation
    # panels use. Permission is decided server-side (owner/admin); unknown or
    # expired ids fail with the API's own error, which is not swallowed here.

    @staticmethod
    def _require_ref(value: Any, label: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError(f"{label} cannot be empty")
        return text

    def _room_path(self, room_id: str, suffix: str = "") -> str:
        room = quote_segment(self._require_ref(room_id, "room_id"))
        return f"/chat/rooms/{room}{suffix}"

    def _user_path(self, room_id: str, user_id: Any, suffix: str) -> str:
        user = quote_segment(self._require_ref(user_id, "user_id"))
        return self._room_path(room_id, f"{suffix}/{user}")

    def room(self, room_id: str, *, members_limit: Optional[int] = None) -> Any:
        """``GET /chat/rooms/:id/info`` — public room record.

        The URL is the room's ``roomId`` (``room_...``), not the Mongo ``_id``
        that also appears in :meth:`my_rooms`; the ``_id`` form answers 404.
        ``/info`` does not include the caller's role: use :meth:`room_state`
        (``/init``) or :meth:`room_role` for that.
        """

        payload = self.transport.get(
            self._room_path(room_id, "/info"),
            params=clean_params({"membersLimit": members_limit}),
        )
        data = data_of(payload)
        if isinstance(data, dict) and isinstance(data.get("room"), dict):
            return data["room"]
        return data

    def room_init(self, room_id: str, *, members_limit: int = 10) -> Any:
        """``GET /chat/rooms/:id/init`` — room, VC state, ``myRole`` and more."""

        payload = data_of(
            self.transport.get(
                self._room_path(room_id, "/init"),
                params={"membersLimit": max(1, int(members_limit))},
            )
        )
        return payload or {}

    def room_state(self, room_id: str, *, members_limit: int = 10) -> Any:
        """The room record from ``/init`` (caller's ``myRole``/``myPermissions``)."""

        payload = self.room_init(room_id, members_limit=members_limit)
        if isinstance(payload, dict) and isinstance(payload.get("room"), dict):
            return payload["room"]
        return payload

    def room_type(self, room_id: str) -> Optional[str]:
        """``"group"``, ``"channel"`` … (``None`` when the API omits it)."""

        room = self.room(room_id)
        if not isinstance(room, dict):
            return None
        value = room.get("roomType") or room.get("type")
        return str(value).strip().lower() if value else None

    def is_channel(self, room_id: str) -> bool:
        return self.room_type(room_id) == "channel"

    @staticmethod
    def _member_matches(member: Any, target: str) -> bool:
        if not isinstance(member, dict):
            return False
        nested = member.get("user") if isinstance(member.get("user"), dict) else {}
        member_id = (
            member.get("userId")
            or member.get("_id")
            or member.get("id")
            or nested.get("userId")
            or nested.get("_id")
            or nested.get("id")
        )
        return member_id is not None and str(member_id) == target

    def room_role(
        self,
        room_id: str,
        user_id: Optional[str] = None,
        *,
        query: Optional[str] = None,
    ) -> Optional[str]:
        """Lower-cased role (``owner``/``admin``/``member``) or ``None``.

        Defaults to the logged-in account. The caller's own role comes from
        ``/init`` (``/info`` has no ``myRole``); another member's role comes
        from the member search. ``query`` (a display name) is a fallback for
        rooms with more members than one search page: the search endpoint
        filters by name, so a member outside the first page can still be
        found. Role lookups fail closed: ``None`` means "unknown".
        """

        target = (
            str(user_id).strip()
            if user_id is not None
            else (str(self.user_id) if self.user_id else "")
        )
        if not target:
            return None

        members: List[Any] = []
        if self.user_id and target == str(self.user_id):
            state = self.room_state(room_id, members_limit=1)
            if isinstance(state, dict):
                role = role_of(state)
                if role:
                    return role
                if isinstance(state.get("members"), list):
                    members = state["members"]

        if not members:
            members = self.search_room_members(room_id, "")
        for member in members:
            if self._member_matches(member, target):
                return role_of(member)

        wanted = str(query or "").strip()
        if wanted:
            for member in self.search_room_members(room_id, wanted):
                if self._member_matches(member, target):
                    return role_of(member)
        return None

    def is_room_admin(self, room_id: str, user_id: Optional[str] = None) -> bool:
        return is_admin_role(self.room_role(room_id, user_id))

    def search_room_members(
        self, room_id: str, query: str = "", **params: Any
    ) -> List[Any]:
        """``GET /chat/rooms/:id/members/search`` (empty query lists members)."""

        query_params: Dict[str, Any] = {"q": str(query or "")}
        query_params.update(params)
        payload = self.transport.get(
            self._room_path(room_id, "/members/search"),
            params=clean_params(query_params),
        )
        return extract_items(payload, "members", "users")

    def kick_user(self, room_id: str, user_id: str) -> Any:
        """Remove a member from the room. The key here is ``targetUserId``."""

        return self.transport.post(
            self._room_path(room_id, "/kick"),
            json_body={"targetUserId": self._require_ref(user_id, "user_id")},
        )

    def ban_user(self, room_id: str, user_id: str, reason: str = "") -> Any:
        """Ban a member (they cannot rejoin until unbanned)."""

        return self.transport.post(
            self._room_path(room_id, "/ban"),
            json_body={
                "userId": self._require_ref(user_id, "user_id"),
                "reason": str(reason or ""),
            },
        )

    def unban_user(self, room_id: str, user_id: str) -> Any:
        return self.transport.delete(self._user_path(room_id, user_id, "/ban"))

    def banned_users(self, room_id: str) -> List[Any]:
        payload = self.transport.get(self._room_path(room_id, "/banned"))
        return extract_items(payload, "banned", "users")

    def restrict_user(
        self,
        room_id: str,
        user_id: str,
        restrictions: Any,
        duration: Any = None,
    ) -> Any:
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
        return self.transport.post(
            self._user_path(room_id, user_id, "/restrict"), json_body=body
        )

    def unrestrict_user(self, room_id: str, user_id: str) -> Any:
        """Remove every restriction from a member (also lifts a mute)."""

        return self.transport.delete(self._user_path(room_id, user_id, "/restrict"))

    def restricted_users(self, room_id: str) -> List[Any]:
        payload = self.transport.get(self._room_path(room_id, "/restricted"))
        return extract_items(payload, "restricted", "users")

    def mute_user(self, room_id: str, user_id: str, duration: Any = None) -> Any:
        """Full mute (``mutedAll``) — the app's own mute button."""

        return self.restrict_user(
            room_id, user_id, {MUTED_ALL: True}, duration=duration
        )

    def unmute_user(self, room_id: str, user_id: str) -> Any:
        """Lift a mute. Removes any other restriction on the member too."""

        return self.unrestrict_user(room_id, user_id)

    def promote_admin(
        self,
        room_id: str,
        user_id: str,
        permissions: Any = None,
    ) -> Any:
        """Grant admin. ``permissions=None`` keeps the server's default set."""

        body: Dict[str, Any] = {
            "userId": self._require_ref(user_id, "user_id"),
        }
        validated = normalize_permissions(permissions)
        if validated is not None:
            body["permissions"] = validated
        return self.transport.post(self._room_path(room_id, "/admin"), json_body=body)

    def demote_admin(self, room_id: str, user_id: str) -> Any:
        return self.transport.delete(self._user_path(room_id, user_id, "/admin"))

    def update_admin_permissions(
        self, room_id: str, user_id: str, permissions: Any
    ) -> Any:
        validated = normalize_permissions(permissions)
        if validated is None:
            raise ValueError(
                "permissions is required; pass a dict ({} removes every extra "
                "permission)"
            )
        return self.transport.patch(
            self._user_path(room_id, user_id, "/admin"),
            json_body={"permissions": validated},
        )

    def set_member_title(
        self,
        room_id: str,
        user_id: str,
        title: str,
        color: Optional[str] = None,
    ) -> Any:
        """Set (or clear, with ``""``) the colored title shown next to a name."""

        body: Dict[str, Any] = {"title": str(title or "").strip()}
        if color is not None:
            body["titleColor"] = str(color)
        return self.transport.patch(
            self._user_path(room_id, user_id, "/members") + "/title",
            json_body=body,
        )

    def transfer_owner(self, room_id: str, user_id: str, password: str) -> Any:
        """Hand the room to another member; the server re-checks the password."""

        secret = str(password or "")
        if not secret:
            raise ValueError("transfer_owner needs the account password")
        return self.transport.post(
            self._room_path(room_id, "/transfer-owner"),
            json_body={
                "userId": self._require_ref(user_id, "user_id"),
                "password": secret,
            },
        )

    def update_room_settings(
        self, room_id: str, settings: Optional[Mapping[str, Any]] = None, **fields: Any
    ) -> Any:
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
        return self.transport.patch(
            self._room_path(room_id, "/settings"), json_body=body
        )

    def set_room_read_only(self, room_id: str, enabled: bool = True) -> Any:
        """Only admins may post (what a broadcast channel looks like)."""

        return self.update_room_settings(room_id, readOnly=bool(enabled))

    def set_default_restrictions(self, room_id: str, restrictions: Any) -> Any:
        return self.update_room_settings(
            room_id, defaultRestrictions=normalize_restrictions(restrictions)
        )

    def pin_message(self, room_id: str, message_id: str) -> Any:
        return self.transport.post(
            self._room_path(room_id, "/pin"),
            json_body={"messageId": self._require_ref(message_id, "message_id")},
        )

    def unpin_message(self, room_id: str, message_id: Optional[str] = None) -> Any:
        """Unpin one message, or the current one when no id is given."""

        params = (
            {"messageId": self._require_ref(message_id, "message_id")}
            if message_id is not None
            else None
        )
        return self.transport.delete(self._room_path(room_id, "/pin"), params=params)

    def unpin_all_messages(self, room_id: str) -> Any:
        return self.transport.delete(self._room_path(room_id, "/pins"))

    def pinned_messages(self, room_id: str) -> List[Any]:
        """Pinned messages, read from the room record (``/info``).

        There is no ``GET /pins`` (it answers 404); the room payload carries
        ``pinnedMessages`` and the legacy single ``pinnedMessage``.
        """

        room = self.room(room_id)
        if not isinstance(room, dict):
            return []
        pins = room.get("pinnedMessages")
        if isinstance(pins, list):
            return pins
        single = room.get("pinnedMessage")
        if isinstance(single, dict):
            return [single]
        return []

    def room_actions(
        self,
        room_id: str,
        *,
        types: Any = None,
        actor: Optional[str] = None,
        cursor: Optional[str] = None,
    ) -> Any:
        """Moderation audit feed (``GET …/actions``, ``v=2``)."""

        if isinstance(types, str):
            types = [types]
        kinds = [str(item).strip() for item in (types or []) if str(item).strip()]
        payload = self.transport.get(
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

    def room_action_message(
        self, room_id: str, action_id: str, message_id: Optional[str] = None
    ) -> Any:
        action = quote_segment(self._require_ref(action_id, "action_id"))
        payload = self.transport.get(
            self._room_path(room_id, f"/actions/{action}/message"),
            params=clean_params({"messageId": message_id}),
        )
        return data_of(payload)

    def purge_member_messages(
        self, room_id: str, user_id: str, *, ban: bool = False, reason: str = ""
    ) -> Any:
        """Delete every message a member sent; optionally ban in the same call."""

        params: Dict[str, Any] = {"ban": 1 if ban else 0}
        if reason:
            params["reason"] = str(reason)
        return self.transport.delete(
            self._room_path(
                room_id,
                f"/messages/from/{quote_segment(self._require_ref(user_id, 'user_id'))}",
            ),
            params=params,
        )

    def batch_delete_messages(self, room_id: str, message_ids: Any) -> Any:
        """Delete many messages in one request (the id list travels in the body)."""

        if isinstance(message_ids, str):
            message_ids = [message_ids]
        ids = [str(item).strip() for item in (message_ids or []) if str(item).strip()]
        ids = list(dict.fromkeys(ids))
        if not ids:
            raise ValueError("message_ids cannot be empty")
        return self.transport.request_json(
            "DELETE",
            self._room_path(room_id, "/messages/batch"),
            json_body={"messageIds": ids},
        )

    def clear_room_messages(self, room_id: str) -> Any:
        """Delete the room's whole message history (owner only, server-checked)."""

        return self.transport.delete(self._room_path(room_id, "/messages"))

    # -- music and calls ---------------------------------------------------

    def music_search(
        self,
        query: Optional[str] = None,
        *,
        sort_by: Optional[str] = None,
        page: int = 1,
        limit: int = 8,
    ) -> List[Any]:
        """Browse/search the music store.

        ``sortBy`` defaults to relevance for a search and popularity for a
        plain browse; an explicit ``sort_by`` always wins.
        """

        payload = self.transport.get(
            "/music/browse",
            params={
                "search": query or "",
                "sortBy": sort_by or ("relevance" if query else "popular"),
                "page": page,
                "limit": limit,
            },
        )
        return extract_items(payload, "songs")

    def music_discover(self, **params: Any) -> Any:
        return self.transport.get("/music/discover", params=clean_params(params))

    def music_playlists(self, **params: Any) -> List[Any]:
        payload = self.transport.get("/music/playlists", params=clean_params(params))
        return extract_items(payload, "playlists")

    def music_liked(self, **params: Any) -> List[Any]:
        payload = self.transport.get("/music/liked", params=clean_params(params))
        return extract_items(payload, "songs")

    def ice_servers(self) -> List[Any]:
        """TURN/STUN servers handed to voice clients."""

        payload = data_of(self.transport.get("/calls/ice-servers"))
        if isinstance(payload, dict):
            servers = payload.get("iceServers")
            if isinstance(servers, list):
                return servers
        return extract_items(payload, "iceServers")

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> "SessionClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        user = self.user_id
        token = "set" if self.token else "none"
        return f"SessionClient(user_id={user!r}, token={token})"
