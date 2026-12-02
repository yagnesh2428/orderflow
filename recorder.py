#!/usr/bin/env python3
"""
Order-flow recorder (separate project - does not touch nifty-desk or equity-desk).

* Opens ONE Dhan live-feed connection (Dhan allows 5 per account; the desks use 2).
* Subscribes to FULL packets (price, volume, 5-level depth) for the symbols in config.
* Appends every update to  <DATA>/ticks/<SYM>/<SYM>_<YYYY-MM-DD>.csv
* Runs from start until OF_STOP (default 15:35 IST) and then exits.
* Reads a COPY of the Dhan token (made by the root copy timer); never logs in itself,
  never writes to the desks' files.
* Reconnects at most once every 60 seconds so the server can never hit Dhan's
  "10 connection attempts per minute" IP block, which would also affect the desks.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import struct
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))
HOME = Path(os.environ.get("OF_HOME", "/home/flow"))
DATA = Path(os.environ.get("OF_DATA", str(HOME / "data")))
TOKEN_FILE = Path(os.environ.get("OF_TOKEN_FILE", str(HOME / "secrets" / "dhan_token.json")))
CLIENT_ID = os.environ.get("DHAN_CLIENT_ID", "").strip()
SYMBOLS = [s.strip().upper() for s in os.environ.get("OF_SYMBOLS", "RELIANCE,TCS").split(",") if s.strip()]
STOP = os.environ.get("OF_STOP", "15:35")
MIN_RECONNECT_GAP = int(os.environ.get("OF_TEST_GAP","60"))  # seconds between connection attempts - never lower this
FEED_URL = "wss://api-feed.dhan.co?version=2&token={t}&clientId={c}&authType=2"
SCRIP_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
FALLBACK_IDS = {"RELIANCE": "2885", "TCS": "11536"}
FULL_FMT = "<BHBIfHIfIIIIIIffff"   # 62 bytes, then 5 x 20-byte depth levels
DEPTH_FMT = "<IIHHff"              # bid qty, ask qty, bid orders, ask orders, bid price, ask price
DISCONNECT_REASONS = {805: "connection limit reached", 806: "Data API subscription not active",
                      807: "token expired", 808: "invalid client ID", 809: "authentication failed"}

log = logging.getLogger("recorder")


def now_ist() -> datetime:
    return datetime.now(IST)


def stop_time() -> datetime:
    h, m = STOP.split(":")
    return now_ist().replace(hour=int(h), minute=int(m), second=0, microsecond=0)


# ------------------------------------------------------------------ security ids
def resolve_ids(symbols: list[str]) -> dict[str, str]:
    """Look up NSE equity security IDs in Dhan's scrip master (cached per day)."""
    cache = DATA / "reference" / f"nse_eq_ids_{now_ist():%Y-%m-%d}.json"
    if cache.exists():
        ids = json.loads(cache.read_text())
    else:
        ids = {}
        try:
            with urllib.request.urlopen(SCRIP_URL, timeout=60) as r:
                text = r.read().decode("utf-8", "replace")
            rd = csv.DictReader(io.StringIO(text))
            for row in rd:
                if (row.get("SEM_EXM_EXCH_ID") == "NSE" and row.get("SEM_SEGMENT") == "E"
                        and row.get("SEM_SERIES", "EQ") == "EQ"):
                    ids[row.get("SEM_TRADING_SYMBOL", "").upper()] = row.get("SEM_SMST_SECURITY_ID", "")
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({s: ids[s] for s in symbols if s in ids}))
        except Exception as e:
            log.warning("Could not download Dhan scrip master (%s); using built-in IDs", e)
    out = {}
    for s in symbols:
        sid = ids.get(s) or FALLBACK_IDS.get(s)
        if sid:
            out[s] = str(sid)
        else:
            log.error("No security ID found for %s - skipping it", s)
    return out


