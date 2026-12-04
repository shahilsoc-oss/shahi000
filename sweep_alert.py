"""
Rolling 4H sweep alert bot.

Strategy:
  1. Keep a rolling window of the last MAX_CANDLES_TRACKED completed 4H candles
     per pair (default 4 = the last 16 hours). Each 4H high/low is built by us
     from the 15min candles, aligned like a standard forex chart (candles open at
     5 PM New York time and every 4 hours after; DST-aware).
  2. Watch 15min candles. When a 15min candle's wick or body touches or crosses
     the high or low of an UNTOUCHED 4H candle in that window, send a Telegram
     alert naming which 4H candle(s) were swept.
  3. Each direction (high / low) of each 4H candle alerts only once. A level
     that price already traded through before we started tracking it, or
     longer ago than MAX_ALERT_AGE_MINUTES (e.g. during quiet hours), is
     marked as swept silently instead of alerting late.

State is persisted to state.json between runs (this script is meant to be
invoked every 5 minutes by a scheduler, e.g. GitHub Actions).
"""

import os
import json
import sys
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import requests

IST = timezone(timedelta(hours=5, minutes=30))

# ---------------------------------------------------------------- settings --
BUCKET_HOURS = 4  # candle size we mark levels on

# Candle size used to detect sweeps. Must divide 60 and be offered by both data
# sources: 1, 5, 15 or 30.
BASE_MINUTES = 15
CANDLES_PER_HOUR = 60 // BASE_MINUTES

# 4H candle alignment. Standard forex charts (OANDA, TradingView forex, most
# MT4/MT5 brokers) open 4H candles at 17:00 New York time, then every 4 hours:
# 17, 21, 1, 5, 9, 13 New York time. DST is handled automatically.
# For plain UTC-aligned candles (00, 04, 08 UTC...) use "UTC" and 0.
ALIGN_TZ = "America/New_York"
ALIGN_ANCHOR_HOUR = 17

MAX_CANDLES_TRACKED = 20  # how many recent 4H candles to keep watching
MIN_CANDLES_FOR_TRUSTED_BUCKET = BUCKET_HOURS * CANDLES_PER_HOUR // 2  # needs >= half the candles
MAX_ALERT_AGE_MINUTES = 30  # sweeps older than this are marked silently, not alerted

# Enough history to always contain MAX_CANDLES_TRACKED complete 4H candles
# (plus the forming one and a possibly-truncated oldest one), and to cover the
# 8-hour quiet-hours gap.
CANDLE_OUTPUTSIZE = (MAX_CANDLES_TRACKED + 2) * BUCKET_HOURS * CANDLES_PER_HOUR
# ----------------------------------------------------------------------------

