"""
Runs your Chartink screeners, saves the results for the web page, and
(with --notify) sends the stocks that are NEW since the last notification
to Telegram and/or WhatsApp.

Usage:
    python screener.py            # refresh results only (used during market hours)
    python screener.py --notify   # refresh + send notification (used after market close)
    python screener.py --intraday # refresh + alert stocks that entered since the last close (market hours)

Settings come from environment variables (set them as GitHub Actions secrets):
    TELEGRAM_BOT_TOKEN   token from @BotFather
    TELEGRAM_CHAT_ID     your chat id (see README)
    CALLMEBOT_PHONE      optional, WhatsApp number with country code, e.g. 919876543210
    CALLMEBOT_APIKEY     optional, key CallMeBot sends you on WhatsApp
    PAGE_URL             optional, link to your live screener page (added to messages)
    NOTIFY_WHEN_EMPTY    optional, "1" to also get a message on days with no new stocks
"""

import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

IST = timezone(timedelta(hours=5, minutes=30))
ROOT = Path(__file__).resolve().parent
DATA = ROOT / "docs" / "data"
LATEST = DATA / "latest.json"
BASELINE = DATA / "baseline.json"      # what was already notified
HISTORY = DATA / "history"
ALERTED = DATA / "alerted_today.json"  # intraday alerts already sent today

# ---------------------------------------------------------------- scans
SEG = {"n500": "57960", "mid": "1090585", "small": "1090587"}   # Chartink segment ids
FILTERS = "and market cap > 1000 and latest volume > 100000"


def ma(s):
    return (f"( {{{s}}} ( "
            "abs( weekly ema( weekly close , 50 ) - weekly ema( weekly close , 100 ) ) < latest close * 0.03 and "
            "abs( weekly ema( weekly close , 100 ) - weekly ema( weekly close , 150 ) ) < latest close * 0.03 and "
            "abs( weekly ema( weekly close , 150 ) - weekly ema( weekly close , 200 ) ) < latest close * 0.03 and "
            "abs( weekly ema( weekly close , 20 ) - weekly ema( weekly close , 50 ) ) < latest close * 0.03 ) )")


def macd(s):
    return (f"( {{{s}}} ( monthly macd line( 26 , 12 , 9 ) > monthly macd signal( 26 , 12 , 9 ) and "
            f"1 month ago macd line( 26 , 12 , 9 ) <= 1 month ago macd signal( 26 , 12 , 9 ) and "
            f"market cap >= 1000 and latest volume > 100000 ) )")


def st_monthly(s):
    return (f"( {{{s}}} ( monthly close > monthly supertrend( 7 , 3 ) and "
            f"1 month ago close <= 1 month ago supertrend( 7 , 3 ) {FILTERS} ) )")


def st_weekly(s):
    return (f"( {{{s}}} ( weekly close > weekly supertrend( 7 , 3 ) and "
            f"1 week ago close <= 1 week ago supertrend( 7 , 3 ) {FILTERS} ) )")


def st_weekly_last(s):
    return (f"( {{{s}}} ( 1 week ago close > 1 week ago supertrend( 7 , 3 ) and "
            f"2 weeks ago close <= 2 weeks ago supertrend( 7 , 3 ) {FILTERS} ) )")


N5 = SEG["n500"]
BB_UP = (f"( {{{N5}}} ( latest close > latest upper bollinger band( 20 , 2 ) and "
         "1 day ago close <= 1 day ago upper bollinger band( 20 , 2 ) and "
         "( latest close - latest upper bollinger band( 20 , 2 ) ) / latest upper bollinger band( 20 , 2 ) < 0.02 and "
         "latest upper bollinger band( 20 , 2 ) > latest max( 30 , 1 day ago close ) ) )")
BB_DOWN = (f"( {{{N5}}} ( latest close < latest lower bollinger band( 20 , 2 ) and "
           "1 day ago close >= 1 day ago lower bollinger band( 20 , 2 ) and "
           "( latest lower bollinger band( 20 , 2 ) - latest close ) / latest close < 0.02 and "
           "latest lower bollinger band( 20 , 2 ) < latest max( 30 , 1 day ago close ) ) )")

SCANS = {}
for k, s in SEG.items():
    SCANS[f"ma_{k}"] = ma(s)
    SCANS[f"macd_{k}"] = macd(s)
    SCANS[f"st_{k}"] = st_monthly(s)
    SCANS[f"wst_{k}"] = st_weekly(s)
    SCANS[f"wstl_{k}"] = st_weekly_last(s)

