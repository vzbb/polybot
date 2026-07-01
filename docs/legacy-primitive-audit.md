# Legacy Primitive Audit

This file tracks old assumptions that can leak into the multi-bot arena and make the system look like it is learning while it is actually following stale mechanics.

## Fixed Hold Clocks

Status: fixed for arena positions in `src/polybot/strategy_arena.py`.

Old behavior:
- `hold_seconds` was copied into every opened position.
- `resolve_after` acted like a deterministic review/exit clock.
- Bots with the same profile opened positions with identical timing and then resolved in synchronized waves.

Arena behavior now:
- New arena positions keep `planned_hold_seconds` only as analysis metadata.
- New arena positions remove `hold_seconds`, `max_hold_seconds`, `resolve_after`, and `max_resolve_after`.
- `review_after` is randomized per position using a small jitter window.
- Time only schedules a policy review. Profit-taking and stop logic decide whether the position closes.
- Existing arena positions are migrated in place the next time the resolver touches them.

Open follow-up:
- `src/polybot/strategy_learner.py` still uses legacy `resolve_after` and `hold_seconds` for the single-controller dry-run learner.
- `src/polybot/bot.py` and `src/polybot/scalp_executor.py` still contain fixed sleep/hold concepts outside the arena.

## Other Legacy Assumptions To Audit

- Exit pricing: confirm every simulated exit uses the same side's executable bid/ask, never `1 - other_side_price` unless explicitly verified by token pairing.
- Dashboard truncation: any rendered subset must expose the true count separately so 40 visible rows is never mistaken for 40 total positions.
- Legacy learner contamination: shared arena learning should identify source data and avoid treating older flawed runs as equivalent to current arena outcomes.
- Zero-PnL accounting: flat exits must not be counted as losses when reporting win rate or tuning risk.
- Reentry cooldowns: cooldowns should be risk-tier-aware and should not freeze high-yolo experiments for minutes after tiny probe losses.
- Scanner candidate caps: candidate selection should preserve measured price/trend movers and not let book-pressure-only candidates crowd out actual movement.
- Position sizing: sizing knobs must be bounded by bankroll exposure but should still be tunable per profile and episode.
- Exit reason semantics: names like `capital_recycle_exit` should mean policy-driven exit, not hidden max-hold expiry.

## Audit Method

For each primitive, inspect both the runtime state file and the code path that creates or resolves positions. The evidence has to show the behavior directly. A green compile or a dashboard screenshot is not enough.

Useful checks:
- Search for field creation: `rg -n "resolve_after|hold_seconds|max_resolve_after" src/polybot`
- Search for mechanical exits: `rg -n "sleep\\(|max_hold|hold_expired|resolve_after" src/polybot`
- Inspect live arena state: `sessions/strategy_arena.json`
- Inspect controller learner state: `sessions/dry_run_learning.json`
