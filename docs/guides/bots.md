# Deploying a bot

This guide shows a safe production setup for a long-running `VaslBot` or
`AsyncVaslBot` process.

## 1. Keep secrets out of source code

Read the account token or password from environment variables:

```bash
export VASL_BOT_USER=my_bot
export VASL_BOT_PASSWORD=...
```

Do not commit `.env` files, credentials files or tokens. If you use a saved
session, rotate it with `vasl login` when a teammate leaves the project.

## 2. Pick the right client

| Need | Client |
|:---|:---|
| One-off scripts, sync code | `SessionClient` |
| Async services, `asyncio` | `AsyncSessionClient` |
| Chat bots with commands | `VaslBot` / `AsyncVaslBot` |
| Long-running standalone client | `SessionClient(..., auto_relogin=True)` |

## 3. Enable automatic re-login

Pass the account display name and password when creating a standalone client.
The client logs in again when the JWT expires or the API answers `401`, then
replays the request once:

```python
from vasl import SessionClient

client = SessionClient(
    token=old_token,              # optional; can be None
    auto_relogin=True,
    display_name="my_bot",
    password="my_password",
)
profile = client.me()
```

The async client has the same options:

```python
from vasl import AsyncSessionClient

async with AsyncSessionClient(
    token=None,
    auto_relogin=True,
    display_name="my_bot",
    password="my_password",
) as client:
    profile = await client.me()
```

Credentials stay in memory only. Use `client.set_credentials(name, password)`
after creation if you load them later. One lock makes concurrent requests share
a single login.

## 4. Handle disconnects and errors

- Retry `TransportError` and `ServerError` with backoff.
- Stop or pause on `PermissionDeniedError` and `AuthenticationError` that
  remains after auto re-login.
- Honour `RateLimitError.retry_after` when it is present.
- Close the client and socket in a `finally` block or context manager.

```python
from vasl import Realtime, SessionClient
from vasl.errors import RateLimitError, VaslError

with SessionClient(token=token) as client:
    try:
        rooms = client.my_rooms()
    except RateLimitError as exc:
        print("slow down:", exc)
    except VaslError as exc:
        print("API error:", exc.code, exc)
```

## 5. Run with a process supervisor

Use systemd, Docker or another supervisor to restart the process after a crash.
Do not start two bots with the same account at the same time: they compete for
the socket connection and duplicate command replies.

Example systemd unit:

```ini
[Unit]
Description=Vasl bot
After=network-online.target

[Service]
WorkingDirectory=/opt/vasl-bot
Environment=VASL_BOT_USER=my_bot
EnvironmentFile=/etc/vasl-bot.env
ExecStart=/opt/vasl-bot/.venv/bin/python /opt/vasl-bot/bot.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

## 6. Keep commands small

Register commands with `bot.command("ping", handler)`. Use `admin_only=True`
or `owner_only=True` for moderation commands. Check role helpers instead of
trusting message text, and keep cooldowns for expensive commands.
