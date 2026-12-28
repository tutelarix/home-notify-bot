# home-notify-bot

[![CI](https://github.com/tutelarix/home-notify-bot/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/tutelarix/home-notify-bot/actions/workflows/ci.yml)

A private Telegram bot for household power and camera notifications. It runs
on macOS, Linux, and Windows using Telegram long polling. Messages default to
Ukrainian and operational logs are in English.

## Integrations

- [**YASNO**](docs/usage.md#yasno-schedules) shows outage schedules for one
  address in Kyiv. It sends reminders before and at scheduled transitions,
  reports schedule or group changes, and announces tomorrow's schedule,
  emergency outages, and returns to the schedule when published. Notification
  history is stored in SQLite to avoid repeats after a restart.
- [**Deye**](docs/usage.md#local-deye-measurements) reads a local inverter over
  Modbus TCP. It reports external grid availability and the inverter relay's
  connection of the home to that grid as separate states. Alerts cover
  confirmed transitions, available fault codes on disconnection, sustained
  high grid import or battery discharge, battery charge completion, and loss
  and recovery of inverter readings. Relay alerts can include the estimated
  time to charge after reconnection or to discharge after disconnection when
  the battery is operating in that direction.
- [**SvitloBot**](docs/usage.md#svitlobot-channel-reporting) can report the
  confirmed Deye GRID state to one channel with periodic presence pings and
  a single outage signal on confirmed loss. After confirmed grid presence, it
  keeps sending presence pings during a short Deye read interruption and can
  signal an outage if readings remain unavailable for about seven minutes.
  Sustained presence-ping failures and subsequent recovery are reported to
  private recipients. Failed outage signals are logged.
- [**Hikvision**](docs/usage.md#hikvision-recorder-alerts) sends intrusion,
  line-crossing, and camera obstruction alerts from a local recorder. It
  updates the original obstruction alert when the recorder confirms that the
  view is clear again. Alerts can include a three-frame archive collage from
  any camera. Optional
  [protected remote viewing](docs/deployment.md#hikvision-remote-viewing-test-page)
  adds 30-second event clips or verified excerpts when available, and live
  WebRTC views, with access limited to configured Gmail accounts.

## Telegram commands

| Command | What it shows |
| --- | --- |
| `/start` | Command help. |
| `/status` | An overview of the next planned YASNO transition and Deye grid, relay, and battery status, including charging or discharging estimates when available. |
| `/power_schedule` | The detailed YASNO schedule for today and tomorrow when published. |
| `/inverter` | Cached Deye measurements and battery time estimates, with a **🔋 Батареї** button for individual battery packs. |
| `/power_stats` | Daily Deye energy counters and observed time with and without grid supply for today or yesterday, when data is available. |
| `/cameras` | When protected live viewing is available, lists named Hikvision cameras confirmed online and provides a link for each. |

Commands are available to configured users in their own private chats.
Commands from other users in private chats trigger an alert to configured
recipients, at most once every five minutes globally. Telegram delivery uses
independent retries for each recipient, with up to three attempts in 30
seconds. See [commands, access, and delivery](docs/usage.md#commands-and-access).

## Quick start

Run one bot process per Telegram token. Stop any other instance using the same
token and wait for it to exit before starting this one.

For Hikvision media, prepare the tools for the features you want before starting.
See [Hikvision tools and ngrok setup](docs/deployment.md#quick-deployment).

Install uv and obtain a complete project checkout or source archive. From its
root, open the setup menu:

```text
uv run --no-project scripts/deploy.py
```

Choose **1) Start** and follow the initial prompts. Have the
[Telegram token and recipient IDs](docs/telegram-setup.md) ready. uv can provision
Python 3.14 for the bot. The launcher uses the operating system's credential
store for the Telegram token and optional Hikvision, Cloudflare TURN, and
SvitloBot credentials. On Linux, saving the token requires an accessible
Secret Service session. See [credential storage by platform](docs/deployment.md#saved-data).

To configure more integrations after the first launch, stop the bot with Ctrl+C
and wait for it to exit. Reopen the menu, make your changes in **Settings**,
then choose **1) Start**.

After initial setup, use `--start` when the current user's saved Telegram token
is accessible without a credential-store prompt.

```text
uv run --no-project scripts/deploy.py --start
```

If the token is missing or needs an unlock, open the menu and choose **1) Start**.
The bot can start with an optional integration disabled if its credentials
are inaccessible. See [repeat launch and settings](docs/deployment.md#repeat-launch-and-settings).

Each recipient must open their own private Telegram chat with the bot and send
`/start` before they can receive alerts. Use `/status` to check configured YASNO
and Deye data. For Hikvision and SvitloBot, use the walkthroughs under
[Verification](#verification).

When upgrading, start the new release under the same OS account to reuse the
launcher's saved settings. To keep YASNO history when upgrading or switching from
a direct launch, follow the [upgrade guide](docs/deployment.md#update-to-a-newer-version).
If the database is inside the old release directory, move it to a permanent
location first. See [move an existing database](docs/deployment.md#move-a-database-out-of-an-old-release).

For a direct environment-based launch, set `TELEGRAM_BOT_TOKEN` and
`ALLOWED_TELEGRAM_USER_IDS` as shown in the
[configuration guide](docs/usage.md#configuration), then run:

```sh
uv sync --locked
uv run --locked python -m app
```

Runtime logs are written to `logs/home-notify-bot.jsonl`.
See [operational logs](docs/usage.md#operational-logs).

## Layout

- `app/bot/`: commands, access checks, message delivery, and integration monitors.
- `app/core/`: configuration and saved deployment settings.
- `app/schedules/`: YASNO acquisition, schedule models, and planning.
- `app/inverter/`: Deye acquisition, data models, and statistics.
- `app/svitlobot/`: Channel API client and grid reporting.
- `app/hikvision/`: recorder events, archive media, and live view support.
- `app/utils/`: shared utilities, including logging.
- `app/i18n/`: message lookup and translation catalogs.
- `scripts/`: deployment launcher and local integration checks.
- `tests/`: application and launcher tests.
- `docs/`: detailed instructions.
- `logs/`: local runtime logs, excluded from Git.

## Verification

Run the same checks locally and in CI:

```sh
uv run --locked poe verify
```

CI runs on Ubuntu and Windows. The test suite uses fictional settings and mocks
for integration requests. Tests that decode archive footage skip when FFmpeg is
missing from `PATH`. Some recording tests also skip without a build that meets
the [event recording requirements](docs/deployment.md#hikvision-remote-viewing-test-page).
Use the walkthroughs for checks with real
[Deye hardware](docs/usage.md#manual-acceptance-on-macos-and-windows),
and [SvitloBot reporting](docs/deployment.md#svitlobot-setup). For Hikvision,
trigger a recorder event and check that the Telegram alert arrives. Follow the
[Hikvision walkthrough](docs/usage.md#manual-hikvision-acceptance) for any
enabled collage, recording, and live-view features.
