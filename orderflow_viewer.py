#!/usr/bin/env python3
"""
Order-flow viewer for equity-desk tick files.

Reads the CSVs that equity-desk already records:
    /home/desk/equity-data/ticks/<SYMBOL>/<SYMBOL>_<YYYY-MM-DD>.csv
    columns: timestamp,price,cum_volume,ltq,bid,ask

Shows, in a web browser (laptop or iPhone):
    * footprint candles (estimated sell x buy volume at each price)
    * session volume profile with POC / value area
    * delta per candle and cumulative delta (CVD)

Buy/sell split is ESTIMATED: Dhan's feed is not tick-by-tick, so volume between
two snapshots is classified with the quote rule (trade at/above ask = buy,
at/below bid = sell) and falls back to the tick rule (up = buy, down = sell).

Python standard library only - nothing to install.
Settings come from environment variables (see OF_* below).
"""
from __future__ import annotations

import base64
import csv
import gzip
import hmac
import json
import math
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

TICKS_DIR = Path(os.environ.get("OF_TICKS_DIR", "/home/desk/equity-data/ticks"))
HOST = os.environ.get("OF_HOST", "0.0.0.0")
PORT = int(os.environ.get("OF_PORT", "8080"))
USER = os.environ.get("OF_USER", "flow")
PASSWORD = os.environ.get("OF_PASSWORD", "")
SESSION_START = os.environ.get("OF_SESSION_START", "09:15:00")
SESSION_END = os.environ.get("OF_SESSION_END", "15:30:00")
IST = timezone(timedelta(hours=5, minutes=30))

