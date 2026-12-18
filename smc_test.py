#!/usr/bin/env python3
"""SMC sweep + fair-value-gap test on REAL recorded order flow (agreed with the user, 18 Dec 2026).

Question: does the "liquidity sweep + fair value gap" signal (from the Colab chart code the user shared) make
money after real costs on NSE stock/index futures - and do REAL VPIN and REAL order-book imbalance help?

Data: this project's own recorder ticks (/home/flow/data/ticks/<NAME>-FUT/...), every recorded day.
  * buy/sell volume: each volume change signed by trade price vs the previous mid (tick test)
  * real VPIN: equal-volume buckets (1/50 of the median daily volume of EARLIER days), last 50 buckets
  * real OBI: total buy qty vs total sell qty in the book at the bar close
  * the chart code's proxies are tested too: candle "VPIN" > 0.5 and close-location "OBI"
Signal (same rules as the chart code, plus the mirror image for shorts):
  long  = a bar sweeps below the lowest low of the previous 15 bars and closes back above it, and within
          the next 4 bars a bullish fair value gap forms (low > high two bars back, middle candle bullish
          with body > 1.2x average)
  short = the mirror image
Trades (futures, intraday only, never held overnight):
  enter at the ask (long) / bid (short) at the signal bar's close; exit at the bid / ask after 1, 2 or 4 bars,
  or "SL/2R": stop at the sweep extreme, target 2x the risk, else at the day's last bar.
  Costs: STT 0.05% on the sell side (since 1 Apr 2026), exchange, SEBI, stamp duty, GST, Rs 20/order.
No look-ahead: the "high VPIN" cut-off and bucket size use only days before the trade.
Pass bar (same as the desks): 30+ trades, average net > 0, edge >= 90% likely, positive in BOTH halves of
the days. Research only - places no orders and changes nothing else.

Run on the server (as root, in the DigitalOcean web console):
    sudo -u flow nice -n 10 /home/flow/orderflow/.venv/bin/python /home/flow/orderflow/smc_test.py
Options: --tf 15 (bar minutes, default "5,15"), --symbols RELIANCE-FUT,TCS-FUT (default: every -FUT)
"""
from __future__ import annotations

import argparse
import csv
import gzip
import os
import random
import re
import statistics as st
import sys
import time
import urllib.parse
import urllib.request
from math import erf, sqrt
from pathlib import Path

HOME = Path(os.environ.get("OF_HOME", "/home/flow"))
DATA = Path(os.environ.get("OF_DATA", str(HOME / "data")))
TICKS = DATA / "ticks"
OUT = DATA / "smc_test"
ENV_FILE = Path(__file__).resolve().parent / ".env"

SWING, FVG_MULT, SWEEP_WINDOW, AVG_BODY = 15, 1.2, 4, 10
PROXY_WIN = 20
HOLDS = [1, 2, 4]
OPEN_S, LAST_S = 9 * 3600 + 15 * 60, 15 * 3600 + 30 * 60
STT, EXCH, SEBI, STAMP, GST, BROK = 0.0005, 0.0000173, 1e-6, 0.00002, 0.18, 20.0
LOT_NOTIONAL = 700_000   # rough value of one stock-futures lot, only to turn Rs 20 brokerage into a %
MIN_TRADES = 30
FILTERS = ["none", "real VPIN high", "real OBI agrees", "real VPIN high + OBI agrees",
           "chart proxy VPIN>0.5", "chart proxy OBI agrees"]


# ------------------------------------------------------------------ data
def secs(ts: str) -> int:
    h, m, s = ts[11:19].split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def read_day(path: Path) -> list[tuple]:
    opener = gzip.open if path.suffix == ".gz" else open
    out = []
    with opener(path, "rt", newline="") as f:
        r = csv.reader(f)
        head = next(r, None) or []
        ix = {h: i for i, h in enumerate(head)}
        need = ["timestamp", "price", "cum_volume", "bid", "ask", "total_buy_qty", "total_sell_qty"]
        if not all(k in ix for k in need):
            return []
        cols = [ix[k] for k in need]
        for row in r:
            try:
                t, p, v, b, a, tb, ts_ = (row[i] for i in cols)
                out.append((secs(t), float(p), float(v), float(b or 0), float(a or 0),
                            float(tb or 0), float(ts_ or 0)))
            except (ValueError, IndexError):
                continue
    return out


