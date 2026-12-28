# Manual deployment

First obtain the version you want to run, then use its own `scripts/deploy.py`
to set up and start it on macOS, Ubuntu, or Windows. The script uses the project
containing it; it does not clone repositories or change versions.

## Quick deployment

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and
   extract the complete bot release you want to run. Use its own `scripts/deploy.py`.
   uv can install Python 3.14 for the bot. On upgrade, stop the old bot with
   Ctrl+C and extract the new release to a separate directory. Run **Start**
   from the new release under the same OS account to reuse your settings.
2. Install the tools for your Hikvision features. The bot can send text alerts
   with just the recorder settings.

   | Feature | Tools | Check in the terminal |
   | --- | --- | --- |
   | Collage | [FFmpeg](https://ffmpeg.org/download.html) | `ffmpeg -version` |
   | Event recording | ngrok and a numbered FFmpeg release **9.0.2 or later** with `libx264` | `ffmpeg -version` and `ffmpeg -encoders` |
   | Live | ngrok, [go2rtc v1.10.0](https://github.com/AlexxIT/go2rtc/releases/tag/v1.10.0) and a [Cloudflare TURN key](https://developers.cloudflare.com/realtime/turn/generate-credentials/#create-a-turn-key) | `go2rtc -version` |

   Choose the package for your OS and CPU. Use `go2rtc.exe` on Windows and
   `go2rtc` on macOS or Linux. Rename the extracted binary if it has a platform
   suffix. On macOS or Linux, run `chmod +x ./go2rtc` if needed. Add tool
   directories to `PATH` and reopen the terminal before running the checks.

3. For either video button, install ngrok for
   [macOS](https://ngrok.com/download/macos), [Windows](https://ngrok.com/download/windows),
   or [Linux](https://ngrok.com/download/linux). Under the same OS account that
   will run the bot, configure the [ngrok authtoken](https://dashboard.ngrok.com/get-started/your-authtoken).

   ```text
   ngrok config add-authtoken "YOUR_AUTHTOKEN"
   ngrok config check
   ```

4. In the extracted release directory, run `uv run --no-project scripts/deploy.py`.
   Choose **Start** to complete initial setup with your [Telegram token and user IDs](telegram-setup.md).
   For either video button, enable Hikvision, answer `y` at
   **Enable Hikvision remote viewing? [y/N]**, and enter the allowed Gmail addresses.
5. To add viewer access later or set up **Live**, stop the running bot with
   Ctrl+C, wait for it to exit, and reopen the launcher. In **Settings → 14) Hikvision
   remote viewing**, choose **Enable remote viewing** if you still need to add
   the Gmail list. For **Live**, also choose **Add Cloudflare TURN credentials**
   and enter the TURN key's **Token ID** and **API Token**. Enter `y` at the save
   prompt for each change. Return to the main menu and choose **Start**.
6. Once the bot is running, check `/status` and open the expected buttons in a new
   Hikvision alert. With remote viewing enabled, a ready ngrok tunnel logs
   `Hikvision remote viewing test page is ready.`

## Prerequisites

- **uv**, installed and available in the terminal. Follow the
  [uv installation instructions](https://docs.astral.sh/uv/getting-started/installation/)
  and check `uv --version` after reopening the terminal.
- **Access to the private GitHub repository** to obtain a release's source code.
  Git is needed only if you choose cloning; a source archive needs no Git.
- **An internet connection** for source downloads, dependencies, Python
  provisioning when needed, and Telegram operation.
- **A bot token and numeric recipient IDs**, prepared using
  [Telegram bot setup](telegram-setup.md).
- **An interactive terminal**: Terminal on macOS, a terminal on Ubuntu, or
  PowerShell on Windows, and a writable project directory outside cloud-synced
  folders, separate from development.

Python does not need to be installed separately: uv can provision it. The setup
script needs Python 3.10 or newer; the bot in this version needs Python 3.14.
Each project directory gets its own `.venv`. Do not copy environments between
computers or set an external `UV_PROJECT_ENVIRONMENT`.

## First installation

1. Choose a release tag from the repository's
   [tags](https://github.com/tutelarix/home-notify-bot/tags) whose exact commit has
   successful Ubuntu and Windows checks in
   [CI](https://github.com/tutelarix/home-notify-bot/actions/workflows/ci.yml).
2. Obtain that version in a directory of your choice:
   - **Source archive:** download the selected tag's ZIP or tar.gz from GitHub
     and extract it. The extracted project must include `app/`, `scripts/`,
     `pyproject.toml`, and `uv.lock`.
   - **Git:** install [Git](https://git-scm.com/install/), configure
     [GitHub authentication](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/about-authentication-to-github),
     and clone the selected tag. Replace `TAG_NAME` and `DESTINATION_PATH` below
     with your chosen tag and directory:

     ```text
     git clone --branch TAG_NAME https://github.com/tutelarix/home-notify-bot.git "DESTINATION_PATH"
     ```

   Use the script included in that version, rather than a separately downloaded
   script from another revision.
3. Stop any other instance using the same bot token. Open a terminal in the
   obtained project's root and run:

   ```text
   uv run --no-project scripts/deploy.py
   ```

   This command is the same in macOS/Ubuntu terminals and Windows PowerShell.
4. Select **1) Start**. The script installs runtime dependencies using
   `uv sync --locked --no-dev`. On first setup it asks for the following:
   1. Enter the Telegram token at the hidden prompt and enter allowed numeric
      Telegram user IDs separated by commas.
   2. At `Enable YASNO schedules? [Y/n]:`, press Enter or enter `y` to provide
      the exact Kyiv street name and house number. Enter `n` to skip YASNO.
   3. Enter a Deye logger IP address or hostname, or skip Deye at the
      [Deye prompt](#local-deye-setup).
   4. At `Enable Hikvision? [Y/n]:`, press Enter or enter `y` to follow
      [Hikvision setup](#hikvision-setup). Enter `n` to skip the recorder.
   5. If YASNO is enabled, press Enter to accept the proposed absolute path to
      `notification-history.sqlite` in the [user data directory](#saved-data).
      To reuse an existing database, enter its absolute file path. A custom path
      outside the user data directory requires an existing writable parent.
   6. Review the summary of the enabled integrations, whether the token is
      configured, and the selected history path when YASNO is enabled. The bot
      starts after the summary.

The script uses the dependencies and code shipped in its own release directory,
including when launched by absolute path from another working directory. It
starts `uv run --locked --no-dev python -m app` in that directory. The selected
settings are stored separately so future releases can share them.

The script validates the token format and requires an interactive terminal for
hidden entry. It supplies the token in the bot launch environment, outside the
command arguments and settings file. The launcher uses the user's saved
configuration and does not load `.env` automatically.

On Windows, if Ctrl+V introduces a control character at the hidden prompt, use
right-click or the terminal's Paste menu instead. Do not paste the token into
commands or send it in diagnostic output.

Deployment progress appears in the terminal: prerequisite checks, dependency
installation, input prompts, bot launch, and process exit code. The bot reports
its own connection and readiness state. Bot failure logs include a safe category,
known exception types in the cause chain, and a fixed hint where available;
they exclude exception text, request URLs, tokens, recipient IDs, and tracebacks.
Unknown exception classes are reported using a generic known base type.

Keep the terminal open. Stop with Ctrl+C and allow in-flight work to finish.

If the bot stops responding in a classic Windows PowerShell window and resumes
after you press Enter, text selection may have paused the console. Right-click
the window title bar, open **Properties → Options**, and clear **QuickEdit Mode**
(**Виділення мишею** in the Ukrainian interface) under the edit options. Click
**OK** to apply the change to the current window while the bot keeps running.
See [Microsoft's notes on console selection](https://github.com/microsoft/terminal/blob/main/doc/specs/%234993%20-%20Keyboard%20Selection/Keyboard-Selection.md).

Logs are in that version's `logs/`; see [Operational logs](usage.md#operational-logs).
Check `/status` manually after launch. Each recipient must first open
a private chat with the bot and send `/start`.

## Saved data

The stable application identifier is `home-notify-bot`, even if the release
directory, repository, or Telegram bot is renamed. The data directory contains
`settings.json` and, by default, `notification-history.sqlite` when YASNO is
enabled. `settings.json` contains the selected Telegram recipient IDs,
integration switches, the YASNO address and absolute history path, the Deye
host, and the Hikvision recorder address and username. Keep the settings file
and history database private.

| Platform | Default data directory | Credential store |
| --- | --- | --- |
| macOS | `~/Library/Application Support/home-notify-bot` | Keychain |
| Windows | `%LOCALAPPDATA%\home-notify-bot` | Credential Manager |
| Linux | `$XDG_DATA_HOME/home-notify-bot` or `~/.local/share/home-notify-bot` | Secret Service |

Each user data directory has its own credential entry. macOS and Linux use
the service `home-notify-bot` with an account beginning with
`telegram-bot-token:`. Windows uses a target beginning with `home-notify-bot:`.
On Linux, separate `XDG_DATA_HOME` directories have separate tokens. Moving or
renaming the release directory keeps the same settings and token.

Hikvision uses a separate entry whose account begins with `hikvision-recorder:`
on macOS and Linux. On Windows, the target ends with `:hikvision-recorder`.
The launcher keeps the password in the protected store and passes it to the
bot process when the integration is enabled.

If the store is locked or unavailable, enter a token at the hidden prompt for
that launch. Linux requires a running, accessible Secret Service session to save
the token.

## Repeat launch and settings

Choose **Start** to use the saved recipient IDs, integrations, token, and history
path. When the token is missing, `Start` asks only for the token. When no settings
file exists, `Start` opens the first-time setup. On a repeat launch, the terminal
reports whether YASNO history is configured.

After completing the first setup with **1) Start**, run the following command
from the release directory on Windows, macOS, or Linux to start with the current
OS user's saved settings:

```text
uv run --no-project scripts/deploy.py --start
```

This uses the same startup and Ctrl+C shutdown as **1) Start**. The saved
Telegram token must already be readable without unlocking the credential store
or approving access. If the settings or token are unavailable, the command
exits with an error. Run `uv run --no-project scripts/deploy.py` to open the
menu and complete setup or restore access to the saved token. If optional
Hikvision credentials require approval, the launcher skips the affected
integration or TURN access and starts the bot.

If first setup could save the settings but could not save the token, the next
`Start` asks only for the token again. Upgrading from a launcher that used a
single shared credential also requires one fresh token entry. If settings
change in another terminal while you are entering the token, retry **Start**
to use the latest settings.
If another terminal saves a token while **Start** is waiting for hidden entry,
or a saved token becomes accessible after unlocking the credential store, the
launcher keeps the saved token and asks you to retry **Start**.

After first setup, choose **Settings** to change a single value. At
`Save this change? [Y/n]:`, press Enter or enter `y` to save, or enter `n`
to discard the change.

- **Telegram**: Replace the token through hidden entry, or edit recipient IDs.
  Use one launcher session at a time when replacing the token.
  To save a changed recipient list, explicitly enter `y` at the confirmation.
- **YASNO**: Toggle schedules or edit the address. When editing the address,
  Enter keeps the existing value for that field.
- **Deye**: Toggle the integration or edit the logger address.
- **Hikvision**: Toggle the integration, replace the password through hidden
  entry, or remove just the recorder credential with **Forget Hikvision password**.
  Choose **Edit Hikvision connection** to change the address or username for an
  existing recorder. Enter keeps the current value for that field. A changed
  connection requires a password entered through the hidden prompt before saving.
  Open **Hikvision remote viewing** to enable viewing, edit the allowed Gmail
  addresses or choose **Disable remote viewing** and confirm with `y`.
  Enter at the hidden address prompt cancels the edit. Stop the bot and select
  **Start** to apply changes.
- **YASNO notification history**: Edit its absolute file path. Enter keeps the
  current path. The launcher checks that the location is writable and that an
  existing SQLite database uses a compatible history schema and can reserve
  notifications for distinct recipients, record delivery results, and write
  schedule markers. The launcher rolls back its test writes. SQLite may also
  recover a transaction interrupted by a crash. The launcher reports validation
  failures and keeps the previous path. You can choose a new filename or an empty
  writable database. For a new filename, the launcher initializes and removes a
  temporary database before saving the path.
  The bot initializes these databases with schema version 1 and uses compatible
  unversioned databases in place. If an older release was interrupted after
  creating the first history table, the bot creates the missing table when it
  opens the database. For a symbolic link, the location of the target must be writable.
  Choose a path separate from the launcher's settings and lock files.

Confirm the selected change to save it. Cancelling preserves the previous
settings. Disabling an integration preserves any details already saved for it.

In **Maintenance**, choose **Forget Telegram token** to remove the local token
and keep the saved settings and history. **Reset settings** shows the known history
path and asks for confirmation before removing the settings file and local credentials.
The reset keeps the history database on disk. If an operation fails, the menu
reports which action to retry. Retrying accepts an already absent file or token.
Removing a local token entry leaves the token active in Telegram. To revoke it,
use BotFather.

### Local Deye setup

Run `uv run --no-project scripts/deploy.py` from the project directory in the
macOS or Ubuntu terminal or in Windows PowerShell. After the YASNO step, the script
asks for the Deye logger's local address, including when YASNO was skipped.

- At `Deye logger IP or hostname (Enter to skip):`, enter the logger's IP address
  or hostname to enable Deye, or press Enter to skip it.
- If your terminal already has `DEYE_HOST` set, the prompt offers to use the
  configured address during first setup. Press Enter to accept it, type a
  replacement, or enter `-` to skip Deye.

The saved Deye choice takes precedence on later starts. The bot uses its standard
port and unit ID unless `DEYE_PORT` or `DEYE_UNIT_ID` is already set in the terminal.
Deye statistics start fresh with each process. See
[Local Deye measurements](usage.md#local-deye-measurements) for details.

### SvitloBot setup

1. Enable Deye and verify a local reading with `/inverter`.
2. Run `uv run --no-project scripts/deploy.py` and choose
   **Settings → SvitloBot → Set or replace channel key**. Paste the channel key
   at the hidden prompt and confirm. This saves it in a separate entry in the
   platform credential store.
3. Choose **Enable or disable SvitloBot** and enable transmission. Start the bot
   or restart it if it was running. The manual **Start** can ask for access to
   the saved key. `--start` uses the saved setting and skips SvitloBot if the
   credential is missing or cannot be read without a prompt.

Disabling SvitloBot keeps the channel key. **Forget channel key** disables
transmission and removes the entry. **Reset settings** also removes the entry.
If credential removal fails, follow the prompt to unlock the store and retry.
After the settings have been reset, save the intended channel key in the new
setup before enabling transmission.
These changes apply on the next Start. To stop transmission immediately, press
Ctrl+C in the running bot's window and wait for it to exit.
Run one copy of the bot per channel key. When switching releases, wait for the
old copy to exit before starting the new one. The sender waits at least one
minute at each start while Deye confirms the grid state.
The expanded channel status may mark this sender as anonymous and show its
model and app label. See [SvitloBot FAQ 44](https://svitlobot.in.ua/faq#faq-44).
If you save settings in a release older than SvitloBot support, use **Set or
replace channel key** to save the key again after returning to a supported
release. Then enable the integration.

The application label comes from installed package metadata. Before creating a
release, set `project.version` in `pyproject.toml` to the approved release version,
refresh `uv.lock`, and check that the version in a built wheel matches the tag.

#### Check Deye decisions without sending to the channel

In a terminal with `DEYE_HOST` set to the local logger, run
`uv run --locked python scripts/check_svitlobot.py`. Set `DEYE_PORT` and
`DEYE_UNIT_ID` if the installation uses non-default values. Set `TIME_ZONE` to
the same value as on the bot if it uses a custom time zone. The script reads
GRID and logs the command it would send. It needs no channel key or Telegram
credentials. Stop it with Ctrl+C.

For a deployed acceptance check, use the single Windows instance configured
for the channel. Verify the application label and ping time in the channel's
expanded status. Compare a natural loss and return of GRID with the inverter
display and check that the return is reported independently of the relay.

### Hikvision setup

Enter the recorder's local IP address, hostname, or HTTP(S) origin, followed by
the operator username and the password at the hidden prompt. To add Hikvision to
an existing installation, choose **Settings → Enable or disable Hikvision**.
If the password is missing or the credential store cannot be read, the launcher
reports it and starts the other configured integrations.

On the tested recorder, the operator needs **Remote: Notify Surveillance Center / …**
for events and **Remote: Playback/Download** for archive frames. Use the existing
detection and recording settings.

For archived frames, install FFmpeg and check `ffmpeg -version` in the terminal
used to launch the bot:

- **macOS:** install it with `brew install ffmpeg` if you use Homebrew.
- **Windows:** choose a build from the [FFmpeg downloads page](https://ffmpeg.org/download.html#build-windows),
  add the directory containing `ffmpeg.exe` to `PATH`, and reopen PowerShell.
- **Ubuntu:** install the system package with `sudo apt install ffmpeg`.

With FFmpeg unavailable, the camera integration still sends text alerts.
See [Hikvision recorder alerts](usage.md#hikvision-recorder-alerts) for the
supported photo setup and acceptance checks.

#### Hikvision remote viewing test page

The optional viewer serves a protected access confirmation page and opens event
recordings or camera streams through the **Event recording** and **Live** buttons
in camera alerts.
Install the native ngrok agent for [macOS](https://ngrok.com/download/macos),
[Windows](https://ngrok.com/download/windows), or [Linux](https://ngrok.com/download/linux).
Configure its authtoken using the ngrok instructions under the same OS account
that runs the bot. Check `ngrok version` and `ngrok config check` in its terminal.
On Windows, reopen PowerShell after changing `PATH`. On Ubuntu, a launcher that
runs under a different account needs that account's own ngrok configuration and
access to its Secret Service session for the saved recorder password.

During first Hikvision setup, answer `y` at **Enable Hikvision remote viewing?**
and enter the exact permitted `@gmail.com` addresses at the hidden prompt. On an
existing installation use **Settings → Hikvision remote viewing → Enable remote viewing**.
The same menu has **Show ngrok setup instructions** and the option to edit an
existing viewer list.
The list lives in the private deployment settings. The bot reuses the existing
ngrok configuration and stores no ngrok token of its own.
Use the primary address shown by Google at sign-in. Viewer access is scoped to
Gmail identities because Google is authoritative for those addresses.

Select **Start** and wait for `Hikvision remote viewing test page is ready.`
Open the account's assigned HTTPS domain from the ngrok dashboard. The viewer
uses an outbound tunnel and binds only to loopback on the host. The viewer
retries after a startup timeout or a lost connection. Access resumes when the
protected HTTPS endpoint is ready again. If configuration or policy prevents
the first connection, check the warning and restart after correcting the issue.
If the warning includes an `ERR_NGROK_` code, look it up in the
[ngrok error reference](https://ngrok.com/docs/errors/).
The bot continues sending recorder alerts while remote viewing is unavailable.

On the test page, sign in with each permitted account in a separate browser
session. Open the same URL without a session and with an unlisted account first.
The anonymous request should ask for sign-in, the unlisted account should be
denied, and both permitted accounts should see the confirmation page. Remove
one address, restart the bot, and reload in the removed account's existing
session. It should be denied. Ctrl+C should stop the agent and close the page's
endpoint. These are live acceptance checks in addition to the offline tests.

Event recordings require a numbered FFmpeg release build (9.0.2 or newer) with
`libx264`.
Check `ffmpeg -version` in the terminal used to run the bot. On
Ubuntu 22.04 and 24.04, install a supported build from the
[FFmpeg download page](https://ffmpeg.org/download.html) and put its directory
before the system FFmpeg on `PATH`.
If FFmpeg does not meet the recording requirement, the bot logs the reason and
continues sending camera alerts without recording buttons. Collages remain
available with older builds that can decode the archive.

Live viewing uses the recorder's RTSP substream on its standard RTSP port.
The recorder account needs permission to view the camera. Each camera has one
on-demand feed shared by its viewers.

#### WebRTC live viewing

1. Download the [go2rtc v1.10.0 release file](https://github.com/AlexxIT/go2rtc/releases/tag/v1.10.0)
   for the host OS and CPU architecture. Extract the archive if needed.
   Install the executable under the name `go2rtc` on macOS or Linux, or
   `go2rtc.exe` on Windows. Rename files with platform-specific names,
   such as `go2rtc_darwin_arm64`, and on macOS or Linux make the file
   executable with `chmod +x ./go2rtc` if needed. Add its directory to
   `PATH` for the account that runs the bot. Run `go2rtc -version` in
   the same environment that will run the bot to verify that it is discoverable.
2. Create a dedicated TURN key in **Cloudflare → Realtime → TURN Server**.
   Keep its **TURN Token ID** and **API Token** private.
3. After completing initial setup with remote viewing enabled, choose
   **Settings → Hikvision remote viewing → Add Cloudflare TURN credentials**.
   Both inputs are hidden and the launcher stores them in the system credential
   store. Choose **Start** to apply them. For a saved key, choose
   **Manage Cloudflare TURN credentials → Replace credentials** or
   **Clear credentials** in that same menu.

For a manual launch, the equivalent private environment variables are
`HIKVISION_TURN_KEY_ID` and `HIKVISION_TURN_API_TOKEN`. With credentials
configured, go2rtc serves WebRTC and Cloudflare TURN relays its encrypted media.
The **Live** button requires both go2rtc and configured TURN credentials.
The bot issues a separate temporary relay credential per viewer, valid for at
most 20 minutes, and requests revocation when the session ends. During a longer
viewing session, the player reconnects automatically before the credential
expires. A brief pause is possible. Google authorization stays on the ngrok viewer.
See [known Hikvision limitations](usage.md#known-hikvision-limitations) for
credentials issued during shutdown.

Cloudflare bills against the account's shared Realtime allowance. Check
[Realtime pricing](https://developers.cloudflare.com/realtime/sfu/platform/pricing/)
and monitor **Realtime → TURN Server → Analytics**.

The launcher stores event recording link metadata in
`hikvision-recording-links.sqlite` next to `settings.json`. Event recording
links remain available for 24 hours after the alert, including after a restart
on the same ngrok domain. Live links expire after 24 hours or when the bot stops.
Clip files are not retained in that database. The bot continues to send camera
alerts if the saved YASNO history
path conflicts with the link database. Protection applies even while YASNO is
disabled. Stop the bot before moving the history. Move the database and any
matching `-journal`, `-wal`, or `-shm` files together to a private directory,
keeping their filenames. Select the moved database as the new history path.
SQLite can then recover any interrupted transaction. Changing the setting
alone can leave a database at a reserved filename.

To check playback, open **Event recording** and **Live** from a real alert on
an iPhone over mobile data. After the collage arrives, reopen both buttons
from the same alert. Seek within the recording. Check both buttons in the
Telegram browser and open the viewer in Safari. With two allowed accounts,
open the same camera at the same time. Leave playback on one device and close
the other. Confirm the first keeps playing. Close the final viewer and allow
30 seconds for the shared camera feed and its go2rtc process to stop.
To test early pause in Safari, tap Play if autoplay is blocked. Once playback
starts, tap Pause before the first camera frame. Wait at least 20 seconds
and confirm the player stays paused. Tap Play again to resume on the same
page. If the first frame arrives before you can pause, record this case as
unverified.
Check audio if the recorder supplies it, check a forwarded link from an
unlisted account, and confirm Ctrl+C cleans up active streams. Repeat on each
intended host OS.

The HTTPS gateway can read the traffic to apply Google sign-in and access
rules. In the ngrok account settings, use **Data Retention → Traffic Inspector →
Full capture → Disabled** to keep request and response bodies out of cloud
inspection. See [what the gateway can see](https://ngrok.com/docs/gateway/security-dev-productivity/what-data-ngrok-can-see).

## Update to a newer version

1. Stop the old process with Ctrl+C and wait for exit.
2. Obtain the new tagged version in a separate directory using the same archive
   or clone procedure. Keep the old directory for a possible return.
3. Run the new version's `scripts/deploy.py` and choose **Start**. It reuses the
   token, settings, and exact YASNO history path for the same OS user. When
   upgrading from a release without saved settings, complete first setup and
   select the existing history file if you want to continue using it.
4. After startup, check the logs and send `/status`.
5. If you configured a Telegram command menu, compare it with the
   [current list](telegram-setup.md#5-review-botfather-settings) and update it
   through BotFather if needed.

To return to a previous release, stop the new process and use the previous
release's script. A version with persistent setup uses the same settings. If an
older version asks for configuration, enter the desired absolute history path.
Each release uses its own `.venv` and `logs/`. When Hikvision is enabled,
the bot uses the release's `tmp/` for camera media and remote viewing.
The bot scans this release's `tmp/` at startup and hourly, including after
Hikvision is disabled. A workspace is eligible for cleanup after both its
directory entry and ownership marker have gone at least 24 hours without a
modification. The bot verifies the marker before removing the workspace and
holds a lock on it while the workspace is active. If setup or cleanup is
interrupted, the bot preserves directories whose ownership it cannot verify.
If working storage is unavailable, camera alerts continue as text. Scheduled
cleanup continues in text-only mode whenever the release's `tmp/` is accessible.
Check `tmp/` and its permissions if media are unavailable.

Saving settings with a release that predates Hikvision can remove the recorder
configuration from the shared settings file. To keep the Hikvision configuration,
use a release with Hikvision support when changing settings. If the configuration
was removed, open **Settings → Enable or disable Hikvision** when you return to a
release with Hikvision support and enter the recorder details again.

Saving settings with a release that predates WebRTC live viewing can remove
the Cloudflare TURN setup flag from the shared settings file. When you return
to a release with live viewing, new alerts may have no **Live** button. Restore
it through **Settings → Hikvision remote viewing**. Choose **Add Cloudflare TURN
credentials**, or choose **Manage Cloudflare TURN credentials → Replace
credentials** if the menu shows that the key is still stored.

### Move a database out of an old release

1. Stop the bot and wait for its process to exit. Find the old
   `notification-history.sqlite` or the custom file you used in that version.
2. Prepare the [user data directory](#saved-data) under your own account. On macOS
   and Linux, run `umask 077` before creating the directory or copying the database.
   Set the app data directory's permissions to `0700` with `chmod 700` before
   copying, including when the directory already exists. On Windows, use your
   account's private app data directory.
3. Copy the old database to an unused filename in that directory, for example
   `migrated-history.sqlite`. Keep the original as a backup. If SQLite sidecar
   files are present after shutdown, create a SQLite backup of the database before
   moving it. On macOS and Linux, set `chmod 600` on the resulting file and verify
   the directory and file permissions with `ls -ld` and `ls -l` before starting.
4. On first setup enter the new absolute path. With saved settings, choose
   **Settings → Edit history path** and confirm the new path.
5. Start the bot and verify YASNO works with the copied database. Rename or remove
   the old release directory after confirming the saved path points to the new copy.

## Manual cleanup

Before removing the last release, **Settings → Reset settings** removes the
saved configuration and local credentials. After removing the program, use
Keychain Access on macOS, Credential Manager on Windows, or the Secret Service
keyring manager on Linux to remove the [credential for this data directory](#saved-data).
Use **Forget Telegram token** and **Forget Hikvision password** before uninstalling
if you need to distinguish between multiple data directories sharing a credential store. Older launchers
may have left a shared entry for service `home-notify-bot` and account
`telegram-bot-token`. On Windows, check for the old targets `home-notify-bot`
and `telegram-bot-token@home-notify-bot`. Delete `settings.json` and
`settings.lock` separately from the [user data directory](#saved-data) after
all launchers have stopped.

To discard notification history as well, stop the bot and delete the exact SQLite
file you selected during setup, along with any matching SQLite sidecar files.
Record the path before resetting settings, especially if you chose a custom
location. Deleting history removes deduplication for earlier notifications.

## Manual credential-store check

On both macOS and Windows, use a separate test OS account and a test bot token
from BotFather. Run first setup and stop the bot after it connects. Find the
[credential entry](#saved-data) in Keychain Access or under Windows Credentials
in Credential Manager. Start a second copy of the release from another directory and confirm
the token prompt is skipped. Replace the token with another test token and verify
that the next start connects as the replacement bot. On Windows, check that the
credential store contains one Telegram entry for the test data directory. Then choose
**Forget Telegram token** and confirm the next `Start` asks only for the test token.

With Hikvision enabled, verify a separate recorder entry beside the Telegram
entry. Restart and check that the launcher uses the saved recorder password.
Use **Replace Hikvision password** with a valid test recorder credential and
verify the new credential on the next start. Then select **Forget Hikvision
password** and verify that the recorder entry disappears and the Telegram
entry remains. Use **Reset settings** to clean up.

The script runs the bot in the foreground and does not configure autostart.
CI checks code, not home-PC deployment or Telegram delivery; verify those on the
target computer. Development checks are separate; see [Verification](usage.md#verification).

## Schedule acceptance check

1. Start one instance and check logs for source failures or history errors.
2. Confirm that bot commands remain responsive while schedules are monitored.
3. Compare the selected address on YASNO with received dated schedule messages.
4. Confirm schedule reminders on the target macOS/Windows machine; bot messages
   describe planned times, not measured power changes.
5. Stop and restart using the same history path. Fresh acquisition is required;
   already reserved notifications must not be repeated.

See [YASNO schedules](usage.md#yasno-schedules) for failure notifications,
history semantics, and preservation across version updates.

## Exact YASNO address input

For the requested Kyiv address, use the Ukrainian name rather than a Latin
transliteration:

```dotenv
YASNO_STREET=вул. Прикладна
YASNO_HOUSE=1
```

Enter the full street name, including `вул.`, exactly as YASNO names it.
Deployment verifies street, house and current group with the shared YASNO client
on first setup or when editing the address. It does not require a published
schedule for this check.
Missing or ambiguous addresses allow another entry or cancellation. Network and
source errors are reported separately; they do not prove an address is absent.
Rate limiting stops verification; retry deployment later. The check receives no
bot token or recipient IDs and does not send Telegram messages. Group IDs are
resolved again during normal monitoring and are not saved as configuration.
