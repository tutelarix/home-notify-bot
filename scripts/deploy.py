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

_ADDRESS_ERROR_EXIT_CODE = 2
_RATE_LIMIT_EXIT_CODE = 4

_LOGGER = logging.getLogger("home_notify_bot.deployment")
_ENVIRONMENT_KEYS_TO_CLEAR = (
    "YASNO_STREET",
    "YASNO_HOUSE",
    "NOTIFICATION_HISTORY_PATH",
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


def _configure_deye(environment: dict[str, str]) -> None:
    default_host = environment.get("DEYE_HOST", "").strip()
    prompt = (
        "Deye logger IP or hostname (Enter to accept configured address): "
        if default_host
        else "Deye logger IP or hostname (Enter to skip): "
    )
    host = input(prompt).strip() or default_host
    if host:
        environment["DEYE_HOST"] = host
    else:
        for key in ("DEYE_HOST", "DEYE_PORT", "DEYE_UNIT_ID"):
            environment.pop(key, None)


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
    while True:
        choice = input("Enable YASNO schedules? [Y/n]: ").strip().lower()
        if choice in ("", "y", "n"):
            break
        _LOGGER.warning("Enter y, n, or press Enter.")
    if choice == "n":
        _LOGGER.info("YASNO schedules disabled.")
    else:
        while True:
            street = input(
                "\nEnter the full street name in Ukrainian, including its prefix, "
                "exactly as shown by YASNO.\n"
                "Example: вул. Прикладна\n"
                "Kyiv street: "
            ).strip()
            house = input("House number: ").strip()
            if not street or not house:
                _LOGGER.warning("Street and house are required. Enter them again.")
                continue
            _LOGGER.info("Checking address with YASNO...")
            checked = subprocess.run(
                [
                    uv,
                    "run",
                    "--locked",
                    "--no-dev",
                    "python",
                    "-m",
                    "app.schedules.check_address",
                ],
                cwd=directory,
                env=dict(environment, YASNO_STREET=street, YASNO_HOUSE=house),
                check=False,
            )
            if checked.returncode == 0:
                break
            if checked.returncode == _RATE_LIMIT_EXIT_CODE:
                raise _DeploymentError(
                    "YASNO rate limit reached. Retry deployment later."
                )
            if checked.returncode == _ADDRESS_ERROR_EXIT_CODE:
                _LOGGER.warning("Address was not found or is ambiguous.")
            else:
                _LOGGER.warning(
                    "YASNO address verification failed; this does not mean the address is absent."
                )
            if input("Enter the address again? [y/N]: ").strip().lower() != "y":
                raise _DeploymentError(
                    "Address verification cancelled. Bot was not started."
                )
        default_history = directory / "notification-history.sqlite"
        history = input(
            f"Notification history database [{default_history}] (Enter to use default): "
        ).strip() or str(default_history)
        if not street or not house or not Path(history).is_absolute():
            raise _DeploymentError(
                "Street, house and an absolute history file path are required."
            )
        runtime_environment.update(
            YASNO_STREET=street, YASNO_HOUSE=house, NOTIFICATION_HISTORY_PATH=history
        )
    _configure_deye(runtime_environment)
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
