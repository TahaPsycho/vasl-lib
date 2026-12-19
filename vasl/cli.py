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
    vasl profiles list                # saved accounts / profiles
    vasl completion bash              # shell completion script (bash|zsh|fish)

The token is stored in the system keyring (service ``vasl-sdk``) when
``keyring`` is installed and working; otherwise it falls back to
``~/.config/vasl/credentials.json`` (mode 0600). Pass ``--token`` or set
``VASL_TOKEN`` / ``VASL_API_KEY`` to bypass storage.

Use ``--profile NAME`` (or ``VASL_PROFILE``) to keep several accounts. Every
command accepts ``--json`` for one parseable JSON document on stdout, including
errors (``{"ok": false, "error": {...}}``).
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


def _json_mode(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False))


def _emit(args: argparse.Namespace, payload: Any, text: Optional[str] = None) -> None:
    if _json_mode(args) or text is None:
        _print(payload)
    else:
        print(text)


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
        import keyring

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


def _profiles_of(data: Dict[str, Any]) -> Dict[str, Any]:
    profiles = data.get("profiles")
    return profiles if isinstance(profiles, dict) else {}


def active_profile(data: Optional[Dict[str, Any]] = None) -> str:
    raw = load_credentials() if data is None else data
    profiles = _profiles_of(raw)
    if profiles:
        active = raw.get("active")
        if isinstance(active, str) and active in profiles:
            return active
        for name in profiles:
            return str(name)
    return "default"


