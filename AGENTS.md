# Project guide

## Purpose and current behavior

home-notify-bot is a private Telegram bot for home notifications. It validates
configuration at startup and uses long polling. See
[Commands and access](docs/usage.md#commands-and-access) for the current commands.
Private commands from unauthorized senders generate alerts to configured
recipients, limited globally to once per 300 seconds.
Other rejected updates produce no replies or alerts.
Outbound messages use independent per-recipient delivery with up to three attempts
and a 30-second total budget. See [Delivery and failures](docs/usage.md#delivery-and-failures)
for retry policy, ambiguous outcomes, and shutdown behavior.

Development runs on macOS; CI runs checks on Ubuntu and Windows. See [Setup and usage](docs/usage.md)
for platform-specific examples and detailed configuration.

## Stack and layout

Use Python 3.14 and uv. Runtime dependencies include python-telegram-bot;
development tools are Ruff, strict mypy, pytest, pytest-asyncio, and Poe the Poet.
`pyproject.toml` contains project/tool settings; `uv.lock` records exact versions.

- `app/__main__.py`: CLI entry point.
- `app/bot/delivery.py`: bounded single-message and concurrent recipient delivery.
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

The runtime uses a token and an allowlist of user IDs from environment variables.
See [Configuration](docs/usage.md#configuration) for validation rules, shell
examples, and exit behavior, and [Telegram bot setup](docs/telegram-setup.md)
for BotFather and recipient setup. Normal shutdown returns exit code 0.

## Implementation and review

- Before implementation, trace the current behavior and agree on what to reuse.
  Identify the source, interpretation, and confirmation rule for each relevant
  state. Use the same rule when another integration reports the same state.
  Agree on any intentional difference and its user-visible effect in the plan.
- Keep runtime state in memory by default. Before adding persistence, agree on
  the requirement that spans runs, the minimum data needed, and the behavior on
  startup, restart, and shutdown. Include a representative acceptance scenario
  for each decision.
- If a technical or platform limitation requires a change to the requested
  behavior or a user-visible trade-off, explain the limitation. Present the
  feasible options, describe what the user would experience with each one,
  and recommend an option. Get the user's approval before implementing the
  affected behavior.
- Confirm ambiguous or conflicting requirements with the user. Obtain explicit
  approval before changing an agreed requirement or adding a new one, including
  when an independent review proposes the change.

- After each implementation step, have separate agents run at least two
  independent review passes with the full scope below.
- Verify each finding with a reproduction or concrete evidence. Check the
  agreed requirements and documented limitations before assessing the impact
  for supported use cases, expected scale, and project complexity. If a
  finding covered by an approved limitation also affects a supported scenario,
  assess that scenario separately.
- Fix confirmed important defects within the agreed scope. Verify each fix
  through the affected entry point and check the result the user would see.
- Gather rare findings from both review passes and present them together. For
  each case, explain the conditions, the user-visible impact, and the effort
  and regression risk of a fix. Recommend fixing or deferring it. Wait for
  the user's explicit decision before applying the fix or treating the case as
  an accepted limitation. Continue independent work while waiting.
- Use `/review` with **Review uncommitted changes** for each pass. Review the
  entire uncommitted working tree, including staged, unstaged, and relevant
  untracked changes. Check interactions across all changes and with existing
  code, including relevant failure paths. Run a full independent review before
  handing off and repeat it after every round of fixes, even when the targeted
  checks pass.
- Handoff is ready when the final full review finds no unresolved confirmed
  issues other than exceptions the user explicitly agreed to leave open. If
  resolving a finding would change the agreed scope, get the user's decision.
  Record lasting exceptions under known limitations in the relevant integration
  section of [the usage guide](docs/usage.md). Use a shared section for behavior
  that affects multiple integrations. Include the conditions, code location,
  user-visible impact, and reason for accepting each exception. Link to the
  permanent entry from task notes and share it with later reviewers and in the
  handoff.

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

Run reusable component tests with their own dependencies and use domain data
and results in their assertions. Keep Telegram-specific tests with the bot and
delivery code. When testing how components are connected, create the bot
through its normal application factory and substitute the source readers and
Telegram transport.

In bot behavior tests, build expected localized messages from explicit
translation keys and test their values, structure, and delivery as relevant.
Use literal translated text only when testing localization or specific approved
wording.

## Code conventions

- Replace numeric literals that encode behavior or policy with descriptive named
  constants. Include units in names where relevant, such as `_ACCESS_ALERT_COOLDOWN_SECONDS`.
  Prefix internal constants with `_`; ordinary structural values such as zero
  and one do not require constants unless they carry domain meaning.
- Prefix private/protected functions, methods, attributes, constants, and helper
  classes with `_`. Keep public interfaces and framework-required names intact,
  including logging's `filter` and `format` methods.
- Store internal instance state in attributes prefixed with `_`, even when other
  modules need to read it. Expose read access through public `@property` methods
  without setters unless mutation is explicitly required. For example,
  `SourceError` stores `_category` and exposes `category`. Reading a value from
  another module does not by itself justify a directly writable public attribute.
  Public fields in explicit data models (such as frozen dataclasses), enum
  members, and framework-required attributes are intentional exceptions.
  During review, inspect assignments to `self.<name>` as well as function names;
  document intentional public attributes rather than assuming they are internal.
- Document public application functions and methods with English Sphinx-style
  docstrings: `:param name:`, `:return:`, and `:raises ExceptionType:` as applicable.
  Keep types in annotations.
- Put the opening `"""` on its own line, start the text on the next line, and
  put the closing `"""` on its own line. Use this layout for all docstrings.

## Component boundaries

- Design existing and future components for independent use. Keep their clients,
  models, and domain logic importable and testable on their own so they can be
  packaged for other projects. YASNO and Deye are examples of this rule.
- Decode and validate source data and apply domain rules in the owning component.
  Expose typed results with unavailable values represented explicitly so the bot
  can render them directly.
- Keep dependencies pointing from the application to the reusable components.
  Connect components at the application boundary and pass configuration and
  services through explicit parameters or small interfaces. Keep Telegram and
  bot-specific formatting, translations, and delivery at that boundary.
- Reuse shared utilities when they can stay independent of the components that
  use them.

## Languages and logging

Keep source code, identifiers, comments, operational files, documentation,
CLI diagnostics, and logs in English. Bot-facing messages default to Ukrainian.
Use `translate` from `app.i18n.messages` and stable message keys.
Add languages as JSON catalogs; unknown locales and missing translated keys
fall back to Ukrainian. Missing default-language keys raise `KeyError`.

Before implementing a new feature or changing an existing one, show the user
every new or changed notification template and get their approval. Include the
exact wording, icons, and layout. Preserve previously approved templates unless
the user approves a specific change.

Use the standard `logging` module rather than `print`, with application logger
`home_notify_bot`. See [Operational logs](docs/usage.md#operational-logs) for
console routing, JSONL format, file location, rotation, and initialization errors.

## Configuration and secret handling

Use type annotations compatible with strict mypy. Keep configuration parsing,
logging, and message lookup in their existing modules.
Review the root README and any README files that cover an area you change.
Update affected README sections in the same change when functionality, setup,
commands, or user workflows change. Periodically check the project's README
files against the current implementation and detailed guides, and fix outdated
instructions, descriptions, and links.
Describe only implemented capabilities in bot messages and usage instructions.
Do not list unsupported or planned features there as disconnected or unavailable.
Report an integration failure or disconnected state only after that integration
exists. Plans and technical proposals may describe future capabilities when
explicitly labeled as planned.
Keep Telegram setup instructions platform-neutral and separate shell-specific
commands for macOS and Windows.

Never include tokens or entire configuration objects in terminal prompts,
diagnostics, or logs. Keep raw configuration values out of diagnostics and logs.
In terminal prompts, indicate whether settings are configured without echoing
their values. Exclude the token field from configuration string representations.
The logger does not automatically redact arbitrary messages.

Interactive deployment may show the absolute YASNO history database path as
the proposed default and selected path during first setup, the current path
when editing it, and the path to keep in the reset confirmation. On repeat
starts, report only whether YASNO history is configured.

Keep credentials and real user IDs out of source, documentation, and tests.
Keep private information out of source code, release titles, and release
descriptions. Use generic labels or fictional values in place of real camera
names, personal details, local network addresses, and private file paths.
Local `.env` variants, `.venv`, logs, caches, and build outputs are ignored;
`.env.example` remains eligible for tracking.

## Git workflow

- Create commits only when explicitly requested by the user.
- When committing a module, include only test and resource changes related to
  the agreed task, along with required `__init__.py` files. Related resources may
  include `uk.json` or `.env.example`; do not include unrelated changes merely
  because they are in a corresponding test or resource file.
- Leave unrelated changes untouched, including changes already staged. Exclude
  them from the requested commit and preserve their staging state.
- Verify the exact content intended for each commit. For a partial commit from a
  mixed working tree, run the relevant checks on an isolated copy of the
  candidate applied to its parent. Include required dependencies and, when
  moving files, include the new paths, removal of the old paths, and updated
  imports in the same commit.
- Amend or rewrite an earlier commit only when explicitly requested by the user.
- The user performs all pushes. Do not run `git push`.

### Privacy checks before publication

The publication review covered the default branch, all release tags and source
archives, release descriptions, and GitHub Actions history. Repeat these checks
before making the repository public:

- In a new clone, set the local Git email to the committer's own GitHub-provided
  noreply address. Check author and committer addresses throughout the history
  that will be published.
- Run Gitleaks with redacted output on the working tree and on all branches and
  tags. Search every published revision's tracked files and commit messages for
  household addresses, personal emails, device identifiers, and chat IDs.
  Include source code, documentation, test fixtures, and evidence files. Keep
  the actual search values and private backups outside the repository.
- After a rewrite, compare the remote branch and tag targets with the reviewed
  copy. Verify the existing releases and their source archives. Use tag links
  in release notes so links still open the intended version.
- Check Actions metadata and GitHub Repository Activity for references to old
  commits. Deleting a workflow run does not delete its Git commit. If GitHub
  still serves sensitive content at a known revision, report that separately
  before the owner decides whether to make the repository public. See
  [GitHub's guidance on removing sensitive data](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository).

## Continuous integration

[CI workflow](.github/workflows/ci.yml) runs the shared verification sequence on
Ubuntu and Windows. See [Verification](docs/usage.md#verification) for the checks
and local commands, and [Platform status](docs/usage.md#platform-status) for the
verification boundaries.

Workflow details not covered by the usage guide:

- CI uses Python from `.python-version` and the latest stable uv. Triggers are
  pushes to main, pull requests targeting main, and manual dispatches.
- Actions use stable release tags; updating an Action tag is a separate change.
- Only the uv dependency cache is persisted; each runner creates its own local
  `.venv`.
- The README badge reports push runs on main. Local checks do not establish
  GitHub Actions success: confirm both platform jobs after the user pushes.
- CI uses no Telegram secrets and performs no release publication or deployment.
