# home-notify-bot

[![CI](https://github.com/tutelarix/home-notify-bot/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/tutelarix/home-notify-bot/actions/workflows/ci.yml)

A personal Telegram bot project for home notifications.

## Current status

The application runs a private long-polling Telegram bot:

- `/start` explains available commands. `/status` summarizes configured sources.
- `/power_schedule` shows the detailed YASNO schedule. `/inverter` shows cached Deye measurements and battery time estimates when available, with a **🔋 Батареї** button for individual pack readings.
- `/power_stats` shows Deye energy counters and observed time with and without grid supply for today or yesterday.
- `/cameras` lists online Hikvision cameras and opens their protected live views.
- Deye alerts report when the inverter detects or loses grid frequency, when its
  relay connects or disconnects the home, extended read failures, sustained
  high grid import or battery discharge, and completion of a battery charging cycle.
  Grid transition alerts include the preceding interval when it was continuously observed.
  Disconnection alerts include distinct Deye fault codes read in either confirmation poll.
- The optional [SvitloBot integration](docs/deployment.md#svitlobot-setup) reports
  confirmed Deye GRID state to one channel and sends service-health notices
  only to the private bot recipients.
- Hikvision sends local intrusion, line-crossing, and camera obstruction alerts.
  When the recorder confirms that the view is clear again, the bot updates the
  original obstruction alert. For any camera, it can add three verified
  archive frames as one collage to the original message.
  The optional [remote viewer](docs/deployment.md#hikvision-remote-viewing-test-page)
  protects event recordings and live camera views with a Gmail account allowlist.
- Outbound messages retry transient failures, with at most three attempts and a 30-second budget per recipient. Duplicates remain possible.
- Access requires an allowed sender in their own private chat.
- Private commands from other users notify configured recipients, at most once every five minutes globally.
- Ukrainian messages, English operational logs, and offline behavioral tests.

## Quick start

Install uv and Python 3.14, then run from the repository root:

```text
uv sync --locked
```

Set `TELEGRAM_BOT_TOKEN` and `ALLOWED_TELEGRAM_USER_IDS` as shown in the
[configuration guide](docs/usage.md#configuration). Configure YASNO schedules,
[local Deye measurements](docs/usage.md#local-deye-measurements), or
[Hikvision recorder alerts](docs/usage.md#hikvision-recorder-alerts) as needed, then run:

```text
uv run python -m app
```

For first-time BotFather setup, tokens, recipient IDs, and a manual launch, see
[Telegram bot setup](docs/telegram-setup.md).

See [Setup and usage](docs/usage.md) for macOS and Windows PowerShell commands,
configuration examples, logs, translation catalogs, and verification commands.

For setup from a tagged checkout or source archive, run
`uv run --no-project scripts/deploy.py`. The launcher saves settings and uses
the system credential store for the Telegram token and optional Hikvision
and Cloudflare TURN credentials. Later releases can use the same settings and
YASNO history.
See [Manual deployment](docs/deployment.md).

## Layout

- `app/bot/`: commands, access checks, message delivery, and integration monitors.
- `app/core/`: configuration.
- `app/schedules/`: YASNO acquisition, schedule models, and planning.
- `app/inverter/`: Deye acquisition, data models, and statistics.
- `app/svitlobot/`: Channel API client and grid reporting.
- `app/hikvision/`: local camera event acquisition and archive frame extraction.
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
The user has confirmed that `/start` and `/status` work with Telegram.
The archive decoding test requires FFmpeg in `PATH` and skips when it is absent.
The complete recorder-to-phone flow requires a separate
[manual camera check](docs/usage.md#manual-hikvision-acceptance).

## Outage notifications

The bot monitors YASNO schedules for one address in Kyiv city. It sends planned
outage/restoration reminders, schedule and group changes, tomorrow's schedule,
and explicit emergency/schedule-return messages for the household group.
Notification history is stored separately to preserve deduplication on restart.
See [YASNO setup and behavior](docs/usage.md#yasno-schedules).
