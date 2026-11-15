# Setup and usage

## Install

Requirements: uv and Python 3.14. Run commands from the repository root.
The project uses a local `.venv` and the versions recorded in `uv.lock`.
Do not set `UV_PROJECT_ENVIRONMENT` to an external path or copy the macOS
virtual environment to Windows. Each system needs its own `.venv`.

macOS, zsh/bash:

```sh
unset UV_PROJECT_ENVIRONMENT
uv sync --locked
```

Windows PowerShell (not yet tested):

```powershell
Remove-Item Env:UV_PROJECT_ENVIRONMENT -ErrorAction SilentlyContinue
uv sync --locked
```

These environment changes affect the current shell only. uv may download Python
3.14 if it cannot find a compatible local installation. Installing dependencies
may use the network; the application and tests do not make network requests.

## Configuration

- `TELEGRAM_BOT_TOKEN`: required, non-empty; whitespace-only values are invalid.
  The token is not verified against Telegram.
- `ALLOWED_TELEGRAM_USER_IDS`: one or more different positive decimal integers,
  separated by commas. Spaces around IDs are allowed. Empty entries and
  duplicate IDs are invalid; there is no fixed user-count limit.

`.env.example` contains fictional examples only. The application does not
automatically load `.env`. Never put real credentials or user IDs in Git.

macOS, zsh/bash (fictional values):

```sh
export TELEGRAM_BOT_TOKEN='EXAMPLE_NOT_A_REAL_TOKEN'
export ALLOWED_TELEGRAM_USER_IDS='111111111,222222222'
uv run python -m app
```

Windows PowerShell (fictional values; not yet tested):

```powershell
$env:TELEGRAM_BOT_TOKEN = 'EXAMPLE_NOT_A_REAL_TOKEN'
$env:ALLOWED_TELEGRAM_USER_IDS = '111111111,222222222'
uv run python -m app
```

Success produces `INFO: Configuration verified.` on stdout and exit code 0.
Invalid configuration produces an English error on stderr and exit code 1.
This checks configuration only; it does not start a Telegram bot.

## Operational logs

Logging setup lives in `app/utils/logging.py`, with its tests in
`tests/app/utils/test_logging.py`.

The standard Python `logging` module writes INFO records to stdout and
WARNING/ERROR records to stderr. All operational messages are in English.
The application logger is `home_notify_bot`; third-party loggers are not enabled.

Each run appends to `logs/home-notify-bot.jsonl`, relative to the working directory.
Run from the repository root to keep logs in the intended location. The directory
is created automatically. Tests use temporary directories instead.

Each UTF-8 line is a JSON object containing:

- `timestamp`: ISO 8601 timestamp in UTC.
- `level`: logging level, such as `INFO` or `ERROR`.
- `logger`: logger name.
- `message`: English operational message.

The file rotates at approximately 5 MiB and retains up to three backups:
`.jsonl.1`, `.jsonl.2`, and `.jsonl.3`. This setup is for a single application
process. The entire root `logs/` directory is excluded from Git.

Tokens, raw configuration values, and full configuration objects must not be
logged. Current diagnostics include only a parameter name and a safe explanation.
The logger does not automatically sanitize arbitrary messages: callers must keep
secrets out of messages. If file logging cannot be initialized, the CLI reports
`ERROR: Unable to initialize file logging.` and exits with code 1.

## Bot message languages

Service diagnostics and bot-facing text are separate. The current CLI uses
English operational logs. The Ukrainian catalog is prepared for bot-facing
messages; Telegram delivery is not implemented.

```python
from app.i18n.messages import translate

message = translate("configuration.valid")  # Ukrainian by default.
```

Catalogs live in `app/i18n/locales/`. Each JSON file maps stable
English message keys to translated text. To add a language, add a catalog such
as `en.json` with the same keys, and pass `locale="en"` to `translate`.
No message lookup code changes are needed. There is no per-user language
setting at this stage.

Unknown locales and missing translated keys fall back to Ukrainian. Unknown
keys in the Ukrainian catalog raise `KeyError`; invalid catalogs are reported
as errors instead of silently hiding translation problems. Locale identifiers
accept two or three lowercase letters and optional hyphen-separated subtags.

## Verification

Run from the repository root on macOS or Windows PowerShell:

```text
uv sync --locked
uv run --locked poe verify
uv run python -c "import sys; print(sys.prefix)"
git check-ignore .venv/pyvenv.cfg
```

For individual checks, use `uv run --locked poe lint`, `poe format-check`,
`poe types`, `poe test`, or `poe build`, always with the `uv run --locked` prefix.
Targets live in `[tool.poe.tasks]` in `pyproject.toml`; `verify` runs them in order
and stops at the first failure. Poe is installed with the development dependencies.

`sys.prefix` must point to this checkout's `.venv`. The ignore check should print
`.venv/pyvenv.cfg`. `.env.example` must remain eligible for Git tracking.

Tests mirror `app/` under `tests/app/`. Each filename
is prefixed with `test_`: for example, `core/config.py` has `core/test_config.py`,
and `__main__.py` has `test___main__.py`.

Tests exercise the main public behavior of configuration, translation lookup,
console/file logging, and rotation, with representative error cases. CLI tests
check success, invalid configuration, and secret-free output/logs through the
module entry point. Private helpers are not called or patched. All data is
fictional, logs use temporary directories, and no real credentials, Telegram
clients, or network calls are used.

## Platform status

Checks have been run on macOS with Python 3.14. Windows PowerShell instructions
have not been tested on Windows. Telegram and home equipment remain untested.

## References

Official API references checked on 2026-11-14:

- [Python logging handlers](https://docs.python.org/3.14/library/logging.handlers.html)
- [Python package resources](https://docs.python.org/3.14/library/importlib.resources.html)
- [uv build backend](https://docs.astral.sh/uv/concepts/build-backend/)
