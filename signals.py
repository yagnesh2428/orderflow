#!/usr/bin/env python3
"""
Order-flow signals -> Telegram (paper alerts only; never places orders).

Setup (completed candles, default 5-minute):
  LONG  = liquidity sweep below the recent low, close back above it, sellers trapped at the
          low (selling >= 1.5x buying in the bottom rows of the footprint) and buyers win the
          candle (delta > 0). Stop just below the sweep; target = POC, else VAH. Needs >= 1.5R.
  SHORT = the mirror image at the highs (target = POC, else VAL).

Protection built in:
  * Trend filter: only trades in the direction of the recent daily trend (OF_BIAS=AUTO), or a
    fixed direction (LONG / SHORT / BOTH).
  * Event filter: no new signals in the windows listed in events.csv (e.g. RBI policy).
  * Risk rules: max trades per day, stop for the day after a daily loss limit (in R) or after
    N losses in a row.
  * Honest results: every paper trade is scored in rupees for OF_LOTS lots, after brokerage,
    STT, exchange charges, SEBI fee, stamp duty, GST and slippage, and kept in a ledger.

Usage:
  python signals.py                 run live (systemd starts it 09:10 IST, stops 15:35)
  python signals.py --replay DATE   what it would have sent on a past day (no Telegram, no ledger)
  python signals.py --setup TOKEN   connect the Telegram bot (after pressing Start in the bot)
  python signals.py --report        print the all-time paper scorecard
"""
from __future__ import annotations

