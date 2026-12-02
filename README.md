# My Screeners

Runs 10 Chartink screeners (plus weekly Supertrend scans) on GitHub Actions.

- **Live page:** https://bhavinjoshih.github.io/screener/
- **Every 30 min, ~9:30 AM to 3:30 PM IST, Mon–Fri:** results refresh and the page updates itself.
- **4:15 PM IST, Mon–Fri:** results refresh on closing data, and a Telegram (and optional WhatsApp) message lists any stock that newly entered a screener.

## Settings

Settings → Secrets and variables → Actions

| Secret | What |
|---|---|
| `TELEGRAM_BOT_TOKEN` | token from @BotFather |
| `TELEGRAM_CHAT_ID` | your chat id |
| `CALLMEBOT_PHONE` | optional, WhatsApp number e.g. `919876543210` |
| `CALLMEBOT_APIKEY` | optional, key from CallMeBot |

| Variable | What |
|---|---|
| `PAGE_URL` | link added to messages |
| `NOTIFY_WHEN_EMPTY` | `1` = also message on days with no new stocks |

Screener rules are in `screener.py`. Manual run: Actions → Run screeners → Run workflow.

Technical screen only, not investment advice.
