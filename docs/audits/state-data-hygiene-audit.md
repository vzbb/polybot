# State And Data Hygiene Audit

Status: open
Scope: runtime state, backups, scanner cache, dashboard truth model
Source: multi-agent audit, 2026-07-01

## Summary

The repository does not currently commit runtime JSON/log artifacts, but ignored runtime files are live inputs. That means stale or contaminated state can drive the dashboard and strategy behavior after resets, restarts, and checkouts.

## Findings

1. Dashboard state can be internally inconsistent.
   Files: `.dashboard_state.json`, `sessions/runs.json`
   Risk: dashboard can report an active run/session while the ledger does not contain matching run records.

2. Runtime JSON is live input, not passive logs.
   Files: `src/polybot/dashboard.py`, `sessions/dry_run_learning.json`, `sessions/strategy_arena.json`
   Risk: ignored runtime state can silently become current strategy/dashboard truth.

3. Arena shared learning can retain legacy/negative history after a fresh reset.
   Files: `sessions/strategy_arena.json`, `src/polybot/strategy_learner.py`
   Risk: invalid older runs can influence shared learning, sizing, and profile selection.

4. Backup-reset preserves contaminated data before wiping.
   Files: `src/polybot/dashboard.py`, `backups/runtime/`
   Risk: backups can later re-legitimize flawed state unless marked archive-only.

5. Reset is not a stable clean boundary.
   Files: `src/polybot/dashboard.py`
   Risk: backup-reset can immediately restart workers and repopulate state, making pre-reset and post-reset data hard to distinguish.

6. External scanner cache sits outside repo reset hygiene.
   Files: `src/polybot/config.py`, `src/polybot/scanner.py`
   Risk: `~/.hermes/polymarket_cache.json` can affect movement signals after a nominal repo reset.

7. Large ignored artifacts are present inside the repo tree.
   Paths: `signals_out/`, `data/`, `logs/`, `sessions/`, `backups/`
   Risk: disk growth, accidental copying, and confusion about authoritative current state.

8. Secrets are not tracked in source, but local wallet files require caution.
   Files: `.gitignore`, runtime logs/backups
   Risk: any private key printed in terminal/chat should be treated as compromised and rotated before live use.

## Required Follow-Up

- Move runtime data behind `POLYBOT_RUNTIME_DIR`.
- Stop creating runtime dirs at import time.
- Add a clean reset mode that does not auto-restart.
- Add state provenance fields: `source`, `episode_id`, `created_by_version`, `quarantine_status`.
- Add scripts to inspect and clean runtime state.
- Keep backups archive-only and clearly mark them contaminated unless explicitly promoted.
