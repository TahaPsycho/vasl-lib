# Migration notes

## From 0.2.x to 0.3.x

### Async methods are native

`AsyncSessionClient` and `AsyncDevClient` now call `httpx.AsyncClient` through
`AsyncTransport`. Before, some methods ran the sync client in a worker thread.
Now every public session method, including `file_source` and
`chat_image_copy`, runs on the event loop without a worker-thread HTTP call.

What you may need to change:

- Do not call blocking `requests` hooks inside async handlers.
- Use `async with AsyncSessionClient(...)` to close the `httpx` client.
- Pass `client=<httpx.AsyncClient>` for custom TLS, proxies or tests.

### Typed responses and realtime events

`vasl.types` now includes typed dictionaries for rooms, messages, games,
polls, stickers, GIFs, chat folders, pinned posts, listening state and realtime
events. Signatures on common session methods use these types instead of
`JsonDict`. Runtime values are still plain `dict` objects, so old code keeps
working. New code can use the types for autocomplete and mypy checks.

New event names in `RealtimeEventName` and `RealtimeEventMap`:
`typing-start`, `typing-stop` and `peer-typing`.

### Streaming uploads

`SessionClient.upload()` and `DevClient.uploads.upload()` stream files from
disk in chunks with a real `Content-Length` header instead of loading the whole
file into memory. `progress(sent, total)` reports bytes as they are uploaded.
Multipart helpers such as avatars and chat attachments still read the image,
because those routes use multipart form bodies.

### Corrected request shapes

- `set_pinned_vasls()` sends `vaslIds` (was `fileIds`).
- `accept_game()` sends the `supports` list required by the server.
- `invite_game()` accepts optional `time_control=`.
- `vote_poll()` and `poll_voters()` use zero-based option indices.
- `listen_along()` takes a numeric user id; the live server currently returns
  state only for the caller's own id.
- `Realtime.typing()` and `AsyncRealtime.typing()` emit `typing-start` without
  waiting for an ACK.

If you mocked raw request bodies in tests, update those assertions.

### Automatic re-login

`SessionClient` and `AsyncSessionClient` accept:

```python
SessionClient(
    token=token,
    auto_relogin=True,
    display_name="my_bot",
    password="secret",
    token_refresh_margin=60.0,
)
```

The default is `False`, so existing behavior does not change. With it enabled,
the client calls `login()` on `401` and before sending a JWT that expires
inside `token_refresh_margin`, then replays the request once. Credentials live
in memory only.

### CLI

- `--json` is accepted before or after the subcommand.
- `--profile NAME` and `vasl profiles list|use|remove NAME` manage several
  accounts. Old single-account credential files still load as `default`.
- `vasl completion bash|zsh|fish` prints a completion script.
- `vasl login` reports the active profile; `--verbose` still prints the raw
  login response.
