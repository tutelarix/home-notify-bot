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
   IDs separated by commas. It starts `uv run --locked --no-dev python -m app`.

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

## Update to a newer version

1. Stop the old process with Ctrl+C and wait for exit.
2. Obtain the new tagged version in a separate directory using the same archive
   or clone procedure. Keep the old directory for a possible return.
3. Run the new version's own `scripts/deploy.py` and choose **1) Set up and start**.
4. Enter the token and recipient IDs again; check logs, `/status`, and `/test`.

To return to the previous version, stop the new process and run the script from
the preserved old directory. It synchronizes that version's dependencies before
starting. Downloads may be needed. Logs remain in their respective directories;
no files, environments, or secrets are automatically copied between versions.

The script runs the bot in the foreground and does not configure autostart.
CI checks code, not home-PC deployment or Telegram delivery; verify those on the
target computer. Development checks are separate; see [Verification](usage.md#verification).
