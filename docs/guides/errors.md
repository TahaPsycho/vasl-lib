# Error handling

Every API error inherits from `vasl.errors.VaslError`. Catch a specific class
when the recovery action is different, and catch `VaslError` at the top level of
a job.

## Exception map

| Exception | Typical cause | What to do |
|:---|:---|:---|
| `TransportError` | DNS, timeout, connection reset | Retry with backoff |
| `AuthenticationError` | Missing, expired or revoked token | Re-login, refresh token |
| `SessionExpiredError` | Session JWT expired or revoked | Re-login |
| `ValidationError` | Bad body, missing field, bad option index | Fix the request |
| `PermissionDeniedError` | Ban, role check, private room | Stop retrying |
| `NotFoundError` | Unknown message, room, user or file | Check the id |
| `ConflictError` | Already member, duplicate action | Treat as success if idempotent |
| `RateLimitError` | Too many requests or login attempts | Wait `retry_after` |
| `ServerError` | API 5xx or maintenance | Retry later, keep idempotency |
| `UploadTooLargeError` | File above the upload limit | Shrink or split the file |
| `CaptchaError` | Cap challenge could not be solved | Retry login later |
| `RealtimeUnavailableError` | `python-socketio` is not installed | Install the `realtime` extra |

## Useful fields

All HTTP errors expose:

- `status_code`: HTTP status, when available.
- `code`: API error code such as `CAPTCHA_REQUIRED` or `POLL_BAD_OPTIONS`.
- `message`: human-readable text from the API.
- `request_id`: correlation id from response headers, when present.
- `payload`: decoded response body, when available.

```python
from vasl.errors import RateLimitError, ValidationError, VaslError

try:
    client.vote_poll(message_id, [0])
except ValidationError as exc:
    print("bad vote:", exc.code, exc)
except RateLimitError as exc:
    print("retry after:", getattr(exc, "retry_after", None))
except VaslError as exc:
    print("failed:", type(exc).__name__, exc.code, exc.request_id)
```

## Retries

`Transport` retries safe requests (`GET`, `HEAD`, `OPTIONS`, `PUT`, `DELETE`) on
network errors and `408`, `429`, `500`, `502`, `503` and `504`. `POST` is only
replayed on `429`, because a server crash after processing could duplicate a
message or a ban. Pass `retries=` to change the limit or `retries=0` for a
single attempt.

Uploads to storage retry from byte zero. The finalize call is throttled by the
server; a `429` there means the object reached storage but no file record was
created, so wait before uploading again.

## Auth recovery

- `VaslBot` and `AsyncVaslBot` refresh tokens when credentials are provided.
- `SessionClient(auto_relogin=True, display_name=..., password=...)` and
  `AsyncSessionClient(...)` re-login on `401` and before an expiring JWT is
  sent.
- Without auto re-login, catch `AuthenticationError` and call `login()` or
  `set_token()` yourself.

## CLI errors

Without `--json`, errors go to stderr and the process exits with code `1`.
With `--json`, stdout contains one JSON document:

```json
{
  "ok": false,
  "error": {
    "type": "ValidationError",
    "message": "...",
    "code": "CAPTCHA_REQUIRED",
    "request_id": "...",
    "status": 400
  }
}
```
