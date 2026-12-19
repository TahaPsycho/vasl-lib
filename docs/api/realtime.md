# Realtime

`on()` overloads type common chat and moderation events plus voice signaling:
`vc:join` receives `VcJoinAckDict`; `vc:leave`, `rtc:offer`, `rtc:answer` and
`rtc:ice-candidate` receive `VoiceEventDict`. The same overloads exist on
`AsyncRealtime`. `RealtimeEventMap` in `vasl.types` lists every typed event.

::: vasl.realtime.Realtime
