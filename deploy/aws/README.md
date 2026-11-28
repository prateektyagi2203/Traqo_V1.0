# Traqo BTST Core on AWS

> **Superseded:** production now runs on the shared 2 GB Lightsail box with systemd timers. See [../lightsail/README.md](../lightsail/README.md). With `slim_docs.jsonl`, peak engine RSS measured on that box is 1.04 GB, so the RAM sizing below is outdated.

Runs the BTST Core strategy unattended on an hourly schedule (`paper_trader.py slot HH:MM`):
09:20 monitor (gap-down exits, cache warm); 12:45 / 13:45 / 14:45 scan + entry within a
cumulative budget of 2 / 4 / 6 (core patterns only at 12:45), with same-day SL/target checks
on the live price; 15:10 expiries, pattern re-validation of today's entries and leftover slots.
Every signal outcome is stored in the `signal_log` table. Data comes from FYERS only (fail-closed: no Yahoo fallback for
Indian tickers); orders go to Zerodha Kite when `EXECUTION_MODE = "LIVE"` in `trading_config.py`.

## 1. Server
- Lightsail 8 GB ($44/mo) or EC2 with 8 GB in `ap-south-1` (Mumbai), Ubuntu. Measured engine RAM: 2.7 GB steady, 3.9 GB peak per run, so 4 GB is too tight.
- Attach an **Elastic IP** and register it as the static IP in the Kite developer console (SEBI rule for order APIs).
- Security group: SSH from your IP only. Use an SSH tunnel for the dashboard (`ssh -L 8521:localhost:8521 ...`); do not open port 8521 publicly.

## 2. Install
```bash
bash deploy/aws/bootstrap.sh
# from your PC: copy runtime data that is not in git
scp -r paper_trades rag_documents_v2 models feedback ubuntu@<elastic-ip>:/opt/traqo/
```

## 3. Secrets (`/opt/traqo/.env`, chmod 600, never commit)
```
KITE_API_KEY=...
KITE_ACCESS_TOKEN=...        # regenerate every morning after Kite login
FYERS_APP_ID=...             # e.g. XXXXXXXXXX-100
FYERS_SECRET_KEY=...
FYERS_REDIRECT_URI=...       # must match the FYERS app's redirect URL
TRAQO_BACKUP_BUCKET=...
```
Kite access tokens expire daily, so the Kite login must be done every trading
morning before 15:10. FYERS tokens expire daily at 06:30 IST: run
`.venv/bin/python fyers_auth.py login` each trading morning (token is stored in the
gitignored `secrets/fyers_token.json`). Without a valid FYERS token every run aborts
and no trade is entered. Check with `.venv/bin/python market_data.py status`.

## 4. Schedule
```bash
crontab deploy/aws/traqo.crontab
```

## 5. Operations
| Task | Command |
|---|---|
| Kill-switch status | `.venv/bin/python paper_trader.py kill_status` |
| Strategy P&L | `.venv/bin/python paper_trader.py prod_report` |
| Emergency stop (blocks all entries) | `touch paper_trades/KILL_SWITCH` |
| Resume | `rm paper_trades/KILL_SWITCH` |
| Logs / alerts | `tail -f paper_trades/scheduler.log paper_trades/ALERTS.log` |

## 6. Going live
Only after 2 weeks of PAPER trading with the kill-switch OK:
set `EXECUTION_MODE = "LIVE"` in `trading_config.py`. The first 15 live trades are capped at Rs 25K each (`PROD_RAMP_*`).
If an exit order fails, the log line `EXIT ORDER FAILED ... SELL MANUALLY IN KITE` is written — check the Kite app.
