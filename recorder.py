#!/usr/bin/env python3
"""
Order-flow recorder (separate project - does not touch nifty-desk or equity-desk).

* Opens ONE Dhan live-feed connection (Dhan allows 5 per account; the desks use 2).
* Records FULL packets (price, volume, best bid/ask) for:
    - the NSE stocks in OF_SYMBOLS            -> saved as e.g. RELIANCE
    - the current-month NSE futures in OF_FUTURES ("ALL" = every stock + index future)
                                              -> saved as e.g. RELIANCE-FUT, NIFTY-FUT
  The futures contract is picked fresh every morning (nearest expiry that has not passed),
  so it rolls to the next month by itself after expiry day.
* Writes  <DATA>/ticks/<NAME>/<NAME>_<YYYY-MM-DD>.csv ; older days are gzip-compressed,
  and days older than OF_KEEP_DAYS are deleted, so the disk never fills up.
* Runs until OF_STOP (default 15:35 IST) and then exits.
* Reads a COPY of the Dhan token (made by the root copy timer); never logs in itself.
* Reconnects at most once every 60 seconds so the server can never hit Dhan's
  "10 connection attempts per minute" IP block, which would also affect the desks.
"""
from __future__ import annotations

import asyncio
import csv
import gzip
import io
import json
import logging
import os
import re
import shutil
import signal
import struct
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))
HOME = Path(os.environ.get("OF_HOME", "/home/flow"))
DATA = Path(os.environ.get("OF_DATA", str(HOME / "data")))
TICKS = DATA / "ticks"
TOKEN_FILE = Path(os.environ.get("OF_TOKEN_FILE", str(HOME / "secrets" / "dhan_token.json")))
CLIENT_ID = os.environ.get("DHAN_CLIENT_ID", "").strip()
SYMBOLS = [s.strip().upper() for s in os.environ.get("OF_SYMBOLS", "RELIANCE,TCS").split(",") if s.strip()]
FUTURES = os.environ.get("OF_FUTURES", "ALL").strip().upper()
KEEP_DAYS = int(os.environ.get("OF_KEEP_DAYS", "60"))
MIN_FREE_GB = float(os.environ.get("OF_MIN_FREE_GB", "8"))  # stop writing below this, to protect the desks
STOP = os.environ.get("OF_STOP", "15:35")
MIN_RECONNECT_GAP = max(30, int(os.environ.get("OF_TEST_GAP", "60")))  # never below 30s
FEED_URL = "wss://api-feed.dhan.co?version=2&token={t}&clientId={c}&authType=2"
SCRIP_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
FALLBACK_EQ = {"RELIANCE": "2885", "TCS": "11536"}
SEG_CODE = {"NSE_EQ": 1, "NSE_FNO": 2}
FULL_FMT = "<BHBIfHIfIIIIIIffff"   # 62 bytes, then 5 x 20-byte depth levels
DEPTH_FMT = "<IIHHff"              # bid qty, ask qty, bid orders, ask orders, bid price, ask price
FUT_RE = re.compile(r"^(?P<u>.+)-[A-Za-z]{3}\d{4}-FUT$")
DISCONNECT_REASONS = {805: "connection limit reached", 806: "Data API subscription not active",
                      807: "token expired", 808: "invalid client ID", 809: "authentication failed"}

log = logging.getLogger("recorder")


def now_ist() -> datetime:
    return datetime.now(IST)


def stop_time() -> datetime:
    h, m = STOP.split(":")
    return now_ist().replace(hour=int(h), minute=int(m), second=0, microsecond=0)


# ------------------------------------------------------------------ instruments
def _expiry(text: str) -> str | None:
    text = (text or "").strip()
    for fmt, n in (("%Y-%m-%d", 10), ("%d-%m-%Y", 10), ("%d/%m/%Y", 10), ("%d-%b-%Y", 11)):
        try:
            return datetime.strptime(text[:n], fmt).date().isoformat()
        except ValueError:
            pass
    return None