def profile_entry(
    data: Dict[str, Any], profile: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    name = profile or active_profile(data)
    profiles = _profiles_of(data)
    if profiles:
        entry = profiles.get(name)
        return entry if isinstance(entry, dict) else None
    if name == "default" and data.get("token"):
        return data
    return None


def _selected_profile(args: argparse.Namespace) -> str:
    return (
        getattr(args, "profile", None)
        or os.environ.get("VASL_PROFILE")
        or active_profile()
    )


def save_profile(profile: str, entry: Dict[str, Any]) -> None:
    data = load_credentials()
    profiles = _profiles_of(data)
    if profile == "default" and not profiles:
        merged = dict(data)
        merged.update(entry)
        save_credentials(merged)
        return
    if not profiles and data.get("token"):
        legacy = {
            k: v
            for k, v in data.items()
            if k in ("token", "user_id", "display_name", "saved_at")
        }
        profiles = {"default": legacy}
    profiles = dict(profiles)
    merged_entry = dict(profiles.get(profile) or {})
    merged_entry.update(entry)
    profiles[profile] = merged_entry
    root = {k: v for k, v in data.items() if k not in ("token", "user_id")}
    root["profiles"] = profiles
    root["active"] = profile
    save_credentials(root)


def remove_profile(profile: str) -> bool:
    data = load_credentials()
    profiles = _profiles_of(data)
    if not profiles:
        if profile != "default":
            return False
        _delete_keyring()
        try:
            CREDENTIALS_PATH.unlink()
        except OSError:
            pass
        return True
    if profile not in profiles:
        return False
    updated = dict(profiles)
    updated.pop(profile, None)
    root = {k: v for k, v in data.items() if k not in ("profiles", "active")}
    if updated:
        root["profiles"] = updated
        if data.get("active") == profile or data.get("active") not in updated:
            root["active"] = next(iter(updated))
    if not updated:
        root.pop("profiles", None)
        root.pop("active", None)
    save_credentials(root)
    return True


def resolve_token(args: argparse.Namespace) -> Optional[str]:
    explicit = getattr(args, "token", None)
    if explicit:
        return explicit
    env_token = os.environ.get("VASL_TOKEN")
    if env_token:
        return env_token
    name = getattr(args, "profile", None) or os.environ.get("VASL_PROFILE")
    data = load_credentials()
    entry = profile_entry(data, name)
    if isinstance(entry, dict):
        token = entry.get("token")
        return str(token) if token else None
    return None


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
    profile = getattr(args, "profile", None) or os.environ.get("VASL_PROFILE")
    if not profile:
        raw = load_credentials()
        profiles = _profiles_of(raw)
        profile = "default"
        if profiles:
            active = raw.get("active")
            if isinstance(active, str) and active in profiles:
                profile = active
    data = payload.get("data") if isinstance(payload, dict) else None
    inner = data if isinstance(data, dict) else {}
    user_raw = inner.get("user") or (
        payload.get("user") if isinstance(payload, dict) else None
    )
    user = user_raw if isinstance(user_raw, dict) else {}
    user_id = (
        client.user_id
        or (payload.get("userId") if isinstance(payload, dict) else None)
        or inner.get("userId")
        or user.get("userId")
        or user.get("id")
    )
    entry = {
        "token": client.token,
        "user_id": str(user_id) if user_id else None,
        "display_name": args.user,
    }
    save_profile(profile, entry)
    if _json_mode(args):
        result: Dict[str, Any] = {
            "ok": True,
            "profile": profile,
            "user": args.user,
            "user_id": entry["user_id"],
            "saved": True,
        }
        if args.verbose:
            result["session"] = payload
        _print(result)
    else:
        print(f"[+] logged in as {args.user} (profile: {profile})")
        print(f"    token saved to {CREDENTIALS_PATH}")
        if args.verbose:
            _print(payload)
    return 0


def cmd_logout(args: argparse.Namespace) -> int:
    profile = getattr(args, "profile", None) or os.environ.get("VASL_PROFILE")
    if profile:
        removed = remove_profile(profile)
        if not removed and _profiles_of(load_credentials()):
            _emit(
                args,
                {"ok": True, "profile": profile, "removed": False},
                f"profile not found: {profile}",
            )
            return 0
        out = {"ok": True, "profile": profile, "removed": True}
    else:
        _delete_keyring()
        try:
            CREDENTIALS_PATH.unlink()
        except OSError:
            pass
        out = {"ok": True, "removed": True, "all": True}
    _emit(args, out, "[+] saved credentials removed")
    return 0


def cmd_profiles(args: argparse.Namespace) -> int:
    action = args.action or "list"
    if action == "list":
        data = load_credentials()
        profiles = _profiles_of(data)
        if profiles:
            active = active_profile(data)
            items: List[Dict[str, Any]] = []
            for name, entry in profiles.items():
                entry = entry if isinstance(entry, dict) else {}
                items.append(
                    {
                        "name": name,
                        "active": name == active,
                        "user_id": entry.get("user_id"),
                        "display_name": entry.get("display_name"),
                    }
                )
        elif data.get("token"):
            items = [
                {
                    "name": "default",
                    "active": True,
                    "user_id": data.get("user_id"),
                    "display_name": data.get("display_name"),
                }
            ]
        else:
            items = []
        if _json_mode(args):
            _print(
                {"profiles": items, "active": active_profile(data), "count": len(items)}
            )
        else:
            for item in items:
                mark = "*" if item["active"] else " "
                who = item.get("display_name") or item.get("user_id") or ""
                print(f"{mark} {item['name']}\t{who}")
            if not items:
                print("no saved profiles")
        return 0
    name = args.name
    if not name:
        raise ValueError(f"profiles {action} needs a profile name")
    if action == "use":
        data = load_credentials()
        profiles = _profiles_of(data)
        if profiles:
            if name not in profiles:
                raise ValueError(f"unknown profile: {name}")
            root = dict(data)
            root["active"] = name
            save_credentials(root)
        elif name != "default" or not data.get("token"):
            raise ValueError(f"unknown profile: {name}")
        _emit(
            args,
            {"ok": True, "active": name},
            f"[+] active profile: {name}",
        )
        return 0
    if action == "remove":
        if not remove_profile(name):
            raise ValueError(f"unknown profile: {name}")
        _emit(args, {"ok": True, "removed": name}, f"[+] removed profile: {name}")
        return 0
    raise ValueError(f"unknown profiles action: {action}")


def cmd_me(args: argparse.Namespace) -> int:
    _print(_client(args).me())
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    results = _client(args).music_search(args.query, limit=args.limit)
    if _json_mode(args):
        _print({"query": args.query, "count": len(results), "results": results})
        return 0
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
    if _json_mode(args):
        _print({"rooms": rooms, "count": len(rooms), "public": bool(args.public)})
        return 0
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
    if _json_mode(args):
        _print({"room": args.room, "messages": messages, "count": len(messages)})
        return 0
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
    socket = Realtime(
        client.token or "",
        send_gap=0,
        logger=(lambda *a, **k: None) if _json_mode(args) else print,
    )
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
    quiet = bool(args.quiet or _json_mode(args))

    def progress(sent: int, total: int) -> None:
        if quiet:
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
    if _json_mode(args):
        _print({"ok": True, "ref": args.ref, "url": url, "path": path})
    else:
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


# -- shell completion ------------------------------------------------------


def completion_script(shell: str, parser: argparse.ArgumentParser) -> str:
    sub_actions = [
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    ]
    choices: Dict[str, Any] = sub_actions[0].choices if sub_actions else {}
    commands = sorted(choices)
    options_by_command: Dict[str, List[str]] = {}
    for name, sub in choices.items():
        opts = ["--help"]
        for action in sub._actions:
            opts.extend(action.option_strings)
        if name != "completion" and name != "profiles":
            opts.extend(["--json", "--profile"])
        options_by_command[name] = sorted(set(opts))
    global_opts = sorted(
        {opt for action in parser._actions for opt in action.option_strings}
    )
    if shell == "bash":
        lines = [
            "_vasl_completions() {",
            '    local cur="${COMP_WORDS[COMP_CWORD]}"',
            '    local prev="${COMP_WORDS[COMP_CWORD-1]}"',
            '    local commands="%s"' % " ".join(commands),
            "    if [[ ${COMP_CWORD} -eq 1 ]]; then",
            '        COMPREPLY=( $(compgen -W "$commands %s" -- "$cur") )'
            % " ".join(global_opts),
            "        return 0",
            "    fi",
            '    case "${COMP_WORDS[1]}" in',
        ]
        for name in commands:
            lines.append(
                '        %s) COMPREPLY=( $(compgen -W "%s" -- "$cur") ) ;;'
                % (name, " ".join(options_by_command[name]))
            )
        lines.extend(
            [
                "        *) COMPREPLY=() ;;",
                "    esac",
                "}",
                "complete -F _vasl_completions vasl",
                "",
            ]
        )
        return "\n".join(lines)
    if shell == "zsh":
        lines = [
            "#compdef vasl",
            "_vasl() {",
            "    local -a commands",
            "    commands=(",
        ]
        for name in commands:
            lines.append(f"        '{name}:vasl {name} command'")
        lines.extend(
            [
                "    )",
                "    if (( CURRENT == 2 )); then",
                "        _describe 'command' commands",
                "        return",
                "    fi",
                "    case $words[2] in",
            ]
        )
        for name in commands:
            opts = options_by_command[name]
            lines.append(
                "        %s) _arguments %s ;;"
                % (name, " ".join(f"'{opt}'" for opt in opts))
            )
        lines.extend(["    esac", "}", '_vasl "$@"', ""])
        return "\n".join(lines)
    if shell == "fish":
        lines = [
            "complete -c vasl -f",
            "complete -c vasl -n '__fish_use_subcommand' -a '%s'" % " ".join(commands),
        ]
        for name in commands:
            lines.append(
                "complete -c vasl -n '__fish_seen_subcommand_from %s' -a '%s'"
                % (name, " ".join(options_by_command[name]))
            )
        lines.append("")
        return "\n".join(lines)
    raise ValueError(f"unsupported shell: {shell}")


def cmd_completion(args: argparse.Namespace) -> int:
    script = completion_script(args.shell, build_parser())
    if _json_mode(args):
        _print({"shell": args.shell, "script": script})
    else:
        sys.stdout.write(script)
    return 0


# -- parser ----------------------------------------------------------------


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print one parseable JSON document (errors too)",
    )
    parser.add_argument(
        "--profile",
        default=argparse.SUPPRESS,
        help="credential profile to use (default: active profile)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vasl", description="Vasl (vasl.social) SDK command line"
    )
    parser.add_argument("--token", help="session JWT (defaults to saved token)")
    parser.add_argument(
        "--json",
        action="store_true",
        help="print one parseable JSON document (errors too)",
    )
    parser.add_argument(
        "--profile",
        help="credential profile to use (default: active profile)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    login = sub.add_parser("login", help="log in and save a session token")
    _add_common(login)
    login.add_argument("--user", required=True, help="display name")
    login.add_argument("--password", help="password (prompted when omitted)")
    login.add_argument("--verbose", action="store_true")
    login.set_defaults(func=cmd_login)

    logout = sub.add_parser("logout", help="remove saved credentials")
    _add_common(logout)
    logout.set_defaults(func=cmd_logout)

    profiles = sub.add_parser("profiles", help="manage saved account profiles")
    _add_common(profiles)
    profiles.add_argument(
        "action",
        nargs="?",
        default="list",
        choices=["list", "use", "remove"],
        help="list (default), use or remove a profile",
    )
    profiles.add_argument("name", nargs="?", help="profile name for use/remove")
    profiles.set_defaults(func=cmd_profiles)

    me = sub.add_parser("me", help="show the current profile")
    _add_common(me)
    me.set_defaults(func=cmd_me)

    search = sub.add_parser("search", help="search the music store")
    _add_common(search)
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=8)
    search.set_defaults(func=cmd_search)

    rooms = sub.add_parser("rooms", help="list chat rooms")
    _add_common(rooms)
    rooms.add_argument("--public", action="store_true", help="public rooms only")
    rooms.add_argument("--limit", type=int, help="page size send to the API")
    rooms.add_argument(
        "--all", action="store_true", help="follow pages until the last page"
    )
    rooms.add_argument("--max-pages", type=int, default=100)
    rooms.set_defaults(func=cmd_rooms)

    messages = sub.add_parser("messages", help="list a room's messages")
    _add_common(messages)
    messages.add_argument("room")
    messages.add_argument("--limit", type=int, default=30, help="page size")
    messages.add_argument("--pages", type=int, default=1, help="maximum pages")
    messages.set_defaults(func=cmd_messages)

    send = sub.add_parser("send", help="send a chat message over the socket")
    _add_common(send)
    send.add_argument("room")
    send.add_argument("text")
    send.set_defaults(func=cmd_send)

    upload = sub.add_parser("upload", help="upload a file (presign → PUT → finalize)")
    _add_common(upload)
    upload.add_argument("path")
    upload.add_argument("--filename", help="filename sent to presign")
    upload.add_argument("--mime", help="MIME type override")
    upload.add_argument("--retries", type=int, default=3)
    upload.add_argument("--quiet", action="store_true", help="no progress output")
    upload.set_defaults(func=cmd_upload)

    download = sub.add_parser("download", help="download a URL or file id")
    _add_common(download)
    download.add_argument("ref", help="http(s) URL or file id")
    download.add_argument("--dest", help="destination path")
    download.set_defaults(func=cmd_download)

    devapi = sub.add_parser("devapi", help="developer API checks")
    _add_common(devapi)
    devapi.add_argument(
        "what", nargs="?", default="me", choices=["me", "limits", "health"]
    )
    devapi.add_argument("--key", help="vsk_... API key (or VASL_API_KEY)")
    devapi.add_argument(
        "--signed", action="store_true", help="use HMAC signing (level 2+)"
    )
    devapi.add_argument("--host", help="override the API base")
    devapi.set_defaults(func=cmd_devapi)

    completion = sub.add_parser(
        "completion", help="print shell completion script (bash|zsh|fish)"
    )
    _add_common(completion)
    completion.add_argument("shell", choices=["bash", "zsh", "fish"])
    completion.set_defaults(func=cmd_completion)

    return parser


def _error_payload(exc: BaseException) -> Dict[str, Any]:
    detail: Dict[str, Any] = {
        "type": type(exc).__name__,
        "message": str(exc),
    }
    for attr, key in (
        ("code", "code"),
        ("request_id", "request_id"),
        ("status_code", "status"),
    ):
        value = getattr(exc, attr, None)
        if value is not None:
            detail[key] = value
    return detail


def main(argv: Optional[List[str]] = None) -> int:
    enable_utf8_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except SystemExit as exc:
        if _json_mode(args) and exc.code not in (0, None):
            _print(
                {"ok": False, "error": {"type": "SystemExit", "message": str(exc.code)}}
            )
            return int(exc.code) if isinstance(exc.code, int) else 1
        raise
    except VaslError as exc:
        if _json_mode(args):
            _print({"ok": False, "error": _error_payload(exc)})
        else:
            print(f"error: {exc}", file=sys.stderr)
            if exc.code:
                print(f"code: {exc.code}", file=sys.stderr)
            if exc.request_id:
                print(f"request_id: {exc.request_id}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        if _json_mode(args):
            _print({"ok": False, "error": _error_payload(exc)})
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