SAFE = re.compile(r"^[A-Za-z0-9_\-&]+$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _secs(hms: str) -> int:
    h, m, s = hms.split(":")
    return int(h) * 3600 + int(m) * 60 + int(float(s))


OPEN_S = _secs(SESSION_START)
CLOSE_S = _secs(SESSION_END)
LUMP_FROM = _secs("15:00:00")

# ---------------------------------------------------------------- data loading
_cache: dict[str, tuple[float, int, list]] = {}


def load_ticks(path: Path) -> list[tuple[int, float, int, float, float]]:
    """Return [(secs_of_day, price, cum_volume, bid, ask)], cached by mtime/size."""
    st = path.stat()
    key = str(path)
    hit = _cache.get(key)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    rows = []
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", newline="") as f:
        reader = csv.reader(f)
        header = next(reader, None) or []
        ix = {h.strip(): i for i, h in enumerate(header)}
        need = ("timestamp", "price", "cum_volume", "bid", "ask")
        if not all(k in ix for k in need):
            return []
        it, ip, iv, ib, ia = (ix[k] for k in need)
        for r in reader:
            try:
                ts = r[it]
                secs = _secs(ts[11:].strip() or "0:0:0")
                rows.append((secs, float(r[ip]), int(float(r[iv])), float(r[ib] or 0), float(r[ia] or 0)))
            except (ValueError, IndexError):
                continue  # half-written last line, blank line, etc.
    _cache[key] = (st.st_mtime, st.st_size, rows)
    return rows


def classify(rows):
    """Turn snapshots into estimated trades: [(secs, price, volume, side)] side=+1 buy/-1 sell."""
    out = []
    prev_cum = None
    prev_price = None
    side = 1
    recent: list[int] = []
    skipped = 0
    session_vol = 0
    for secs, price, cum, bid, ask in rows:
        if prev_cum is None or cum < prev_cum:  # first row or counter reset
            prev_cum, prev_price = cum, price
            continue
        dv = cum - prev_cum
        prev_cum = cum
        if secs < OPEN_S or secs >= CLOSE_S:  # skip pre-open auction / post-close
            prev_price = price
            continue
        if dv <= 0 or price <= 0:
            continue
        # Ignore lumps of volume that are not normal trading (e.g. the exchange adding
        # closing-session / block volume in one update): far bigger than recent updates.
        if len(recent) >= 50 and secs >= LUMP_FROM:  # end-of-day lumps only
            med = sorted(recent)[len(recent) // 2]
            if dv > max(100 * med, 1000) and dv > 0.08 * session_vol:
                skipped += dv
                continue
        session_vol += dv
        recent.append(dv)
        if len(recent) > 300:
            recent.pop(0)
        s = 0
        if 0 < bid < ask:  # usable quote
            if price >= ask:
                s = 1
            elif price <= bid:
                s = -1
        if s == 0 and prev_price is not None:
            if price > prev_price:
                s = 1
            elif price < prev_price:
                s = -1
        if s == 0:
            s = side
        side = s
        prev_price = price
        out.append((secs, price, dv, s))
    return out


def level(price: float, row: float) -> float:
    return round(math.floor(price / row + 1e-9) * row, 4)


def hhmm(secs: int) -> str:
    return f"{secs // 3600:02d}:{secs % 3600 // 60:02d}"


def day_file(sym: str, date: str) -> Path | None:
    for p in (TICKS_DIR / sym / f"{sym}_{date}.csv", TICKS_DIR / sym / f"{sym}_{date}.csv.gz"):
        if p.exists():
            return p
    return None


def build(sym: str, date: str, tf: int, row: float) -> dict:
    path = day_file(sym, date)
    if path is None:
        return {"error": f"No data file for {sym} on {date}"}
    trades = classify(load_ticks(path))
    span = tf * 60
    candles: dict[int, dict] = {}
    profile: dict[float, list[int]] = {}
    for secs, price, vol, s in trades:
        b = (secs - OPEN_S) // span
        c = candles.get(b)
        if c is None:
            c = candles[b] = {"t": hhmm(OPEN_S + b * span), "o": price, "h": price, "l": price,
                              "c": price, "v": 0, "buy": 0, "sell": 0, "fp": {}}
        c["h"] = max(c["h"], price)
        c["l"] = min(c["l"], price)
        c["c"] = price
        c["v"] += vol
        lv = level(price, row)
        cell = c["fp"].setdefault(lv, [0, 0])  # [sell, buy]
        p = profile.setdefault(lv, [0, 0])
        if s > 0:
            c["buy"] += vol
            cell[1] += vol
            p[1] += vol
        else:
            c["sell"] += vol
            cell[0] += vol
            p[0] += vol
    out = []
    cvd = 0
    for b in sorted(candles):
        c = candles[b]
        c["delta"] = c["buy"] - c["sell"]
        cvd += c["delta"]
        c["cvd"] = cvd
        c["fp"] = [[lv, sv, bv] for lv, (sv, bv) in sorted(c["fp"].items())]
        out.append(c)

    levels = sorted(profile)
    poc = vah = val = None
    if levels:
        vols = [sum(profile[lv]) for lv in levels]
        total = sum(vols)
        pi = max(range(len(levels)), key=lambda i: vols[i])
        lo = hi = pi
        acc = vols[pi]
        while acc < 0.7 * total and (lo > 0 or hi < len(levels) - 1):
            up = vols[hi + 1] if hi < len(levels) - 1 else -1
            dn = vols[lo - 1] if lo > 0 else -1
            if up >= dn:
                hi += 1
                acc += up
            else:
                lo -= 1
                acc += dn
        poc, vah, val = levels[pi], levels[hi], levels[lo]
    mtime = datetime.fromtimestamp(path.stat().st_mtime, IST).strftime("%H:%M:%S")
    return {
        "sym": sym, "date": date, "tf": tf, "row": row, "updated": mtime,
        "candles": out,
        "profile": [[lv, profile[lv][0], profile[lv][1]] for lv in levels],
        "poc": poc, "vah": vah, "val": val,
    }


def symbols() -> list[str]:
    if not TICKS_DIR.exists():
        return []
    names = [p.name for p in TICKS_DIR.iterdir()
             if p.is_dir() and SAFE.match(p.name) and any(p.glob(f"{p.name}_*.csv*"))]
    index = ["NIFTY-FUT", "BANKNIFTY-FUT", "FINNIFTY-FUT", "MIDCPNIFTY-FUT", "NIFTYNXT50-FUT"]
    # index futures first, then stocks, then stock futures (each alphabetical)
    return sorted(names, key=lambda n: (0, index.index(n)) if n in index
                  else (1 if not n.endswith("-FUT") else 2, n))


def dates(sym: str) -> list[str]:
    d = TICKS_DIR / sym
    found = []
    for p in d.glob(f"{sym}_*.csv*"):
        m = re.search(r"(\d{4}-\d{2}-\d{2})\.csv(\.gz)?$", p.name)
        if m:
            found.append(m.group(1))
    return sorted(set(found), reverse=True)


def default_row(sym: str, date: str) -> float:
    """Pick a footprint row size so a typical day has a readable number of levels."""
    try:
        rows = load_ticks(day_file(sym, date))
        price = next((r[1] for r in reversed(rows) if r[1] > 0), 1000.0)
    except (OSError, TypeError):
        price = 1000.0
    for step in (0.05, 0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10, 20, 50):
        if price * 0.0003 <= step:  # ~0.03% of price per row
            return step
    return 50.0


# ---------------------------------------------------------------- web server
class Handler(BaseHTTPRequestHandler):
    server_version = "OrderFlow/1.0"

    def log_message(self, fmt, *args):  # keep journal quiet except errors
        pass

    def _auth_ok(self) -> bool:
        h = self.headers.get("Authorization", "")
        if not h.startswith("Basic "):
            return False
        try:
            user, _, pw = base64.b64decode(h[6:]).decode().partition(":")
        except Exception:
            return False
        return hmac.compare_digest(user, USER) & hmac.compare_digest(pw, PASSWORD)

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, separators=(",", ":")).encode(), "application/json")

    def do_GET(self):
        if not self._auth_ok():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Order Flow"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/":
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif u.path == "/api/symbols":
                self._json({"symbols": symbols()})
            elif u.path == "/api/dates":
                sym = q.get("sym", "")
                if not SAFE.match(sym):
                    return self._json({"error": "bad symbol"}, 400)
                ds = dates(sym)
                self._json({"dates": ds, "row": default_row(sym, ds[0]) if ds else 1})
            elif u.path == "/api/data":
                sym, date = q.get("sym", ""), q.get("date", "")
                if not SAFE.match(sym) or not DATE_RE.match(date):
                    return self._json({"error": "bad symbol or date"}, 400)
                tf = max(1, min(60, int(q.get("tf", "5"))))
                row = float(q.get("row", "0") or 0) or default_row(sym, date)
                row = max(0.01, min(1000.0, row))
                self._json(build(sym, date, tf, row))
            else:
                self._send(404, b"not found", "text/plain")
        except Exception as e:  # never crash the server on one bad request
            self._json({"error": str(e)}, 500)


PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<title>Order Flow</title>
<style>
 :root{--bg:#0f1216;--panel:#171b21;--grid:#232a33;--text:#c9d1d9;--muted:#7d8590;
  --up:#26a69a;--dn:#ef5350;--poc:#f5c542;--va:#4a90e2}
 *{box-sizing:border-box} html,body{margin:0;height:100%;background:var(--bg);color:var(--text);
  font:13px -apple-system,Segoe UI,Roboto,sans-serif;overflow:hidden}
 #bar{display:flex;flex-wrap:wrap;gap:6px;align-items:center;padding:6px 8px;background:var(--panel);
  border-bottom:1px solid var(--grid)}
 select,button,input{background:#0f1216;color:var(--text);border:1px solid #2d3640;border-radius:6px;
  padding:5px 8px;font:inherit}
 input{width:64px} button{cursor:pointer} button.on{background:#1f6feb;border-color:#1f6feb;color:#fff}
 #info{padding:4px 8px;color:var(--muted);font:12px ui-monospace,Menlo,Consolas,monospace;min-height:22px}
 body{display:flex;flex-direction:column} #wrap{flex:1;min-height:0;position:relative;overflow:hidden}
 canvas{position:absolute;left:0;top:0}
 canvas{display:block;touch-action:none}
 .lbl{color:var(--muted)} #status{margin-left:auto;color:var(--muted)}
</style></head><body>
<div id="bar">
 <select id="sym"></select>
 <select id="date"></select>
 <select id="tf"><option>1</option><option>3</option><option selected>5</option><option>15</option><option>30</option></select>
 <span class="lbl">row</span><input id="row" type="number" step="0.05" min="0.05">
 <button id="zin">+</button><button id="zout">&minus;</button>
 <button id="latest">Latest</button>
 <button id="live" class="on">Live</button>
 <span id="status"></span>
</div>
<div id="info">Loading&hellip;</div>
<div id="wrap"><canvas id="cv"></canvas></div>
<script>
const $=id=>document.getElementById(id);
const cv=$('cv'), ctx=cv.getContext('2d');
let D=null, cw=innerWidth<700?34:60, off=0, hover=-1, live=true, timer=null;
const css=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const C={bg:css('--bg'),grid:css('--grid'),text:css('--text'),muted:css('--muted'),up:css('--up'),dn:css('--dn'),poc:css('--poc'),va:css('--va')};
const fmtV=v=>{const a=Math.abs(v);return a>=1e7?(v/1e7).toFixed(1)+'Cr':a>=1e5?(v/1e5).toFixed(1)+'L':a>=1e3?(v/1e3).toFixed(1)+'k':''+v};
const fmtP=p=>(+p).toFixed(2);

async function j(u){const r=await fetch(u);return r.json()}
async function init(){
  const s=await j('/api/symbols');
  $('sym').innerHTML=s.symbols.map(x=>`<option>${x}</option>`).join('');
  if(!s.symbols.length){$('info').textContent='No symbols found in ticks folder';return}
  await loadDates(); }
async function loadDates(){
  const r=await j('/api/dates?sym='+encodeURIComponent($('sym').value));
  $('date').innerHTML=r.dates.map(x=>`<option>${x}</option>`).join('');
  $('row').value=r.row; off=0; await load(); }
async function load(){
  const q=`sym=${encodeURIComponent($('sym').value)}&date=${$('date').value}&tf=${$('tf').value}&row=${$('row').value}`;
  try{ const d=await j('/api/data?'+q);
    if(d.error){$('info').textContent=d.error;D=null;draw();return}
    D=d; $('status').textContent='updated '+d.updated+' IST'; draw(); }
  catch(e){$('status').textContent='offline - retrying'}
}
function schedule(){clearInterval(timer); if(live) timer=setInterval(()=>{ if($('date').selectedIndex===0) load() },5000)}

function size(){
  const w=$('wrap').clientWidth,h=$('wrap').clientHeight,r=devicePixelRatio||1;
  cv.width=w*r;cv.height=h*r;cv.style.width=w+'px';cv.style.height=h+'px';
  ctx.setTransform(r,0,0,r,0,0); draw();
}

function draw(){
  const W=cv.clientWidth,H=cv.clientHeight; ctx.fillStyle=C.bg;ctx.fillRect(0,0,W,H);
  if(!D||!D.candles.length){ctx.fillStyle=C.muted;ctx.font='14px sans-serif';
    ctx.fillText(D?'No trades yet for this day (market opens 09:15 IST)':'',20,40);return}
  const AX=58, PW=W-AX, priceH=Math.round(H*0.66), dH=Math.round(H*0.15), cH=H-priceH-dH;
  const profW=Math.round(PW*0.18), CW=PW-profW;   // candles left of the profile column
  const cs=D.candles, n=cs.length, vis=Math.max(1,Math.floor(CW/cw));
  off=Math.max(0,Math.min(off,Math.max(0,n-vis)));
  const end=n-off, start=Math.max(0,end-vis), V=cs.slice(start,end);
  const xOf=i=>CW-(V.length-i)*cw;   // left edge of candle i in V
  // price scale
  let lo=Infinity,hi=-Infinity; V.forEach(c=>{lo=Math.min(lo,c.l);hi=Math.max(hi,c.h)});
  const pad=Math.max((hi-lo)*0.06,D.row*2); lo-=pad;hi+=pad;
  const y=p=>8+(hi-p)/(hi-lo)*(priceH-16);
  const rowPx=Math.abs(y(0)-y(D.row));
  // grid + price axis
  ctx.font='11px ui-monospace,Menlo,Consolas,monospace';ctx.textBaseline='middle';
  const step=niceStep((hi-lo)/8);
  for(let p=Math.ceil(lo/step)*step;p<=hi;p+=step){const yy=Math.round(y(p))+.5;
    ctx.strokeStyle=C.grid;ctx.beginPath();ctx.moveTo(0,yy);ctx.lineTo(PW,yy);ctx.stroke();
    ctx.fillStyle=C.muted;ctx.textAlign='left';ctx.fillText(fmtP(p),PW+4,yy)}
  // session volume profile (behind candles, right side)
  const prof=D.profile, maxPV=Math.max(1,...prof.map(p=>p[1]+p[2]));
  const vahY=y(D.vah+D.row), valY=y(D.val);
  ctx.fillStyle='rgba(74,144,226,0.07)';ctx.fillRect(0,vahY,PW,valY-vahY);
  prof.forEach(([lv,s,b])=>{const y0=y(lv+D.row),hh=Math.max(1,rowPx-(rowPx>3?1:0));
    const wS=s/maxPV*profW,wB=b/maxPV*profW, inVA=lv>=D.val&&lv<=D.vah;
    ctx.globalAlpha=inVA?0.35:0.18;
    ctx.fillStyle=C.dn;ctx.fillRect(PW-wS-wB,y0,wS,hh);
    ctx.fillStyle=C.up;ctx.fillRect(PW-wB,y0,wB,hh);ctx.globalAlpha=1});
  hline(y(D.poc+D.row/2),C.poc,'POC '+fmtP(D.poc),PW,AX);
  hline(vahY,C.va,'VAH',PW,AX,true); hline(valY,C.va,'VAL',PW,AX,true);
  // candles / footprint
  const fpMode=cw>=70&&rowPx>=3, showNums=fpMode&&rowPx>=11;
  V.forEach((c,i)=>{const x=xOf(i),up=c.c>=c.o,col=up?C.up:C.dn;
    if(fpMode){
      const maxCell=Math.max(1,...c.fp.map(f=>Math.max(f[1],f[2])));
      const bx=x+4,bw=cw-8;
      c.fp.forEach(([lv,s,b])=>{const y0=y(lv+D.row),hh=Math.max(1,rowPx-1);
        // imbalance: one side 3x the other
        let bg='rgba(125,133,144,'+(0.08+0.35*Math.max(s,b)/maxCell)+')';
        if(b>=3*Math.max(s,1)&&b>0) bg='rgba(38,166,154,'+(0.25+0.5*b/maxCell)+')';
        else if(s>=3*Math.max(b,1)&&s>0) bg='rgba(239,83,80,'+(0.25+0.5*s/maxCell)+')';
        ctx.fillStyle=bg;ctx.fillRect(bx+4,y0,bw-4,hh);
        if(showNums){ctx.fillStyle=C.text;ctx.font=Math.min(11,rowPx-2)+'px ui-monospace,Menlo,Consolas,monospace';
          ctx.textAlign='right';ctx.fillText(fmtV(s),bx+4+(bw-4)/2-3,y0+hh/2);
          ctx.textAlign='left';ctx.fillText(fmtV(b),bx+4+(bw-4)/2+3,y0+hh/2)}});
      // thin OHLC strip on left of the cell column
      ctx.fillStyle=col;ctx.fillRect(bx,y(c.h),2,Math.max(1,y(c.l)-y(c.h)));
      ctx.fillRect(bx-1,Math.min(y(c.o),y(c.c)),4,Math.max(1,Math.abs(y(c.o)-y(c.c))));
    } else {
      const mid=Math.round(x+cw/2)+.5,bw=Math.max(1,cw*0.6);
      ctx.strokeStyle=col;ctx.beginPath();ctx.moveTo(mid,y(c.h));ctx.lineTo(mid,y(c.l));ctx.stroke();
      ctx.fillStyle=col;ctx.fillRect(x+(cw-bw)/2,Math.min(y(c.o),y(c.c)),bw,Math.max(1,Math.abs(y(c.o)-y(c.c))));
    }
  });
  // delta bars
  const dTop=priceH, dMid=dTop+dH/2, maxD=Math.max(1,...V.map(c=>Math.abs(c.delta)));
  sep(dTop,PW,W,'Delta');
  V.forEach((c,i)=>{const x=xOf(i),h=c.delta/maxD*(dH/2-6);
    ctx.fillStyle=c.delta>=0?C.up:C.dn;ctx.fillRect(x+cw*0.2,dMid-Math.max(h,0),cw*0.6,Math.abs(h)||1);
    if(cw>=46){ctx.fillStyle=C.text;ctx.font='10px ui-monospace,Menlo,Consolas,monospace';ctx.textAlign='center';
      ctx.fillText(fmtV(c.delta),x+cw/2,c.delta>=0?dMid+8:dMid-8)}});
  // CVD line
  const cTop=priceH+dH; sep(cTop,PW,W,'CVD');
  let cl=Math.min(...V.map(c=>c.cvd)),ch=Math.max(...V.map(c=>c.cvd)); if(cl===ch){cl-=1;ch+=1}
  const yc=v=>cTop+8+(ch-v)/(ch-cl)*(cH-20);
  ctx.strokeStyle=C.va;ctx.lineWidth=1.5;ctx.beginPath();
  V.forEach((c,i)=>{const x=xOf(i)+cw/2;i?ctx.lineTo(x,yc(c.cvd)):ctx.moveTo(x,yc(c.cvd))});ctx.stroke();ctx.lineWidth=1;
  ctx.fillStyle=C.muted;ctx.textAlign='left';ctx.fillText(fmtV(V[V.length-1].cvd),PW+4,yc(V[V.length-1].cvd));
  // time labels
  ctx.fillStyle=C.muted;ctx.textAlign='center';const every=Math.max(1,Math.ceil(60/cw));
  V.forEach((c,i)=>{if((start+i)%every===0)ctx.fillText(c.t,xOf(i)+cw/2,priceH-6)});
  // hover highlight + info
  const hi_=hover>=0&&hover<V.length?hover:V.length-1, hc=V[hi_];
  if(hover>=0&&hover<V.length){ctx.fillStyle='rgba(255,255,255,0.05)';ctx.fillRect(xOf(hover),0,cw,H)}
  $('info').textContent=`${D.sym} ${hc.t}  O ${fmtP(hc.o)} H ${fmtP(hc.h)} L ${fmtP(hc.l)} C ${fmtP(hc.c)}  Vol ${fmtV(hc.v)}  Δ ${fmtV(hc.delta)}  CVD ${fmtV(hc.cvd)}  |  POC ${fmtP(D.poc)} VAH ${fmtP(D.vah+D.row)} VAL ${fmtP(D.val)}  (buy/sell estimated)`;
  cv._map={xOf,vlen:V.length,PW:CW};
}
function hline(yy,col,label,PW,AX,dash){ctx.strokeStyle=col;ctx.setLineDash(dash?[4,4]:[]);ctx.beginPath();
  ctx.moveTo(0,Math.round(yy)+.5);ctx.lineTo(PW,Math.round(yy)+.5);ctx.stroke();ctx.setLineDash([]);
  ctx.fillStyle=col;ctx.fillRect(PW,yy-8,AX,16);ctx.fillStyle='#000';ctx.textAlign='left';ctx.font='10px ui-monospace,Menlo,Consolas,monospace';ctx.fillText(label,PW+3,yy)}
function sep(yy,PW,W,label){ctx.strokeStyle='#2d3640';ctx.beginPath();ctx.moveTo(0,yy+.5);ctx.lineTo(W,yy+.5);ctx.stroke();
  ctx.fillStyle=C.muted;ctx.textAlign='left';ctx.font='11px sans-serif';ctx.fillText(label,6,yy+10)}
function niceStep(r){const p=Math.pow(10,Math.floor(Math.log10(r))),f=r/p;return (f<1.5?1:f<3?2:f<7?5:10)*p}

// interaction: drag to pan, wheel / buttons to zoom, tap or hover to inspect
let drag=null;
cv.addEventListener('pointerdown',e=>{drag={x:e.clientX,off,moved:false};cv.setPointerCapture(e.pointerId)});
cv.addEventListener('pointermove',e=>{
  if(drag){const dx=e.clientX-drag.x; if(Math.abs(dx)>4)drag.moved=true; off=Math.max(0,drag.off+Math.round(dx/cw)); draw(); return}
  pick(e)});
cv.addEventListener('pointerup',e=>{if(drag&&!drag.moved)pick(e);drag=null});
cv.addEventListener('wheel',e=>{e.preventDefault();zoom(e.deltaY<0?1.15:1/1.15)},{passive:false});
function pick(e){const m=cv._map;if(!m)return;const r=cv.getBoundingClientRect(),x=e.clientX-r.left;
  const k=Math.floor((x-(m.PW-m.vlen*cw))/cw); hover=x<m.PW&&k>=0?k:-1;draw()}
function zoom(f){cw=Math.max(6,Math.min(220,cw*f));draw()}
$('zin').onclick=()=>zoom(1.4);$('zout').onclick=()=>zoom(1/1.4);
$('latest').onclick=()=>{off=0;hover=-1;draw()};
$('live').onclick=()=>{live=!live;$('live').classList.toggle('on',live);schedule()};
$('sym').onchange=loadDates;$('date').onchange=()=>{off=0;load()};$('tf').onchange=load;$('row').onchange=load;
addEventListener('resize',size);
let _wh='';new ResizeObserver(()=>{const k=$('wrap').clientWidth+'x'+$('wrap').clientHeight;if(k!==_wh){_wh=k;size()}}).observe($('wrap'));
size();init();schedule();
</script></body></html>"""


def main():
    if not PASSWORD:
        sys.exit("Refusing to start: set OF_PASSWORD so the charts are not open to the whole internet.")
    if not TICKS_DIR.exists():
        print(f"Warning: {TICKS_DIR} does not exist yet", file=sys.stderr)
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Order-flow viewer on http://{HOST}:{PORT}  (ticks: {TICKS_DIR})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