def day_files(sym: str) -> list[tuple[str, Path]]:
    found = {}
    for p in (TICKS / sym).glob(f"{sym}_*.csv*"):
        m = re.search(r"_(\d{4}-\d{2}-\d{2})\.csv(\.gz)?$", p.name)
        if m:
            found[m.group(1)] = p
    return sorted(found.items())


def build_bars(rows: list[tuple], tf: int, day: str) -> tuple[list[dict], list[float]]:
    """Bars of tf minutes + the day's signed trade volumes (for VPIN buckets)."""
    bars, trades = [], []
    prev_cum = prev_mid = None
    side = 1
    cur = None
    for s, p, cum, b, a, tb, tsq in rows:
        if s < OPEN_S or s >= LAST_S or p <= 0:
            continue
        dv = 0.0 if prev_cum is None else max(0.0, cum - prev_cum)
        prev_cum = cum
        mid = (b + a) / 2 if b > 0 and a >= b else p
        if prev_mid is not None and p != prev_mid:
            side = 1 if p > prev_mid else -1
        prev_mid = mid
        if dv:
            trades.append(side * dv)
        k = (s - OPEN_S) // (tf * 60)
        if cur is None or cur["k"] != k:
            if cur:
                bars.append(cur)
            cur = {"day": day, "k": k, "o": p, "h": p, "l": p, "c": p, "buy": 0.0, "sell": 0.0,
                   "bid": b, "ask": a, "tb": tb, "ts": tsq, "ntr": len(trades)}
        cur["h"], cur["l"], cur["c"] = max(cur["h"], p), min(cur["l"], p), p
        if b > 0 and a >= b:
            cur["bid"], cur["ask"] = b, a
        cur["tb"], cur["ts"] = tb, tsq
        if dv:
            cur["buy" if side > 0 else "sell"] += dv
        cur["ntr"] = len(trades)
    if cur:
        bars.append(cur)
    return bars, trades


def ncdf(z: float) -> float:
    return 0.5 * (1 + erf(z / sqrt(2)))


# ------------------------------------------------------------------ features + signals
def add_features(bars: list[dict], trades_by_day: dict, bucket_by_day: dict) -> None:
    # real VPIN at each bar close (buckets of the day's own trades, bucket size from earlier days)
    vp_cache = {}
    for b in bars:
        d = b["day"]
        size = bucket_by_day.get(d)
        b["vpin"] = None
        if not size:
            continue
        if d not in vp_cache:
            imbs, acc_b, acc_s, marks = [], 0.0, 0.0, []
            for x in trades_by_day[d]:
                if x > 0:
                    acc_b += x
                else:
                    acc_s -= x
                while acc_b + acc_s >= size:
                    imbs.append(abs(acc_b - acc_s) / (acc_b + acc_s))
                    acc_b = acc_s = 0.0
                marks.append(len(imbs))
            vp_cache[d] = (imbs, marks)
        imbs, marks = vp_cache[d]
        n = marks[b["ntr"] - 1] if b["ntr"] else 0
        if n >= 10:
            b["vpin"] = sum(imbs[max(0, n - 50):n]) / min(50, n)
    # chart-code proxies + real OBI
    dps = []
    for b in bars:
        tot = b["tb"] + b["ts"]
        b["obi"] = (b["tb"] - b["ts"]) / tot if tot else 0.0
        rng = b["h"] - b["l"]
        b["clv"] = (2 * (b["c"] - b["l"]) / rng - 1) if rng else 0.0
        dps.append(b["c"] - b["o"])
    pv = []
    for i, b in enumerate(bars):
        w = dps[max(0, i - PROXY_WIN + 1):i + 1]
        sd = st.pstdev(w) if len(w) > 1 else 0
        prob = ncdf(dps[i] / sd) if sd else 0.5
        v = b["buy"] + b["sell"]
        pv.append((abs(2 * prob - 1) * v, v))
        a = pv[max(0, i - PROXY_WIN + 1):i + 1]
        tv = sum(x[1] for x in a)
        b["proxy_vpin"] = sum(x[0] for x in a) / tv if tv else 0.0
        b["proxy_obi"] = sum(x["clv"] for x in bars[max(0, i - 2):i + 1]) / min(3, i + 1)


