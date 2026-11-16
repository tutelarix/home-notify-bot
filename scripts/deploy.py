# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""
Set up and start the accompanying bot version on macOS, Ubuntu, or Windows.
"""

import getpass
import logging
import os
import re
import shutil
import subprocess
import warnings
from pathlib import Path

_LOGGER = logging.getLogger("home_notify_bot.deployment")
_ENVIRONMENT_KEYS_TO_CLEAR = (
    "TELEGRAM_BOT_TOKEN",
    "ALLOWED_TELEGRAM_USER_IDS",
    "UV_PROJECT_ENVIRONMENT",
    "VIRTUAL_ENV",
    "UV_ENV_FILE",
    "UV_PROJECT",
    "UV_WORKING_DIR",
)


class _DeploymentError(Exception):
    pass


def _read_token() -> str:
    while True:
        _LOGGER.info("Waiting for bot token input (hidden).")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                token = getpass.getpass("Bot token (hidden): ")
            except getpass.GetPassWarning:
                raise _DeploymentError(
                    "Hidden token entry needs an interactive terminal."
                ) from None
        if any(ord(character) < 32 or ord(character) == 127 for character in token):
            _LOGGER.warning(
                "Token contains control characters. Paste again using the terminal's Paste menu."
            )
        elif any(character.isspace() for character in token):
            _LOGGER.warning("Token must not contain whitespace. Enter it again.")
        elif not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            _LOGGER.warning(
                "Invalid token format. Enter the complete BotFather token again."
            )
        else:
            return token


def _start(directory: Path, environment: dict[str, str], uv: str) -> int:
    _LOGGER.info("Installing runtime dependencies...")
    subprocess.run(
        [uv, "sync", "--locked", "--no-dev"], cwd=directory, env=environment, check=True
    )
    _LOGGER.info("Runtime dependencies are ready.")
    token = _read_token()
    _LOGGER.info("Waiting for allowed recipient IDs.")
    recipients = input("Allowed numeric Telegram user IDs (comma-separated): ").strip()
    if not recipients:
        raise _DeploymentError("Recipient IDs are required.")
    runtime_environment = dict(
        environment, TELEGRAM_BOT_TOKEN=token, ALLOWED_TELEGRAM_USER_IDS=recipients
    )
    _LOGGER.info(
        "Launching bot. Waiting for Telegram startup. Logs: %s", directory / "logs"
    )
    process = subprocess.Popen(
        [uv, "run", "--locked", "--no-dev", "python", "-m", "app"],
        cwd=directory,
        env=runtime_environment,
    )
    # The terminal delivers Ctrl+C to both processes. Wait for the bot to finish.
    while True:
        try:
            code = process.wait()
            _LOGGER.log(
                logging.INFO if code == 0 else logging.ERROR,
                "Bot process exited (code=%s).",
                code,
            )
            return code
        except KeyboardInterrupt:
            _LOGGER.info("Waiting for bot shutdown.")


def main() -> int:
    """
    Set up and start the project containing this script.

    :return: Bot exit code, one on deployment failure, or 130 on cancelled input.
    """
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in _ENVIRONMENT_KEYS_TO_CLEAR
    }
    try:
        action = input(
            "\nDeployment\n\n1) Set up and start\n0) Exit\n\nChoose 0 or 1: "
        ).strip()
        if action == "0":
            return 0
        if action != "1":
            raise _DeploymentError("Unknown action.")
        _LOGGER.info("Checking project files and uv...")
        uv = shutil.which("uv")
        if not uv:
            raise _DeploymentError("Install uv before running this script.")
        # Bind setup to the version shipped with this script, not the shell's cwd.
        directory = Path(__file__).resolve().parent.parent
        if not all(
            (directory / name).is_file()
            for name in ("pyproject.toml", "uv.lock", "app/__main__.py")
        ):
            raise _DeploymentError(
                "Required project files are missing. Use a complete checkout or archive."
            )
        _LOGGER.info("Project files and uv are ready.")
        return _start(directory, environment, uv)
    except _DeploymentError as error:
        _LOGGER.error("%s", error)
    except subprocess.CalledProcessError as error:
        _LOGGER.error(
            "Dependency installation failed (exit %s). Review the output before retrying.",
            error.returncode,
        )
    except (OSError, UnicodeError):
        _LOGGER.error(
            "Unable to access a deployment file, directory, or required executable."
        )
    except (EOFError, KeyboardInterrupt):
        _LOGGER.info("Deployment input cancelled.")
        return 130
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
