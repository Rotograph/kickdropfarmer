# Contributing

## Setup and checks

Needs [uv](https://docs.astral.sh/uv/) and Python 3.12 or newer.

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```

The test suite needs a POSIX system (tested on Linux). It uses no network, no real Chromium and no Xvfb.

Two helper scripts:

```sh
uv run python scripts/dev_server.py      # dashboard with fake data, no Kick access needed
uv run python scripts/check_kick_api.py  # checks that Kick's endpoints still match the parsers
```

Change dependencies with `uv add` and `uv remove`, not by editing `pyproject.toml`.

## Test safety

- Keep the autouse `os.killpg` fake in `tests/conftest.py`. A mocked pid converts to 1, and `os.killpg(1, SIGKILL)` signals every process of the user.
- `stop_process` refuses a pid of 1 or lower. Do not loosen that.
- Inject factories (`viewer_factory`, `browser_factory`, `renew`) instead of patching.

## Code rules

- All Kick HTTP and websocket traffic goes through `curl_cffi` with `impersonate="chrome"`.
- Kick fields can be missing: parse tolerantly in `src/kick/models.py`, and update `scripts/check_kick_api.py` when a parser changes.
- Kick constants carry a comment naming their source.
- A file ported from another project starts with a header such as `# Ported from rangermix/TwitchDropsMiner (MIT), <path> at c04eabc.` and the project stays listed in `THIRD_PARTY_NOTICES.md`.
- Never log or commit `session_token`, cookie values or `Authorization` values.

## Dashboard

The dashboard runs under a strict Content-Security-Policy.

- No inline script, inline style or inline event handler. New code goes in a file under `web/static/` loaded with `<script src>`.
- Build DOM with `el(tag, text, attrs)`, never `innerHTML`.
- Pass every link or image from Kick data through `safeUrl()`.
- Mutating `fetch` calls must run on a page that loads `auth.js`, which adds the `X-KDM-Request` header.
