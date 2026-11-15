# Project guide

## Purpose and current behavior

home-notify-bot is a personal Telegram bot project for home notifications.
The current application validates environment configuration, writes operational
logs, and exits. It does not start a Telegram client or make network requests.
Telegram commands, message delivery, electricity schedules, Deye, and Hikvision
integrations are not implemented.

Development and checks run on macOS. Windows is the planned runtime platform,
but its instructions have not been tested. See [Setup and usage](docs/usage.md)
for platform-specific examples and detailed configuration.

## Stack and layout

Use Python 3.14 and uv. Runtime dependencies include python-telegram-bot;
development tools are Ruff, strict mypy, pytest, pytest-asyncio, and Poe the Poet.
`pyproject.toml` contains project/tool settings; `uv.lock` records exact versions.

- `app/__main__.py`: CLI entry point.
- `app/core/config.py`: configuration parsing and validation.
- `app/utils/logging.py`: console and rotating file logging.
- `app/i18n/messages.py`: translation lookup.
- `app/i18n/locales/`: packaged JSON translation catalogs.
- `tests/app/`: tests mirroring the application package layout.
- `[tool.poe.tasks]` in `pyproject.toml`: shared local and CI verification targets.
- `docs/`: detailed technical instructions.
- `logs/`: generated local logs, excluded from Git.

The project uses an installed `app` package at the repository root and the
standard root `.venv`.
Do not use an external `UV_PROJECT_ENVIRONMENT`. Each platform needs its own
virtual environment; do not copy `.venv` between macOS and Windows.

## Install and run

Run commands from the repository root:

```text
uv sync --locked
uv run python -m app
```

Set the following environment variables before starting:

- `TELEGRAM_BOT_TOKEN`: required, non-empty; whitespace-only values are invalid.
- `ALLOWED_TELEGRAM_USER_IDS`: one or more different positive decimal integers,
  separated by commas. Surrounding spaces are allowed.

`.env.example` contains fictional values. The application does not automatically
load `.env`, and configuration checks do not verify the token against Telegram.
A valid configuration produces an English INFO message on stdout and exit code 0.
Configuration errors go to stderr with exit code 1.

## Tests and code checks

Run all checks (lint, formatting, types, tests, and build):

```text
uv run --locked poe verify
```

Run a single verification target:

```text
uv run --locked poe lint
uv run --locked poe format-check
uv run --locked poe types
uv run --locked poe test
uv run --locked poe build
```

Poe tasks are defined in `pyproject.toml`. The `verify` sequence runs all targets
in order and stops at the first failure.

Run tests for a source directory or a single module:

```text
uv run pytest tests/app/core
uv run pytest tests/app/core/test_config.py
uv run pytest tests/app/test___main__.py
```

Mirror source paths beneath `tests/` and name each test module `test_` followed
by the original filename. For example, `app/core/config.py`
maps to `tests/app/core/test_config.py`; `__main__.py` maps to
`test___main__.py`. Do not create tests for empty package initializers.

Test the main behavior of public functions and important failure cases. Use
representative inputs rather than exhaustive variations. Do not call, patch,
or assert the internals of private helpers. Tests use fictional configuration
and temporary directories; keep them independent of local credentials and
avoid network requests. After changing
translation resources or package layout, build a wheel with `uv build --wheel`
and verify that translation lookup works from the built package.

## Code conventions

- Prefix private/protected functions, methods, attributes, constants, and helper
  classes with `_`. Keep public interfaces and framework-required names intact,
  including logging's `filter` and `format` methods.
- Document public application functions and methods with English Sphinx-style
  docstrings: `:param name:`, `:return:`, and `:raises ExceptionType:` as applicable.
  Keep types in annotations.
- Put the opening `"""` on its own line, start the text on the next line, and
  put the closing `"""` on its own line. Use this layout for all docstrings.

## Languages and logging

Keep source code, identifiers, comments, operational files, documentation,
CLI diagnostics, and logs in English. Bot-facing messages default to Ukrainian.
Use `translate` from `app.i18n.messages` and stable message keys.
Add languages as JSON catalogs; unknown locales and missing translated keys
fall back to Ukrainian. Missing default-language keys raise `KeyError`.

Use the standard `logging` module rather than `print`. The application logger
is `home_notify_bot`: INFO goes to stdout, WARNING/ERROR to stderr, and all
records are written to `logs/home-notify-bot.jsonl`, relative to the working
directory. JSON records contain UTC time, level, logger name, and message.
Files rotate at approximately 5 MiB, retaining up to three backups.
File logging initialization failures produce an error and exit code 1.

## Configuration and secret handling

Use type annotations compatible with strict mypy. Keep configuration parsing,
logging, and message lookup in their existing modules.
Keep README.md aligned with implemented functionality as capabilities change.

Never include tokens, raw configuration values, or entire configuration objects
in diagnostics or logs. Exclude the token field from configuration string
representations. The logger does not automatically redact arbitrary messages.
Keep credentials and real user IDs out of source, documentation, and tests.
Local `.env` variants, `.venv`, logs, caches, and build outputs are ignored;
`.env.example` remains eligible for tracking.

## Git workflow

- Create commits only when explicitly requested by the user.
- When committing a module, include its corresponding test, required
  `__init__.py` files, and related resources such as `uk.json` or `.env.example`.
- Keep unrelated staged changes out of the requested commit and preserve them
  in staging.
- Amend or rewrite an earlier commit only when explicitly requested by the user.
- The user performs all pushes. Do not run `git push`.

## Continuous integration

`.github/workflows/ci.yml` runs CI on Ubuntu and Windows with Python from
`.python-version` and the latest stable uv. It runs on pushes to main, pull
requests targeting main, and manual dispatches. Each platform runs
`uv run --locked poe verify`: uv prepares the environment and
locked dependencies, and Poe runs Ruff, formatting checks, strict mypy
for application and tests, pytest, and distribution builds. It stops at the first failure.
Actions use stable release tags; updating an Action tag is a separate change.
Only the uv dependency cache is persisted; each runner creates its own local
`.venv`.

The README badge links to the workflow and reports push runs on main.
Local checks do not establish Windows or GitHub Actions success: confirm
both platform jobs after the user pushes the workflow. No Telegram secrets,
release publication, or deployment are involved.