def pick_instruments(rows, today: str) -> list[list]:
    """From scrip-master rows choose [[name, segment, security_id, expiry, lot_size], ...]."""
    eq_ids: dict[str, str] = {}
    best: dict[str, tuple[str, str, int]] = {}  # underlying -> (expiry, security id, lot size)
    want_fut = None if FUTURES == "ALL" else {s.strip() for s in FUTURES.split(",") if s.strip()}
    for row in rows:
        if row.get("SEM_EXM_EXCH_ID") != "NSE":
            continue
        seg, sid = row.get("SEM_SEGMENT"), (row.get("SEM_SMST_SECURITY_ID") or "").strip()
        if not sid:
            continue
        if seg == "E" and row.get("SEM_SERIES", "EQ") == "EQ":
            eq_ids[(row.get("SEM_TRADING_SYMBOL") or "").upper()] = sid
        elif seg == "D" and row.get("SEM_INSTRUMENT_NAME") in ("FUTSTK", "FUTIDX") and FUTURES not in ("", "NONE"):
            ts = (row.get("SEM_TRADING_SYMBOL") or "").upper()
            m = FUT_RE.match(ts)
            und = (row.get("UNDERLYING_SYMBOL") or (m.group("u") if m else "")).upper()
            exp = _expiry(row.get("SEM_EXPIRY_DATE", ""))
            if not und or not exp or exp < today:
                continue
            if want_fut is not None and und not in want_fut:
                continue
            if und not in best or exp < best[und][0]:
                try:
                    lot = int(float(row.get("SEM_LOT_UNITS") or 0))
                except ValueError:
                    lot = 0
                best[und] = (exp, sid, lot)
    out = []
    for s in SYMBOLS:
        sid = eq_ids.get(s) or FALLBACK_EQ.get(s)
        if sid:
            out.append([s, "NSE_EQ", sid, "", 1])
        else:
            log.error("No NSE stock found called %s - skipping it", s)
    for und, (exp, sid, lot) in sorted(best.items()):
        out.append([f"{und}-FUT", "NSE_FNO", sid, exp, lot])
    return out


def resolve_instruments() -> list[list]:
    today = now_ist().date().isoformat()
    ref = DATA / "reference"
    ref.mkdir(parents=True, exist_ok=True)
    cache = ref / f"instruments_{today}.json"
    if cache.exists():
        lst = json.loads(cache.read_text())
        if all(len(i) >= 5 for i in lst):  # older cache files had no lot size
            return lst
    try:
        with urllib.request.urlopen(SCRIP_URL, timeout=120) as r:
            text = r.read().decode("utf-8", "replace")
        out = pick_instruments(csv.DictReader(io.StringIO(text)), today)
        cache.write_text(json.dumps(out))
        for old in ref.glob("instruments_*.json"):
            if old.name < f"instruments_{(now_ist().date() - timedelta(days=14)).isoformat()}":
                old.unlink()
        return out
    except Exception as e:
        log.warning("Could not download Dhan instrument list (%s)", e)
    # fall back to the most recent saved list, dropping contracts that have expired
    for old in sorted(ref.glob("instruments_*.json"), reverse=True):
        lst = [i for i in json.loads(old.read_text()) if not i[3] or i[3] >= today]
        log.warning("Using saved instrument list %s", old.name)
        return lst
    return [[s, "NSE_EQ", FALLBACK_EQ[s], "", 1] for s in SYMBOLS if s in FALLBACK_EQ]


# ------------------------------------------------------------------ housekeeping
def housekeeping():
    """gzip earlier days' CSVs and delete anything older than KEEP_DAYS."""
    today = now_ist().date()
    cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
    if not TICKS.exists():
        return
    zipped = removed = 0
    for p in TICKS.glob("*/*_*.csv*"):
        m = re.search(r"_(\d{4}-\d{2}-\d{2})\.csv(\.gz)?$", p.name)
        if not m:
            continue
        day = m.group(1)
        if day < cutoff:
            p.unlink()
            removed += 1
        elif day < today.isoformat() and not m.group(2):
            gz = p.with_name(p.name + ".gz")
            with p.open("rb") as src, gzip.open(gz, "wb", compresslevel=6) as dst:
                shutil.copyfileobj(src, dst)
            p.unlink()
            zipped += 1
    if zipped or removed:
        log.info("Housekeeping: compressed %d old files, deleted %d expired files", zipped, removed)


