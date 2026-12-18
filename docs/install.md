# Installation

## From PyPI

```bash
python -m pip install vasl-sdk
```

Optional extras:

| Extra | Adds | Needed for |
|:---|:---|:---|
| `realtime` | `python-socketio[client]` | `Realtime`, `VaslBot` |
| `cli` | `keyring` | Secure CLI token storage |
| `async` | `httpx` | `AsyncSessionClient`, `AsyncDevClient` |
| `dev` | `pytest`, `ruff`, `python-socketio`, `httpx`, `keyring` | Development |

```bash
python -m pip install "vasl-sdk[realtime,cli,async]"
```

Requirements: Python 3.9 or newer. The only mandatory dependency is `requests`.

## From source

```bash
git clone https://github.com/TahaPsycho/vasl-lib.git
cd vasl-lib
python -m pip install -e ".[dev]"
```

## Documentation build

```bash
python -m pip install -r requirements-docs.txt
python -m mkdocs serve
```
