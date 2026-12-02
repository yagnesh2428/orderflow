# Order Flow

My own order-flow charts for NSE stocks (RELIANCE, TCS): footprint candles,
volume profile (POC / value area), delta and CVD. Runs on my DigitalOcean server
as its own user `flow`, completely separate from nifty-desk and equity-desk.

* `recorder.py`: records Dhan live data 09:05–15:35 IST on weekdays into `/home/flow/data/ticks`:
  RELIANCE and TCS stocks plus the current-month future of every NSE stock and index (e.g. `NIFTY-FUT`).
  Older days are compressed automatically, and days older than 60 are deleted.
  Runs at low priority with CPU and memory caps, and pauses if free disk falls below 8 GB, so nifty-desk and equity-desk always come first.
* `orderflow_viewer.py`: password-protected chart page, opens in any browser
* `signals.py`: Telegram paper alerts (liquidity sweep + trapped traders + delta flip) for NIFTY, BANKNIFTY, RELIANCE and TCS futures, with exit alerts and a daily summary. `--replay YYYY-MM-DD` shows what it would have sent on a past day.
* `install.sh`: one-command install / update (run as root)
* `uninstall.sh`: removes the services (desks untouched)

Buy/sell volume is **estimated**, because Dhan's feed sends snapshots rather than every single trade.
