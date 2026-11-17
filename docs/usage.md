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

Windows PowerShell:

```powershell
Remove-Item Env:UV_PROJECT_ENVIRONMENT -ErrorAction SilentlyContinue
uv sync --locked
```

These environment changes affect the current shell only. uv may download Python
3.14 if it cannot find a compatible local installation. Installing dependencies
may use the network; the application contacts Telegram and YASNO; tests mock transport and remain offline.

For runtime setup from a tagged checkout or source archive and manual version
updates, see [Manual deployment](deployment.md).

## Configuration

- `TELEGRAM_BOT_TOKEN`: required, non-empty; whitespace-only values are invalid.
  The token is not verified against Telegram.
- `ALLOWED_TELEGRAM_USER_IDS`: one or more different positive decimal integers,
  separated by commas. Spaces around IDs are allowed. Empty entries and
  duplicate IDs are invalid; there is no fixed user-count limit.

- `YASNO_STREET` and `YASNO_HOUSE`: exact Kyiv street name and house number.
- `NOTIFICATION_HISTORY_PATH`: absolute SQLite file path with an existing writable parent.

`.env.example` contains example configuration, including the requested address.
Token and recipient examples are fictional. The application does not
automatically load `.env`. Never put real credentials or user IDs in Git.

macOS, zsh/bash (fictional values):

```sh
export TELEGRAM_BOT_TOKEN='EXAMPLE_NOT_A_REAL_TOKEN'
export ALLOWED_TELEGRAM_USER_IDS='111111111,222222222'
export YASNO_STREET='Fictional Street'
export YASNO_HOUSE='7'
export NOTIFICATION_HISTORY_PATH="$HOME/home-notify-history.sqlite"
uv run python -m app
```

Windows PowerShell (fictional values):

```powershell
$env:TELEGRAM_BOT_TOKEN = 'EXAMPLE_NOT_A_REAL_TOKEN'
$env:ALLOWED_TELEGRAM_USER_IDS = '111111111,222222222'
$env:YASNO_STREET = 'Fictional Street'
$env:YASNO_HOUSE = '7'
$env:NOTIFICATION_HISTORY_PATH = Join-Path $env:USERPROFILE 'home-notify-history.sqlite'
uv run python -m app
```

A valid configuration starts long polling. Stop with Ctrl+C. Invalid configuration
or a fatal startup error produces safe English diagnostics and exit code 1.
The runtime checks the token with Telegram; environment validation alone does not.

## Commands and access

Each intended recipient must first open a private chat with the bot and send
`/start`. Only configured user IDs in their own private chats can run commands.
Groups, edited messages, business updates, callbacks, and inline updates are rejected.

- `/start`: help for the caller.
- `/status`: confirmation that the bot is processing commands.
- `/test`: a test notification per configured recipient, including the caller, followed by API-confirmed and unconfirmed/error counts. Arguments cannot add recipients.

### Delivery and failures

Each logical message has a separate budget per recipient: at most three send
attempts within 30 seconds, including requests and waits. Each request has a
five-second application timeout. Independent recipients are attempted concurrently;
one recipient's retry wait does not delay another recipient's initial attempt.
The expected recipient count is currently up to ten; configuration does not impose
that as a hard limit.

Temporary network failures retry after two seconds and then five seconds.
Telegram flood-control responses count as attempts and wait at least the requested
duration, accepting both integer seconds and timedelta values. If the wait cannot
fit the remaining budget, delivery stops without retrying early. Known permanent
rejections and programming errors are not retried; migrated chats are not followed.
Three attempts are a maximum, not a promise when time runs out.

A timeout is unconfirmed and does not prove non-delivery. A later rejection does
not remove that uncertainty. Telegram may have accepted an earlier request whose
response was lost, so retries can produce duplicate messages. A later successful
API response confirms that recipient once; counts are per recipient, not attempt,
and are not read receipts. Errors do not stop remaining recipients. The summary
has its own delivery budget; its failure or retry never repeats the notifications.
Cancellation stops pending delivery work and propagates to the caller.

Unknown private senders receive no reply. Their commands (including unknown
commands) trigger an alert with sender ID and optional username to configured
recipients. Ordinary text and other rejected update types do not trigger alerts.
The global alert cooldown is 300 seconds, measured before attempting delivery;
failed delivery still consumes the cooldown. It is held in memory and resets on
restart. Retries use the same alert event and do not reserve another cooldown.
An alert reports rejected access,
not proof of a successful intrusion.

Polling discards pending updates at startup and subscribes only to ordinary
messages; local authorization still applies. Source acquisition at startup can produce schedule notifications.

### Shutdown and restart

Stop with Ctrl+C. Standard graceful shutdown may wait for bounded in-flight work,
including a notification broadcast followed by its separately budgeted summary;
it is not instantaneous. Schedule delivery tasks are owned and cancelled by the monitor; there are no custom signal
handlers. Retry limits apply to outbound messages, not to long polling.

