"""Session client for the internal API the web and mobile apps use.

Authenticate with a session JWT (from the browser's ``vasl_jwt_token`` local
storage entry) or with ``login()``, which solves the Cap proof-of-work captcha
when the server asks for it.

This surface powers everything a *user* can do: profile, feed, chat rooms,
uploads and the music store. Bot developers combine it with
:class:`vasl.realtime.Realtime` for live chat.

The vendor's official API-key surface lives in :mod:`vasl.devapi` and is the
more stable choice when a key is available.

The client is split by domain: this module keeps identity, authentication,
URL resolution and the shared path helpers, while the mixins in
``vasl._session`` add social, files, chat, rooms, room admin and music.
"""

from __future__ import annotations

import io
import os
import threading
from typing import Any, Callable, Dict, Iterator, List, Optional, Union, cast
from urllib.parse import urlencode, urlsplit

import requests

from ._session.chat import ChatMixin
from ._session.files import FilesMixin
from ._session.music import MusicMixin
from ._session.room_admin import RoomAdminMixin
from ._session.rooms import RoomsMixin
from ._session.social import SocialMixin
from .captcha import solve_captcha as _solve_captcha
from .config import API_ORIGIN, CAPTCHA_BASE, CDN_BASE, SESSION_API_BASE
from .errors import APIError, AuthenticationError, TransportError
from .http import BearerAuth, Transport
from .signing import quote_segment
from .types import (
    AuthLoginDict,
    AuthSessionDict,
    JsonDict,
    MessageDict,
    RoomDict,
    SessionDict,
)
from .utils import extract_items, jwt_claims, token_expiring_soon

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


