# Polymarket Bot Arena

Dry-run Polymarket CLOB v2 strategy lab with a Flask dashboard and side-by-side simulated strategy bots.

## Current Architecture

This project intentionally uses one controller process and many independent arena bots.

- The controller scans Gamma/CLOB once per cycle.
- Every arena bot receives the same market tape.
- Each arena bot has its own starting bankroll, open positions, resolved ledger, P&L, and tuning knobs.
- No arena bot can exceed its own bankroll exposure.
- Exits use executable bid/ask pricing, not midpoint fantasy fills.

## Run

```bash
cd /root/polymarket-bot
python3 dashboard.py --host 0.0.0.0 --port 8765
```

Then open:

```text
http://<host-or-tailnet-ip>:8765
```

Start the dry-run swarm from the dashboard, or from the API:

```bash
curl -X POST http://127.0.0.1:8765/api/control/start \
  -H 'Content-Type: application/json' \
  -d '{"dry_run": true}'
```

## Useful Commands

```bash
python3 unified_runner.py --dry-run
python3 unified_runner.py --daemon --interval 12 --dry-run
python3 unified_runner.py --status
python3 -m py_compile src/polybot/*.py
```

## API

```text
GET  /api/status
GET  /api/strategy/arena
POST /api/strategy/arena/reset
POST /api/control/start
POST /api/control/stop
POST /api/control/scan
```

## Layout

```text
.
├── dashboard.py              # root wrapper
├── unified_runner.py         # root wrapper
├── runner_supervisor.py      # root wrapper
├── pyproject.toml
├── src/polybot/
│   ├── dashboard.py          # Flask app/API
│   ├── templates/index.html  # arena-first dashboard
│   ├── unified_runner.py     # scan/plan/learn cycle
│   ├── strategy_arena.py     # side-by-side independent dry-run bots
│   ├── strategy_learner.py   # executable dry-run resolution and global learner
│   ├── pulse_tuner.py        # pulse profiles and policy recommendations
│   ├── scanner.py            # Gamma/CLOB scanner
│   ├── signals.py            # trade command generation
│   └── config.py             # repo-root anchored config
├── sessions/                 # runtime ledgers, ignored by git
├── logs/                     # runtime logs, ignored by git
└── signals_out/              # scanner output, ignored by git
```

## Safety

This is dry-run infrastructure. It does not submit live Polygon transactions.

The arena is designed to find and kill bad strategy variants quickly before any production migration.