TWELVEDATA_API_KEY = os.environ["TWELVEDATA_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
OANDA_API_TOKEN = os.environ.get("OANDA_API_TOKEN")  # only required for OANDA-sourced pairs
OANDA_ENV = os.environ.get("OANDA_ENV", "practice")  # "practice" (demo, free) or "live"
OANDA_BASE = (
    "https://api-fxpractice.oanda.com/v3" if OANDA_ENV == "practice" else "https://api-fxtrade.oanda.com/v3"
)

# Which data source each pair comes from
DATA_SOURCE = {
    "XAUUSD": "twelvedata",
    "NAS100": "oanda",
}

# Symbol per source: Twelve Data format for twelvedata pairs,
# OANDA instrument name for oanda pairs.
PAIRS = {
    "XAUUSD": "XAU/USD",
    "NAS100": "NAS100_USD",
}

STATE_FILE = os.path.join(os.path.dirname(__file__), "state.json")
TD_BASE = "https://api.twelvedata.com/time_series"
_ALIGN_ZONE = ZoneInfo(ALIGN_TZ)


def utcnow():
    return datetime.now(timezone.utc)


def parse_time(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def fmt_time(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def to_ist(utc_time_str):
    return parse_time(utc_time_str).astimezone(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def range_ist(bucket_start_str):
    """e.g. '07:30-11:30 IST (2026-12-04)' for the 4H candle starting at that UTC time."""
    start = parse_time(bucket_start_str).astimezone(IST)
    end = start + timedelta(hours=BUCKET_HOURS)
    return f"{start.strftime('%H:%M')}-{end.strftime('%H:%M')} IST ({start.strftime('%Y-%m-%d')})"


def bucket_start(dt):
    """UTC start time of the 4H candle that contains dt."""
    local = dt.astimezone(_ALIGN_ZONE)
    shifted = local - timedelta(hours=ALIGN_ANCHOR_HOUR)
    floored_hour = (shifted.hour // BUCKET_HOURS) * BUCKET_HOURS
    start_local = shifted.replace(hour=floored_hour, minute=0, second=0, microsecond=0) + timedelta(
        hours=ALIGN_ANCHOR_HOUR
    )
    return start_local.astimezone(timezone.utc)


def td_get(symbols, interval, outputsize):
    resp = requests.get(
        TD_BASE,
        params={
            "symbol": ",".join(symbols),
            "interval": interval,
            "outputsize": outputsize,
            "apikey": TWELVEDATA_API_KEY,
            "timezone": "UTC",
            "order": "ASC",
        },
        timeout=20,
    )
    data = resp.json()
    if len(symbols) == 1:
        data = {symbols[0]: data}

    out = {}
    for sym in symbols:
        entry = data.get(sym, {})
        values = entry.get("values")
        if not values:
            print(f"WARNING: no data for {sym}: {entry.get('message', entry)}", file=sys.stderr)
            out[sym] = []
            continue
        out[sym] = [
            {
                "time": v["datetime"],
                "open": float(v["open"]),
                "high": float(v["high"]),
                "low": float(v["low"]),
                "close": float(v["close"]),
            }
            for v in values
        ]
    return out


def oanda_get_candles(instrument, count):
    """Fetch closed candles (BASE_MINUTES size) from OANDA's v20 API, normalized to the
    same {time, open, high, low, close} shape used for Twelve Data."""
    if not OANDA_API_TOKEN:
        print("WARNING: OANDA_API_TOKEN not set, skipping OANDA-sourced pair", file=sys.stderr)
        return []
    resp = requests.get(
        f"{OANDA_BASE}/instruments/{instrument}/candles",
        headers={"Authorization": f"Bearer {OANDA_API_TOKEN}"},
        params={"granularity": f"M{BASE_MINUTES}", "count": count, "price": "M"},
        timeout=20,
    )
    data = resp.json()
    raw_candles = data.get("candles")
    if not raw_candles:
        print(f"WARNING: no OANDA data for {instrument}: {data}", file=sys.stderr)
        return []

    out = []
    for c in raw_candles:
        if not c.get("complete"):
            continue  # OANDA tells us directly whether the candle has closed
        t = c["time"].split(".")[0]
        dt = datetime.strptime(t, "%Y-%m-%dT%H:%M:%S")
        out.append(
            {
                "time": dt.strftime("%Y-%m-%d %H:%M:%S"),
                "open": float(c["mid"]["o"]),
                "high": float(c["mid"]["h"]),
                "low": float(c["mid"]["l"]),
                "close": float(c["mid"]["c"]),
            }
        )
    return out


def send_telegram(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    resp = requests.post(
        url,
        json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"},
        timeout=20,
    )
    if resp.status_code != 200:
        print(f"Telegram send failed: {resp.text}", file=sys.stderr)


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def closed_candles(candles, interval_minutes):
    """Only candles that have actually finished, judged by elapsed time."""
    now = utcnow()
    return [
        c for c in candles
        if parse_time(c["time"]) + timedelta(minutes=interval_minutes) <= now
    ]


def process_pair(display_name, symbol, state):
    ps = state.setdefault(display_name, {})
    ps.pop("hours", None)  # drop leftovers from the old 1H state format
    ps.pop("last_5m_time", None)
    ps.setdefault("levels", [])  # [{time, high, low, high_swept, low_swept}], oldest first

    if DATA_SOURCE.get(display_name) == "oanda":
        closed = oanda_get_candles(symbol, CANDLE_OUTPUTSIZE)
    else:
        closed = closed_candles(td_get([symbol], f"{BASE_MINUTES}min", CANDLE_OUTPUTSIZE)[symbol], BASE_MINUTES)
    if not closed:
        return

    closed.sort(key=lambda c: c["time"])
    now = utcnow()

    # Tag every candle with the 4H candle it belongs to
    tagged = [(c, bucket_start(parse_time(c["time"]))) for c in closed]
    buckets = {}
    for c, bs in tagged:
        buckets.setdefault(bs, []).append(c)

    # --- Add newly completed 4H candles to the tracked window ---
    now_bucket = bucket_start(now)
    oldest_bucket = min(buckets)  # may be cut off by the fetch window, so never trust it
    trusted = [
        bs for bs in sorted(buckets)
        if bs < now_bucket and bs != oldest_bucket  # not still forming, not possibly truncated
        and len(buckets[bs]) >= MIN_CANDLES_FOR_TRUSTED_BUCKET
    ]
    newest_known = max((lvl["time"] for lvl in ps["levels"]), default=None)
    for bs in trusted[-MAX_CANDLES_TRACKED:]:
        key = fmt_time(bs)
        if newest_known is not None and key <= newest_known:
            continue  # already tracking it (or it already aged out of the window)
        cs = buckets[bs]
        ps["levels"].append(
            {
                "time": key,
                "high": max(c["high"] for c in cs),
                "low": min(c["low"] for c in cs),
                "high_swept": False,
                "low_swept": False,
            }
        )
        print(f"{display_name}: tracking new 4H candle {range_ist(key)} "
              f"high={ps['levels'][-1]['high']} low={ps['levels'][-1]['low']} (from {len(cs)} {BASE_MINUTES}min candles)")

    ps["levels"].sort(key=lambda l: l["time"])
    if len(ps["levels"]) > MAX_CANDLES_TRACKED:
        for old in ps["levels"][:-MAX_CANDLES_TRACKED]:
            print(f"{display_name}: {range_ist(old['time'])} aged out of the tracking window")
        ps["levels"] = ps["levels"][-MAX_CANDLES_TRACKED:]

    # --- Look for the first candle after each 4H candle that took out an untouched level ---
    pending = {}  # (direction, sweeping candle time) -> {"candle": c, "levels": [...]}

    def register(direction, candle, lvl):
        age = now - (parse_time(candle["time"]) + timedelta(minutes=BASE_MINUTES))
        if age <= timedelta(minutes=MAX_ALERT_AGE_MINUTES):
            group = pending.setdefault((direction, candle["time"]), {"candle": candle, "levels": []})
            group["levels"].append(lvl)
        else:
            print(f"{display_name}: {direction} of {range_ist(lvl['time'])} was already swept at "
                  f"{candle['time']} UTC (too old to alert) -- marked as swept")

    for lvl in ps["levels"]:
        lvl_start = parse_time(lvl["time"])
        after = [c for c, bs in tagged if bs > lvl_start]  # candles after that 4H candle closed
        if not lvl["high_swept"]:
            hit = next((c for c in after if c["high"] >= lvl["high"]), None)
            if hit:
                lvl["high_swept"] = True
                register("HIGH", hit, lvl)
        if not lvl["low_swept"]:
            hit = next((c for c in after if c["low"] <= lvl["low"]), None)
            if hit:
                lvl["low_swept"] = True
                register("LOW", hit, lvl)

    for (direction, _), group in sorted(pending.items(), key=lambda kv: kv[0][1]):
        c = group["candle"]
        price_key = "high" if direction == "HIGH" else "low"
        lines = "\n".join(
            f"• {range_ist(l['time'])} | level {l[price_key]}" for l in group["levels"]
        )
        msg = (
            f"<b>{display_name} - 4H {direction} swept</b>\n"
            f"Swept 4H candle(s):\n{lines}\n"
            f"{BASE_MINUTES}min candle: O {c['open']} H {c['high']} L {c['low']} C {c['close']}\n"
            f"Time: {to_ist(c['time'])}"
        )
        send_telegram(msg)
        print(f"{display_name}: {direction} sweep alert sent for {len(group['levels'])} level(s) at {c['time']}")


def in_quiet_hours():
    hour = utcnow().astimezone(IST).hour
    return hour >= 22 or hour < 6


def main():
    if in_quiet_hours():
        print("Quiet hours (10 PM - 6 AM IST) -- skipping this run, no API calls made.")
        return

    state = load_state()
    for display_name, symbol in PAIRS.items():
        try:
            process_pair(display_name, symbol, state)
        except Exception as e:
            print(f"ERROR processing {display_name}: {e}", file=sys.stderr)
    save_state(state)


if __name__ == "__main__":
    main()
