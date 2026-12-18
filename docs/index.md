# vasl-sdk

Python client for [vasl.social](https://vasl.social): the official developer API
(`/api/v1`), the app session API (`/api`), the Socket.IO realtime channel and a
small bot framework.

!!! note
    This project is not official and is not affiliated with the Vasl team.
    `DevClient` targets the documented developer API. `SessionClient` targets
    the internal API used by the web and mobile apps, which has no public
    contract and can change without notice.

## Two API surfaces

| Surface | Class | Auth | Use it for |
|:---|:---|:---|:---|
| Developer API (`/api/v1`) | `DevClient` | `vsk_live_...` key, Bearer or HMAC | Stable tools, data jobs, bots with scopes |
| Session API (`/api`) | `SessionClient` | Session JWT | Chat, music, uploads, personal automation |
| Socket.IO | `Realtime` | Session JWT | Live messages, typing, voice signalling |

## Install

```bash
python -m pip install vasl-sdk              # core
python -m pip install "vasl-sdk[realtime]"  # + Socket.IO
python -m pip install "vasl-sdk[cli]"       # + keyring for the CLI
python -m pip install "vasl-sdk[async]"     # + httpx for async clients
```

## Minimal example

```python
from vasl import SessionClient

client = SessionClient()          # reads VASL_TOKEN
print(client.me()["displayName"])
client.send_message("room_id", "hello from vasl-sdk")
```

## Links

- [Source code](https://github.com/TahaPsycho/vasl-lib)
- [Issues](https://github.com/TahaPsycho/vasl-lib/issues)
- [Changelog](changelog.md)
- [Release checklist](release.md)
