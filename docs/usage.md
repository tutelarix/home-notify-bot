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
- `TIME_ZONE`: optional IANA time zone for Telegram timestamps and Deye
  calendar dates. Defaults to `Europe/Kyiv`. For Deye daily counters, use the
  same time zone as the inverter clock. YASNO's published days use Kyiv time.
- `HIKVISION_ADDRESS`, `HIKVISION_USERNAME`, and `HIKVISION_PASSWORD`: optional
  local recorder integration. Supply all three when configuring the runtime
  directly. The [launcher](deployment.md#hikvision-setup) prompts for the
  password privately and can load it from the system credential store.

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
Commands are accepted in the owner’s private chat. Statistics buttons require an
accessible bot message in the same owner chat. Groups, edited messages, business
updates, and inline callbacks are rejected.

- `/start`: help for the caller.
- `/status`: a compact overview of configured sources. It shows Deye grid uncertainty
  and battery charge, the next planned YASNO transition, and relevant source warnings.
- `/power_schedule`: the detailed YASNO view for today and tomorrow, including
  intervals, durations, and the last source check.
- `/inverter`: cached Deye measurements, including grid input and LOAD output
  voltage and frequency, with the timestamp and freshness. Tap **🔋 Батареї**
  to see individual pack readings.
- `/power_stats`: Deye counters and grid observations for the selected local date.
- `/cameras`: the online Hikvision cameras with a protected live link for each.

### Delivery and failures

Each logical message has a separate budget per recipient: at most three send
attempts within 30 seconds, including requests and waits. Delivery runs
concurrently for each recipient, with independent retry waits.
The expected recipient count is currently up to ten; configuration does not impose
that as a hard limit.

Telegram flood-control responses count as attempts and wait at least the requested
duration, accepting both integer seconds and timedelta values. If the wait cannot
fit the remaining budget, delivery stops without retrying early. Known permanent
rejections and programming errors stop delivery. Migrated chats are not followed.

YASNO notifications have a ten-second Telegram read timeout and a twelve-second
limit for the entire attempt, including connection and sending. Delivery warnings
report these limits as `response timeout` and `request timeout`, respectively.
A connection failure, a connection-pool timeout, or an explicit proxy connection
error allows a retry after two seconds and then five seconds. If the transport
reports an HTTP proxy's `CONNECT` timeout as a read timeout, the bot logs
`response timeout` and ends delivery as unconfirmed. The bot also ends delivery
as unconfirmed when Telegram may have accepted the request but the response is
missing. The message may be missed. The history database retains the outcome for
that recipient, including after restart.

Hikvision uses the same ten-second read timeout and twelve-second attempt limit
as YASNO. The bot sends a text alert first. If delivery is unconfirmed, it stops
that initial send rather than risk a second alert. Later changes use the
confirmed message ID for that recipient.

Other messages have a five-second application timeout. Temporary network failures
retry after two seconds and then five seconds. A response timeout may occur after
Telegram accepted the request, so these retries can produce duplicates. A later
rejection does not resolve the uncertainty of an earlier request.

An affirmative API response confirms delivery for that recipient.
Errors do not stop remaining recipients.
Cancellation stops pending delivery work and propagates to the caller.

Unknown private senders receive no reply. Their commands (including unknown
commands) trigger an alert with sender ID and optional username to configured
recipients. Ordinary text and other rejected update types do not trigger alerts.
The global alert cooldown is 300 seconds, measured before attempting delivery;
failed delivery still consumes the cooldown. It is held in memory and resets on
restart. Retries use the same alert event and do not reserve another cooldown.
An alert reports rejected access,
not proof of a successful intrusion.

Polling discards pending updates at startup and subscribes to ordinary messages
and callback queries. Local authorization applies to both. Source acquisition at startup can produce schedule notifications.

### Shutdown and restart

Stop with Ctrl+C. Graceful shutdown may wait for in-flight operations to finish
within their time limits. The monitor owns and cancels schedule delivery tasks.
The application uses the standard signal handling. Retry limits apply to outbound
messages, not to long polling.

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

Telegram delivery warnings include a safe failure reason, attempt count, the
duration of the last attempt, and whether a retry was scheduled. YASNO delivery
warnings identify the notification source. Hikvision delivery warnings identify
the operation, camera channel, and opening event timestamp. A final collage
acquisition warning identifies the event, failed stage, and reason.

When Telegram confirms that a collage was attached at least 30 seconds
after the bot received its opening event, the bot logs one INFO record for the
event. It records time before archive work, the wait for an archive slot,
search and polling time, downloads, FFmpeg, and any delay before retrying the
archive. For the recipient whose confirmation crossed the threshold, it records
time spent attaching or confirming the photo and the other time after the
collage was ready. That other time includes any wait for the initial text
message before the first photo request, as well as pauses and fallback text
edits between requests. Archive timings include all attempts. The record
contains the camera channel and event time.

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
The user has confirmed `/start` and `/status` with Telegram. This manual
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

`/power_schedule` and schedule notifications use compact Telegram HTML with indented
outage/electricity intervals and durations. Dates use `DD.MM.YYYY` and timestamps
use `TIME_ZONE`. Schedule sections retain their published Kyiv dates. When a
displayed interval starts on a different date, its start includes that date.
Electricity periods are derived from known schedule boundaries; unknown period
boundaries and durations are omitted.
In `/power_schedule`, an unpublished tomorrow schedule is mentioned only from 19:00
Kyiv time. A published tomorrow schedule is shown immediately, and automatic
publication notifications are not delayed until 19:00.
The short `/status` shows the current and following confirmed schedule intervals
when a planned transition is known. If the group has no planned outages or the
next day's schedule is unpublished, the reply can report that status directly.

Each failed or incomplete source check is logged immediately. After 1200 seconds
without a complete successful check, the bot attempts one warning, then one
recovery message after valid complete data returns. Rate limiting postpones
requests. A request has a 10-second timeout and a refresh cycle has a
30-second budget. The polling interval is ten minutes. Last-known applicable
schedules in the current process carry a staleness label. Every restart requires
fresh data.

History reserves each logical notification per recipient before sending.
Confirmed, rejected, unconfirmed and interrupted cycles are not replayed.
Existing bounded retries within one cycle remain; duplicates are still possible
and a crash after reservation may lose a message. History contains no schedule
cache or bot token. If history is unavailable, schedule monitoring stops and
commands remain available; consult logs. Telegram failure can prevent warnings.

Deployment defaults to `notification-history.sqlite` in the user's permanent
data directory. It saves the chosen absolute path and reuses it across release
directories. To reuse or move a database from an older release, see
[Manual deployment](deployment.md#move-a-database-out-of-an-old-release).
Direct environment-based launches require `NOTIFICATION_HISTORY_PATH` when
YASNO is configured. Keep history private because it contains recipient IDs.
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
and history path. `/status` only includes configured sources and reports when neither
is configured. If only tomorrow's YASNO data fails validation, `/status` shows
the warning alongside a confirmed event within today's schedule, when available.
After a failed check without fresh data for today, `/status` labels a cached
emergency state as last known. `/power_schedule` can still display eligible
last-known schedule intervals with their staleness label.
`/start` lists the detailed commands for the configured sources.


## Local Deye measurements

Deye is independent of YASNO. For an interactive launch, enter the local logger
hostname or IP address at the [Deye prompt](deployment.md#local-deye-setup).
When launching the bot directly, set `DEYE_HOST` in the terminal.
`DEYE_PORT` defaults to 502 and `DEYE_UNIT_ID` defaults to 1. Omit all three
variables to disable Deye on a direct launch. The bot rejects partial or invalid
endpoint settings.
No username, password or cloud account is used. Enable Modbus TCP on the logger
before starting; the bot issues holding-register reads only.

macOS, zsh/bash (fictional endpoint):

```sh
export DEYE_HOST='inverter.example.invalid'
uv run --locked python -m app
```

Windows PowerShell (fictional endpoint):

```powershell
$env:DEYE_HOST = 'inverter.example.invalid'
uv run --locked python -m app
```

Keep the required Telegram settings from Configuration. YASNO settings are optional.
One local reader polls every 30 seconds, with a five-second read-cycle budget and
no immediate retries. `/inverter` reads one cached snapshot, never the hardware.
It shows measured load and signed grid power (positive import, negative export),
battery SOC and charging/discharging power, and the last successful observation
in the configured time zone. Failed acquisition or 35 seconds without a successful observation
marks retained values as stale. Freshness checks both monotonic elapsed time and
the UTC age of the observation, including time spent suspended. An observation
dated in the future after a backward clock adjustment is also treated as stale.
Before the first success it shows waiting rather
than fabricated zero values. Pending reads are cancelled and the connection is
closed on shutdown.

After two minutes of continuously unsuccessful reads, the bot sends a Deye
availability warning to configured recipients. It repeats the warning hourly
during continued failure. Two consecutive successful reads confirm recovery.
Recovery is sent to recipients for whom a warning was attempted. The bot uses the
same bounded Telegram delivery policy for each independent notice.

The bot watches two signals in each poll. Register 79 reports grid frequency
in steps of 0.01 Hz. On the supported 50 Hz grid, 45–55 Hz means the inverter
detects the grid and 0 Hz means it does not. Register 194 reports whether the
inverter relay connects the home to the grid. Other values leave the respective
signal unknown. Zero grid import does not determine either state.

`/status` and `/inverter` show grid availability first and apartment connection
second. They normally use fresh observations of frequency and relay position.
If a separate verified grid signal is supplied, commands and notifications use
its confirmed state. They show grid availability as unknown while that signal
is missing or disputed. The grid can be available while the relay is open.
`/inverter` groups power, voltage, and frequency for the grid input and the
apartment LOAD output. A dash marks an unavailable value, including readings
above the software limits of 500 V and 100 Hz. When a voltage and frequency pair
has one zero and one nonzero value,
the response uses a dash for each. A pair of zero values appears as measured.
The displayed voltages and LOAD frequency do not determine grid state.
If readings are stale or a check fails, `/inverter` shows the status and time
of the latest attempt. It includes a short failure reason when available and
uses the general read-failure message for a valid Modbus refusal.

Tap **🔋 Батареї** below `/inverter` to get a separate message with both packs
in the local logger's order. Each block shows charge, BMS-reported state of
health, cycle count, average temperature, and the difference between maximum
and minimum cell voltage. If the logger rejects a pack's register range, the
reader tries the individual fields within the same read-cycle budget, alternating
packs if both ranges are rejected. The battery reply prefers the charge from the
later pack read when available. A dash marks an unavailable value. One timestamp
shows when the last usable battery data arrived for that observation, in the
configured time zone. An observation with no usable battery data has no battery
timestamp. If the snapshot is
stale or the latest poll failed, the reply shows the warning and the time of
the last successful measurement, when available. The button reads the cache.

When the measurements support it, `/inverter` and `/status` show the same rough
forecast below the battery charge, with the expected clock time first and the
remaining duration second. The clock time is based on the measurement timestamp
in `TIME_ZONE` and includes the day and month if it falls on a later local date.
The estimate uses the locally configured bank capacity and the average magnitude
of up to three valid current readings in the same direction. The discharge
estimate ends at the inverter's configured shutdown SOC. The charging estimate
uses 100% SOC as its calculation target. Changing load or tapering charge current
can change the estimate.

The charging estimate disappears when the bot confirms the end of a cycle,
even if reported SOC remains below 100%. It can return after a new confirmed
charging cycle or when charging at 100 W or more resumes after discharge.
At startup, residual charging below 100 W has no estimate until active
charging is confirmed. Estimates under one minute or with unavailable inputs
are omitted.

Automatic notices require two matching readings per signal. The first confirmed
state sets the baseline. Later notices list grid availability and apartment
connection in the same order as the commands. They highlight confirmed changes
and label an unconfirmed companion state as unknown. Each transition shows the
time of the first matching reading during continuous observation. After a gap,
two fresh matching readings are needed and the transition time is unknown.
When grid availability changes during continuous observation, its notice
includes the preceding observed interval. 💡 marks preceding availability
and ▪️ marks preceding unavailability. The interval starts with the first
supported observation in that run or period. An interval that crosses midnight
shows both dates on one line. A change of apartment connection alone does not
include an interval.

Apartment connection notices include the same battery row and forecast as
`/inverter` when the current reading shows charging after a connection or
discharging after a disconnection. If the forecast falls on a different local
date from the timestamp in the notice, it includes the day and month, even
when the notice is updated after midnight. The notice is sent at confirmation,
even if the estimate is unavailable. At the regular poll two cycles later, about 60
seconds after confirmation, the bot checks once for a new forecast or a change to
the displayed clock time or duration. It edits each original message independently
once Telegram confirms its delivery. A gap in polling, an unknown or opposite relay
position, or the loss of the estimate after the edit was prepared cancels pending
edit attempts.
An edit Telegram has already accepted may still appear. A new notice still
requires two matching readings. An edit requires a supported estimate and
must start within 90 seconds of confirmation.

When the grid goes away or the apartment disconnects while the grid is still
available, the notice includes active Deye fault codes read during either of the
two consecutive polls that confirm the change. Distinct codes appear in numeric
order, separated by commas. If one fault read is unavailable, codes from the
other still appear. The code row is omitted when neither read reports an active
fault. The event time comes from the first matching observation.

Changes confirmed in the same poll share one message. Changes confirmed in
later polls arrive separately. A transition confirmed in the same poll as Deye recovery
shares the recovery message for recipients of the unavailability warning.
Availability warnings and recovery messages include the time of confirmation.
The integration has offline tests; new Deye hardware operation and Windows runtime
acceptance must be checked separately. Deye endpoint details are suppressed in
library diagnostics; application failures use fixed safe messages.


### High consumption warnings

Grid import and battery discharge are checked independently. A warning requires
three consecutive readings over at least 60 seconds above 4.5 kW from the grid
or above 1.0 kW from the batteries. A reading in the hysteresis band interrupts
high confirmation without ending an active episode. Normalization requires the
same consecutive readings at or below 4.2 kW or 0.9 kW respectively.

One warning per channel and recipient can be attempted every 30 minutes, including
during a new episode within that interval. Continued high values qualify for a
reminder after the interval. A failed check breaks confirmation. Normalization
messages go to recipients for whom the bot attempted a warning in that episode.
Measured grid import, house load, and charging power are presented separately.

### Battery charging completion

The bot sends one notice per confirmed charging cycle while the inverter is
connected to the grid. Two consecutive readings above 200 W of charging start
the cycle. Completion requires at least three consecutive readings below 100 W
spanning at least 60 seconds from the first low reading. Zero charging power
qualifies. A reading of 100 W or higher restarts low-power confirmation.
Discharge, a disconnected or unknown relay, a gap in core measurements, or a
bot restart clears the cycle.

The notice shows the total charging power in watts from the completion reading
and the charge level of each battery when available. Individual levels have
0.1% resolution and are reported independently of the inverter's aggregate
level. Completion can be detected below 100% or with individual levels missing.

### Daily energy and grid coverage

Open `/power_stats` in your private chat and use the day buttons. The report shows
the inverter's daily counters in kWh as of the displayed time, which can include
energy accumulated before this bot run. When the run has confirmed grid
observations for the selected date, the report shows the total observed time
with supply (💡) and without supply (▪️). It displays up to 40 recent periods
and includes earlier confirmed periods in the totals. Unknown gaps between
confirmed periods appear with ❔ and contribute to neither total. Coverage
ends at the last observation and splits at local midnight. The timeline and
the grid notices use the same confirmed signal. By default this comes from Deye
frequency readings. A separately configured physical grid signal takes priority,
including when its state is unknown.

The monitor schedules one serialized reading at 23:59 local time. The report uses
the observed timestamp. A missed or failed final sample uses the last suitable
same-date reading and marks the summary incomplete. The final snapshot does not
cover the remaining fraction of the day. A new run starts with empty local
history, so yesterday becomes unavailable. A read crossing midnight is discarded.

### Known Deye limitations

- **Discharge forecast while connected to the grid.** The supported home setup
  draws power from the grid while the apartment is connected. If a different
  installation reports both a connected relay and battery discharge, the
  [forecast](../app/bot/deye_formatting.py#L177) in `/inverter` and `/status`
  still says “Вимкнення”. The forecast describes when the battery reaches the
  configured shutdown charge level, and the apartment can remain powered by
  the grid. The single label is used for the supported setup.
- **Battery forecast during the autumn clock rollback.** The
  [forecast](../app/bot/deye_formatting.py#L177) uses the local clock time after
  the rollback. For example, `03:05 · ще 10 хв` can follow a measurement at
  `03:55` in the first occurrence of that hour. The elapsed time remains
  correct. The forecast omits the UTC offset to keep the display compact during
  this brief transition.
- **Overnight forecast refresh when the relay transition time is unknown.**
  After a gap in Deye readings, a relay notice may have no dated timestamp to
  use as a reference. The [forecast](../app/bot/deye_formatting.py#L177) then
  uses the latest measurement date. If the refresh arrives after midnight and
  the forecast ends on that new date, `04.12 о 01:47` can become `о 01:48` in a
  notice sent on `03.12`. The time still refers to `04.12`. This display
  limitation is accepted because it requires both a notice with no dated
  timestamp and a refresh across local midnight.
- When an observed interval crosses the autumn clock rollback in the configured
  time zone, its notice can show local times such as `03:59–03:00 (1 хв)`.
  The end can look earlier than the start because the
  [formatter](../app/bot/deye_formatting.py#L151) omits UTC offsets. The elapsed
  duration remains correct. This display ambiguity is accepted because it
  occurs only when the interval spans the clock rollback.
- If the system clock moves backward between two usable battery replies in one
  five-second read cycle, the **🔋 Батареї** timestamp can show the earlier
  reply's clock time. The [battery decoder](../app/inverter/deye_models.py)
  selects the largest wall-clock timestamp, and the readings still come from
  the same poll. This display limitation is accepted because the clock change
  must coincide with battery acquisition within a single cycle.

### Manual acceptance on macOS and Windows

- Configure the local Deye reader, verify the first read with `/inverter`, and match
  its values with the inverter screen. Compare positive battery discharge when observed.
- Check `/status`, `/power_schedule`, and the two `/power_stats` buttons in the owner
  chat. Check the 23:59 timestamp and next-day fallback when observable.
- Observe Deye unavailability and recovery when they occur. Check that a stop
  closes the reader and that a restart has empty local statistics history.
- During a natural outage and recovery, compare the frequency and relay notices
  with the inverter screen.

## SvitloBot channel reporting

The [optional integration](deployment.md#svitlobot-setup) reports the external
grid as observed at the Deye GRID input. It uses the same 30-second observations
as the private bot. Two consecutive observations confirm initial presence or
a change. The first ping requires confirmed presence and at least 60 seconds
since the sender started. Grid confirmation runs during that minute. Subsequent
pings repeat at 60-second intervals while the evidence stays fresh.
Grid availability uses the same GRID frequency as Deye notifications. On the
supported 50 Hz grid, 0 Hz means absent and 45–55 Hz means present. Other
frequencies or a missing reading leave the signal unknown. Displayed voltage
and relay position do not affect this decision.

Deye's confirmed transition from presence to absence allows one outage signal,
including when two fresh readings after a gap confirm the change and the exact
time of the transition is unknown.

If an interrupted or rejected Deye read follows fresh confirmation of GRID
presence, SvitloBot keeps sending presence pings for five minutes past the
two-minute Deye unavailability threshold. The timer starts with the first
failed read and runs independently of Telegram delivery. If reads still fail
at the end of the interval, SvitloBot stops presence pings and attempts one
outage signal under its normal rate limit. A successful read ends the grace period.
Two fresh readings then confirm the actual status. An outage signal already
attempted during the interruption is not repeated for the same absence.

Reported absence and unknown frequencies do not start the grace period.
Outside the grace period, unknown measurements pause transmissions and clear
pending commands. An estimated state affects channel reporting only. Deye
notices and private SvitloBot failure warnings continue to use measured data.

Presence and outage commands share the same 60-second minimum between attempts.
The startup wait preserves this minimum across sequential runs. If an outage
signal is waiting and GRID returns, the
wait is cancelled. One valid observation that disagrees with confirmed absence
pauses sending until the next observation resolves the disagreement. The channel
stays quiet at startup when GRID is absent and during shutdown.
After an observation gap, the bot resumes with fresh GRID confirmation.
Missed pings are skipped.

After a `400` or `403`, presence attempts continue every five minutes while GRID
remains present. A `429` preserves the current retry interval and can extend
the shared wait using `Retry-After`. Other
failures can be retried on the next eligible presence cycle. HTTP `202` means
the request was queued, regardless of the body format. It preserves the current
retry interval and does not confirm success.
Outage signals are never retried. Request timing and outcomes are kept in memory.

Five minutes of unsuccessful transmission with confirmed GRID triggers a
private warning, followed by hourly reminders while the failure continues.
A confirmed success sends one recovery to each recipient whose warning
Telegram confirmed.
No reminders go out during expected silence without fresh GRID presence.
The hourly schedule resumes after GRID confirmation. Reminders that fell
during the gap are skipped.
If Telegram may already have accepted a notice, the bot skips retries for
that notice to avoid duplicates.

### Known SvitloBot limitations

Settings changes apply on the next Start. Stop the running bot with Ctrl+C to
stop transmission immediately. See [SvitloBot setup](deployment.md#svitlobot-setup).

Each start waits at least one minute. A longer pause from a previous run,
such as a `Retry-After` delay or a five-minute refusal interval, ends with that
run. The new sender honors the next response it receives. This avoids saving
request state. Run one copy of the bot per channel key so the limit applies
across the installation. See [reporter timing](../app/svitlobot/reporter.py).

Private warning delivery is tracked for the current run. If the bot restarts
after a warning, it does not send a recovery for that earlier warning.
GRID reporting resumes normally. Keeping this tracking in memory avoids a
separate persistent delivery record for each recipient.
See [private SvitloBot notices](../app/bot/svitlobot_notices.py).

SvitloBot reporting is intended for a computer that stays awake. The sender
uses the same observation freshness rules as Deye and the monotonic clock for
request spacing. After system sleep, a platform that pauses its monotonic
clock can resume pings or reminders later than the wall time suggests.
See [reporter timing](../app/svitlobot/reporter.py).

An HTTP `200` confirms delivery only with an empty body or a recognized success
value, such as `OK`, JSON `{"success": true}`, or the plain-text `Accepted request
from …` reply observed on a live ping. If the service accepts a ping but returns
a different format, the bot may warn privately about a failure. The bot keeps
response bodies out of logs.

Loss of internet access or stopping the bot can also interrupt pings. The
service may interpret that silence as a power outage. Subscribers see the
notification produced by SvitloBot based on the channel and its signal rules.
The bot reports only the GRID input of the configured inverter.

If the inverter remains unreachable beyond the grace period, the channel can
show an outage while power is still available. The grace period covers short
inverter restarts. A longer interruption is reported as absence until live
measurements confirm presence again. See [Deye monitoring](../app/bot/deye_monitor.py).

#### Backward system clock adjustment

During an active Deye grace period, the system clock can be set back between
the timestamping of a reading and its freshness check. The reading then appears
to be from the future and is excluded from GRID confirmation. The grace period
can end early, interrupting presence pings. If further reads fail, the channel
may show an outage while power is still available. Pings resume after two fresh
readings confirm presence. This limitation is accepted because it requires a
clock adjustment during that specific part of a read. It was reproduced with a
controlled clock. See [Deye GRID publishing](../app/bot/deye_monitor.py#L514).

## Hikvision recorder alerts

For zone intrusion and line crossing events from the local Hikvision recorder,
the first event starts a 10-second window for that camera and sends a
text alert to each configured recipient. An event before the end of the window
updates the same message. An event at or after the end starts a new message.
The bot remembers each window for five minutes after first receiving its opening
event, so a delayed event can still update its original message.
When the recorder has not supplied a camera name, the bot uses the channel label.
If the name becomes available, the bot updates that camera's unnamed alerts from
the previous five minutes of the current connection.
After the event stream reconnects, the bot refreshes the camera list when the
first event arrives. Until it can confirm the camera name, an unnamed event
opens a separate alert even within an earlier window on the same channel. The
bot updates the new alert when the name becomes available and keeps the names
on earlier alerts.
The caption groups repeats of the same event type in the same second using
`×N` and fits the Telegram photo caption limit of 1024 characters.

When the recorder detects an obstructed view, the bot sends an opening alert
using the signal time. Once the camera has no unresolved obstruction, an active
signal timestamped more than five seconds after the latest confirmed recovery
opens a new alert even if the journal is unavailable. Within five seconds,
the journal must identify a separate episode before the bot sends a new alert.
Repeated active signals for an unresolved obstruction share the same check.
When the journal confirms recovery, the bot uses its start and stop times and
shows the elapsed duration in the original message or photo caption. Attached
frames retain their own times. If the journal cannot confirm recovery, the
opening alert stays in place. See the
[obstruction message examples](message-templates.md#camera-obstruction).

With FFmpeg available, the bot prepares a collage for any camera that sends a
supported event. It uses the main archive track for the event's channel even
when the camera has no name. It looks for frames at −1, +1, and +6 seconds from
the first event's `dateTime` in the recorder event stream. It uses the recorder's
playback reference and the camera clock in the downloaded video to find the
frames. Archive lookups use the recorder's Kyiv time zone independently of the
Telegram display zone. During the autumn clock change, a target in the repeated
hour can refer to two recordings. The bot keeps the text alert and logs the ambiguity for
those targets. It also keeps the text and logs the cause if the search result
is incomplete or an overlapping recording cannot be verified. It attaches
confirmed frames in chronological order as one image
and lists their times in the updated caption. For a retryable acquisition
failure, the bot waits 30 seconds and tries the archive once more for the same
event. For suitable recordings, FFmpeg seeks shortly before each confirmed
frame window and extracts the frames in parallel. If a seek cannot supply a
confirmed frame, the bot decodes the downloaded clip from the beginning.
Collages and event recordings share a bot-wide limit of four FFmpeg processes.
Up to two collage jobs can search and process archive data at a time. A job
releases its slot while it waits for the next archive check. Each attempt allows
60 seconds of total waiting for a slot and a separate 60 seconds for archive
checks, polling delays, and processing. Each FFmpeg process can run for up to
24 seconds within the archive budget. If a deadline expires during FFmpeg
processing, the bot logs the cause and keeps the text alert without downloading
the recording again for that event.
Each download is capped at 96 MiB. If a recording needed to verify a
target frame exceeds that limit, the bot keeps the text and logs the size
failure without retrying. The original message stays as text until the collage
is attached.
See [Hikvision setup](deployment.md#hikvision-setup).

When remote viewing is ready, the camera alert can include an event recording
link. It refers to that alert's first trigger and remains the same when the bot
adds event lines or a collage. An allowed viewer can open the link for 24 hours
to request a 30-second clip, from three seconds before the first event to 27
seconds after it. If the interval spans two adjacent archive files, the viewer
joins them when it can verify continuous footage. If the full interval is
unavailable, it may show a verified excerpt that contains the event and display
“Доступна лише частина запису”. The clip includes audio from the same interval
when the archive has an audio track. If only one file supplies audio in a
joined clip, that audio stays at its original position. For supported Hikvision
archives, the bot corrects a stable audio clock offset when the packets and track
coverage agree throughout the file.
Other recordings use the original audio timestamps. Recordings require a known
recorder channel, verified archive timing and FFmpeg. The bot retains and rechecks
the available camera identifiers, including a serial number or port reported on
its own. The recorder channel and first event time identify the archive lookup.
A confirmed serial and port keep the same link valid if the camera is renamed.
The page reports when a recording is still being prepared or cannot be confirmed.
If the link is opened before the end of the clip, the page refreshes while
waiting for the last frames. Recordings join the preparation queue once that
time has passed. The bot prepares up to two recordings at a time, in queue
order. Requests for the same recording share one job. If a direct MP4 request
times out while the recording is queued, opening the same link again keeps its
place. The 60-second archive preparation budget starts when the job has a slot.
After a temporary recorder failure, opening the same link again after five
seconds can restart preparation. If the camera catalog was unavailable when
the link was issued, the link retains the original event and known camera
details, including after a bot restart. When preparing a clip, the viewer
rechecks the camera catalog before each segment download and after rendering.
Temporary working files are removed after preparation. The finished MP4 is
limited to 32 MiB. Repeated requests can use the verified clip from the in-memory
cache for up to two minutes. The page shows the preparation times below the
video, including the wait for the end of the recording, the preparation queue,
archive requests and retries, and MP4 preparation and verification. It also
indicates when the page opened with a clip that was already prepared. If the
player cannot continue after the cached clip was replaced, reopen the recording
page to load the new video.
The recorder manages retention of its original footage. If the catalog
temporarily omits a channel or a detail needed to confirm an already stored
link, the link remains available for another attempt. The known limitations
below cover cases where a new link may fail before it is stored.
New camera identifiers require confirmation against the details saved for
the original event. If a search returns only different archive files and
does not confirm a conflict, the viewer waits for a known file. Opening the
same link again can recover the clip when the catalog returns that file.
The viewer checks the
offset in the camera event against the recorder's Kyiv archive time and
withholds an excerpt if its decoded frames contain a gap. While the recorder
may still be writing the footage, the bot retries an incomplete download
within the existing archive time budget. The bot sends alerts without a
recording button while the viewer is unavailable or the recorder channel is
still unknown. A new event can trigger another camera lookup.

The **Live** button opens the camera associated with the alert. It is available
when remote viewing is ready, go2rtc is installed, Cloudflare TURN credentials
are configured, and the bot has identified the camera.
If go2rtc or the TURN credentials are unavailable when the bot starts, alerts
can still include a collage and the **Event recording** button when available.
The bot can add the button to an existing alert once the protected route and
camera lookup are ready. It keeps the same link through later updates and the
collage. A live link is valid for 24 hours from issuance or until the bot stops.
After a restart, request `/cameras` for fresh links. When opening a replaced
camera from an alert, use an event that occurred after the restart.

Open `/cameras` in your private chat to get a fresh list of named cameras the
recorder confirms are online. Each camera has its own button. The bot sends the
list only to the caller and enables Telegram's forwarding protection. Type the
command directly or add it to the optional BotFather menu. Opening a button uses
the same protected WebRTC viewer as an alert. It checks the selected channel,
name, and online status again before playback.

If the recorder confirms all channels are offline, the bot reports that no
cameras are available. If it cannot read the list or confirm any named online
camera from incomplete status data, it reports that it could not get the list.
If protected live viewing is unavailable, the bot reports that live viewing
is unavailable. Each of these replies has no camera buttons.

The first authorized viewer starts the camera's substream. Other viewers of the
same camera share that stream. Up to two distinct cameras can stream at once.
If both slots are in use, try the third camera again after a slot becomes free.
WebRTC keeps a separate session per viewer. Losing access or closing a session
ends that viewer's feed. The shared camera process is released after 30 seconds
without viewers.
If a camera disconnects or its video stops advancing, the WebRTC player retries
once. The player allows another retry after sustained playback resumes. If the
retry fails, open the link again after the camera reconnects. If the browser
blocks autoplay, press **Play** in the video controls. Audio is included when
the browser can play the substream's codec.
See [WebRTC setup](deployment.md#webrtc-live-viewing).

### Known Hikvision limitations

- **Manual recorder clock rollback.** If the recorder's clock is moved backward
  while the bot is running, the bot can miss obstruction alerts in the repeated
  interval. New events normally resume once the recorder time has passed the
  latest event time the bot remembers. Restart the bot after changing the clock
  to reset its search boundary immediately. The journal records inspected on
  the recorder had no per-record identifier to distinguish old and new entries
  with the same timestamp, even after a restart. Automatic handling is deferred
  because manual clock changes are rare. See
  [obstruction tracking](../app/bot/hikvision_obstruction.py).
- **Obstruction entries published after the journal check ends.** Repeated
  active signals share one journal check per camera. If the recorder adds a new
  obstruction start only after the check has ended and sends no further active
  signal, the bot may miss the new episode. This trade-off was accepted so the
  bot can stop checking once the known episodes are resolved.
  See [obstruction tracking](../app/bot/hikvision_obstruction.py).
- **Shared obstruction journal reader.** A slow journal request for one camera
  can delay the recovery edit for another camera. Initial alerts are independent
  of journal reads. A burst of active signals can trigger intermediate reads
  before the final check. Keeping those reads can reveal a new episode sooner,
  while a shared reader limits concurrent recorder requests. See
  [obstruction tracking](../app/bot/hikvision_obstruction.py).
- **Continuous series of distinct obstruction episodes.** If the same camera
  keeps reporting separate obstructions without a five-second gap between
  active signals, the bot can retain and recheck an increasingly long history,
  even when the journal confirms every recovery. This can slow later recovery
  edits. After the check settles, the next active signal advances the search
  and releases old alerts outside it. An earlier cutoff is deferred by agreement
  because it would limit how far back the bot can correct a reported recovery.
  See [obstruction lookup and retention](../app/bot/hikvision_obstruction.py#L163).
- **Late obstruction signals.** The five-second limit prioritizes prompt
  warnings during a journal outage. A delayed repeat timestamped beyond that
  limit can open a warning that stays unresolved. A signal within the limit
  needs journal confirmation of a separate episode, which can delay the alert
  during an outage. Late signals and starts outside the next journal search
  can also prevent the bot from confirming the right episode. See
  [obstruction tracking](../app/bot/hikvision_obstruction.py).
- **First obstruction signal timestamped after the recorded stop.** If the
  first active signal for a channel after bot startup is a repeat with an event
  time later than that episode's recorded stop, the bot can send a warning that
  stays open and keep reading the journal. This was reproduced offline.
  Automatically attaching the earlier stop is deferred by agreement because a
  signal with this timing could belong to a new obstruction. See
  [initial alert matching](../app/bot/hikvision_obstruction.py#L432).
- **Intermediate episode revealed by a journal correction.** If the journal
  first reports one interval and later reveals several shorter episodes inside
  it, moving the original alert to a later episode can leave an intermediate
  episode without a separate alert. This was reproduced offline. Replaying
  earlier episodes in this case is deferred by agreement until the bot can
  distinguish them from unrelated historical records. See
  [journal reconciliation](../app/bot/hikvision_obstruction.py).
- **Obstruction boundaries with the same timestamp.** A stop and a new start
  with the same recorder timestamp on one camera may leave the first alert open
  and suppress the second. This limitation was accepted because the journal
  does not establish the order of the two boundaries. See
  [obstruction matching](../app/hikvision/hikvision_models.py).
- **Two fractional obstruction starts after a whole-second signal.** If the
  first journal response contains two starts within the signal's second and
  the first stop is missing, the bot can leave the original alert open and omit
  a separate alert for the second start. The signal alone cannot identify which
  start belongs to it. This combination was reproduced with simulated records
  and has not been observed on the tested recorder. Handling it is deferred.
  See [obstruction tracking](../app/bot/hikvision_obstruction.py).
- **Two complete obstruction episodes start in the same second.** If the first
  active signal has whole-second precision and the first journal response
  already contains two distinct start and stop pairs with both starts in that
  second, the bot can leave the original alert open and miss the second alert.
  This was reproduced with simulated records and deferred by agreement because
  it requires two separate obstructions within one second. See
  [obstruction tracking](../app/bot/hikvision_obstruction.py).
- **Missing obstruction stop.** If the recorder permanently omits a stop, the
  warning can stay open. Repeated searches start at the same old boundary and
  cover a growing range. This limitation was accepted to keep looking for recorder
  confirmation without adding an expiry rule for open warnings. See
  [obstruction tracking](../app/bot/hikvision_obstruction.py).
- **Obstruction stop omitted from a later search.** If one journal response
  includes two stops for one start and the next response temporarily omits the
  earlier stop, the bot can report recovery at the later time. This was
  reproduced with simulated journal responses. Retaining disputed stops across
  searches is deferred by agreement. See
  [obstruction tracking](../app/bot/hikvision_obstruction.py).
- **Unmatched stop disappears after a new warning.** A journal response can
  show the previous episode's stop by itself, at the same time as an earlier
  active signal or in a search that ends before the new signal. If the next
  response omits that stop and the new episode's start, the bot can attach the
  previous start to the new warning and report a wrong duration. Retaining
  unmatched boundaries across these overlapping searches is deferred by
  agreement. See [journal reconciliation](../app/bot/hikvision_obstruction.py).
- **Obstruction records in the repeated autumn hour.** When a journal timestamp
  can represent either occurrence of a local time, the bot can miss a separate
  episode between those two possible moments. If an ambiguous start appears
  after a recovery was reported and both possible times fall inside the reported
  interval, the earlier message may retain an incorrect recovery time and
  duration. Separate episodes after both possible times can still be confirmed.
  Checking both timestamp interpretations and revising previously reported
  recoveries in this case are deferred by agreement. See
  [obstruction matching](../app/hikvision/hikvision_models.py) and
  [obstruction tracking](../app/bot/hikvision_obstruction.py).
- **Obstruction journal format variants.** Repeated journal records can pass
  the duplicate check if the recorder changes the order of fields within a
  record or rewrites literal `Z` timestamps with an equivalent explicit offset.
  The client can then treat an incomplete search as complete. A damaged alarm
  `metaId` prefix can also hide a start from the matcher, and an explicit `.000`
  loses its precision marker when parsed. These cases can leave a valid pair
  unconfirmed or return a pair without sufficient evidence. Handling them is
  deferred by agreement because the recorder samples used for this feature
  have whole-second event times and a consistent journal format.
  Identical records on separate pages cause the search to be rejected because
  their contents cannot establish whether they are distinct journal entries.
  See [journal pagination](../app/hikvision/hikvision_client.py) and
  [obstruction matching](../app/hikvision/hikvision_models.py).
- **Malformed camera status records.** The recorder should supply one channel
  ID per status record. A record with two distinct IDs may be attributed to the
  first. Two explicitly offline records without IDs may make a camera
  availability check report an error even when all configured channels are
  offline. Handling these cases is deferred because both require malformed
  recorder XML. See [camera availability](../app/hikvision/hikvision_client.py#L421).
- **Recording evicted before the page refreshes.** If three recordings finish
  before the first waiting page refreshes, the two-entry MP4 cache can evict
  the first clip. The page may show that recording is being prepared again.
  The fix is deferred by agreement because it requires several simultaneous
  requests and the same link can prepare the clip again. See
  [recording cache](../app/bot/hikvision_recording.py#L537).
- **Long release paths on Windows.** If the release is installed in a deeply
  nested folder, the temporary working directory can exceed the Windows limit
  for the go2rtc process. In this case **Live** can be unavailable. Use a
  shorter path to the release folder. Automatic handling is deferred by
  agreement because it requires an unusually long installation path. See
  [temporary workspace](../app/utils/runtime_temp.py) and
  [go2rtc process startup](../app/hikvision/hikvision_webrtc.py).
- **Inherited permissions on macOS.** A shared release folder can pass access
  rules to `tmp/` and its media files. Other local users granted access by
  those rules may be able to read temporary recordings and collages. Install
  the release in a private folder without inherited access for other users.
  Automatic ACL checks are deferred by agreement for private installations.
  See [temporary workspace setup](../app/utils/runtime_temp.py).
- **Live button during tunnel reconnection.** If ngrok disconnects while the
  bot is looking up the camera for a new alert and the recorder lookup fails
  before ngrok reconnects, that alert can remain without a **Live** button.
  Text delivery proceeds independently, and a later event can trigger a new lookup.
  Recovery for the original alert is deferred by agreement because it would
  require retaining the pending lookup across this rare combination of failures.
  See [live link lookup](../app/bot/hikvision_viewer.py#L157).
- **Live button on an obstruction alert after a recorder reconnect.** If the
  catalog lookup fails and the recorder event stream reconnects before the next
  active signal, the existing alert can remain without a **Live** button.
  Recovery edits and the existing event recording link can still work. Retrying
  the lookup for an alert from the earlier connection is deferred by agreement
  to keep the existing camera checks after a reconnect. See
  [obstruction live lookup](../app/bot/hikvision_monitor.py#L583).
- **Reopening a camera during idle cleanup.** If a viewer opens the same
  camera while its shared process is shutting down after 30 seconds without
  viewers, the first connection attempt can fail. The player makes one
  automatic retry. The timing window is limited to process cleanup, so handling
  it separately is deferred by agreement. See
  [shared feed cleanup](../app/hikvision/hikvision_webrtc.py#L341).
- **Server-side WebRTC network isolation.** Google authorization protects the
  signaling routes, and the bundled player configures its own connection to
  use TURN. The native go2rtc 1.10.0 bridge still processes the SDP offered by
  an authorized viewer and can make ICE connectivity checks over its host
  network. Its configuration does not enforce server-side TURN-only routing.
  Network isolation is deferred by agreement because it requires a separate
  bridge build or host-specific networking rules. See
  [offer forwarding](../app/bot/hikvision_viewer.py) and
  [go2rtc WebRTC configuration](https://github.com/AlexxIT/go2rtc/blob/v1.10.0/internal/webrtc/webrtc.go)
  (checked 2026-12-01).
- **Cross-host RTSP redirects.** During **Live** viewing, if the configured
  recorder sends an RTSP 301 or 302 redirect to a different host, stock go2rtc
  v1.10.0 can reuse the recorder credentials at that destination. The bot
  supplies the initial recorder address and credentials to go2rtc.
  This risk remains open while the project uses the stock build.
  A custom go2rtc build is out of scope. See
  [RTSP feed setup](../app/hikvision/hikvision_webrtc.py#L329) and
  [go2rtc redirect handling](https://github.com/AlexxIT/go2rtc/blob/v1.10.0/pkg/rtsp/client.go#L98-L131)
  (checked 2026-12-02).
- **TURN credentials issued during shutdown.** If the bot stops after
  Cloudflare issues a temporary credential but before the issuance call
  returns it to the viewer session, the credential can remain valid until it
  expires, for up to 20 minutes. The session ends before opening its viewer
  connection or delivering the credential to the player. Waiting for
  issuance to finish is deferred by agreement because it can delay shutdown
  and still cannot recover a response that never arrives. See
  [viewer session cleanup](../app/hikvision/hikvision_webrtc.py#L415) and
  [Cloudflare credential revocation](https://developers.cloudflare.com/realtime/turn/generate-credentials/#revoke-credentials)
  (checked 2026-12-01).
- **TURN credential issuance diagnostics.** If Cloudflare rejects a request
  for temporary TURN credentials, **Live** shows that the feed is unavailable.
  The application log has no TURN-specific warning for this failure. Check the
  saved Cloudflare TURN credentials when investigating. The separate warning
  is deferred by agreement because this rejection is uncommon in the expected
  setup and the player already reports the failure. See
  [WebRTC session error handling](../app/hikvision/hikvision_webrtc.py#L418).
- **Negative audio clock correction.** The automatic correction covers the
  positive shift measured on the recorder. If the required shift is negative,
  the clip uses the original timestamps and may have out-of-sync or missing
  audio. This was reproduced with synthetic media. Support is deferred until an
  affected recorder sample is available. See
  [audio offset detection](../app/hikvision/hikvision_timing.py).
- **FFmpeg audio codec detection.** The renderer relies on FFmpeg to identify
  the input codec. FFmpeg interpreted a synthetic μ-law stream as A-law and
  introduced noise. The recorder samples checked so far were identified as
  μ-law. A codec override is deferred until the issue is reproduced on a recorder
  sample. See [recording rendering](../app/hikvision/hikvision_archive.py).
- **Event recording after a video timestamp rollover.** If the archive file
  begins before the MPEG presentation timestamp counter rolls over and the
  entire requested clip follows the rollover, the trim filter may stop before
  reaching the requested frames. The viewer then reports that the recording
  is unavailable. This was reproduced with synthetic video. The fix is deferred
  until there is a recorder sample or a targeted approach that preserves
  normal clip decoding time. See
  [recording rendering](../app/hikvision/hikvision_archive.py).
- **Reload after waiting for an event recording.** If the player reached its
  prepared page through automatic refresh, manually reloading that URL can omit
  the cache note. The video and preparation times are still available. Open
  the original Telegram button to see the cache note. See
  [recording page](../app/bot/hikvision_viewer.py).
- **An open player requests a clip that has changed.** If a full or partial
  recording leaves the cache and the next preparation produces different
  bytes, a player holding the older version can stop during playback or seeking.
  Reopen the Telegram button to load the new version. The viewer rejects the
  old byte-range request to avoid combining different versions. Automatic
  recovery is deferred because this requires eviction, changed video and an
  additional player request. See [MP4 delivery](../app/bot/hikvision_viewer.py).
- **Retries and per-file size limits.** If a download exceeds 96 MiB on a retry,
  the viewer can report an unavailable recording even after preparing a usable
  excerpt. If the first part of a fresh recording by itself exceeds the 32 MiB
  MP4 limit before reaching the event, the viewer can stop before preparing the
  second part. These cases were reproduced with controlled input sizes and are
  deferred. See [archive preparation](../app/hikvision/hikvision_archive.py).
- **Slow download of a neighboring archive file.** A slow second download can
  exhaust the shared 60-second preparation budget even when the first file
  already contains the full clip. The viewer then reports that the recording
  is unavailable. Reopen the same Telegram link to try again. This was
  reproduced with a simulated recorder. Changing the preparation order is
  deferred because it requires rechecking how conflicting files are detected.
  See [archive preparation](../app/hikvision/hikvision_archive.py#L695).
- **Event time exactly matches the first timestamp after a file boundary.**
  If that camera timestamp was rounded to the event time, a short gap around
  the event can still pass the join checks. This was reproduced
  with synthetic footage. A stricter check could reject continuous footage
  when the recorder reports timestamps at that precision. See
  [camera timestamp mapping](../app/hikvision/hikvision_timing.py).
- **Event falls within milliseconds after a file boundary.** The recorder's
  timestamp rounding can make continuous source files appear to have a gap
  at the join. The viewer can report that the recording is unavailable if it
  cannot verify coverage of the event. This was reproduced with synthetic
  footage when the event occurred 5 ms after the boundary. Improving the join
  requires distinguishing rounding from missing frames. See
  [archive preparation](../app/hikvision/hikvision_archive.py).
- **A brief change in frame rate near the event.** The viewer uses neighboring
  frames to confirm a slower cadence. It may still reject video if the change
  is too brief to distinguish from dropped frames. See
  [event frame coverage](../app/hikvision/hikvision_archive.py).
- **The only available file starts within one camera clock tick after the event.**
  Its first timestamp can round to the event time, allowing the viewer to
  show an excerpt whose first frame is slightly later. This was reproduced
  with a 25 ms offset in synthetic footage. Rejecting this timestamp outright
  could also reject genuine events at the start of a file. See
  [camera timestamp mapping](../app/hikvision/hikvision_timing.py).
- **Previously invalidated recording links.** If an earlier version already
  marked a link invalid, the link can stay unavailable for the rest of its
  24-hour lifetime. The stored flag does not distinguish a split archive
  from failed camera or time verification, so the viewer preserves it. See
  [archive evidence](../app/bot/hikvision_recording.py).
- **Archive search omits a file and extends its neighbor.** If the recorder
  temporarily omits a known file and extends a neighboring file into its
  interval, the viewer may return the extended recording if it passes the
  current camera and decoded time checks. When the response includes both
  overlapping files, the viewer rejects the recording. This was reproduced
  with a simulated catalog. Tracking historical interval starts is deferred.
  See [archive evidence](../app/bot/hikvision_recording.py).
- **Recording links after a manual camera rename.** The cached camera name can
  cause a new recording link to be rejected. This mismatch does not refresh the
  catalog, so later links from the same camera can also fail until another event
  refreshes the catalog or the bot restarts. After renaming a camera, restart
  the bot and use links from new alerts. The behavior was reproduced offline
  and accepted because manual renames are rare. See
  [camera link registration](../app/bot/hikvision_recording.py#L272).
- **Missing camera details during link registration.** A catalog refresh that
  briefly omits a previously reported camera detail, such as the port, can reset
  the time since the camera was considered unchanged. An event that occurred
  during that refresh and arrives afterward can receive a recording button whose
  link was never stored. That button stays unavailable even when the detail
  returns. The behavior was reproduced offline and accepted because it requires
  both an incomplete catalog refresh and an event that arrives across the refresh
  boundary. See [catalog refresh](../app/bot/hikvision_recording.py#L354).
- **Event in the same second as the initial camera catalog.** The recorder can
  report the event time to whole seconds while the bot records the catalog time
  with fractional seconds. An event received just after the initial catalog
  loads can appear older than that catalog and get a recording button whose link
  was never stored. The button stays unavailable. This was reproduced offline
  and accepted because it affects the remainder of a single second at startup.
  See [camera link registration](../app/bot/hikvision_recording.py#L272).
- **Camera names for direct live links.** Give each camera channel a distinct
  display name in the recorder. Channels with matching names have identical
  labels, even though their links open different channels. See
  [live camera links](../app/bot/hikvision_viewer.py#L198).
- **Camera replacement, reassignment or rename.** Restart the bot once the
  recorder shows the new camera names or channel mapping. This reloads the
  catalog for new alerts and expires previous live-view links. Changes to camera
  names or channel mapping while the bot is running are outside the supported workflow.

  If the recorder delivers an event from the old camera after the restart and
  the event has no camera name, the new alert's **Live** button can open the
  replacement camera on that channel. This is accepted because it requires
  both a camera replacement and a delayed event across the restart. Open
  **Live** from an alert for an event that occurred after the restart. See
  [live camera binding](../app/hikvision/hikvision_live.py#L139).

  The same delayed event can show archived frames from the old camera under
  the replacement's catalog name. The archive identifies the footage by channel
  and event time. This limitation is accepted because it requires a camera
  replacement and an unnamed event from before the restart arriving afterward.
  See [collage preparation](../app/bot/hikvision_monitor.py#L625).

  Previously issued event recording links can stay active for their original
  24-hour lifetime. If a recording link captured only the channel number, the
  recorder can return footage from the replacement camera for that link even
  after the restart. Use links from new alerts for the reassigned channel.
  For a same-name replacement, a delayed event from the old camera can also
  pass the link's time check if the recorder clock is ahead of the bot host.
  Both cases were reproduced with simulated events and archive data. See
  [camera link registration](../app/bot/hikvision_recording.py).
- **Obstruction repeat with a name that differs from the cache.** If an unnamed
  obstruction uses a cached camera name, a later active signal with a different
  name can leave the cache unchanged. Subsequent unnamed alerts on that channel
  can keep the cached name. Resolving conflicting names from a repeat is
  deferred by agreement because the name alone does not establish when the
  channel changed. Restart the bot after a camera rename or reassignment. See
  [obstruction name handling](../app/bot/hikvision_monitor.py#L565).
- **Obstruction name first reported after the alert window expires.** If the
  catalog still has no camera name and the first named repeat arrives more than
  five minutes after the unnamed opening alert, the repeat may not supply the
  name for subsequent unnamed alerts. Those alerts use the channel number until
  the bot learns the name from the catalog or another event. Extending name
  lookup beyond the alert window is deferred by agreement because the channel
  number identifies the camera in this case. See
  [obstruction name handling](../app/bot/hikvision_monitor.py#L565).
- **Archive clock shifts.** The clock visible in the recording can shift
  by about half a second while video timestamps advance normally. In the
  [55-episode replay](hikvision-performance.md#implementation-replay), one
  alert stayed text-only because the time of one frame could not be confirmed.
  The bot requires
  [verified times for all three frames](../app/hikvision/hikvision_timing.py).
  On 2026-11-25, unauthenticated HTTP `Date` values from the recorder and two
  cameras agreed in two series about five minutes apart and were about 1–2
  seconds behind the Mac's local clock. Direct `Device Time` readings and the
  source of the archive shifts remain unverified.
- **Case-sensitive IPv6 interface names.** The recorder address validator
  lowercases the interface name after `%` in a scoped IPv6 address. A connection
  can fail if the local interface name contains uppercase letters. The fix is
  deferred because use of this address form has not been verified in the
  current deployment.
  See [recorder address validation](../app/core/config.py).
- **Interrupted connection edit.** The launcher saves the password before
  updating the settings file. If interrupted between those writes, or if both
  saving the settings file and restoring the previous password fail, the next
  start can skip Hikvision. Check the saved connection in Settings and use
  **Replace Hikvision password** for that connection. The fix is deferred
  because the interruption window is short, an ordinary settings write failure
  restores the old credential, and other integrations remain available. See
  [connection editing](../scripts/deploy.py).
- **Late notice of a camera change.** After a channel is reassigned or renamed,
  an event with the new name can arrive out of order. Later unnamed events may
  still use the old label and trigger a collage for that channel. This limitation
  is accepted because channel changes require a restart and this case also
  requires missing names and out-of-order delivery. See
  [event handling](../app/bot/hikvision_monitor.py).
- **Unknown time of a camera replacement.** If the camera list is the
  only source of the new name after reconnecting, it gives no replacement
  timestamp. A late event without a name whose timestamp falls between the
  last known event from the old camera and the first known event from the
  replacement may use the replacement's label even if the event came from
  the old camera. This was reproduced offline. The limitation is accepted
  because channel changes require a restart, and withholding collages in this
  interval could suppress valid collages. See
  [event handling](../app/bot/hikvision_monitor.py#L335).
- **Late unnamed event before the replacement name arrives.** After a channel is
  reassigned and the stream reconnects, a delayed event without a camera name
  may open an alert labeled with the channel number even if its timestamp
  predates the last known event from the old camera. If a newer event then
  supplies the replacement's name, the earlier alert can use the new label
  while its collage shows the old camera. This was reproduced offline and is
  accepted because channel changes require a restart and the sequence requires
  both a replacement and out-of-order events. See
  [camera name updates](../app/bot/hikvision_monitor.py#L321).
- **Camera changed during a collage window.** If another camera takes
  over a channel between the first and last target frames, an archive response
  can supply footage from both cameras for that track. The original alert can
  then show a collage containing a frame from the replacement camera. This was
  reproduced with simulated recordings. The fix is deferred because the
  change must occur within the seven-second frame window and the archive
  identifies the recordings by track. See
  [archive frame lookup](../app/hikvision/hikvision_archive.py).
- **Shorter recording interval after a search failure.** If a retry returns
  the same recording with a shorter interval, a previously observed overlap
  can disappear from the search results. The bot may attach a collage using
  another recording for that frame without verifying the earlier overlap.
  This sequence was reproduced offline. There is no confirmed occurrence in field use. The limitation is accepted for the current release because showing
  text alone in this case could also suppress a valid collage when the
  recorder correctly revises the interval. See
  [archive lookup](../app/hikvision/hikvision_archive.py).
- **Archive download failure can be reported as a frame error.** If a
  required segment repeatedly returns HTTP 503 and another segment in the same
  search result is processed successfully afterward, the final log can report
  unavailable frames without mentioning the HTTP error. The alert stays text
  only. The diagnostic fix is deferred because alert delivery and frame
  verification still behave as expected. See
  [archive frame lookup](../app/hikvision/hikvision_archive.py).
- **Overlapping deadlines during FFmpeg shutdown.** After a 24-second FFmpeg
  timeout, the bot stops the process and waits for it to exit. If the 60-second
  archive deadline expires during that wait, the log can report
  `archive deadline during FFmpeg` instead of `FFmpeg timeout`. In both cases,
  archive acquisition ends for the event and the alert stays text only. This
  diagnostic limitation is accepted because both messages identify FFmpeg
  processing as the point of failure. See
  [archive deadline handling](../app/hikvision/hikvision_archive.py#L334).
- **Manual replacement during temporary directory cleanup.** After the bot
  clears a workspace, it checks the directory before removing the empty entry.
  If someone replaces that workspace with a different empty directory of the
  same name between those two operations, cleanup can remove the replacement.
  The fix is deferred by agreement because the timing window is narrow and
  this final operation affects only empty directories. Keep the temporary
  directory layout in place while the bot runs or stops. See
  [workspace removal](../app/utils/runtime_temp.py).
- **Manual replacement of a workspace marker during cleanup.** If someone
  replaces the ownership marker inside a verified workspace between its final
  identity check and removal, the replacement file can be removed. This is
  accepted because it requires manually changing an internal marker during
  that brief interval. Keep workspace markers in place while the bot runs or
  stops. See [workspace removal](../app/utils/runtime_temp.py).

### Manual Hikvision acceptance

1. Start one bot instance with two allowed recipients. Confirm that both have
   opened their private chats with the bot. Before any camera event, type
   `/cameras` in an authorized private chat and open each listed camera. Verify
   that the list matches the recorder's online cameras.
2. Trigger a zone entry and a line crossing on one camera in the same
   10-second window. Check that the phone receives the initial text alert
   immediately, before the photo is attached. Verify the recorder camera
   name and the separate times of the events.
3. Wait for the collage in the original message for both recipients. Compare
   the camera clock on each frame with the times in the caption and the first
   event's time. Check one phone for additional notifications during the edit.
   Repeat on a different channel and verify that its collage shows that camera.
4. In a separate run, trigger a second event after 10 seconds while the first
   photo is still pending. Check that the second event opens its own message
   and the late photo updates the first message. If the archive responds
   before the second event, use the offline regression test to cover this order.
5. Briefly obstruct the view of a test camera and verify that both recipients
   receive the opening alert. Clear the view and compare the recovery time and
   duration in each original message with the recorder journal.

Run this check on the deployment platform. The offline tests use fictional
events and mocked network transport.