# ------------------------------------------------------------------ parsing
def parse(buf: bytes) -> list[tuple]:
    """Return [(code, security_id, fields...)] for FULL (8) and DISCONNECT (50) packets."""
    out = []
    i = 0
    while i + 8 <= len(buf):
        code = buf[i]
        if code == 8 and i + 162 <= len(buf):
            f = struct.unpack_from(FULL_FMT, buf, i)
            bq, aq, _, _, bid, ask = struct.unpack_from(DEPTH_FMT, buf, i + 62)  # best level
            # f: 0 code,1 len,2 seg,3 sid,4 ltp,5 ltq,6 ltt,7 atp,8 vol,9 tsq,10 tbq
            out.append((8, str(f[3]), f[4], f[5], f[6], f[8], f[9], f[10], bid, ask, bq, aq))
            step = 162
        elif code == 50 and i + 10 <= len(buf):
            f = struct.unpack_from("<BHBIH", buf, i)
            out.append((50, str(f[3]), f[4]))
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
    def __init__(self, names: dict[str, str]):
        self.names = names  # security id -> symbol
        self.files: dict[str, tuple] = {}
        self.last: dict[str, tuple] = {}

    def _file(self, sym: str):
        day = f"{now_ist():%Y-%m-%d}"
        cur = self.files.get(sym)
        if cur and cur[0] == day:
            return cur[1]
        if cur:
            cur[2].close()
        p = DATA / "ticks" / sym / f"{sym}_{day}.csv"
        p.parent.mkdir(parents=True, exist_ok=True)
        new = not p.exists() or p.stat().st_size == 0
        fh = p.open("a", newline="", buffering=1)
        w = csv.writer(fh)
        if new:
            w.writerow(HEADER)
        self.files[sym] = (day, w, fh)
        return w

    def write(self, pkt):
        _, sid, ltp, ltq, ltt, vol, tsq, tbq, bid, ask, bq, aq = pkt
        sym = self.names.get(sid)
        if not sym or ltp <= 0:
            return
        key = (ltp, vol, bid, ask, bq, aq)
        if self.last.get(sym) == key:  # nothing changed
            return
        self.last[sym] = key
        ts = now_ist().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        self._file(sym).writerow([ts, f"{ltp:.2f}", vol, ltq, f"{bid:.2f}", f"{ask:.2f}", bq, aq, tbq, tsq, ltt])

    def close(self):
        for _, _, fh in self.files.values():
            fh.close()


# ------------------------------------------------------------------ main loop
def read_token() -> str | None:
    try:
        return json.loads(TOKEN_FILE.read_text()).get("token")
    except Exception as e:
        log.warning("Cannot read token copy %s: %s", TOKEN_FILE, e)
        return None


async def record():
    import websockets  # installed in this project's own .venv

    ids = resolve_ids(SYMBOLS)
    if not ids:
        log.error("No symbols to record")
        return 1
    log.info("Recording %s until %s IST", ", ".join(f"{s}({i})" for s, i in ids.items()), STOP)
    writer = Writer({v: k for k, v in ids.items()})
    sub = {"RequestCode": 21, "InstrumentCount": len(ids),
           "InstrumentList": [{"ExchangeSegment": "NSE_EQ", "SecurityId": i} for i in ids.values()]}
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
                    await ws.send(json.dumps(sub))
                    log.info("Connected to Dhan feed")
                    while now_ist() < stop_time():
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
                                reason = DISCONNECT_REASONS.get(pkt[2], f"code {pkt[2]}")
                                log.error("Dhan disconnected us: %s", reason)
                                if pkt[2] in (805, 806, 808):
                                    log.error("Stopping for today so the desks are not affected")
                                    return 2
                                if pkt[2] in (807, 809):  # wait for the desks' next token refresh
                                    gap = 300
                                raise ConnectionError(reason)
                    try:
                        await ws.send(json.dumps({"RequestCode": 12}))
                    except Exception:
                        pass
            except Exception as e:
                log.warning("Feed connection problem: %s (retry in %ss)", e, gap)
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