The bot cannot deliver while its process or computer is stopped or offline.
Pending sends are not resumed after process exit. Schedule notification claims
and outcomes remain in the configured history database; schedules do not. A new process discards
pending Telegram updates instead of replaying queued commands.

## Operational logs

Logging setup lives in `app/utils/logging.py`, with its tests in
`tests/app/utils/test_logging.py`.

The standard Python `logging` module writes INFO records to stdout and
WARNING/ERROR records to stderr. All operational messages are in English.
The application logger is `home_notify_bot`; raw Telegram/HTTP logs are suppressed; application errors use fixed descriptions and safe categories.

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
messages; Telegram commands use the Ukrainian catalog.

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
console/file logging, and rotation, with representative error cases. CLI tests mock valid runtime startup and check invalid configuration offline. Private helpers are not called or patched. All data is
fictional, logs use temporary directories, and no real credentials or network calls are used. Telegram dispatch uses mocked transport.

## Platform status

Local checks run on macOS with Python 3.14; CI runs checks on Ubuntu and Windows.
The user has confirmed `/start`, `/status`, and `/test` with Telegram. This manual
check was performed on macOS; Windows runtime has not been manually verified.

## References

Official API references checked on 2026-11-14:

- [Python logging handlers](https://docs.python.org/3.14/library/logging.handlers.html)
- [Python package resources](https://docs.python.org/3.14/library/importlib.resources.html)
- [uv build backend](https://docs.astral.sh/uv/concepts/build-backend/)

## YASNO schedules

Configure one Kyiv-city household with `YASNO_STREET` (the exact YASNO street
name), `YASNO_HOUSE`, and `NOTIFICATION_HISTORY_PATH` (an absolute SQLite file
path whose parent directory already exists and is writable). No group ID is
configured. The bot resolves the group at startup and every 600 seconds.

The bot sends schedule-based outage/restoration reminders 30 minutes before
and at the event, schedule/group changes, and the first published tomorrow
schedule. It operates around the clock in Europe/Kyiv. These messages describe
the schedule, not measured electricity supply. Explicit emergency status for
the selected group suspends reminders; an explicit applicable current-day
schedule or NoOutages permits the corresponding return message.

`/status` and schedule notifications use compact Telegram HTML with indented
outage/electricity intervals and durations. Dates use `DD.MM.YYYY`; times use
Europe/Kyiv. Electricity periods are derived from known schedule boundaries,
not measurements. Unknown period boundaries and durations are omitted.
In `/status`, an unpublished tomorrow schedule is mentioned only from 19:00
Kyiv time. A published tomorrow schedule is shown immediately, and automatic
publication notifications are not delayed until 19:00.

Each failed source check is logged immediately. After 1200 seconds of continuous
failure the bot attempts one warning, then one recovery message after valid
complete data returns. Rate limiting postpones requests. A request has a
10-second timeout and a refresh cycle a 30-second budget; these are distinct
from the ten-minute polling interval. Last-known applicable schedules in the
current process carry a staleness label. Every restart requires fresh data.

History reserves each logical notification per recipient before sending.
Confirmed, rejected, unconfirmed and interrupted cycles are not replayed.
Existing bounded retries within one cycle remain; duplicates are still possible
and a crash after reservation may lose a message. History contains no schedule
cache or bot token. If history is unavailable, schedule monitoring stops and
commands remain available; consult logs. Telegram failure can prevent warnings.

Deployment defaults to `notification-history.sqlite` in its own project root
when Enter is pressed, even if launched from another working directory. A custom
absolute path is optional in deployment; direct launches still require
`NOTIFICATION_HISTORY_PATH`.

When updating into a separate directory, reuse the previous database's absolute
path or copy the database into the new project root while both processes are
stopped. Reuse that history when returning to a compatible version. Keep history private; it contains recipient IDs.
Deleting history removes deduplication. Do not run multiple instances.

## Exact YASNO address input

For the requested Kyiv address, use the Ukrainian name rather than a Latin
transliteration:

```dotenv
YASNO_STREET=вул. Прикладна
YASNO_HOUSE=1
```

Enter the full street name, including `вул.`, exactly as YASNO names it.
Deployment verifies street, house and current group with the shared YASNO client
before starting the bot. It does not require a published schedule for this check.
Missing or ambiguous addresses allow another entry or cancellation. Network and
source errors are reported separately; they do not prove an address is absent.
Rate limiting stops verification; retry deployment later. The check receives no
bot token or recipient IDs and does not send Telegram messages. Group IDs are
resolved again during normal monitoring and are not saved as configuration.

### Optional schedule monitoring

YASNO monitoring is optional. Omit `YASNO_STREET`, `YASNO_HOUSE`, and
`NOTIFICATION_HISTORY_PATH` together to run without it. Partial configuration
is rejected. Deployment asks whether to enable YASNO before requesting its address
and history path. Without a configured monitor, `/status` reports that monitoring
is not configured; `/start` and `/test` remain available.
