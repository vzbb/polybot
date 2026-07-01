# Signal And Gating Audit

Status: open
Scope: scanner, signal builder, pulse tuner, arena opener
Source: multi-agent audit, 2026-07-01

## Summary

The signal pipeline contains several gates that can make profitable trades unreachable or make diagnostics misleading. Some are conservative by design, but several are contradictory with the current arena model.

## Findings

1. Selected-side duplicate checks use the scanner outcome before final side selection.
   Files: `src/polybot/signals.py`
   Risk: valid opposite-side trades can be blocked, while duplicate exposure on the actually selected side can slip through.

2. Scanner caps the public strategy tape before downstream strategy selection.
   Files: `src/polybot/scanner.py`
   Risk: candidates beyond `PULSE_OUTPUT_LIMIT`, `PULSE_MEASURED_OUTPUT_LIMIT`, and `PULSE_BOOK_PRESSURE_OUTPUT_LIMIT` are unrecoverable by downstream logic.

3. Controller profile scoring ignores supported subtypes.
   Files: `src/polybot/pulse_tuner.py`, `src/polybot/signals.py`
   Risk: profile/policy can be chosen from `price_move` only while the tape is dominated by `trend_move` or `book_pressure`.

4. Book-pressure trades are fallback-only in the controller.
   Files: `src/polybot/signals.py`, `src/polybot/pulse_tuner.py`
   Risk: book pressure cannot compete normally with price/trend candidates, even when it is the main available signal class.

5. Spread/profit gates stack into a high required move.
   Files: `src/polybot/signals.py`
   Risk: small real positive-edge scalps may be rejected because raw expected move must cover roughly two times spread cost before later gates.

6. Shared-learning veto is absolute after only three samples.
   Files: `src/polybot/signals.py`, `src/polybot/strategy_arena.py`
   Risk: a tiny early loser sample can permanently block improved later versions of a setup or market.

7. Arena blocks one open position per market slug.
   Files: `src/polybot/strategy_arena.py`
   Risk: opposite-side exposure is impossible even when the selected side economics flip.

8. Arena ranks using untuned profile parameters but enters using tuned profile parameters.
   Files: `src/polybot/strategy_arena.py`
   Risk: high-yolo or relaxed profiles can still see candidates in strict base-profile order, making viable relaxed trades lose to caps/budget fill order.

9. Rejection reporting hides candidate-level contradictions.
   Files: `src/polybot/signals.py`, `src/polybot/strategy_arena.py`
   Risk: dashboard can report one dominant rejection reason without revealing that the selected side changed or the opposite side nearly passed.

## Required Follow-Up

- Make duplicate/reentry keys use final selected side, not raw scanner outcome.
- Separate scanner archival completeness from strategy-visible ranking.
- Make profile scoring subtype-aware.
- Replace absolute shared-learning veto with confidence-weighted sizing or probation.
- Record candidate-level rejection traces for the selected side and best rejected side.
