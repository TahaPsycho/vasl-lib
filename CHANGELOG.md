# Changelog

All notable changes to `vasl-lib` are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.3.0] - 2026-12-19

### Added

- **Async SDK** — `AsyncSessionClient`, `AsyncDevClient`, `AsyncRealtime` and `AsyncVaslBot` (install with `pip install "vasl-lib[async]"`). `AsyncTransport` uses `httpx.AsyncClient` with the same retry, pacing, jitter, structured log and auth-replay rules as `Transport`; nearly every `AsyncSessionClient` method (login/register/auth, profile/social, rooms and room admin, chat including multipart media sends, polls, scheduled messages, feed/files/comments/stories, music/playlists, notifications, uploads, pagination) and every `AsyncDevClient` resource namespace (`search`, `vasls`, `music`, `users`, `chat`, `uploads`, `notifications`) run natively on the async transport, including the streaming blob helpers (`file_source`, `chat_image_copy`); no public async method falls back to a worker-thread HTTP call. `AsyncVaslBot` mirrors the sync bot's automatic re-login: `token_refresh_margin=`, `refresh_token()`, an async realtime `token_provider`, and an `on_auth_error` hook (covering both async calls and delegated sync calls) that logs in again and replays the rejected REST request once.
- **Typed payloads** — `vasl.types` with `TypedDict` shapes for users, rooms, messages, files, tracks, vasls, playlists, comments, sessions, notifications, presign/upload/quota/limit responses, realtime events (`RealtimeEventMap`) and socket ACKs (`AckDict`, `SendMessageAckDict`, `MessagesInitAckDict`, `VcJoinAckDict`), plus `JsonDict` for generic endpoints. All public `SessionClient`/`DevClient` methods and native async resources now have explicit, non-`Any` return types. `Realtime.on()`/`AsyncRealtime.on()` type common handlers plus voice moderation and signaling events (`vc:join` → `VcJoinAckDict`; `vc:leave`, `rtc:offer`, `rtc:answer`, `rtc:ice-candidate` → `VoiceEventDict`), and `mypy vasl` runs in CI with `check_untyped_defs = true`.
- **Pagination helpers** — `SessionClient.paginate()`, `iter_rooms()` and `iter_messages()`, mirroring `DevClient.paginate()`.
- **Resilient uploads** — `put_object()` retries transient statuses/network errors from byte zero and accepts a `progress(sent, total)` callback; `SessionClient.upload()` and `DevClient.uploads.upload()` accept `progress=` and `retries=`. Presigned PUT uploads stream in chunks when a progress callback is given. Async uploads (`AsyncSessionClient.upload()` and `AsyncDevClient.uploads.upload()`) read files from disk in chunks inside a worker thread with real `progress(sent, total)` updates, so large files do not block the event loop or load fully into memory; retries restart from byte zero.
- **CLI** — `upload`, `download`, `messages`, `logout` and `profiles` commands, `rooms --all` pagination, clean error messages, `--json` and shell completion, and token storage in the system keyring (`keyring`, service `vasl-lib`) with the existing 0600 file as fallback (`VASL_NO_KEYRING=1` forces the file).
- **Docs and release automation** — MkDocs site with mkdocstrings API reference (`docs/`, `mkdocs.yml`) deployed to GitHub Pages by `docs.yml`; PyPI Trusted Publishing workflow (`publish.yml`) with a tag/version check (`scripts/check_version.py`); new extras `async`, `cli`, `docs`.
- **Async live tests** — opt-in read-only live checks for `AsyncSessionClient` over the real `httpx.AsyncClient` and `AsyncRealtime` over `socketio.AsyncClient` (same `VASL_LIVE_TESTS=1` gate and token variables).
- **Expanded typed payloads** — new `TypedDict` shapes for rooms, messages, games, polls, stickers, GIFs, chat folders, pinned posts, listening state and realtime typing events (`typing-start`, `typing-stop`, `peer-typing`); common session methods now return these types instead of `JsonDict`.
- **Standalone auto re-login** — `auto_relogin=True` with `display_name`/`password`, `set_credentials()` and `refresh_token()` on `SessionClient` and `AsyncSessionClient`, covering both `401` replay and proactive refresh of an expiring JWT.
- **Streaming sync uploads** — `SessionClient.upload()` and `DevClient.uploads.upload()` stream files from disk with `Content-Length` and real progress; large files are no longer loaded into memory.
- **CLI upgrades** — `--json` output for every command (errors included), multi-account profiles (`--profile`, `vasl profiles list|use|remove`) and shell completion (`vasl completion bash|zsh|fish`).
- **Guides and quality** — bot deployment, error handling and migration guides, a new example, expanded read-only live contract tests, coverage reporting and a package build/twine check job in CI.

### Changed

- Version bumped to `0.3.0`; `pyproject.toml` and `vasl.config.__version__` must match (checked in CI on release tags).
- Request shapes fixed from live testing: `set_pinned_vasls` sends `vaslIds`, `accept_game` sends `supports`, `invite_game` accepts `time_control`, poll votes use zero-based indices, and `Realtime.typing`/`AsyncRealtime.typing` emit `typing-start` without waiting for an ACK.

## [0.2.0] - 2026-12-18

### Added

