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
`vasl-lib`, account `session`). Without a working keyring it falls back to
`~/.config/vasl/credentials.json` with mode `0600`.

Override paths and tokens:

| Variable | Meaning |
|:---|:---|
| `VASL_TOKEN` | Session JWT (wins over the stored token) |
| `VASL_API_KEY` | Developer API key for `vasl devapi` |
| `VASL_PROFILE` | Profile name to use by default |
| `VASL_CREDENTIALS` | Path of the fallback credentials file |
| `--token` | Session JWT for one command |
| `--profile` | Profile name for one command |

## Multiple accounts

Save each account under a profile name:

```bash
vasl login --user main_bot --password ... --profile main
vasl login --user test_bot --password ... --profile test
vasl profiles list                 # active profile is marked with *
vasl profiles use main             # change the active profile
vasl me --profile test             # use one profile for one command
vasl logout --profile test         # remove one profile
vasl logout                        # remove all saved credentials
```

A credentials file written by an older version with a single token is read as
the `default` profile.

## Machine-readable output

Pass `--json` before or after the subcommand. Every command prints one valid
JSON document to stdout. Progress output and debug text are suppressed.

```bash
vasl --json me
vasl rooms --public --json
vasl messages ROOM_ID --json
vasl search "shajarian" --json
vasl completion bash --json
```

Errors also become JSON when `--json` is set:

```json
{
  "ok": false,
  "error": {
    "type": "ValidationError",
    "message": "...",
    "code": "CAPTCHA_REQUIRED",
    "status": 400
  }
}
```

The exit code is non-zero on failure. Without `--json`, errors go to stderr.

## Shell completion

```bash
# bash
eval "$(vasl completion bash)"
# zsh
eval "$(vasl completion zsh)"
# fish
vasl completion fish | source
```

Add the line to your shell profile (`~/.bashrc`, `~/.zshrc` or
`~/.config/fish/config.fish`) to load it in every session.
