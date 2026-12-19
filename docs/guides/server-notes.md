# Server behavior notes

These notes record behavior seen on the live `vasl.social` server during SDK
testing (2026-12-19). They are not SDK bugs. They describe what the server
returns today, so future tests do not misread these answers as broken SDK
methods or bad test setup. The server can change at any time; update this file
when a live check shows a different answer.

## `listen_along` only returns the caller's own state

`SessionClient.listen_along(user_id)` and the async method call
`GET /music/listen-along/:userId`.

- A numeric user id of the **logged-in account** returns the listening state
  JSON (empty queue when nothing is playing).
- Another user's numeric id answers `404 User not found`.
- The same `404` happens for another user even when:
  - that user published a state with `listening_status(...)`,
  - the caller follows (`toggle_vasler`) that user,
  - a Mongo `_id` or display name is used instead of the numeric id.

So only the caller's id is useful on the live server today. The SDK keeps the
`user_id` path parameter because that is the route shape.

## `poll_states` returns an empty map

`SessionClient.poll_states(message_ids)` posts `{"messageIds": [...]}` to
`POST /chat/polls/state`.

- For a valid poll message id the live server answers `{"polls": {}}`, even
  after votes exist.
- `vote_poll`, `retract_poll_vote`, `close_poll` and `poll_voters` work and
  return the updated poll block or voter list.
- Vote values use **zero-based option indices** (`[0]`, `[1]`); text labels
  fail with `400 POLL_BAD_OPTIONS`.

Read poll state from the message object (`message["poll"]`) or the vote
response until the server populates `polls`.

## Routes that answer 404

These SDK methods call routes that the live server currently answers with
`404` (JSON "route not found" style body):

| SDK method | Route | Live answer |
|:---|:---|:---|
| `music_rec_shelves()` | `GET /music-rec/shelves` | `404` |
| `vpoints_top_buyers(...)` | `GET /vpoints/top-buyers` | `404` |
| `notification_settings()` | `GET /chat/notifications/settings` | `404` |

The web app catches errors on the music recommendation shelf path and shows an
empty section. Callers of these methods should catch `NotFoundError` /
`VaslError` or use the working alternatives (`discover_shelves()`,
`leaderboard()`, notification list endpoints).

## Registration is sometimes closed

`register()` can answer:

```text
503 ServerError: در حال حاضر امکان ثبت‌نام وجود ندارد. لطفاً کمی بعد دوباره تلاش کنید.
```

This happened after several successful registrations in one session. It is a
temporary server-side signup limit or maintenance window, not a captcha or SDK
failure. Wait and retry later; do not loop on `register()`.

## Login rate limit and captcha

- Repeated failed or successful login attempts can trigger
  `429 RateLimitError` with a 15-minute wait. Plan account tests so they do not
  create many sessions in a row; a password change does not reset this limit.
- `login(..., solve_captcha=False)` answers `400 CAPTCHA_REQUIRED` when the
  server asks for a Cap challenge. With the default `solve_captcha=True` the
  SDK solves the challenge locally and retries once.
- `change_password(..., sign_out_others=True)` returns `{"message": ...,
  "revoked": 0, "keptOlder": ...}`; it does not itself trigger the login rate
  limit, but the next `login()` can hit the 15-minute limit.

## Other live-server quirks worth knowing

- **Game invites in a public/group room**: `decline_game()` answers
  `403 این دعوت برای همه است`; anyone in the room may accept, so there is no
  single opponent to decline. The challenger also cannot decline; delete the
  invite message instead.
- **Sticker URL validation**: `save_sticker_url(url)` answers
  `400 آدرس استیکر نامعتبر است` for arbitrary PNG URLs. Sticker search and
  `send_sticker` still work with real sticker URLs from the catalog.
- **GIF search**: `search_gifs()` can answer `503 GIF_UNAVAILABLE` when the
  external GIF provider is down. This is not an SDK error.
- **GIF upload**: `upload_gif()` rejects a minimal 1x1 GIF with a conversion
  error; use a normal animated GIF.
- **Upload finalize throttle**: media finalization is roughly one call per
  three minutes per account. A `429` on finalize means the object reached
  storage but no file record was created.
- **Game turn order**: after accepting a chess invite, the opponent moves
  white and `game()["game"]["state"]["white"]` is `"b"`.
- **Typing events**: the SDK emits `typing-start`. The live tests did not
  receive a `typing` or `peer-typing` event from the server, so delivery of
  incoming typing events is unverified.

## Live verification snapshot

The same testing pass verified the SDK fixes for:
`set_pinned_vasls` (`vaslIds` key), `accept_game` (`supports` list),
`invite_game(time_control=...)`, zero-based poll votes, `Realtime.typing`
(`typing-start` with no ACK), sync/async auth flows, streaming upload/download,
`resong` with a real `fileId`, and `reorder_chat_tabs`.
