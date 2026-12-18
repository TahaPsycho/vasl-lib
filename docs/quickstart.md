# Quick start

## Developer API key

Create a key in the app at **Settings → Account → Developer** or at
[vasl.social/developers](https://vasl.social/developers). The key is shown once.

```python
from vasl import DevClient

api = DevClient()                 # reads VASL_API_KEY
print(api.me())
print(api.health())

for track in api.search.tracks(artist="Shajarian", limit=5):
    print(track.get("name"), track.get("id"))

for item in api.paginate("/vasls", limit=50):
    print(item)
```

Level 2 and higher keys use HMAC signing:

```python
api = DevClient("vsk_live_<keyid>_<secret>", signed=True)
```

## Session token

Copy `vasl_jwt_token` from the browser local storage on `vasl.social`, or log
in with a display name and password:

```python
from vasl import SessionClient

client = SessionClient("eyJhbGciOi...")
print(client.me())

client = SessionClient()
client.login("my_name", "my_password")   # solves the captcha when required
print(client.user_id)
```

## Realtime

```python
from vasl import Realtime

rt = Realtime(token_provider=lambda: client.token)
rt.on("new-message")(lambda message: print(message["content"]))
rt.connect()
rt.subscribe("room_id")
rt.send_message("room_id", "hello")
```

## Bot

```python
from vasl import VaslBot

bot = VaslBot(display_name="my_bot", password="...", rooms="auto")

@bot.command("ping")
def ping(ctx):
    ctx.reply("pong")

bot.run()
```