import csv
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
APP_DIR = Path(__file__).resolve().parent
HOME = Path(os.environ.get("OF_HOME", "/home/flow"))
DATA = Path(os.environ.get("OF_DATA", str(HOME / "data")))
STATE_DIR = DATA / "signals"
LEDGER = STATE_DIR / "trades.csv"
ENV_FILE = APP_DIR / ".env"
EVENTS_FILE = APP_DIR / "events.csv"
TG_TOKEN = os.environ.get("TG_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()

WATCH = [s.strip().upper() for s in os.environ.get(
    "OF_SIGNAL_LIST", "NIFTY-FUT,BANKNIFTY-FUT,RELIANCE-FUT,TCS-FUT").split(",") if s.strip()]
TF = int(os.environ.get("OF_SIGNAL_TF", "5"))
LOTS = int(os.environ.get("OF_LOTS", "5"))
BIAS = os.environ.get("OF_BIAS", "AUTO").strip().upper()        # AUTO / LONG / SHORT / BOTH
MAX_TRADES_DAY = int(os.environ.get("OF_MAX_TRADES_DAY", "3"))
MAX_LOSS_R_DAY = float(os.environ.get("OF_MAX_LOSS_R_DAY", "2"))  # stop for the day at -2R
MAX_LOSSES_IN_ROW = int(os.environ.get("OF_MAX_LOSSES_IN_ROW", "2"))
SLIPPAGE_PCT = float(os.environ.get("OF_SLIPPAGE_PCT", "0.01"))  # per side, % of price
TRAP = float(os.environ.get("OF_TRAP", "1.5"))  # trapped side >= 1.5x the other side at the extreme
LOOKBACK = 6            # candles that define the "recent" high/low that gets swept
MIN_RR = 1.5
FIRST_SIGNAL = "09:45"  # let the day's structure form first
LAST_SIGNAL = "15:00"
TIME_EXIT = "15:20"
STOP_AT = "15:35"

# Charges for NSE futures (checked 2 Dec 2026): Dhan brokerage Rs 20 per order;
# STT 0.05% sell side (from 1 Apr 2026); NSE transaction 0.00183% both sides (from 1 Mar 2026);
# SEBI fee Rs 10 per crore both sides; stamp duty 0.002% buy side; GST 18% on
# brokerage + transaction + SEBI fee.
BROKERAGE_PER_ORDER = 20.0
STT_SELL = 0.0005
NSE_TXN = 0.0000183
SEBI_FEE = 0.000001
STAMP_BUY = 0.00002
GST = 0.18

log = logging.getLogger("signals")
REPLAY = False


# ---------------------------------------------------------------- telegram
def tg(text: str) -> bool:
    if REPLAY or not (TG_TOKEN and TG_CHAT_ID):
        log.info("[telegram] %s", text.replace("\n", " | "))
        if REPLAY:
            print("TG> " + text.replace("\n", "\n    "))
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
    ok = tg("✅ Order Flow Signals connected.\n"
            f"Paper alerts for: {', '.join(WATCH)}\n"
            f"Sized at {LOTS} lots, results shown after all charges.")
    print("Saved. Test message sent." if ok else "Saved, but the test message failed.")
    return 0 if ok else 1


# ---------------------------------------------------------------- helpers
def hm(t: str) -> int:
    h, m = t.split(":")[:2]
    return int(h) * 60 + int(m)


def fmt(p: float) -> str:
    return f"{p:,.2f}"


def rupees(v: float) -> str:
    return f"-₹{abs(v):,.0f}" if v < 0 else f"₹{v:,.0f}"


def fmt_v(v: float) -> str:
    a = abs(v)
    return f"{v/1e7:.1f}Cr" if a >= 1e7 else f"{v/1e5:.1f}L" if a >= 1e5 else f"{v/1e3:.1f}k" if a >= 1e3 else f"{v:.0f}"


def ticks(sym: str, date: str) -> list:
    p = of.day_file(sym, date)
    return of.load_ticks(p) if p else []


def lot_sizes() -> dict[str, int]:
    """Lot sizes from the recorder's daily copy of Dhan's instrument list (newest file)."""
    for p in sorted((DATA / "reference").glob("instruments_*.json"), reverse=True):
        try:
            return {i[0]: int(i[4]) for i in json.loads(p.read_text()) if len(i) >= 5 and i[4]}
        except Exception:
            continue
    return {}


def charges(side: str, entry: float, exit_: float, qty: int) -> float:
    """All statutory + broker charges for one round trip (entry and exit), in rupees."""
    buy_px, sell_px = (entry, exit_) if side == "LONG" else (exit_, entry)
    buy_val, sell_val = buy_px * qty, sell_px * qty
    turnover = buy_val + sell_val
    brokerage = 2 * BROKERAGE_PER_ORDER
    txn = NSE_TXN * turnover
    sebi = SEBI_FEE * turnover
    return brokerage + STT_SELL * sell_val + txn + sebi + STAMP_BUY * buy_val + GST * (brokerage + txn + sebi)


def slippage(entry: float, exit_: float, qty: int) -> float:
    return (entry + exit_) * SLIPPAGE_PCT / 100 * qty


# ---------------------------------------------------------------- filters
def load_events() -> list[tuple[str, int, int, str]]:
    out = []
    try:
        for row in csv.reader(EVENTS_FILE.read_text().splitlines()):
            if not row or row[0].startswith("#") or len(row) < 4:
                continue
            out.append((row[0].strip(), hm(row[1]), hm(row[2]), row[3].strip()))
    except FileNotFoundError:
        pass
    return out


def event_block(date: str, t: str) -> str | None:
    for d, a, b, why in load_events():
        if d == date and a <= hm(t) < b:
            return why
    return None


def daily_bias(sym: str, date: str) -> tuple[str, str]:
    """Direction allowed today. AUTO uses the recorded daily closes before today."""
    if BIAS in ("LONG", "SHORT", "BOTH"):
        return BIAS, f"set to {BIAS}"
    closes = []
    for d in of.dates(sym):
        if d >= date:
            continue
        rows = ticks(sym, d)
        if rows:
            closes.append(rows[-1][1])
        if len(closes) >= 6:
            break
    if len(closes) < 6:
        return "BOTH", f"trend unknown (only {len(closes)} recorded days)"
    last, avg5, five_ago = closes[0], sum(closes[:5]) / 5, closes[5]
    if last > avg5 and last > five_ago:
        return "LONG", "uptrend (above 5-day average)"
    if last < avg5 and last < five_ago:
        return "SHORT", "downtrend (below 5-day average)"
    return "BOTH", "no clear trend"


# ---------------------------------------------------------------- signal logic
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


def signal_text(sym: str, s: dict, lot: int, bias_note: str) -> str:
    qty = LOTS * lot
    risk = abs(s["entry"] - s["stop"])
    reward = abs(s["target"] - s["entry"])
    rr = reward / risk if risk else 0
    cost_stop = charges(s["side"], s["entry"], s["stop"], qty) + slippage(s["entry"], s["stop"], qty)
    cost_tgt = charges(s["side"], s["entry"], s["target"], qty) + slippage(s["entry"], s["target"], qty)
    long_ = s["side"] == "LONG"
    a, b = s["trapped"]
    end = (datetime.strptime(s["t"], "%H:%M") + timedelta(minutes=TF)).strftime("%H:%M")
    return (f"{'🟢 LONG' if long_ else '🔴 SHORT'}  {sym}  (paper)\n"
            f"Entry ~{fmt(s['entry'])} | Stop {fmt(s['stop'])} | Target {fmt(s['target'])} ({s['tname']})\n"
            f"Size: {LOTS} lots × {lot} = {qty} qty\n"
            f"If stopped: {rupees(-(risk * qty + cost_stop))} · If target: {rupees(reward * qty - cost_tgt)} "
            f"(after charges) · {rr:.1f}R\n"
            f"Why: swept the recent {'low' if long_ else 'high'} {fmt(s['level'])} and closed back "
            f"{'above' if long_ else 'below'}; {fmt_v(a)} {'sold' if long_ else 'bought'} vs {fmt_v(b)} "
            f"{'bought' if long_ else 'sold'} at the {'low' if long_ else 'high'} (trapped); "
            f"candle delta {s['delta']:+,}; trend: {bias_note}\n"
            f"{s['t']}–{end} IST candle · buy/sell estimated · not advice")


# ---------------------------------------------------------------- state & ledger
def new_state() -> dict:
    return {"sent": [], "open": {}, "closed": [], "summary_sent": False, "halted": None, "bias": {}}


def load_state(date: str) -> dict:
    p = STATE_DIR / f"state_{date}.json"
    if p.exists():
        st = json.loads(p.read_text())
        for k, v in new_state().items():
            st.setdefault(k, v)
        return st
    return new_state()


def save_state(date: str, st: dict):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / f"state_{date}.json").write_text(json.dumps(st, indent=1))


