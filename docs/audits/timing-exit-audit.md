# Timing And Exit Audit

Status: open
Scope: arena, controller learner, legacy live/scalp modules
Source: multi-agent audit, 2026-07-01

## Summary

The fixed `resolve_after` bug was not isolated. Multiple modules still contain time-driven position lifecycle primitives. The arena has been changed to use randomized `review_after` cadence and to remove `hold_seconds`, `resolve_after`, `max_hold_seconds`, and `max_resolve_after` from arena positions. The controller learner and legacy live/scalp modules still need disposition.

## Findings

1. `src/polybot/strategy_arena.py`
   Status: partially fixed.
   Arena positions now migrate away from fixed hold clocks and use `timing_model = "price_action_review"`.
   Remaining concern: `capital_recycle_exit` and `stale_no_edge_exit` still depend on review counters. That may be acceptable as policy, but it must be treated as policy-driven, not as profit-taking.

2. `src/polybot/strategy_learner.py`
   Status: unfixed.
   The controller learner still writes `resolve_after`, `review_after`, `max_resolve_after`, `hold_seconds`, and `max_hold_seconds` into every simulated position. It resolves positions through timed due/max-due reviews and can emit `policy_cut_loss`, `capital_recycle_exit`, `stale_no_edge_exit`, `policy_bleed_exit`, and `policy_flat_exit`.
   Risk: legacy learner outcomes can contaminate shared learning and dashboard interpretation.

3. `src/polybot/bot.py`
   Status: unfixed legacy module.
   The old live/news scalp path schedules an unconditional exit after `asyncio.sleep(hold_seconds)`.
   Risk: process time, not market state, can become the exit trigger.

4. `src/polybot/scalp_executor.py`
   Status: unfixed legacy module.
   `ScalpExecutor.exit()` sells all shares when called and does not check take-profit, stop-loss, quote quality, spread, or stale state.
   Risk: any caller using a timer or shutdown sweep can force a full exit.

5. `src/polybot/bot.py`
   Status: unfixed legacy module.
   Shutdown exits all active scalps through `exit_all()`.
   Risk: process lifecycle becomes a trading signal.

## Required Follow-Up

- Decide whether the controller learner remains supported or is archived.
- Prevent controller learner resolved trades from feeding arena shared learning unless tagged as legacy and explicitly enabled.
- Move legacy live/scalp modules under `src/polybot/legacy/` or delete them after extracting useful code.
- Add tests proving arena exits happen through profit, stop, or explicit policy, not fixed hold expiry.
