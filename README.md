# home-notify-bot

[![CI](https://github.com/tutelarix/home-notify-bot/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/tutelarix/home-notify-bot/actions/workflows/ci.yml)

A personal Telegram bot project for home notifications.

## Current status

The application currently provides:

- Environment configuration validation: a non-empty Telegram token and one or
  more different positive Telegram user IDs. There is no fixed user-count limit.
- English operational logs in the console and rotating JSON Lines files.
- A Ukrainian bot-message catalog with key-based lookup and support for adding
  other language catalogs.
- Unit and CLI integration tests, linting, formatting checks, and type checking.

The CLI validates configuration, writes a log record, and exits. It does not
connect to Telegram or send messages. Translation lookup is available locally;
there are no Telegram conversations at this stage.

## Quick start

Install uv and Python 3.14, then run from the repository root:

```text
uv sync --locked
```

Set `TELEGRAM_BOT_TOKEN` and `ALLOWED_TELEGRAM_USER_IDS`, then run:

```text
uv run python -m app
```

See [Setup and usage](docs/usage.md) for macOS and Windows PowerShell commands,
configuration examples, logs, translation catalogs, and verification commands.

## Layout

- `app/core/`: configuration.
- `app/utils/`: shared utilities, including logging.
- `app/i18n/`: message lookup and translation catalogs.
- `tests/app/`: tests mirroring the application package layout.
- `docs/`: detailed instructions.
- `logs/`: local runtime logs, excluded from Git.

Root files contain project metadata, tool configuration, and contributor rules.
The virtual environment is local to `.venv`; each platform creates its own.
Source code, documentation, and operational text are in English. Bot-facing
messages default to Ukrainian.

## Verification

Run the same checks locally and in CI:

```sh
uv run --locked poe verify
```

## Verification status

Checks have been run on macOS. Windows instructions are available but have not
been tested. Telegram and home equipment have not been tested.