# Names used in notifications (the web page has its own labels)
NAMES = {
    "bb_n500": "Bollinger Band Blast · Nifty 500",
    "ma_n500": "Weekly EMA Squeeze · Nifty 500", "ma_mid": "Weekly EMA Squeeze · Midcap 100",
    "ma_small": "Weekly EMA Squeeze · Smallcap 100",
    "macd_n500": "Monthly MACD Cross · Nifty 500", "macd_mid": "Monthly MACD Cross · Midcap 100",
    "macd_small": "Monthly MACD Cross · Smallcap 100",
    "st_n500": "Monthly Supertrend · Nifty 500", "st_mid": "Monthly Supertrend · Midcap 100",
    "st_small": "Monthly Supertrend · Smallcap 100",
    "wst_n500": "Weekly Supertrend (this week) · Nifty 500", "wst_mid": "Weekly Supertrend (this week) · Midcap 100",
    "wst_small": "Weekly Supertrend (this week) · Smallcap 100",
    "wstl_n500": "Weekly Supertrend (last week) · Nifty 500", "wstl_mid": "Weekly Supertrend (last week) · Midcap 100",
    "wstl_small": "Weekly Supertrend (last week) · Smallcap 100",
}
ORDER = list(NAMES)

# ---------------------------------------------------------------- chartink


class Chartink:
    BASE = "https://chartink.com"

    def __init__(self):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36")
        r = self.s.get(f"{self.BASE}/screener/", timeout=30)
        r.raise_for_status()
        m = re.search(r'<meta name="csrf-token" content="([^"]+)"', r.text)
        if not m:
            raise RuntimeError("Could not find Chartink's security token; the site may have changed.")
        self.token = m.group(1)

    def run(self, clause, tries=3):
        for attempt in range(tries):
            try:
                r = self.s.post(f"{self.BASE}/screener/process",
                                data={"scan_clause": clause},
                                headers={"X-CSRF-TOKEN": self.token,
                                         "X-Requested-With": "XMLHttpRequest",
                                         "Referer": f"{self.BASE}/screener/"},
                                timeout=30)
                r.raise_for_status()
                rows = r.json().get("data")
                if rows is None:
                    raise RuntimeError(f"Unexpected reply: {r.text[:200]}")
                return [[d["nsecode"], d["name"], d["close"], d["per_chg"], d["volume"]] for d in rows]
            except Exception as e:  # noqa: BLE001
                if attempt == tries - 1:
                    raise
                print(f"  retry after error: {e}")
                time.sleep(5 * (attempt + 1))
        return []


def run_all(runner):
    """runner(clause) -> rows. Returns (results dict, list of BB upper-band symbols)."""
    results = {}
    up = runner(BB_UP)
    time.sleep(1)
    down = runner(BB_DOWN)
    seen = set()
    bb = []
    for r in sorted(up + down, key=lambda x: -x[2]):
        if r[0] not in seen:
            seen.add(r[0])
            bb.append(r)
    results["bb_n500"] = bb
    for key, clause in SCANS.items():
        time.sleep(1)  # be polite to Chartink
        results[key] = runner(clause)
        print(f"  {key}: {len(results[key])}")
    return results, [r[0] for r in up]

# ---------------------------------------------------------------- notify


def tv_link(sym, interval="W"):
    return "https://in.tradingview.com/chart/?symbol=" + urllib.parse.quote(f"NSE:{sym}") + f"&interval={interval}"


def new_entries(results, baseline):
    out = {}
    for key in ORDER:
        before = set(baseline.get(key, []))
        fresh = [r for r in results.get(key, []) if r[0] not in before]
        if fresh:
            out[key] = fresh
    return out


def esc(t):
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_messages(new, as_of, page_url, first_run=False, title="Screener update"):
    """Telegram HTML messages (split under the 4096 char limit) + plain text for WhatsApp."""
    head = f"<b>📈 {title} · {as_of}</b>\n"
    if first_run:
        head += "First run: these are all stocks currently in your screeners.\n"
    total = sum(len(v) for v in new.values())
    if not total:
        head += "No new stocks entered your screeners today."
    else:
        head += f"{total} new entr{'y' if total == 1 else 'ies'} since yesterday's close."
    blocks, plain = [], [re.sub(r"<[^>]+>", "", head)]
    for key in ORDER:
        if key not in new:
            continue
        lines = [f"\n<b>{esc(NAMES[key])}</b> ({len(new[key])} new)"]
        plain.append(f"\n*{NAMES[key]}* ({len(new[key])} new)")
        for sym, name, close, chg, _vol in new[key]:
            sign = "+" if chg > 0 else ""
            lines.append(f"• <a href=\"{tv_link(sym)}\">{esc(sym)}</a> ₹{close:,.2f} ({sign}{chg:.2f}%)")
            plain.append(f"• {sym} ₹{close:,.2f} ({sign}{chg:.2f}%)")
        blocks.append("\n".join(lines))
    tail = f"\n\n<a href=\"{page_url}\">Open screener page</a>" if page_url else ""
    if page_url:
        plain.append(f"\nScreener page: {page_url}")

    msgs, cur = [], head
    for b in blocks:
        if len(cur) + len(b) > 3800:
            msgs.append(cur)
            cur = "<i>(continued)</i>"
        cur += "\n" + b
    msgs.append(cur + tail)
    return msgs, "\n".join(plain)


