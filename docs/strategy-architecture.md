# Strategy Arena Architecture

The bot is currently a dry-run strategy laboratory. One scanner cycle builds a shared market tape from Gamma market discovery plus executable CLOB v2 books, then thirteen isolated arena profiles consume that same tape with separate bankrolls, open positions, ledgers, and tuning knobs.

## Runtime Loop

1. `scanner.py` pages Gamma markets and enriches them with CLOB orderbook quotes. Movement signals are emitted only when the current and previous cache snapshots are both CLOB-orderbook based.
2. `signals.py` normalizes price-move and book-pressure signals into executable trade commands.
3. `strategy_arena.py` runs every pulse profile against the same signals.
4. `strategy_learner.py` runs the controller dry-run learner and exports shared learning summaries.
5. `dashboard.py` exposes the API and renders the arena dashboard.

## Current Winner Failure Diagnosis

The June 30 runtime snapshot showed 102 resolved arena positions and zero winners:

- `policy_flat_exit`: 91 exits, all small losers, about `-$5.81`.
- `stop_loss`: 10 exits, about `-$25.53`.
- `policy_cut_loss`: 1 exit, about `-$0.03`.
- Open positions were also mostly zero or negative; there was no evidence of missed positive closes in that snapshot.

That points at entry quality more than exit timing. The scanner observes movement, while the simulated trade must buy at ask and exit at bid. A small or stale move can look tradable while still not clearing the bid/ask gap.

## Changes Applied

The resolver now records richer trade diagnostics:

- `resolved_at` is written alongside `exit_time`.
- `ever_profitable` records whether the position was ever marked above zero.
- `missed_profit_usd` records how much tracked unrealized profit was given back before exit.
- Small negative max-hold exits are now `policy_bleed_exit`, not `policy_flat_exit`.
- Raw-PnL losers that never became profitable now resolve as `capital_recycle_exit` after enough reviews, even if spread-adjusted stop math is neutral.
- Zero-movement positions that never became profitable now resolve as `stale_no_edge_exit` after enough reviews.
- Micro profit exits, trailing locks, and review profits all count as profit-taking hits for learner feedback.

The entry gate now checks the selected side's book quality:

- Gamma-only price movement is not tradeable. Gamma is market discovery only; movement signals require CLOB orderbook snapshots.
- A trade requires executable selected-side bid and ask data at entry.
- `selected_side_imbalance` is recorded on the trade and metadata.
- `spread_backed` records whether the observed move is large enough to justify paying spread.
- `profit_target_covered` records whether expected net move can plausibly reach the executable take-profit target.
- A selected side with weak or negative imbalance is rejected unless the expected move covers spread strongly enough.
- A selected side is rejected as `profit_target_not_covered` if the expected net move cannot cover the spread-aware take-profit target.
- Strong book pressure no longer bypasses spread traps unless the selected side itself has supportive imbalance.

Take-profit and stop-loss thresholds are spread-aware:

- `take_profit_pct >= spread_cost_pct * 1.20`
- `stop_loss_pct >= spread_cost_pct * 1.35`
- Controller and arena sizing both cap oversized yolo orders before budget checks.

## Practical Interpretation

If the next run still produces no winners, inspect these fields first:

- `selected_side_imbalance`
- `spread_cost_pct`
- `spread_backed`
- `profit_target_covered`
- `net_expected_move_pct`
- `take_profit_pct`
- `ever_profitable`
- `missed_profit_usd`
- `exit_reason`
- `last_review_reason`

Watch for positions stuck in `held_for_exit_edge` with negative `last_return_pct`, zero-or-positive `last_stop_return_pct`, and `best_unrealized_pnl <= 0`. Those are capital-recycle candidates: the bot is not being stopped by adverse movement after excluding entry spread, but the raw executable PnL is still negative and the position is tying up bankroll.

Also watch for positions with `last_return_pct == 0`, `best_unrealized_pnl <= 0`, and high review counts. Those are stale no-edge candidates and should not remain open indefinitely.

The expected healthy progression is not instant net profit. It is:

1. Some positions become `ever_profitable`.
2. Some profitable positions close as `micro_take_profit`, `review_profit`, `trailing_profit_lock`, or `take_profit`.
3. Strategy variants that never become profitable shrink or stop entering similar setups.
4. Shared learning increasingly down-sizes bad setup/market buckets and broadcasts winners.

## Next Strategy Work

The next useful mechanical improvements are:

- Add side-by-side counterfactual scoring for both Yes and No before choosing a side. The current system chooses side from profile direction model; this still lets multiple bots chase the same expensive side when a cheaper counter-side has better expected ask-to-bid economics.
- Track per-market tick history so entries can use side-local momentum, not only market midpoint delta.
- Add a small randomized exploration budget that explicitly samples both direction models on high-liquidity markets.
- Store sampled rejected candidates, not only reason counts, so dashboard funnel stats explain exactly why bots are idle.
- Separate strategy scoring from execution accounting so model fitness is based on executable ask-to-bid returns only.
