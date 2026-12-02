# Order Flow

My own order-flow charts for NSE stocks (RELIANCE, TCS): footprint candles,
volume profile (POC / value area), delta and CVD. Runs on my DigitalOcean server
as its own user `flow`, completely separate from nifty-desk and equity-desk.

* `recorder.py`: records Dhan live data 09:05–15:35 IST on weekdays into `/home/flow/data/ticks`
* `orderflow_viewer.py`: password-protected chart page, opens in any browser
* `install.sh`: one-command install / update (run as root)
* `uninstall.sh`: removes the services (desks untouched)

Buy/sell volume is **estimated**, because Dhan's feed sends snapshots rather than every single trade.
