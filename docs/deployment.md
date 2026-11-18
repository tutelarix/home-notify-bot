# Manual deployment

First obtain the version you want to run, then use its own `scripts/deploy.py`
to set up and start it on macOS, Ubuntu, or Windows. The script uses the project
containing it; it does not clone repositories or change versions.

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
4. Select **1) Set up and start** (or **0) Exit**). The script installs runtime
   dependencies using `uv sync --locked --no-dev`.
5. Enter the token at the hidden prompt and the allowed numeric Telegram user
   IDs separated by commas.
6. Answer `Enable YASNO schedules? [Y/n]:`:
   - **Enter** or **`y`** enables schedules. Enter the exact Kyiv street name and
     house number. Then press Enter to keep notification history in
     `notification-history.sqlite` in this project's root, or enter an absolute
     database path with an existing writable parent directory.
   - **`n`** starts without YASNO. No address or history path is requested.
     Check `/status` for the configured sources. `/start` and `/test` remain available.
7. Enter the logger address or skip Deye at the [Deye prompt](#local-deye-setup).

The script then starts `uv run --locked --no-dev python -m app`.

The script always operates in its own project directory, even if launched by
absolute path from another directory. No `.git` directory is required. It does
not select a destination, edit source files, or save installation state.
Development tools are excluded and `uv.lock` is preserved. If installation or
input fails, correct the cause and run the same script again.

Tokens and IDs are requested on every launch, without reusing inherited Telegram
configuration. They are not saved; `.env` is not loaded automatically. The token
is passed only in the bot process environment, not as a command argument. Hidden
entry requires an interactive terminal; the script stops if it cannot hide input.
The script validates token input and reports errors.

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
Logs are in that version's `logs/`; see [Operational logs](usage.md#operational-logs).
Check `/status` and `/test` manually after launch. Each recipient must first open
a private chat with the bot and send `/start`.

### Local Deye setup

Run `uv run --no-project scripts/deploy.py` from the project directory in the
macOS or Ubuntu terminal or in Windows PowerShell. After the YASNO step, the script
asks for the Deye logger's local address, including when YASNO was skipped.

- At `Deye logger IP or hostname (Enter to skip):`, enter the logger's IP address
  or hostname to enable Deye, or press Enter to skip it.
- If your terminal already has `DEYE_HOST` set, the prompt offers to use the
  configured address. Press Enter to accept it or type a replacement. Unset
  `DEYE_HOST` before launching the script if you want to skip Deye.

The selected address applies to the current launch. The bot uses its standard
port and unit ID unless `DEYE_PORT` or `DEYE_UNIT_ID` is already set in the terminal.
See [Local Deye measurements](usage.md#local-deye-measurements) for details.

## Update to a newer version

1. Stop the old process with Ctrl+C and wait for exit.
2. Obtain the new tagged version in a separate directory using the same archive
   or clone procedure. Keep the old directory for a possible return.
3. Run the new version's own `scripts/deploy.py` and choose **1) Set up and start**.
4. Enter the token and recipient IDs again, then answer
   `Enable YASNO schedules? [Y/n]:` again. Enter or `y` enables schedules and
   requests the address and history path; `n` skips both and starts without YASNO.
5. When enabling YASNO, preserve history across version directories by entering
   the previous database's absolute path, or copy it into the new project's root
   as `notification-history.sqlite` while both processes are stopped and accept
   the default. Disabling YASNO does not clear that database.
6. Answer the [Deye prompt](#local-deye-setup) to choose the logger address for
   this launch or skip Deye. After startup, check the logs, `/status`, and `/test`.

To return to the previous version, stop the new process and run the script from
the preserved old directory. It synchronizes that version's dependencies before
starting. Downloads may be needed. Logs remain in their respective directories;
no files, environments, or secrets are automatically copied between versions.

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
before starting the bot. It does not require a published schedule for this check.
Missing or ambiguous addresses allow another entry or cancellation. Network and
source errors are reported separately; they do not prove an address is absent.
Rate limiting stops verification; retry deployment later. The check receives no
bot token or recipient IDs and does not send Telegram messages. Group IDs are
resolved again during normal monitoring and are not saved as configuration.