def signals(bars: list[dict]) -> list[tuple[int, int, float]]:
    """[(bar index, side +1/-1, stop price)] using the chart code's rules and their mirror image."""
    out = []
    body = [abs(b["c"] - b["o"]) for b in bars]
    last_sweep = {1: None, -1: None}
    for i in range(SWING + AVG_BODY + 2, len(bars)):
        lo = min(b["l"] for b in bars[i - SWING:i])
        hi = max(b["h"] for b in bars[i - SWING:i])
        b = bars[i]
        if b["l"] < lo and b["c"] > lo:
            last_sweep[1] = (i, b["l"])
        if b["h"] > hi and b["c"] < hi:
            last_sweep[-1] = (i, b["h"])
        avg = sum(body[i - 1 - AVG_BODY:i - 1]) / AVG_BODY
        mid, c1 = bars[i - 1], bars[i - 2]
        big = body[i - 1] > FVG_MULT * avg
        for side in (1, -1):
            sw = last_sweep[side]
            if not sw or not (1 <= i - sw[0] <= SWEEP_WINDOW) or bars[sw[0]]["day"] != b["day"]:
                continue
            if side == 1 and b["l"] > c1["h"] and mid["c"] > mid["o"] and big:
                out.append((i, 1, sw[1]))
            if side == -1 and b["h"] < c1["l"] and mid["c"] < mid["o"] and big:
                out.append((i, -1, sw[1]))
    return out


# ------------------------------------------------------------------ trades
def charges_pct(price: float, side: str) -> float:
    exch_sebi = EXCH + SEBI
    pct = exch_sebi + GST * (exch_sebi + BROK / LOT_NOTIONAL) + BROK / LOT_NOTIONAL
    return pct + (STT if side == "SELL" else STAMP)


def trade(bars, i, side, stop, how) -> float | None:
    """Net return in basis points (1 bp = 0.01%), or None if the trade can't be placed."""
    b = bars[i]
    if not (b["bid"] > 0 and b["ask"] >= b["bid"]):
        return None
    entry = b["ask"] if side > 0 else b["bid"]
    day = b["day"]
    j_end = i
    while j_end + 1 < len(bars) and bars[j_end + 1]["day"] == day:
        j_end += 1
    if j_end == i:
        return None
    if how == "SL/2R":
        risk = (entry - stop) if side > 0 else (stop - entry)
        if risk <= 0:
            return None
        target = entry + side * 2 * risk
        exit_px = None
        for j in range(i + 1, j_end + 1):
            x = bars[j]
            half = (x["ask"] - x["bid"]) / 2 if x["ask"] >= x["bid"] > 0 else 0
            if (side > 0 and x["l"] <= stop) or (side < 0 and x["h"] >= stop):
                exit_px = stop - side * half
                break
            if (side > 0 and x["h"] >= target) or (side < 0 and x["l"] <= target):
                exit_px = target - side * half
                break
        if exit_px is None:
            x = bars[j_end]
            exit_px = x["bid"] if side > 0 else x["ask"]
    else:
        x = bars[min(i + how, j_end)]
        exit_px = x["bid"] if side > 0 else x["ask"]
    if exit_px <= 0:
        return None
    gross = side * (exit_px - entry) / entry
    cost = charges_pct(entry, "BUY" if side > 0 else "SELL") + charges_pct(exit_px, "SELL" if side > 0 else "BUY")
    return 1e4 * (gross - cost)


