# home-notify-bot

[![CI](https://github.com/tutelarix/home-notify-bot/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/tutelarix/home-notify-bot/actions/workflows/ci.yml)

A personal Telegram bot project for home notifications.

## Current status

The application runs a private long-polling Telegram bot:

- `/start` explains available commands; `/status` reports application capabilities.
- `/test` sends a notification per configured recipient and reports API-confirmed and unconfirmed counts.
- Outbound messages retry transient failures, with at most three attempts and a 30-second budget per recipient. Duplicates remain possible.
- Access requires an allowed sender in their own private chat.
- Private commands from other users notify configured recipients, at most once every five minutes globally.
- Ukrainian messages, English operational logs, and offline behavioral tests.

## Quick start

Install uv and Python 3.14, then run from the repository root:

```text
uv sync --locked
```

Set `TELEGRAM_BOT_TOKEN`, `ALLOWED_TELEGRAM_USER_IDS`, `YASNO_STREET`,
`YASNO_HOUSE` and `NOTIFICATION_HISTORY_PATH` as shown in the
[configuration guide](docs/usage.md#configuration), then run:

```text
uv run python -m app
```

For first-time BotFather setup, tokens, recipient IDs, and a manual launch, see
[Telegram bot setup](docs/telegram-setup.md).

See [Setup and usage](docs/usage.md) for macOS and Windows PowerShell commands,
configuration examples, logs, translation catalogs, and verification commands.

For setup from a tagged checkout or source archive and manual version updates, see
[Manual deployment](docs/deployment.md).

## Layout

- `app/bot/`: commands, access checks, and bounded message delivery.
- `app/core/`: configuration.
- `app/schedules/`: YASNO acquisition, schedule decisions, history and monitoring.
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

Automated checks run locally on macOS and in CI on Ubuntu and Windows.
The user has confirmed that `/start`, `/status`, and `/test` work with Telegram.

## Outage notifications

The bot monitors YASNO schedules for one address in Kyiv city. It sends planned
outage/restoration reminders, schedule and group changes, tomorrow's schedule,
and explicit emergency/schedule-return messages for the household group.
Notification history is stored separately to preserve deduplication on restart.
See [YASNO setup and behavior](docs/usage.md#yasno-schedules).