LEDGER_COLS = ["date", "symbol", "side", "time", "entry", "exit", "result", "points", "R",
               "qty", "gross_rs", "charges_rs", "slippage_rs", "net_rs"]


def ledger_rows() -> list[dict]:
    if not LEDGER.exists():
        return []
    with LEDGER.open(newline="") as f:
        return list(csv.DictReader(f))


def append_ledger(row: dict):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    new = not LEDGER.exists()
    with LEDGER.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LEDGER_COLS)
        if new:
            w.writeheader()
        w.writerow(row)


def close_trade(sym: str, tr: dict, price: float, why: str, st: dict, date: str):
    long_ = tr["side"] == "LONG"
    pts = (price - tr["entry"]) if long_ else (tr["entry"] - price)
    risk = abs(tr["entry"] - tr["stop"]) or 1
    qty = tr["qty"]
    gross = pts * qty
    chg = charges(tr["side"], tr["entry"], price, qty)
    slip = slippage(tr["entry"], price, qty)
    net = gross - chg - slip
    tr.update(exit=price, why=why, pts=round(pts, 2), r=round(pts / risk, 2), net=round(net, 2))
    st["closed"].append({"sym": sym, **tr})
    if not REPLAY:
        append_ledger({"date": date, "symbol": sym, "side": tr["side"], "time": tr["t"],
                       "entry": tr["entry"], "exit": price, "result": why, "points": round(pts, 2),
                       "R": round(pts / risk, 2), "qty": qty, "gross_rs": round(gross, 2),
                       "charges_rs": round(chg, 2), "slippage_rs": round(slip, 2), "net_rs": round(net, 2)})
    icon = {"TARGET": "✅", "STOP": "❌", "TIME": "⏱"}[why]
    tg(f"{icon} {why} {sym} {tr['side']} (paper)\n"
       f"Exit {fmt(price)} · {pts:+.2f} pts ({tr['r']:+.1f}R)\n"
       f"Net {rupees(net)} after {rupees(chg)} charges + {rupees(slip)} slippage ({qty} qty)")


def risk_block(st: dict) -> str | None:
    cl = st["closed"]
    if len(cl) + len(st["open"]) >= MAX_TRADES_DAY:
        return f"max {MAX_TRADES_DAY} trades for today reached"
    if sum(t["r"] for t in cl) <= -MAX_LOSS_R_DAY:
        return f"daily loss limit (-{MAX_LOSS_R_DAY:g}R) reached"
    streak = 0
    for t in reversed(cl):
        if t["net"] < 0:
            streak += 1
        else:
            break
    if streak >= MAX_LOSSES_IN_ROW:
        return f"{streak} losses in a row"
    return None