def passes(name: str, b: dict, vpin_cut: float | None, side: int) -> bool:
    real_hi = b["vpin"] is not None and vpin_cut is not None and b["vpin"] >= vpin_cut
    obi_ok = b["obi"] * side > 0
    return {"none": True, "real VPIN high": real_hi, "real OBI agrees": obi_ok,
            "real VPIN high + OBI agrees": real_hi and obi_ok,
            "chart proxy VPIN>0.5": b["proxy_vpin"] > 0.5,
            "chart proxy OBI agrees": b["proxy_obi"] * side > 0}[name]


# ------------------------------------------------------------------ statistics
def edge_prob(x: list[float], n_draws: int = 2000) -> float:
    """Bayesian bootstrap: chance the true average is above zero."""
    if len(x) > 400:  # large samples: normal approximation (same answer, much faster)
        sd = st.pstdev(x)
        return ncdf(st.fmean(x) / (sd / sqrt(len(x)))) if sd else float(st.fmean(x) > 0)
    rnd = random.Random(7)
    hits = 0
    for _ in range(n_draws):
        w = [rnd.expovariate(1.0) for _ in x]
        hits += sum(a * b for a, b in zip(w, x)) > 0
    return hits / n_draws


def summarise(rows: list[dict], halves_cut: str) -> dict:
    x = [r["net_bps"] for r in rows]
    n = len(x)
    if not n:
        return {"n": 0}
    wins = [v for v in x if v > 0]
    loss = -sum(v for v in x if v <= 0)
    h1 = [r["net_bps"] for r in rows if r["day"] < halves_cut]
    h2 = [r["net_bps"] for r in rows if r["day"] >= halves_cut]
    res = {"n": n, "days": len({r["day"] for r in rows}), "hit": round(100 * len(wins) / n, 1),
           "avg_bps": round(sum(x) / n, 2), "pf": round(sum(wins) / loss, 2) if loss else None,
           "half1_bps": round(sum(h1) / len(h1), 2) if h1 else None,
           "half2_bps": round(sum(h2) / len(h2), 2) if h2 else None,
           "edge_prob": round(100 * edge_prob(x), 1) if n >= 5 else None}
    res["pass"] = bool(n >= MIN_TRADES and res["avg_bps"] > 0 and (res["edge_prob"] or 0) >= 90
                       and (res["half1_bps"] or -1) > 0 and (res["half2_bps"] or -1) > 0)
    return res


# ------------------------------------------------------------------ main
def env_value(key: str) -> str:
    v = os.environ.get(key, "").strip()
    if v or not ENV_FILE.exists():
        return v
    for line in ENV_FILE.read_text().splitlines():
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip('"')
    return ""


def tg(text: str) -> None:
    token, chat = env_value("TG_TOKEN"), env_value("TG_CHAT_ID")
    if not (token and chat):
        print("(Telegram not set up - summary printed above only)")
        return
    for part in [text[i:i + 3800] for i in range(0, len(text), 3800)]:
        data = urllib.parse.urlencode({"chat_id": chat, "text": part}).encode()
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20)
        except Exception as e:  # noqa: BLE001
            print("Telegram failed:", e)