# ------------------------------------------------------------------ parsing
def parse(buf: bytes) -> list[tuple]:
    """Return [(8, seg, sid, ltp, ltq, ltt, vol, tsq, tbq, bid, ask, bq, aq)] and [(50, seg, sid, code)]."""
    out = []
    i = 0
    while i + 8 <= len(buf):
        code = buf[i]
        if code == 8 and i + 162 <= len(buf):
            f = struct.unpack_from(FULL_FMT, buf, i)
            bq, aq, _, _, bid, ask = struct.unpack_from(DEPTH_FMT, buf, i + 62)  # best level
            # f: 0 code,1 len,2 seg,3 sid,4 ltp,5 ltq,6 ltt,7 atp,8 vol,9 tsq,10 tbq
            out.append((8, f[2], str(f[3]), f[4], f[5], f[6], f[8], f[9], f[10], bid, ask, bq, aq))
            step = 162
        elif code == 50 and i + 10 <= len(buf):
            f = struct.unpack_from("<BHBIH", buf, i)
            out.append((50, f[2], str(f[3]), f[4]))
            step = 10
        else:
            ln = struct.unpack_from("<H", buf, i + 1)[0]
            step = ln if 8 <= ln <= len(buf) - i else len(buf) - i  # skip other packet types
        i += step
    return out


# ------------------------------------------------------------------ writing
HEADER = ["timestamp", "price", "cum_volume", "ltq", "bid", "ask", "bid_qty", "ask_qty",
          "total_buy_qty", "total_sell_qty", "ltt"]


class Writer:
    def __init__(self, names: dict[tuple[int, str], str]):
        self.names = names  # (segment code, security id) -> name
        self.files: dict[str, tuple] = {}
        self.last: dict[str, tuple] = {}

    def _file(self, name: str):
        day = f"{now_ist():%Y-%m-%d}"
        cur = self.files.get(name)
        if cur and cur[0] == day:
            return cur[1]
        if cur:
            cur[2].close()
        p = TICKS / name / f"{name}_{day}.csv"
        p.parent.mkdir(parents=True, exist_ok=True)
        new = not p.exists() or p.stat().st_size == 0
        fh = p.open("a", newline="", buffering=65536)
        w = csv.writer(fh)
        if new:
            w.writerow(HEADER)
        self.files[name] = (day, w, fh)
        return w

    def write(self, pkt):
        _, seg, sid, ltp, ltq, ltt, vol, tsq, tbq, bid, ask, bq, aq = pkt
        name = self.names.get((seg, sid))
        if not name or ltp <= 0:
            return
        key = (ltp, vol, bid, ask)  # only store when price, volume or best bid/ask change
        if self.last.get(name) == key:
            return
        self.last[name] = key
        ts = now_ist().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        self._file(name).writerow([ts, f"{ltp:.2f}", vol, ltq, f"{bid:.2f}", f"{ask:.2f}", bq, aq, tbq, tsq, ltt])

    def flush(self):
        for _, _, fh in self.files.values():
            fh.flush()

    def close(self):
        for _, _, fh in self.files.values():
            fh.close()


def disk_ok() -> bool:
    free_gb = shutil.disk_usage(DATA).free / 1e9
    if free_gb < MIN_FREE_GB:
        log.error("Only %.1f GB free on the server - pausing recording to protect the desks", free_gb)
        return False
    return True


