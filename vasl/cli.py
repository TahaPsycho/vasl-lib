"""Command-line helper: ``python -m vasl`` / ``vasl``.

Commands::

    vasl login --user NAME            # captcha solved automatically; token saved
    vasl me                           # profile of the saved session
    vasl search "محمد رضا شجریان"      # music store search
    vasl rooms --public               # list chat rooms
    vasl messages ROOM_ID             # recent messages of a room
    vasl send ROOM_ID "hello"
    vasl upload ./song.mp3            # presign → PUT → finalize
    vasl download URL_OR_FILE_ID      # download to a file
    vasl devapi health                # developer API checks (needs vsk_ key)

The token is stored in the system keyring (service ``vasl-sdk``) when
``keyring`` is installed and working; otherwise it falls back to
``~/.config/vasl/credentials.json`` (mode 0600). Pass ``--token`` or set
``VASL_TOKEN`` / ``VASL_API_KEY`` to bypass storage.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from .config import CREDENTIALS_PATH, DEV_API_BASE
from .devapi import DevClient
from .errors import ConflictError, VaslError
from .session import SessionClient
from .utils import enable_utf8_console

__all__ = ["main"]

KEYRING_SERVICE = "vasl-sdk"
KEYRING_ACCOUNT = "session"


def _print(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


# -- credential storage ----------------------------------------------------


def _keyring() -> Any:
    """Return a usable ``keyring`` module, or ``None`` when unavailable.

    ``keyring`` ships with a "fail" backend on headless Linux and a "null"
    backend in some environments; both would silently drop the token, so they
    are treated as unavailable and the 0600 file fallback is used instead.
    Set ``VASL_NO_KEYRING=1`` to force the file fallback.
    """

    if os.environ.get("VASL_NO_KEYRING"):
        return None
    try:
        import keyring  # type: ignore

        backend = keyring.get_keyring()
        name = type(backend).__module__.lower() + "." + type(backend).__name__.lower()
        if "fail" in name or "null" in name:
            return None
        return keyring
    except Exception:
        return None


def _load_keyring() -> Optional[Dict[str, Any]]:
    kr = _keyring()
    if kr is None:
        return None
    try:
        raw = kr.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    except Exception:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _save_keyring(data: Dict[str, Any]) -> bool:
    kr = _keyring()
    if kr is None:
        return False
    try:
        kr.set_password(
            KEYRING_SERVICE,
            KEYRING_ACCOUNT,
            json.dumps(data, ensure_ascii=False),
        )
    except Exception:
        return False
    return True


def _delete_keyring() -> None:
    kr = _keyring()
    if kr is None:
        return
    try:
        kr.delete_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    except Exception:
        pass


def load_credentials() -> Dict[str, Any]:
    stored = _load_keyring()
    if stored is not None:
        return stored
    try:
        raw = CREDENTIALS_PATH.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_credentials(data: Dict[str, Any]) -> None:
    """Save credentials to the keyring, else the 0600 file atomically.

    The file fallback creates the temp file with mode ``0600`` from the very
    first byte: ``write_text`` would use the process umask (often 0644) and
    leave a readable-by-others window that contains a session token.
    """

    if _save_keyring(data):
        # The token no longer needs to sit in plain text on disk.
        try:
            CREDENTIALS_PATH.unlink()
        except OSError:
            pass
        return

    CREDENTIALS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CREDENTIALS_PATH.with_suffix(".tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=1)
    # A leftover temp file may already have been created with a looser mode;
    # remove it so O_CREAT applies 0600 to the new inode from the start.
    try:
        os.unlink(str(tmp))
    except FileNotFoundError:
        pass
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    try:
        tmp.replace(CREDENTIALS_PATH)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        os.chmod(CREDENTIALS_PATH, 0o600)
    except OSError:  # pragma: no cover - Windows without chmod support
        pass


def resolve_token(args: argparse.Namespace) -> Optional[str]:
    return (
        getattr(args, "token", None)
        or os.environ.get("VASL_TOKEN")
        or load_credentials().get("token")
    )


def _client(args: argparse.Namespace) -> SessionClient:
    token = resolve_token(args)
    client = SessionClient(token=token)
    if not client.token:
        raise SystemExit(
            "no session token: run `vasl login --user NAME` or pass --token"
        )
    return client


# -- commands --------------------------------------------------------------


def cmd_login(args: argparse.Namespace) -> int:
    password = args.password or getpass.getpass(
        f"password for {args.user} (not stored): "
    )
    client = SessionClient()
    payload = client.login(args.user, password)
    saved = load_credentials()
    saved.update(
        {
            "token": client.token,
            "display_name": args.user,
            "user_id": client.user_id,
        }
    )
    save_credentials(saved)
    print(f"[+] logged in as {args.user} (user_id={client.user_id})")
    if _keyring() is not None and _load_keyring() is not None:
        print(f"    token saved to the system keyring ({KEYRING_SERVICE})")
    else:
        print(f"    token saved to {CREDENTIALS_PATH}")
    if args.verbose:
        _print(payload)
    return 0


def cmd_logout(args: argparse.Namespace) -> int:
    _delete_keyring()
    try:
        CREDENTIALS_PATH.unlink()
    except OSError:
        pass
    print("[+] saved credentials removed")
    return 0


def cmd_me(args: argparse.Namespace) -> int:
    _print(_client(args).me())
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    results = _client(args).music_search(args.query, limit=args.limit)
    for index, song in enumerate(results, 1):
        title = (song.get("audioMetadata") or {}).get("title") or song.get("name")
        artist = (song.get("audioMetadata") or {}).get("artist") or song.get("artist")
        print(f"{index:2d}. {title}" + (f" — {artist}" if artist else ""))
    if not results:
        print("no results")
    return 0


def cmd_rooms(args: argparse.Namespace) -> int:
    client = _client(args)
    if args.all:
        rooms = list(
            client.iter_rooms(
                public=args.public,
                limit=args.limit or 50,
                max_pages=args.max_pages,
            )
        )
    else:
        params = {"limit": args.limit} if args.limit is not None else {}
        rooms = (
            client.public_rooms(**params) if args.public else client.my_rooms(**params)
        )
    for room in rooms:
        print(
            f"{room.get('_id') or room.get('id') or room.get('roomId')}\t"
            f"{room.get('name') or room.get('title') or ''}"
        )
    if not rooms:
        print("no rooms")
    return 0


def cmd_messages(args: argparse.Namespace) -> int:
    client = _client(args)
    messages = list(
        client.iter_messages(
            args.room,
            limit=args.limit,
            max_pages=args.pages,
        )
    )
    for message in messages:
        sender = (
            message.get("sender") if isinstance(message.get("sender"), dict) else {}
        )
        who = (
            (sender or {}).get("displayName")
            or message.get("displayName")
            or message.get("userId")
            or message.get("senderId")
            or ""
        )
        message_id = message.get("_id") or message.get("id") or ""
        content = message.get("content") or ""
        print(f"{message_id}\t{who}: {content}")
    if not messages:
        print("no messages")
    return 0


def ensure_room_membership(client: Any, room_id: str) -> None:
    """Join before sending; an existing membership is not an error."""

    try:
        client.join_room(room_id)
    except ConflictError:
        return
    except VaslError as exc:
        text = str(exc).lower()
        if "member" in text or "عضو" in str(exc):
            return
        raise


def cmd_send(args: argparse.Namespace) -> int:
    # REST send is not part of the documented session API; use the socket.
    from .realtime import Realtime

    client = _client(args)
    # The socket only receives room events for rooms the account is in.
    ensure_room_membership(client, args.room)
    socket = Realtime(client.token or "", send_gap=0, logger=print)
    try:
        socket.connect()
        ack = socket.send_message(args.room, args.text)
        _print(ack)
    finally:
        socket.close()
    return 0


def cmd_upload(args: argparse.Namespace) -> int:
    client = _client(args)
    last = {"pct": -1}

    def progress(sent: int, total: int) -> None:
        if args.quiet:
            return
        pct = 100 if total <= 0 else int(sent * 100 / total)
        if pct >= last["pct"] + 10 or pct == 100:
            last["pct"] = pct
            print(f"uploading… {pct}%", file=sys.stderr)

    result = client.upload(
        args.path,
        filename=args.filename,
        mime_type=args.mime,
        progress=progress,
        retries=args.retries,
    )
    _print(result.to_dict())
    return 0


def _download_url(client: SessionClient, ref: str) -> str:
    if ref.lower().startswith(("http://", "https://")):
        return ref
    record = client.file(ref)
    if isinstance(record, dict):
        for candidate in (
            record.get("url"),
            record.get("publicUrl"),
            record.get("filename"),
            record.get("path"),
        ):
            url = client.resolve_file_url(candidate, str(record.get("name") or ""))
            if url:
                return url
        url = client.playable_url(record)
        if url:
            return url
    raise ValueError(f"could not resolve a download URL for {ref!r}")


def cmd_download(args: argparse.Namespace) -> int:
    client = _client(args)
    url = _download_url(client, args.ref)
    dest = args.dest
    if not dest:
        name = os.path.basename(urlsplit(url).path) or "download"
        dest = name
    path = client.download(url, dest)
    print(path)
    return 0


def cmd_devapi(args: argparse.Namespace) -> int:
    key = args.key or os.environ.get("VASL_API_KEY")
    client = DevClient(key, signed=args.signed, base_url=args.host or DEV_API_BASE)
    try:
        if args.what == "health":
            _print(client.health())
        elif args.what == "limits":
            _print(client.limits())
        else:
            _print(client.me())
    finally:
        client.close()
    return 0


# -- parser ----------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vasl", description="Vasl (vasl.social) SDK command line"
    )
    parser.add_argument("--token", help="session JWT (defaults to saved token)")
    sub = parser.add_subparsers(dest="command", required=True)

    login = sub.add_parser("login", help="log in and save a session token")
    login.add_argument("--user", required=True, help="display name")
    login.add_argument("--password", help="password (prompted when omitted)")
    login.add_argument("--verbose", action="store_true")
    login.set_defaults(func=cmd_login)

    logout = sub.add_parser("logout", help="remove the saved session token")
    logout.set_defaults(func=cmd_logout)

    me = sub.add_parser("me", help="show the current profile")
    me.set_defaults(func=cmd_me)

    search = sub.add_parser("search", help="search the music store")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=8)
    search.set_defaults(func=cmd_search)

    rooms = sub.add_parser("rooms", help="list chat rooms")
    rooms.add_argument("--public", action="store_true", help="public rooms only")
    rooms.add_argument("--limit", type=int, help="page size send to the API")
    rooms.add_argument(
        "--all", action="store_true", help="follow pages until the last page"
    )
    rooms.add_argument("--max-pages", type=int, default=100)
    rooms.set_defaults(func=cmd_rooms)

    messages = sub.add_parser("messages", help="list a room's messages")
    messages.add_argument("room")
    messages.add_argument("--limit", type=int, default=30, help="page size")
    messages.add_argument("--pages", type=int, default=1, help="maximum pages")
    messages.set_defaults(func=cmd_messages)

    send = sub.add_parser("send", help="send a chat message over the socket")
    send.add_argument("room")
    send.add_argument("text")
    send.set_defaults(func=cmd_send)

    upload = sub.add_parser("upload", help="upload a file (presign → PUT → finalize)")
    upload.add_argument("path")
    upload.add_argument("--filename", help="filename sent to presign")
    upload.add_argument("--mime", help="MIME type override")
    upload.add_argument("--retries", type=int, default=3)
    upload.add_argument("--quiet", action="store_true", help="no progress output")
    upload.set_defaults(func=cmd_upload)

    download = sub.add_parser("download", help="download a URL or file id")
    download.add_argument("ref", help="http(s) URL or file id")
    download.add_argument("--dest", help="destination path")
    download.set_defaults(func=cmd_download)

    devapi = sub.add_parser("devapi", help="developer API checks")
    devapi.add_argument(
        "what", nargs="?", default="me", choices=["me", "limits", "health"]
    )
    devapi.add_argument("--key", help="vsk_... API key (or VASL_API_KEY)")
    devapi.add_argument(
        "--signed", action="store_true", help="use HMAC signing (level 2+)"
    )
    devapi.add_argument("--host", help="override the API base")
    devapi.set_defaults(func=cmd_devapi)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    enable_utf8_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except VaslError as exc:
        print(f"error: {exc}", file=sys.stderr)
        if exc.code:
            print(f"code: {exc.code}", file=sys.stderr)
        if exc.request_id:
            print(f"request_id: {exc.request_id}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