# ---------------------------------------------------------------- main step
def step(date: str, now_hm: str, st: dict, lots: dict[str, int]):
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
                    close_trade(sym, tr, tr["stop"], "STOP", st, date)
                    break
                if (price >= tr["target"]) if tr["side"] == "LONG" else (price <= tr["target"]):
                    close_trade(sym, tr, tr["target"], "TARGET", st, date)
                    break
            if "why" not in tr:
                if rows:
                    tr["seen"] = rows[-1][0]
                if hm(now_hm) >= hm(TIME_EXIT) and rows:
                    close_trade(sym, tr, rows[-1][1], "TIME", st, date)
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
        st["sent"].append(key)
        sig = check_candle(d, i)
        if not sig:
            continue
        if sym not in st["bias"]:
            st["bias"][sym] = daily_bias(sym, date)
        allowed, note = st["bias"][sym]
        why_not = None
        if allowed != "BOTH" and allowed != sig["side"]:
            why_not = f"against the trend ({note})"
        elif event_block(date, sig["t"]):
            why_not = f"event window: {event_block(date, sig['t'])}"
        elif risk_block(st):
            why_not = risk_block(st)
        if why_not:
            log.info("Skipped %s %s at %s: %s", sym, sig["side"], sig["t"], why_not)
            st.setdefault("skipped", []).append(f"{sig['t']} {sym} {sig['side']}: {why_not}")
            if why_not == risk_block(st) and st["halted"] != why_not:
                st["halted"] = why_not
                tg(f"⏸ Paper signals paused for today: {why_not}.\nThis is the risk rule protecting you.")
            continue
        lot = lots.get(sym) or 1
        tg(signal_text(sym, sig, lot, note))
        st["open"][sym] = {**{k: sig[k] for k in ("side", "entry", "stop", "target", "t")},
                           "qty": LOTS * lot, "seen": (hm(sig["t"]) + TF) * 60 - 1}


# ---------------------------------------------------------------- reports
def scorecard(rows: list[dict]) -> str:
    if not rows:
        return "All-time: no paper trades yet."
    nets = [float(r["net_rs"]) for r in rows]
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n <= 0]
    streak = worst = 0
    for n in nets:
        streak = streak + 1 if n <= 0 else 0
        worst = max(worst, streak)
    avg_w = sum(wins) / len(wins) if wins else 0
    avg_l = sum(losses) / len(losses) if losses else 0
    days = len({r["date"] for r in rows})
    ready = len(rows) >= 50 and sum(nets) > 0
    return (f"All-time paper ({len(rows)} trades, {days} days): net {rupees(sum(nets))} after costs\n"
            f"Win rate {100 * len(wins) / len(rows):.0f}% · avg win {rupees(avg_w)} · avg loss {rupees(avg_l)} · "
            f"worst losing streak {worst}\n"
            + ("✅ Meets the go-live test (50+ trades, profitable after costs)." if ready else
               f"⏳ Not ready for real money: needs 50+ trades and a profit after costs "
               f"({len(rows)}/50 so far)."))


def summary(st: dict) -> str:
    cl = st["closed"]
    lines = ["📊 Order-flow paper summary (today)"]
    if not cl:
        lines.append("No trades today.")
    for t in cl:
        lines.append(f"• {t['t']} {t['sym']} {t['side']} → {t['why']} {t['pts']:+.2f} pts, net {rupees(t['net'])}")
    if cl:
        lines.append(f"Today net {rupees(sum(t['net'] for t in cl))} after all charges")
    for s in st.get("skipped", [])[:5]:
        lines.append(f"Skipped {s}")
    if not REPLAY:
        lines.append("")
        lines.append(scorecard(ledger_rows()))
    return "\n".join(lines)


# ---------------------------------------------------------------- run modes
def run_live() -> int:
    date = datetime.now(IST).strftime("%Y-%m-%d")
    st = load_state(date)
    lots = lot_sizes()
    log.info("Signals for %s on %d-min candles, %d lots; lot sizes: %s", ", ".join(WATCH), TF, LOTS,
             {s: lots.get(s) for s in WATCH})
    ev = [e for e in load_events() if e[0] == date]
    if ev and not st.get("event_note"):
        st["event_note"] = True
        tg("ℹ️ Today: " + "; ".join(f"{e[3]} (no new signals {e[1]//60:02d}:{e[1]%60:02d}–"
                                   f"{e[2]//60:02d}:{e[2]%60:02d} IST)" for e in ev))
    while True:
        now = datetime.now(IST)
        now_hm = now.strftime("%H:%M")
        step(date, now_hm, st, lots)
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
    global REPLAY
    REPLAY = True
    full = {sym: ticks(sym, date) for sym in WATCH}
    if not any(full.values()):
        print("No data for", date, "for", ", ".join(WATCH))
        return 1
    st = new_state()
    lots = lot_sizes()
    real = of.load_ticks
    path_sym = {str(of.day_file(sym, date)): sym for sym in WATCH if of.day_file(sym, date)}
    try:
        for minute in range(hm("09:16"), hm("15:31")):
            cut = minute * 60
            of.load_ticks = lambda p, cut=cut: (
                [r for r in full.get(path_sym[str(p)], []) if r[0] < cut] if str(p) in path_sym else real(p))
            step(date, f"{minute // 60:02d}:{minute % 60:02d}", st, lots)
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
    if len(sys.argv) >= 2 and sys.argv[1] == "--report":
        print(scorecard(ledger_rows()))
        return 0
    if datetime.now(IST).weekday() >= 5:
        return 0
    return run_live()


if __name__ == "__main__":
    sys.exit(main())
