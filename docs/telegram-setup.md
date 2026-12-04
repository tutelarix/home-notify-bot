# Telegram bot setup

This guide covers first-time Telegram setup and running the bot on macOS or
Windows. BotFather settings and recipient setup are the same on both platforms;
use the command examples for your shell. Run commands from the repository root.
See [Setup and usage](usage.md) for logging and development checks.

## 1. Create or select a bot

Open the official [@BotFather](https://t.me/BotFather) in Telegram.

For a new bot:

1. Send `/newbot`.
2. Choose a display name.
3. Choose an available username ending in `bot`.
4. Save the bot link and the API token returned by BotFather.

For an existing bot, send `/mybots`, select that bot, and open its API token
controls. Use the token belonging to the selected bot, not another bot.
The token authenticates the bot; it is different from your personal Telegram ID.

Open your bot using BotFather's link or its exact username, then press **Start**.
Creating the bot in Telegram does not start the application on your computer.

## 2. Keep the token local

Treat the token like a password. Do not put it in source code, Git commits,
screenshots, issue reports, or chat with an assistant. If exposed, revoke it
through BotFather and obtain a replacement.

Install uv and Python 3.14 if needed, then open a terminal in your checkout.

macOS (zsh):

```sh
unset UV_PROJECT_ENVIRONMENT
uv sync --locked
```

Enter the token without echoing it or placing its literal value in shell history:

```zsh
read -rs 'TELEGRAM_BOT_TOKEN?Paste the bot token and press Enter: '
export TELEGRAM_BOT_TOKEN
echo
```

Windows (PowerShell):

```powershell
Remove-Item Env:UV_PROJECT_ENVIRONMENT -ErrorAction SilentlyContinue
uv sync --locked
$token = Read-Host 'Paste the bot token' -AsSecureString
$env:TELEGRAM_BOT_TOKEN = [System.Net.NetworkCredential]::new('', $token).Password
Remove-Variable token
```

Nothing appears while you paste. Keep this terminal open for the remaining steps.
Environment variables belong to this shell session; a new terminal needs its own
configuration. The application does not automatically load `.env`.
`.env.example` contains fictional placeholders, not working credentials.

## 3. Find each recipient's Telegram user ID

1. Open [@userinfobot](https://t.me/userinfobot) in Telegram.
2. Press **Start**.
3. Copy the numeric `Id` from its reply.
4. Ask each intended recipient to repeat these steps for their own account.

This is a third-party bot, not your home bot or BotFather. It does not need your
home bot's token. Do not send it tokens, passwords, or login codes.

Use the numeric ID, such as `111111111`, not an `@username`, phone number, or
the home bot's own ID. Confirm each recipient's identity before adding their ID.
If your Telegram client already displays your numeric user ID, you can copy it
there instead.

A QR code or profile link alone does not add a user to this application's allowed
list. Configure their numeric ID as described below.

## 4. Configure allowed recipients

Replace the fictional numbers with confirmed recipient IDs. For one recipient,
use one number; for multiple recipients, separate distinct IDs with commas.

macOS (zsh):

```sh
export ALLOWED_TELEGRAM_USER_IDS='111111111,222222222'
```

Windows (PowerShell):

```powershell
$env:ALLOWED_TELEGRAM_USER_IDS = '111111111,222222222'
```

Every intended recipient must first open the bot's private chat and press
**Start**. Being listed in configuration alone does not initiate that chat.
No real recipient IDs need to be saved in the repository.

## 5. Review BotFather settings

Keep **Group Privacy / Privacy Mode enabled**. This setting controls group
messages, not private chats. The application rejects group commands regardless
of this setting; access is enforced by configured user IDs and private chat
identity checks. You do not need to add the bot to a group or make it an admin.

Optionally use `/setcommands` in BotFather, select the bot, and submit:

```text
start - Довідка та доступні команди
status - Короткий огляд
power_schedule - Графік YASNO
test - Тестове сповіщення
inverter - Стан інвертора
power_stats - Статистика за сьогодні й учора
cameras - Камери наживо
```

Include `power_schedule` when YASNO is configured, `inverter` and `power_stats`
when Deye is configured, and `cameras` when Hikvision live viewing is configured.
These Ukrainian descriptions are bot-facing text. Configuring the command menu
is optional: commands work when typed manually. The menu does not grant access. To check it, open your bot and type `/` or use
the menu button.

## 6. Run and check the bot

In the same configured terminal:

```sh
uv run python -m app
```

The process should remain running. The current application may show no startup
confirmation; verify it by sending a new command in Telegram after launch.
Pending updates are discarded at each startup.

| Command | Expected result |
| --- | --- |
| `/start` | Ukrainian help sent only to the caller. |
| `/status` | Compact overview of configured sources and relevant warnings. |
| `/power_schedule` | Detailed cached YASNO schedule for today and tomorrow. |
| `/inverter` | Cached Deye measurements, their timestamp, and freshness. |
| `/power_stats` | Current-run daily Deye counters and grid coverage, with a private day selector. |
| `/cameras` | Fresh online camera list with protected live links, sent only to the caller. |
| `/test` | A test notification per configured recipient, then API-confirmed and unconfirmed/error counts to the caller. |

With one reachable recipient, a successful `/test` produces a test notification
and a summary with one confirmed recipient and zero unconfirmed recipients. An API
confirmation does not establish that a person read the message. A timeout is
unconfirmed, not proof of non-delivery. Messages retry temporary failures up to
three total attempts per recipient, within a 30-second budget. Requests have a
five-second application timeout. Network retries wait two seconds, then five;
Telegram flood-control waits are respected; delivery stops if the required wait
cannot fit the remaining budget. Permanent rejections are not retried. Duplicates remain possible
if Telegram accepted a request whose response was lost. Summary retries do not
repeat the notifications. See [Delivery and failures](usage.md#delivery-and-failures).

Commands from an unlisted user in their own private chat receive no reply, but
trigger alerts to configured recipients. Alerts include sender ID and optional
username, with a global five-minute cooldown. Failed alert attempts also consume
the cooldown. It resets on application restart. Ordinary text does not alert.
Only test this with an account whose owner agrees to participate.

Stop with **Ctrl+C**. The bot runs while this process and the computer remain
available. Keep the terminal process running while using the bot. Graceful shutdown
may wait for bounded in-flight delivery. Exhausted attempts are not stored; no
outbound work resumes after exit. A stopped or offline computer cannot deliver
notifications.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Configuration error | Set both environment variables in the terminal that starts the application. |
| Process exits with a Telegram startup/runtime error | Verify the token belongs to this bot, internet access works, and no second instance uses it. Current diagnostics intentionally omit raw exception details. |
| Bot does not reply | Check the exact bot username, your allowed numeric ID, private chat, and send a fresh command after startup. |
| A recipient does not receive `/test` | Confirm they started the bot, have not blocked it, and their ID is configured; inspect the summary. |
| No new access alert | Check the global five-minute cooldown; only private commands from unlisted users qualify. |
| Settings disappear in a new terminal | Re-enter the environment variables; `.env` is not loaded automatically. |

Operational logs are in `logs/home-notify-bot.jsonl`, relative to the working
directory. Review logs before sharing and never share the token. Do not enable
raw Telegram/HTTP debug logging to troubleshoot token-related failures.

## References

Official Telegram documentation checked on 2026-11-15:

- [Create a bot and obtain its token](https://core.telegram.org/bots/tutorial#obtain-your-bot-token)
- [BotFather and bot settings](https://core.telegram.org/bots/features#botfather)
- [Messages received by bots and privacy mode](https://core.telegram.org/bots/faq#what-messages-will-my-bot-get)
- [Telegram user ID and username fields](https://core.telegram.org/bots/api#user)
- [Command menus and authorization](https://core.telegram.org/bots/features#commands)

Third-party service page checked on 2026-11-15:

- [User Info / @userinfobot](https://t.me/userinfobot)
