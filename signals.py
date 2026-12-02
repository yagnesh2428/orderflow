#!/usr/bin/env python3
"""
Order-flow signals -> Telegram (paper alerts only; never places orders).

Setup it looks for, on completed candles (default 5-minute):
  LONG  = liquidity sweep below the recent low, close back above it, sellers trapped at the
          low (selling >= 1.5x buying in the bottom rows of the footprint) and buyers win the candle
          (delta > 0). Stop just below the sweep; target = POC, else VAH. Needs >= 1.5R.
  SHORT = the mirror image at the highs (target = POC, else VAL).

Each signal is tracked as a paper trade: Telegram exit alert on target / stop / 15:20 time exit,
and a summary after the close.

Usage:
  python signals.py                 run live (systemd starts it 09:10 IST, stops 15:35)
  python signals.py --replay DATE   print what it would have signalled on a past day (no Telegram)
  python signals.py --setup TOKEN   connect the Telegram bot (after pressing Start in the bot)
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import orderflow_viewer as of  # same folder: reuses the exact chart calculations

IST = timezone(timedelta(hours=5, minutes=30))
HOME = Path(os.environ.get("OF_HOME", "/home/flow"))
STATE_DIR = Path(os.environ.get("OF_DATA", str(HOME / "data"))) / "signals"
ENV_FILE = Path(__file__).resolve().parent / ".env"
TG_TOKEN = os.environ.get("TG_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
WATCH = [s.strip().upper() for s in os.environ.get(
    "OF_SIGNAL_LIST", "NIFTY-FUT,BANKNIFTY-FUT,RELIANCE-FUT,TCS-FUT").split(",") if s.strip()]
TF = int(os.environ.get("OF_SIGNAL_TF", "5"))
LOOKBACK = 6            # candles that define the "recent" high/low that gets swept
MIN_RR = 1.5
TRAP = float(os.environ.get("OF_TRAP", "1.5"))           # trapped side must be >= 1.5x the other side at the extreme
FIRST_SIGNAL = "09:45"  # let the day's structure form first
LAST_SIGNAL = "15:00"
TIME_EXIT = "15:20"
STOP_AT = "15:35"

log = logging.getLogger("signals")


# ---------------------------------------------------------------- telegram
def tg(text: str) -> bool:
    if not (TG_TOKEN and TG_CHAT_ID):
        log.info("[telegram not set up] %s", text.replace("\n", " | "))
        return False
    data = urllib.parse.urlencode({"chat_id": TG_CHAT_ID, "text": text,
                                   "disable_web_page_preview": "true"}).encode()
    for attempt in range(3):
        try:
            with urllib.request.urlopen(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                                        data=data, timeout=15) as r:
                return r.status == 200
        except Exception as e:
            log.warning("Telegram send failed (%s), attempt %d", e, attempt + 1)
            time.sleep(3)
    return False


def setup(token: str) -> int:
    """Find the chat that pressed Start, save token + chat id into .env, send a test message."""
    if not re.match(r"^\d+:[A-Za-z0-9_-]{20,}$", token):
        print("That does not look like a BotFather token (should be like 123456:ABC...).")
        return 1
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20) as r:
            upd = json.load(r)
    except Exception as e:
        print("Could not reach Telegram with that token:", e)
        return 1
    chats = [u.get("message", {}).get("chat", {}).get("id") for u in upd.get("result", [])]
    chats = [c for c in chats if c]
    if not chats:
        print("No messages found. Open your new bot in Telegram, press START (or send 'hi'), then run this again.")
        return 1
    chat = str(chats[-1])
    lines = [l for l in ENV_FILE.read_text().splitlines() if not l.startswith(("TG_TOKEN=", "TG_CHAT_ID="))]
    lines += [f"TG_TOKEN={token}", f"TG_CHAT_ID={chat}"]
    ENV_FILE.write_text("\n".join(lines) + "\n")
    global TG_TOKEN, TG_CHAT_ID
    TG_TOKEN, TG_CHAT_ID = token, chat
    ok = tg("✅ Order Flow Signals connected.\nYou'll get paper-trade alerts for: " + ", ".join(WATCH))
    print("Saved. Test message sent." if ok else "Saved, but the test message failed.")
    return 0 if ok else 1


# ---------------------------------------------------------------- signal logic
def hm(t: str) -> int:
    h, m = t.split(":")[:2]
    return int(h) * 60 + int(m)


def fmt(p: float) -> str:
    return f"{p:,.2f}"


def check_candle(d: dict, i: int) -> dict | None:
    """Return a signal for completed candle i of build() output d, or None."""
    cs = d["candles"]
    if i < LOOKBACK:
        return None
    c = cs[i]
    if not (hm(FIRST_SIGNAL) <= hm(c["t"]) <= hm(LAST_SIGNAL)):
        return None
    prev = cs[i - LOOKBACK:i]
    lo, hi = min(p["l"] for p in prev), max(p["h"] for p in prev)
    row, poc, vah, val = d["row"], d["poc"], d["vah"] + d["row"], d["val"]
    fp = c["fp"]  # [[level, sell, buy], ...] low -> high
    if len(fp) < 3 or c["v"] <= 0:
        return None
    lo_s, lo_b = sum(f[1] for f in fp[:2]), sum(f[2] for f in fp[:2])
    hi_s, hi_b = sum(f[1] for f in fp[-2:]), sum(f[2] for f in fp[-2:])

    # LONG: swept recent low, closed back above it, sellers trapped at the low, buyers won the bar
    if c["l"] < lo and c["c"] > lo and c["delta"] > 0 and lo_s >= TRAP * max(lo_b, 1):
        entry, stop = c["c"], c["l"] - row
        for name, tgt in (("POC", poc), ("VAH", vah)):
            if tgt and tgt > entry and (tgt - entry) >= MIN_RR * (entry - stop):
                return {"side": "LONG", "entry": entry, "stop": stop, "target": tgt, "tname": name,
                        "level": lo, "trapped": (lo_s, lo_b), "t": c["t"], "delta": c["delta"]}
    # SHORT: swept recent high, closed back below it, buyers trapped at the high, sellers won the bar
    if c["h"] > hi and c["c"] < hi and c["delta"] < 0 and hi_b >= TRAP * max(hi_s, 1):
        entry, stop = c["c"], c["h"] + row
        for name, tgt in (("POC", poc), ("VAL", val)):
            if tgt and tgt < entry and (entry - tgt) >= MIN_RR * (stop - entry):
                return {"side": "SHORT", "entry": entry, "stop": stop, "target": tgt, "tname": name,
                        "level": hi, "trapped": (hi_b, hi_s), "t": c["t"], "delta": c["delta"]}
    return None


def signal_text(sym: str, s: dict) -> str:
    risk = abs(s["entry"] - s["stop"])
    rr = abs(s["target"] - s["entry"]) / risk if risk else 0
    long_ = s["side"] == "LONG"
    a, b = s["trapped"]
    end = (datetime.strptime(s["t"], "%H:%M") + timedelta(minutes=TF)).strftime("%H:%M")
    return (f"{'🟢 LONG' if long_ else '🔴 SHORT'}  {sym}  (paper)\n"
            f"Entry ~{fmt(s['entry'])} | Stop {fmt(s['stop'])} | Target {fmt(s['target'])} ({s['tname']})\n"
            f"Risk {risk:.2f} → reward {abs(s['target'] - s['entry']):.2f} ({rr:.1f}R)\n"
            f"Why: swept the recent {'low' if long_ else 'high'} {fmt(s['level'])} and closed back "
            f"{'above' if long_ else 'below'}; {fmt_v(a)} "
            f"{'sold' if long_ else 'bought'} vs {fmt_v(b)} {'bought' if long_ else 'sold'} at the "
            f"{'low' if long_ else 'high'} (trapped); candle delta {s['delta']:+,}\n"
            f"{s['t']}–{end} IST candle · buy/sell estimated · not advice")


def fmt_v(v: float) -> str:
    a = abs(v)
    return f"{v/1e7:.1f}Cr" if a >= 1e7 else f"{v/1e5:.1f}L" if a >= 1e5 else f"{v/1e3:.1f}k" if a >= 1e3 else f"{v:.0f}"


def ticks(sym: str, date: str) -> list:
    p = of.day_file(sym, date)
    return of.load_ticks(p) if p else []


# ---------------------------------------------------------------- state
def load_state(date: str) -> dict:
    p = STATE_DIR / f"state_{date}.json"
    if p.exists():
        return json.loads(p.read_text())
    return {"sent": [], "open": {}, "closed": [], "summary_sent": False}


def save_state(date: str, st: dict):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / f"state_{date}.json").write_text(json.dumps(st, indent=1))


def close_trade(sym: str, tr: dict, price: float, why: str, st: dict):
    pts = (price - tr["entry"]) if tr["side"] == "LONG" else (tr["entry"] - price)
    risk = abs(tr["entry"] - tr["stop"]) or 1
    tr.update(exit=price, why=why, pts=round(pts, 2), r=round(pts / risk, 2))
    st["closed"].append({"sym": sym, **tr})
    icon = {"TARGET": "✅", "STOP": "❌", "TIME": "⏱"}[why]
    tg(f"{icon} {why} {sym} {tr['side']} (paper)\nExit {fmt(price)} · {pts:+.2f} pts ({tr['r']:+.1f}R)")


def step(date: str, now_hm: str, st: dict, live: bool = True):
    for sym in WATCH:
        # 1) manage the open paper trade: check every price since the last check
        tr = st["open"].get(sym)
        if tr:
            rows = ticks(sym, date)
            for r in rows:
                if r[0] <= tr["seen"] or r[0] < of.OPEN_S:
                    continue
                price = r[1]
                if (price <= tr["stop"]) if tr["side"] == "LONG" else (price >= tr["stop"]):
                    close_trade(sym, tr, tr["stop"], "STOP", st)
                    break
                if (price >= tr["target"]) if tr["side"] == "LONG" else (price <= tr["target"]):
                    close_trade(sym, tr, tr["target"], "TARGET", st)
                    break
            if "why" not in tr:
                if rows:
                    tr["seen"] = rows[-1][0]
                if hm(now_hm) >= hm(TIME_EXIT) and rows:
                    close_trade(sym, tr, rows[-1][1], "TIME", st)
            if "why" in tr:
                del st["open"][sym]
        # 2) look for a new signal on the latest COMPLETED candle
        if sym in st["open"] or not of.day_file(sym, date):
            continue
        try:
            d = of.build(sym, date, TF, of.default_row(sym, date))
        except Exception as e:
            log.warning("build failed for %s: %s", sym, e)
            continue
        cs = d.get("candles") or []
        done = [k for k, c in enumerate(cs) if hm(c["t"]) + TF <= hm(now_hm)]
        if not done:
            continue
        i = done[-1]
        key = f"{sym}@{cs[i]['t']}"
        if key in st["sent"]:
            continue
        sig = check_candle(d, i)
        st["sent"].append(key)
        if sig:
            tg(signal_text(sym, sig))
            st["open"][sym] = {**{k: sig[k] for k in ("side", "entry", "stop", "target", "t")},
                               "seen": (hm(sig["t"]) + TF) * 60 - 1}


def summary(st: dict) -> str:
    cl = st["closed"]
    if not cl:
        return "📊 Order-flow paper summary: no signals today."
    wins = sum(1 for t in cl if t["pts"] > 0)
    lines = [f"📊 Order-flow paper summary: {len(cl)} trades, {wins} won, {len(cl) - wins} lost, "
             f"total {sum(t['r'] for t in cl):+.1f}R"]
    for t in cl:
        lines.append(f"• {t['t']} {t['sym']} {t['side']} → {t['why']} {t['pts']:+.2f} pts ({t['r']:+.1f}R)")
    return "\n".join(lines)


# ---------------------------------------------------------------- run modes
def run_live() -> int:
    date = datetime.now(IST).strftime("%Y-%m-%d")
    st = load_state(date)
    log.info("Signals running for %s on %d-min candles", ", ".join(WATCH), TF)
    while True:
        now = datetime.now(IST)
        now_hm = now.strftime("%H:%M")
        step(date, now_hm, st)
        save_state(date, st)
        if hm(now_hm) >= hm("15:30"):
            if not st["summary_sent"]:
                tg(summary(st))
                st["summary_sent"] = True
                save_state(date, st)
            if hm(now_hm) >= hm(STOP_AT):
                return 0
        time.sleep(20)


def run_replay(date: str) -> int:
    """Walk through a past day minute by minute and print what would have been sent."""
    global TG_TOKEN
    TG_TOKEN = ""  # never send during a replay
    full = {sym: ticks(sym, date) for sym in WATCH}
    if not any(full.values()):
        print("No data for", date, "for", ", ".join(WATCH))
        return 1
    st = {"sent": [], "open": {}, "closed": [], "summary_sent": False}
    real = of.load_ticks
    path_sym = {str(of.day_file(sym, date)): sym for sym in WATCH if of.day_file(sym, date)}
    try:
        for minute in range(hm("09:16"), hm("15:31")):
            cut = minute * 60
            of.load_ticks = lambda p, cut=cut: [r for r in full.get(path_sym.get(str(p), ""), []) if r[0] < cut]
            step(date, f"{minute // 60:02d}:{minute % 60:02d}", st, live=False)
    finally:
        of.load_ticks = real
    print(summary(st))
    return 0


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if len(sys.argv) >= 3 and sys.argv[1] == "--setup":
        return setup(sys.argv[2].strip())
    if len(sys.argv) >= 3 and sys.argv[1] == "--replay":
        return run_replay(sys.argv[2])
    if datetime.now(IST).weekday() >= 5:
        return 0
    return run_live()


if __name__ == "__main__":
    sys.exit(main())
