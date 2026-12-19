# Async clients

Async wrappers for high-traffic bots and web services. Install with
`pip install "vasl-sdk[async]"`.

```python
import asyncio
from vasl import AsyncSessionClient

async def main():
    async with AsyncSessionClient() as client:
        me = await client.me()
        async for message in client.iter_messages("room_id", limit=50):
            print(message["_id"])

asyncio.run(main())
```

Common `AsyncSessionClient` methods (profile/social, rooms and roles, chat,
feed/files, music, notifications, uploads) and all `AsyncDevClient` resource
namespaces (`search`, `vasls`, `music`, `users`, `chat`, `uploads`,
`notifications`) call `AsyncTransport` directly on `httpx.AsyncClient`; rare
unported `AsyncSessionClient` methods remain available as coroutines that run
the sync implementation in a worker thread.

`AsyncRealtime` and `AsyncVaslBot` use `socketio.AsyncClient`. With
`display_name` and `password`, `AsyncVaslBot` refreshes an expiring JWT before
each realtime connect/reconnect (`token_provider`, `token_refresh_margin=60`)
and after a `401` logs in again and replays the rejected REST request once
(`refresh_token()`).

`AsyncSessionClient.upload()` and `AsyncDevClient.uploads.upload()` stream files
from disk in chunks inside a worker thread and call
`progress(sent, total)` for each chunk, so large uploads keep the event loop
free.

::: vasl.async_api.AsyncSessionClient

::: vasl.async_api.AsyncDevClient

::: vasl.async_realtime.AsyncRealtime

::: vasl.async_bot.AsyncVaslBot
