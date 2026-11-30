# Traqo on the shared Lightsail box (production runbook)

Traqo shares the Arbitrage bot's Lightsail instance: Ubuntu 24.04, 2 vCPU, 2 GB RAM, 2 GB swap. The host clock stays UTC. Every unit runs with `TZ=Asia/Kolkata`, and the timers use `Asia/Kolkata` calendars.

| Piece | How it runs |
|---|---|
| Engine slots 09:20 / 12:45 / 13:45 / 14:45 / 15:10 IST, Mon–Fri | `traqo-slot-HHMM.timer` → `traqo-slot@HH:MM.service`, `flock /tmp/traqo.lock`, nice 19, RAM capped at 1.7 GB (measured peak RSS 1.04 GB). NSE holidays are skipped by `paper_trader.py`. |
| Web API + PWA | `traqo-api.service` on `172.17.0.1:8530` (docker0 bridge; not reachable from the internet) |
| Public HTTPS | Arbitrage's Caddy container → `host.docker.internal:8530` for `traqo.ptlabs.in` |
| Excel export 17:45 IST | `traqo-export.timer` → `/opt/traqo/exports/traqo_export_latest.xlsx` (also downloadable from the PWA) |
| DB backup 18:00 IST | `traqo-backup.timer` → `/opt/traqo/backups/paper_trades_YYYY-MM-DD.db.gz`, kept for 30 days |
| Weekly report Fri 18:30 IST | `traqo-weekly.timer` → `traqo_weekly.py` (7-day P&L, win rate, PF, open count, skipped slots) as a `weekly_report` notification |
| Missed-slot catch-up (PWA button) | `POST /api/run-missed` writes `paper_trades/manual_slot.request` → `traqo-manual.path` → `traqo-manual.service` runs `paper_trader.py slot <HH:MM>` under the same flock. Active only when the latest due slot is missed/failed/data_unavailable, before the 15:25 entry cut-off, FYERS is logged in and the kill-switch is clear. LIVE mode asks for the app password. |
| Exit watch (SL / target, every 60 s) | `traqo-exitwatch.service` (always on, ~75 MB): `exit_watch.py` polls one batched FYERS quote for OPEN real trades 09:15–15:30 IST (at :03 of each minute) and closes a trade at the observed price when SL/target is breached (gap-down rule before 09:20). Writes `paper_trades/exitwatch.heartbeat`; while it is fresh the slots skip today's SL/target checks for the tickers it priced, otherwise they fall back to their own checks and send a "Exit watch is not running" alert. No flock; `trade_closer.close_trade` guarantees a trade (and its Kite SELL) is closed once. |
| Logs | `/opt/traqo/paper_trades/scheduler.log`, `journalctl -u traqo-api -u traqo-exitwatch` |

## Install / update

From the PC, copy the working tree to `/opt/traqo`, including `models/`, `paper_trades/`, `feedback/`, `data/`, `web/dist/` and `rag_documents_v2/slim_docs.jsonl`. Do not copy `.env`, `secrets/` or `.venv/`. Then run:

```bash
cd /opt/traqo && ./deploy/lightsail/install.sh   # idempotent: venv, slim deps, units, timers
```

To update code only, copy the changed files, then run `sudo systemctl restart traqo-api traqo-exitwatch`. The slots pick up new code on their next run.

**The server DB is the source of truth.** Do not run `paper_trader.py` on the PC against a copied DB; the Windows scheduled tasks are disabled.

## `.env` (`/opt/traqo/.env`, chmod 600; never commit it)

```
APP_PASSWORD=...                 # required before DNS goes live; without it, proxied requests get 401/403
SESSION_SECRET=...               # python3 -c "import secrets;print(secrets.token_urlsafe(48))"
FYERS_APP_ID=...
FYERS_SECRET_KEY=...
FYERS_REDIRECT_URI=https://traqo.ptlabs.in/auth/fyers/callback
VAPID_PUBLIC_KEY=... / VAPID_PRIVATE_KEY=... / VAPID_SUBJECT=...   # .venv/bin/python traqo_notify.py vapid
# LIVE only (later): KITE_API_KEY / KITE_API_SECRET, redirect https://traqo.ptlabs.in/auth/kite/callback
```

After editing it, run `sudo systemctl restart traqo-api`. The slots read it on every run.

## Access

- **Before DNS:** run `ssh -i <key.pem> -N -L 8530:172.17.0.1:8530 ubuntu@16.4.134.189`, then open http://127.0.0.1:8530. Tunnel requests are trusted even without `APP_PASSWORD`.
- **After DNS:** add an A record `traqo.ptlabs.in → 16.4.134.189`. Caddy obtains the certificate on its own. Open https://traqo.ptlabs.in on the phone, then use Add to Home Screen.
- **FYERS daily login:** use the PWA (Settings → FYERS login). The FYERS app redirect URL must equal `FYERS_REDIRECT_URI`. Before DNS, run `.venv/bin/python fyers_auth.py login` over SSH and paste the redirected URL.

## Caddy (Arbitrage-Bot)

The tracked Arbitrage files are untouched. Two untracked files, also listed in `.git/info/exclude`, do the work:

- `~/Arbitrage-Bot/docker-compose.override.yml` (template: [docker-compose.override.yml](docker-compose.override.yml)) adds `host.docker.internal` and mounts `deploy/Caddyfile.local` over `/etc/caddy/Caddyfile`.
- `~/Arbitrage-Bot/deploy/Caddyfile.local` (template: [Caddyfile.local](Caddyfile.local)) contains the original Arbitrage block plus the `traqo.ptlabs.in` block.

Apply with `cd ~/Arbitrage-Bot && docker compose up -d --no-deps caddy`. Arbitrage's `deploy/update.sh` runs plain `docker compose`, so it keeps applying the override. If Arbitrage's own Caddyfile changes, mirror that change into `Caddyfile.local`.

## Operations

```bash
systemctl list-timers 'traqo-*'                        # next runs (shown in UTC; 03:50 UTC = 09:20 IST)
sudo systemctl start traqo-slot@15:10.service          # run a slot now (blocks; skips on holidays)
tail -f /opt/traqo/paper_trades/scheduler.log
sudo systemctl disable --now 'traqo-slot-*.timer'      # pause the engine (the API keeps serving)
free -m; systemctl status traqo-slot@12:45 | grep -i memory   # week-1: watch RAM/swap on the 2 GB box
```

Restore a backup: stop the timers, run `gunzip -c backups/paper_trades_<date>.db.gz > paper_trades/paper_trades.db`, then start the timers again.