def send_telegram(msgs):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (token and chat):
        print("Telegram not configured, skipping.")
        return
    for m in msgs:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          data={"chat_id": chat, "text": m, "parse_mode": "HTML",
                                "disable_web_page_preview": "true"}, timeout=30)
        if not r.ok:
            raise RuntimeError(f"Telegram error {r.status_code}: {r.text[:200]}")
    print(f"Sent {len(msgs)} Telegram message(s).")


def send_whatsapp(text):
    phone, key = os.getenv("CALLMEBOT_PHONE"), os.getenv("CALLMEBOT_APIKEY")
    if not (phone and key):
        print("WhatsApp not configured, skipping.")
        return
    # CallMeBot limits message length, so send in chunks
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) > 1500:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    for c in chunks:
        r = requests.get("https://api.callmebot.com/whatsapp.php",
                         params={"phone": phone, "text": c, "apikey": key}, timeout=30)
        if not r.ok:
            raise RuntimeError(f"WhatsApp (CallMeBot) error {r.status_code}: {r.text[:200]}")
        time.sleep(3)
    print(f"Sent {len(chunks)} WhatsApp message(s).")

# ---------------------------------------------------------------- main


def load(p, default):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return default


def intraday_alert(new, now):
    """Alert stocks that entered a screener since the last daily summary, once per stock per day."""
    today = f"{now:%Y-%m-%d}"
    alerted = load(ALERTED, {})
    if alerted.get("date") != today:
        alerted = {"date": today, "scans": {}}
    fresh = {}
    for key, rows in new.items():
        done = set(alerted["scans"].get(key, []))
        rows = [r for r in rows if r[0] not in done]
        if rows:
            fresh[key] = rows
    if not fresh:
        print("Intraday: nothing new to alert.")
        return
    msgs, plain = build_messages(fresh, now.strftime("%d %b, %I:%M %p"),
                                 os.getenv("PAGE_URL", "").strip(), title="Intraday alert")
    send_telegram(msgs)
    send_whatsapp(plain)
    for key, rows in fresh.items():
        alerted["scans"].setdefault(key, []).extend(r[0] for r in rows)
    ALERTED.write_text(json.dumps(alerted))


def main(notify=False, runner=None, now=None, intraday=False):
    now = now or datetime.now(IST)
    if runner is None:
        print("Connecting to Chartink…")
        runner = Chartink().run
    results, bb_upper = run_all(runner)

    baseline = load(BASELINE, None)
    first_run = baseline is None
    new = new_entries(results, baseline or {})

    DATA.mkdir(parents=True, exist_ok=True)
    HISTORY.mkdir(exist_ok=True)
    latest = {
        "as_of": now.isoformat(timespec="minutes"),
        "as_of_text": now.strftime("%a %d %b %Y, %I:%M %p IST"),
        "results": results,
        "bb_upper": bb_upper,
        "new": {k: [r[0] for r in v] for k, v in new.items()},
    }
    LATEST.write_text(json.dumps(latest, separators=(",", ":")))
    print(f"Saved {LATEST.relative_to(ROOT)}")

    if intraday and not notify and not first_run:
        intraday_alert(new, now)
    if notify and not os.getenv("FORCE_NOTIFY") and (HISTORY / f"{now:%Y-%m-%d}.json").exists():
        print("Already notified today; refreshed results only.")
        notify = False
    if notify:
        total = sum(len(v) for v in new.values())
        if total or first_run or os.getenv("NOTIFY_WHEN_EMPTY") == "1":
            msgs, plain = build_messages(new, now.strftime("%a %d %b %Y"),
                                         os.getenv("PAGE_URL", "").strip(), first_run, title="Daily summary")
            send_telegram(msgs)
            send_whatsapp(plain)
        else:
            print("No new stocks; no message sent.")
        # today's list becomes the new baseline
        BASELINE.write_text(json.dumps({k: [r[0] for r in v] for k, v in results.items()}))
        (HISTORY / f"{now:%Y-%m-%d}.json").write_text(json.dumps(latest, separators=(",", ":")))
    return latest


if __name__ == "__main__":
    main(notify="--notify" in sys.argv, intraday="--intraday" in sys.argv)