# ------------------------------------------------------------------ main loop
def read_token() -> str | None:
    try:
        return json.loads(TOKEN_FILE.read_text()).get("token")
    except Exception as e:
        log.warning("Cannot read token copy %s: %s", TOKEN_FILE, e)
        return None


def subscribe_messages(instruments: list[list]) -> list[dict]:
    msgs = []
    for k in range(0, len(instruments), 100):  # Dhan: max 100 instruments per message
        batch = instruments[k:k + 100]
        msgs.append({"RequestCode": 21, "InstrumentCount": len(batch),
                     "InstrumentList": [{"ExchangeSegment": i[1], "SecurityId": i[2]} for i in batch]})
    return msgs


async def record():
    import websockets  # installed in this project's own .venv

    housekeeping()
    if not disk_ok():
        return 3
    instruments = resolve_instruments()
    if not instruments:
        log.error("Nothing to record")
        return 1
    n_fut = sum(1 for i in instruments if i[1] == "NSE_FNO")
    log.info("Recording %d stocks and %d futures until %s IST", len(instruments) - n_fut, n_fut, STOP)
    for i in instruments[:8]:
        log.info("  e.g. %s", i)
    writer = Writer({(SEG_CODE[i[1]], i[2]): i[0] for i in instruments})
    loop, me = asyncio.get_running_loop(), asyncio.current_task()
    for sig in (signal.SIGTERM, signal.SIGINT):  # systemd stop -> save everything, then exit
        loop.add_signal_handler(sig, me.cancel)
    subs = subscribe_messages(instruments)
    last_attempt = 0.0
    gap = MIN_RECONNECT_GAP
    try:
        while now_ist() < stop_time():
            wait = gap - (time.monotonic() - last_attempt)
            if wait > 0:
                await asyncio.sleep(wait)
            last_attempt = time.monotonic()
            gap = MIN_RECONNECT_GAP
            token = read_token()
            if not token:
                continue
            try:
                async with websockets.connect(FEED_URL.format(t=token, c=CLIENT_ID), max_size=None,
                                              open_timeout=20, ping_interval=None) as ws:
                    for msg in subs:
                        await ws.send(json.dumps(msg))
                    log.info("Connected to Dhan feed")
                    last_flush = last_disk = time.monotonic()
                    while now_ist() < stop_time():
                        t = time.monotonic()
                        if t - last_flush >= 2:  # write to disk every 2s (fewer, larger writes)
                            writer.flush()
                            last_flush = t
                        if t - last_disk >= 60:
                            last_disk = t
                            if not disk_ok():
                                return 3
                        try:
                            msg = await asyncio.wait_for(ws.recv(), timeout=90)
                        except asyncio.TimeoutError:
                            log.warning("No data for 90s - reconnecting")
                            break
                        if not isinstance(msg, (bytes, bytearray)):
                            continue
                        for pkt in parse(msg):
                            if pkt[0] == 8:
                                writer.write(pkt)
                            elif pkt[0] == 50:
                                reason = DISCONNECT_REASONS.get(pkt[3], f"code {pkt[3]}")
                                log.error("Dhan disconnected us: %s", reason)
                                if pkt[3] in (805, 806, 808):
                                    log.error("Stopping for today so the desks are not affected")
                                    return 2
                                if pkt[3] in (807, 809):  # wait for the desks' next token refresh
                                    gap = 300
                                raise ConnectionError(reason)
                    try:
                        await ws.send(json.dumps({"RequestCode": 12}))
                    except Exception:
                        pass
            except Exception as e:
                log.warning("Feed connection problem: %s (retry in %ss)", e, gap)
            writer.flush()
    except asyncio.CancelledError:
        log.info("Stop requested - data saved")
    finally:
        writer.close()
    log.info("Session over - recorder stopped")
    return 0


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not CLIENT_ID:
        sys.exit("DHAN_CLIENT_ID is missing from the .env file")
    if now_ist().weekday() >= 5:
        log.info("Weekend - nothing to record")
        return 0
    return asyncio.run(record())


if __name__ == "__main__":
    sys.exit(main())
