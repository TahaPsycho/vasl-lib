# Command line

The package installs the `vasl` command. `python -m vasl` does the same.

```bash
vasl login --user NAME             # solve captcha and save the session token
vasl me                            # profile of the saved session
vasl rooms                         # your chat rooms
vasl rooms --public --limit 20     # public rooms
vasl messages ROOM_ID --limit 30   # recent messages of a room
vasl send ROOM_ID "hello"          # send a message over the socket
vasl upload ./song.mp3             # presign, PUT and finalize a file
vasl download URL --dest out.mp3   # download a URL or file id
vasl search "Mohammad Reza Shajarian"
vasl devapi health                 # needs a vsk_ key or VASL_API_KEY
```

## Credentials

`vasl login` stores the token in the system keyring when
[`keyring`](https://pypi.org/project/keyring/) is installed (service
`vasl-sdk`, account `session`). Without a working keyring it falls back to
`~/.config/vasl/credentials.json` with mode `0600`.

Override paths and tokens:

| Variable | Meaning |
|:---|:---|
| `VASL_TOKEN` | Session JWT (wins over the stored token) |
| `VASL_API_KEY` | Developer API key for `vasl devapi` |
| `VASL_CREDENTIALS` | Path of the fallback credentials file |
| `--token` | Session JWT for one command |