def run(symbols: list[str], tfs: list[int]) -> tuple[list[dict], list[dict], str]:
    all_trades = []
    t0 = time.time()
    for k, sym in enumerate(symbols, 1):
        files = day_files(sym)
        if len(files) < 4:
            continue
        rows_by_day = {d: read_day(p) for d, p in files}
        for tf in tfs:
            bars, trades_by_day, bucket_by_day, vols = [], {}, {}, []
            for d, rows in rows_by_day.items():
                if vols:
                    bucket_by_day[d] = st.median(vols) / 50
                bb, tr = build_bars(rows, tf, d)
                bars += bb
                trades_by_day[d] = tr
                if tr:
                    vols.append(sum(abs(x) for x in tr))
            if len(bars) < 60:
                continue
            add_features(bars, trades_by_day, bucket_by_day)
            # "high VPIN" cut-off per day = 70th percentile of VPIN at bar closes on EARLIER days
            cuts, seen = {}, []
            for d in rows_by_day:
                cuts[d] = (sorted(seen)[int(0.7 * (len(seen) - 1))] if len(seen) >= 30 else None)
                seen += [b["vpin"] for b in bars if b["day"] == d and b["vpin"] is not None]
            for i, side, stop in signals(bars):
                b = bars[i]
                for how in HOLDS + ["SL/2R"]:
                    net = trade(bars, i, side, stop, how)
                    if net is None:
                        continue
                    for flt in FILTERS:
                        if passes(flt, b, cuts.get(b["day"]), side):
                            all_trades.append({"symbol": sym, "tf": tf, "day": b["day"], "bar": b["k"],
                                               "side": "long" if side > 0 else "short", "exit": str(how),
                                               "filter": flt, "net_bps": round(net, 2)})
        if k % 20 == 0:
            print(f"  {k}/{len(symbols)} symbols, {time.time() - t0:.0f}s", flush=True)
    days = sorted({t["day"] for t in all_trades})
    cut = days[len(days) // 2] if days else ""
    results = []
    groups: dict[tuple, list] = {}
    for t in all_trades:
        for side in (t["side"], "both"):
            groups.setdefault((t["tf"], side, t["exit"], t["filter"]), []).append(t)
    for (tf, side, how, flt), rows in sorted(groups.items()):
        results.append({"tf": tf, "side": side, "exit": how, "filter": flt, **summarise(rows, cut)})
    return all_trades, results, text_summary(results, symbols, days)


def text_summary(results: list[dict], symbols: list[str], days: list[str]) -> str:
    lines = [f"SMC SWEEP + FVG TEST (paper research) - {len(symbols)} futures, {len(days)} days "
             f"({days[0] if days else '-'} to {days[-1] if days else '-'})",
             "Net of real bid/ask + all charges, in bps (1 bp = 0.01% of price). Long+short, by filter:"]
    for tf in sorted({r["tf"] for r in results}):
        lines.append(f"\n{tf}-min bars, exit after 2 bars:")
        for flt in FILTERS:
            r = next((x for x in results if x["tf"] == tf and x["side"] == "both" and x["exit"] == "2"
                      and x["filter"] == flt), None)
            if r and r["n"]:
                lines.append(f"  {flt}: {r['n']} trades, hit {r['hit']}%, avg {r['avg_bps']} bps, "
                             f"edge {r['edge_prob']}%" + (" PASS" if r["pass"] else ""))
    passed = [r for r in results if r.get("pass")]
    lines.append(f"\nCombinations that pass the bar: {len(passed)} of {len(results)}")
    for r in sorted(passed, key=lambda r: -r["avg_bps"])[:5]:
        lines.append(f"  {r['tf']}m {r['side']} exit {r['exit']} / {r['filter']}: {r['n']} trades, "
                     f"avg {r['avg_bps']} bps, halves {r['half1_bps']}/{r['half2_bps']}")
    if passed:
        lines.append(f"Note: with {len(results)} combinations tried, a few can pass by luck - "
                     "a pass must be confirmed on NEW days before any paper ticket.")
    lines.append("Research only. Nothing was traded or changed.")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", default="5,15")
    ap.add_argument("--symbols", default="")
    a = ap.parse_args()
    tfs = [int(x) for x in a.tf.split(",") if x.strip()]
    if a.symbols:
        symbols = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    else:
        symbols = sorted(p.name for p in TICKS.glob("*-FUT") if p.is_dir())
    if not symbols:
        print("No recorded futures found in", TICKS)
        return 1
    print(f"Testing {len(symbols)} symbols on {tfs}-min bars...", flush=True)
    trades, results, text = run(symbols, tfs)
    OUT.mkdir(parents=True, exist_ok=True)
    for name, rows in (("trades.csv", trades), ("results.csv", results)):
        if rows:
            with (OUT / name).open("w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)
    print(text)
    print("Saved:", OUT / "results.csv", OUT / "trades.csv")
    tg(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
