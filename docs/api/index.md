# API reference

The reference is generated from the docstrings in the source code.

| Module | What it provides |
|:---|:---|
| [`SessionClient`](session.md) | Session API client |
| [`DevClient`](devapi.md) | Developer API client |
| [`Realtime`](realtime.md) | Socket.IO client |
| [`VaslBot`](bot.md) | Bot framework |
| [Models and types](models.md) | `UploadResult` and `TypedDict` shapes |
| [Errors](errors.md) | Exception hierarchy |
| [HTTP transport](http.md) | Retries, pacing, auth, structured logs |
| [Utilities](utils.md) | Signing, captcha, emojis, moderation helpers |
| [Async clients](async.md) | `AsyncSessionClient`, `AsyncDevClient`, `AsyncRealtime`, `AsyncVaslBot` |

## Top-level exports

```python
from vasl import (
    SessionClient,
    DevClient,
    Realtime,
    VaslBot,
    AsyncSessionClient,
    AsyncDevClient,
    AsyncRealtime,
    AsyncVaslBot,
)
```
