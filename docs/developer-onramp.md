# Developer On-Ramp

## Setup

```bash
cd /root/polymarket-bot
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
python -m pip install flask py-clob-client
```

Run the dashboard:

```bash
python dashboard.py --host 0.0.0.0 --port 8765
```

Run one dry-run cycle:

```bash
python unified_runner.py --dry-run
```

Run daemon mode:

```bash
python unified_runner.py --daemon --interval 12 --dry-run
```

## Important Files

- `src/polybot/scanner.py`: Gamma paging and CLOB v2 orderbook quote enrichment. Gamma discovers markets; CLOB books are authoritative for movement signals.
- `src/polybot/signals.py`: signal normalization, side choice, executable quote checks, spread filters, profit-target coverage, and trade command generation.
- `src/polybot/strategy_arena.py`: thirteen independent dry-run bots with isolated bankrolls.
- `src/polybot/strategy_learner.py`: controller dry-run learner and shared learning export.
- `src/polybot/pulse_tuner.py`: pulse profile definitions and policy recommendations.
- `src/polybot/dashboard.py`: Flask API and process controls.
- `src/polybot/templates/index.html`: arena dashboard UI.

## Runtime State

Runtime files are intentionally ignored by git:

- `sessions/strategy_arena.json`
- `sessions/strategy_arena_events.jsonl`
- `sessions/dry_run_learning_events.jsonl`
- `sessions/dry_run_learning.json`
- `sessions/learning_summary.json`
- `sessions/pulse_tuner.json`
- `sessions/runs.json`
- `sessions/episode_events.jsonl`
- `signals_out/latest_signals.json`
- `signals_out/latest_trade_decision.json`
- `logs/runner_worker.log`

`strategy_arena.json` is the arena authority. It stores `episode_number`, `previous_episode`, `episode_yolo_override`, `risk_mix_seeded_episode`, `shared_learning`, `era_memory`, and every per-bot run with its bankroll, open positions, resolved positions, status, and knobs.

There are separate episode counters:

- `strategy_arena.json` has arena `episode_number`.
- `.dashboard_state.json` has dashboard-level `episode_resets`.
- `dry_run_learning.json` has learner `episode_resets`.

Those counters can differ because the arena, dashboard controls, and controller learner reset at different scopes.

## Reset Semantics

There are three reset paths:

- `POST /api/strategy/arena/reset`: hard-resets the arena state to a fresh episode 1 style arena.
- `POST /api/control/new-episode`: starts a new arena episode, resets active bot bankrolls/positions, and preserves longer-lived learning where configured.
- `POST /api/control/backup-reset`: backs up runtime files, clears broad runtime state, and restarts from a cleaner slate.

Use a new episode when testing a fresh run while keeping accumulated lessons. Use backup reset when prior data is structurally flawed and should not influence future runs.

Direct clean reset from a shell, preserving the paper DB:

```bash
/tmp/polymarket-bot-venv/bin/python - <<'PY'
import importlib.util, json, sys
from pathlib import Path
root = Path("/root/polymarket-bot")
sys.path.insert(0, str(root / "src/polybot"))
spec = importlib.util.spec_from_file_location("polybot_dashboard_module", root / "src/polybot/dashboard.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
print(json.dumps(mod.reset_runtime_state(60.0, clear_paper_db=False), indent=2))
PY
```

When debugging, start with:

```bash
jq '.cycles,.last_cycle' sessions/strategy_arena.json
jq '[.runs[]?.resolved_positions[]?] | group_by(.exit_reason) | map({reason:.[0].exit_reason,count:length,pnl:(map(.pnl//0)|add)})' sessions/strategy_arena.json
tail -n 120 logs/runner_worker.log
```

## Development Rules

- Treat executable CLOB bid/ask pricing as authoritative.
- Treat Gamma pricing as market discovery only. Do not create executable movement signals from Gamma-only prices.
- Do not use midpoint pricing for realized PnL.
- Do not open trades without selected-side executable bid and ask.
- Do not open trades whose expected net move cannot cover the spread-aware take-profit target.
- Keep arena bots isolated: no shared bankroll and no shared open positions.
- If shared learning changes behavior, log both the source evidence and applied adjustment.
- Preserve dry-run behavior unless adding an explicit live-trading path with separate review.

## Verification

Basic syntax check:

```bash
python -m py_compile src/polybot/*.py
```

Functional smoke checks:

```bash
python unified_runner.py --dry-run
curl -sS http://127.0.0.1:8765/api/status
```

Candidate funnel checks:

```bash
jq '.data_source,.clob_quotes,.clob_markets,[.pulse_signals[]?.price_source] | unique?' signals_out/latest_signals.json
jq '.signal_summary | {raw_trade_candidates,filtered_trades,rejected_total,rejection_counts,budget_spend_usd}' signals_out/latest_trade_decision.json
```

Expected healthy signs:

- `latest_signals.json` pulse sources are `clob_orderbook`.
- Rejection counts include actionable reasons such as `profit_target_not_covered`, `spread_trap`, `book_pressure_no_net_edge`, or liquidity/volume filters.
- Accepted/open positions include `metadata.profit_target_covered == true`.
- Resolved positions include `ever_profitable` and `missed_profit_usd`.

Useful dashboard checks:

- The arena leaderboard should show thirteen bots.
- The equity curve should plot one series per bot with hover focus.
- Open positions should show executable unrealized PnL.
- Recent exits should show `exit_reason`, `exit_time`, and signed PnL.

## Arena API Shape

`GET /api/status` includes `arena`, and `GET /api/strategy/arena` returns the arena summary directly. Important fields:

- `rows`: leaderboard rows, one per bot.
- `equity_curves`: plotted PnL series for each bot.
- `open_positions`: active arena positions with executable unrealized fields.
- `recent_resolved`: latest exits.
- `shared_learning`: cross-bot setup and market memory.
- `era_memory`: saved high-quality periods.
- `previous_episode`: previous run snapshot.
- `episode_yolo_override`: manual risk override for a new episode.

## Known Design Pressure

The hardest part is not producing more trades. It is producing trades whose expected move clears the ask-to-bid path. Any change that increases activity must also preserve:

- bankroll exposure cap,
- spread-aware entry,
- executable exit pricing,
- clear reason logging,
- post-trade learning evidence.