class SessionClient(
    SocialMixin,
    FilesMixin,
    ChatMixin,
    RoomsMixin,
    RoomAdminMixin,
    MusicMixin,
):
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
        min_interval: float = 0.0,
        jitter: float = 0.25,
        log: Optional[Callable[[Dict[str, Any]], Any]] = None,
        auto_relogin: bool = False,
        display_name: Optional[str] = None,
        password: Optional[str] = None,
        token_refresh_margin: float = 60.0,
    ) -> None:
        self.auto_relogin = bool(auto_relogin)
        self.token_refresh_margin = max(0.0, float(token_refresh_margin))
        self._display_name: Optional[str] = display_name
        self._password: Optional[str] = password
        self._auth_lock = threading.Lock()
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
                min_interval=min_interval,
                jitter=jitter,
                log=log,
            )
        self.transport = transport
        self._raw_session = session
        if (
            self.auto_relogin
            and getattr(self.transport, "on_auth_error", None) is None
            and hasattr(self.transport, "on_auth_error")
        ):
            self.transport.on_auth_error = self._refresh_after_auth_error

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

    def set_credentials(self, display_name: str, password: str) -> None:
        """Store credentials in memory for :attr:`auto_relogin`."""

        self._display_name = display_name
        self._password = password

    def _remember_credentials(self, display_name: str, password: str) -> None:
        if self.auto_relogin:
            self._display_name = display_name
            self._password = password

    def refresh_token(
        self, *, force: bool = False, stale_token: Optional[str] = None
    ) -> Optional[str]:
        """Return a usable token, re-logging in with stored credentials when needed.

        Used by :attr:`auto_relogin`. A lock makes concurrent callers share one
        password login. If ``stale_token`` is no longer current, another caller
        already refreshed it. Tokens without an ``exp`` claim are left alone
        unless ``force=True`` is passed. Without stored credentials the current
        token (possibly ``None``) is returned unchanged.
        """

        with self._auth_lock:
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
            self.login(
                self._display_name,
                self._password,
                workers=self.captcha_workers,
            )
            return self.token

    def _refresh_after_auth_error(self, stale_token: Optional[str] = None) -> bool:
        """Re-login after a rejected request; True when a token is available."""

        if not (self.auto_relogin and self._display_name and self._password):
            return False
        try:
            token = self.refresh_token(force=True, stale_token=stale_token)
        except Exception:
            return False
        return bool(token)

    def require_token(self) -> str:
        if not self.token:
            raise AuthenticationError("no session token: pass token= or call login()")
        if (
            self.auto_relogin
            and self._display_name
            and self._password
            and token_expiring_soon(self.token, self.token_refresh_margin)
        ):
            try:
                self.refresh_token()
            except Exception:
                pass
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
    ) -> AuthLoginDict:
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
        self._remember_credentials(display_name, password)
        return cast(
            AuthLoginDict, payload if isinstance(payload, dict) else {"token": token}
        )

    def register(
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
        body["capToken"] = cap_token or _solve_captcha(
            self.captcha_base,
            workers=workers or self.captcha_workers,
            timeout=self.transport.timeout,
        )
        payload = self.transport.post("/auth/register", json_body=body, auth=False)
        token = self._extract_token(payload)
        if token:
            self.set_token(token)
            self._remember_credentials(display_name, password)
        return cast(AuthLoginDict, payload) if isinstance(payload, dict) else {}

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

    def auth_session(self) -> AuthSessionDict:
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

    def sessions(self) -> List[SessionDict]:
        payload = self.transport.get("/auth/sessions")
        return extract_items(payload, "sessions")

    def revoke_session(self, session_id: str) -> JsonDict:
        return self.transport.delete(f"/auth/sessions/{quote_segment(session_id)}")

    def change_password(
        self,
        new_password: str,
        current_password: Optional[str] = None,
        *,
        sign_out_others: bool = True,
        old_password: Optional[str] = None,
    ) -> JsonDict:
        """Change the account password (``PUT /user/profile/password``).

        The app sends ``currentPassword`` only when it is non-empty and always
        sends ``signOutOthers`` (true by default). ``old_password`` is the
        legacy keyword for ``current_password``; passing both with different
        values raises ``TypeError``.
        """

        if old_password is not None:
            if current_password is not None and current_password != old_password:
                raise TypeError("pass current_password or old_password, not both")
            current_password = old_password

        body: Dict[str, Any] = {"newPassword": new_password}
        if current_password:
            body["currentPassword"] = current_password
        body["signOutOthers"] = bool(sign_out_others)
        return self.transport.request_json(
            "PUT", "/user/profile/password", json_body=body
        )

    # -- profile and social ------------------------------------------------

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
    ) -> Union[str, bytes]:
        """Download a URL (adds the session token only for the API origin).

        Returns the destination path when ``dest`` is given, else the bytes.
        """

        headers = {"User-Agent": "vasl-sdk"}
        if self.token and self._is_api_origin(url):
            headers["Authorization"] = f"Bearer {self.token}"
        sender = self._raw_session
        if sender is None:
            candidate = getattr(self.transport, "session", None)
            if candidate is not None and callable(getattr(candidate, "get", None)):
                sender = candidate
        if sender is None:
            sender = requests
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
            api = urlsplit(self.base_url)
            target = urlsplit(url)
        except ValueError:
            return False
        api_origin = (api.scheme.lower(), api.netloc.lower())
        target_origin = (target.scheme.lower(), target.netloc.lower())
        return bool(api_origin[0] and api_origin[1]) and api_origin == target_origin

    # -- pagination --------------------------------------------------------

    def paginate(
        self,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        items_key: Optional[str] = None,
        limit: int = 50,
        max_pages: int = 100,
        cursor: str = "offset",
    ) -> Iterator[JsonDict]:
        """Iterate any list endpoint page by page with ``offset``/``limit``.

        Mirrors :meth:`vasl.devapi.DevClient.paginate` for the session API.
        Stops when a page is empty or shorter than the server's effective page
        size, or after ``max_pages``. Break out of the loop to stop early.
        """

        offset = 0
        effective_limit: Optional[int] = None
        for _ in range(max(1, int(max_pages))):
            query = dict(params or {})
            query.setdefault("limit", limit)
            query[cursor] = offset
            payload = self.transport.get(path, params=query)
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

    def iter_rooms(
        self,
        *,
        public: bool = False,
        limit: int = 50,
        max_pages: int = 100,
        **params: Any,
    ) -> Iterator[RoomDict]:
        """Yield all rooms page by page (``public=True`` for public rooms)."""

        path = "/chat/rooms/public" if public else "/chat/rooms"
        for item in self.paginate(
            path,
            params=params,
            items_key="rooms",
            limit=limit,
            max_pages=max_pages,
        ):
            yield cast(RoomDict, item)

    def iter_messages(
        self,
        room_id: str,
        *,
        limit: int = 50,
        max_pages: int = 100,
        **params: Any,
    ) -> Iterator[MessageDict]:
        """Yield a room's messages page by page from ``messages-init``."""

        room = quote_segment(self._require_ref(room_id, "room_id"))
        for item in self.paginate(
            f"/chat/rooms/{room}/messages-init",
            params=params,
            items_key="messages",
            limit=limit,
            max_pages=max_pages,
        ):
            yield cast(MessageDict, item)

    # -- chat --------------------------------------------------------------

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