- **Developer API (`DevClient`)** — `uploads.batch` (`POST /uploads/batch`, `upload.batch` grant, up to 50 files per call) and the snake_case upload contract (`mime_type`/`file_size` presign, `storage_key` finalize) with automatic camelCase fallback.
- **Session API (`SessionClient`)** — chat games (chess, xo, rps, connect4, memory), polls, stories, post comments, message forward / delete-for-me / reactions / seen-by, scheduled messages and posts, music queue / resong / charts / daily mixes / playlist collaborators / lyrics, vpoints transfers and top-ups, room media / summary / read-state, song detection, post collaborations, upload limits, notification tabs, leaderboard and room call state.
- **Search** — anchors now include `q` plus `year_from`, `year_to`, `duration_min`/`duration_max`, `bitrate_min`, `has_lyrics`, `language`, `min_plays`, `min_likes`, `min_upvotes`, `sort` and `fields`; `/search/vasls` filters `media`, `has_poll`, `is_revasl`, `min_views` and `min_upvotes`. `next_cursor` is returned only with `sort="newest"`.
- **Emoji helper** — `vasl.emoji("cats_cutecat")` builds `:cats_cutecat:` shortcodes for custom emojis.
- **Bot token refresh** — `VaslBot.refresh_token()` (with `force=True`), `token_refresh_margin=`, a realtime `token_provider` that refreshes an expiring JWT before each connect/reconnect, and an `on_auth_error` hook that logs in again and replays the rejected REST request once. Tokens without an `exp` claim are left alone.
- **HTTP resilience** — `Transport` accepts `min_interval=`, `jitter=`, `log=` and `on_auth_error=`; retries `408`/`429`/`5xx` for idempotent methods, retries `POST` only on `429` (never on `5xx`), honors `Retry-After` as seconds or an HTTP date, closes retried responses and emits structured log records.
- **Live contract tests** — opt-in read-only tests in `tests/live/` (`pytest -m live`), skipped by default, plus an optional `live-contract.yml` workflow that runs with repository secrets or by manual dispatch.
- **CI** — GitHub Actions workflow (`ci.yml`) running the offline tests and ruff on Python 3.9, 3.12 and 3.13.

### Changed

- `SessionClient` is split into a core (identity, auth, URLs, downloads) plus domain mixins under `vasl/_session/`; `from vasl.session import SessionClient` is unchanged.
- The default developer base stays on the working host; the documented `https://vasl.club/api/v1` host had an expired TLS certificate when checked on 2026-11-26. Use `VASL_DEV_BASE` or `base_url=` when the documented host is reachable.
- `uploads.presign`/`finalize` no longer take `legacy=`; the camelCase fallback is automatic and fires only when the server rejects the documented body.
- Bundle-verified request bodies: `unblock_user` is `POST /user/:id/block` with `{"block": false}`, `unreact` sends `DELETE …/reactions` with no body, `answer_story_question` sends `{"text": …}`, `game_move` sends only `{"move": …}`, `accept_game`/`decline_game`/`resign_game` send `{}`, and `schedule_message` sends `{roomId, sendAt, clientId, content}` with an ISO `sendAt`.
- Session endpoint lists in both READMEs name the real paths (`/chat/send-sticker`, `/chat/seen-by/{id}`, `/user/profile/music/browse`).
- Docs: endpoint maps, README examples and the developer API wording were corrected; `emoji()` usage is documented.

### Fixed

- Request builders no longer let caller-supplied fields overwrite required keys (`content`, `roomId`, `name`, `q`, `songId`, `trackId`, `storage_key`); `_ids` accepts `None`, a single id or an iterable; `batch_delete_messages` shares the same helper.
- `me()` and `update_profile()` unwrap the `data` envelope; `user_by_mention()` strips whitespace and ignores non-dict results; `song_detect()` reuses the shared upload reader and MIME detection.
- `VaslBot`: the realtime binding resets on stop (handlers are bound once per connection), stale aliases are dropped when a command is re-registered, the role cache uses the current clock, nested ack containers are unwrapped for message ids, and a missing cooldown or send-gap entry means "no wait".
- `Realtime`: per-room send locks serialize messages in the same room, missing join acks are treated as joined, and `extra` fields cannot override `roomId`/`messageType`/`content`.
- `captcha`: `workers` is coerced safely; malformed challenge payloads and redeem errors raise `CaptchaError`.
- `Transport`: retried responses are closed, and `Retry-After` matching is case-insensitive and accepts HTTP dates.
- `SessionClient._is_api_origin` compares scheme and host; file downloads use the transport HTTP session when available.
- `parse_file_id` and `parse_presign` search nested containers; the CLI removes stale credential temp files and keeps `0600`.

## [0.1.0] - 2026-10-26

### Added

- Initial release: `DevClient` for the official developer API (`/api/v1`) with automatic HMAC signing, `SessionClient` for the app session API (login with the local Cap PoW captcha solver, chat, music, uploads, room moderation), the `Realtime` Socket.IO client, the `VaslBot` framework with commands, cooldowns and admin roles, the `vasl` CLI, five runnable examples and an offline test suite.

[0.3.0]: https://github.com/TahaPsycho/vasl-lib/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/TahaPsycho/vasl-lib/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/TahaPsycho/vasl-lib/releases/tag/v0.1.0
