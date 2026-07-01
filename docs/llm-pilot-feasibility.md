# LLM Pilot Feasibility Report

## Goal

Use an LLM as a strategy pilot without making market-data costs explode or letting free-form model output directly control money. The LLM should interpret compact market state, propose parameter changes or experiments, and explain why a bot should explore, exploit, pause, or retire.

This is a feasibility plan, not implemented runtime code yet. Files such as `pilot_state.py`, `pilot_schema.py`, `pilot_clients/`, and `pilot_decisions.jsonl` are proposed seams for a future implementation.

## Feasible Architecture

Use one shared market-data cache per cycle. Do not let each bot fetch its own market data.

Pipeline:

1. Scanner builds one normalized tape: markets, CLOB quotes, spreads, depth, recent side movements, and open-position telemetry.
2. Feature reducer compresses the tape into small structured summaries per bot and per market cluster.
3. LLM pilot receives only the reduced state and returns strict JSON.
4. Policy guard validates output against bankroll, exposure, spread, max drawdown, and allowed knob ranges.
5. Arena executes approved decisions in dry-run only.
6. Evaluator scores outcomes and writes compact lessons for future prompts.

## Pilot Contract

The LLM should not emit arbitrary trades. It should emit one of these actions:

- `adjust_knobs`: change sizing, hold, take-profit, stop-loss, entry strictness, or yolo within bounded ranges.
- `promote_setup`: increase priority for a setup bucket with evidence.
- `demote_setup`: reduce size or block a setup bucket with evidence.
- `request_probe`: spend a capped exploration budget on a structured candidate.
- `hold_position`: keep an open position because current telemetry supports it.
- `exit_position`: close because profit, deterioration, or opportunity cost justifies it.

Every action must include evidence fields:

- `profile`
- `market_slug`
- `setup_key`
- `observations`
- `expected_failure_mode`
- `confidence`
- `max_budget_usd`
- `valid_until_cycle`

## Cost Control

LLM calls should be event-driven, not per bot per cycle.

Recommended call schedule:

- Every cycle: no LLM by default; use deterministic policy.
- Every 5-10 cycles: one global pilot call summarizing the swarm.
- On large state changes: one call when a bot hits drawdown, finds a profitable era, or accumulates repeated misses.
- On open positions: only call for positions above a dollar threshold or with non-trivial unrealized PnL.

Token shape:

- Send top 10-20 candidate summaries, not full raw markets.
- Send profile-level metrics, not every historical trade.
- Keep a rolling memory of lessons in structured JSON, capped by recency and evidence quality.

At this size, cheap hosted models can be economically viable because the expensive part is not the number of bots; it is the number of market snapshots. Cache the snapshot once, summarize once, and let the pilots reason from shared summaries.

## Safety Guardrails

The guard layer must be deterministic:

- Never allow total open exposure above bankroll.
- Never allow a single pilot to override global drawdown limits.
- Never accept orders without executable CLOB bid/ask data.
- Never treat midpoint exits as realized PnL.
- Reject pilot JSON that lacks evidence, exceeds knob bounds, or references stale cycles.
- Log the before/after state for every accepted pilot action.

## Evaluation

A pilot is useful only if it improves executable outcomes. Score it on:

- Net PnL after bid/ask spread.
- Share of positions that become `ever_profitable`.
- Profit capture rate: realized profit divided by best tracked unrealized profit.
- Time in market per dollar of PnL.
- Drawdown and busted episodes.
- Improvement versus deterministic bots on the same market tape.

The first target is not live trading. The first target is proving that a pilot can consistently improve arena outcomes while using the exact same scanner snapshots as non-LLM bots.

## Implementation Plan

1. Add `pilot_state.py` to produce compact JSON summaries from arena state.
2. Add `pilot_schema.py` with strict JSON schema validation and knob bounds.
3. Add `pilot_clients/` with provider adapters for OpenRouter, DeepSeek-compatible APIs, and a no-op deterministic test client.
4. Add a `pilot_decisions.jsonl` ledger with prompts, responses, accepted actions, rejected actions, and outcome joins.
5. Add dashboard panels for pilot interventions, accepted actions, and post-action results.
6. Run A/B episodes: deterministic swarm versus pilot-assisted swarm on the same cached tape.

The first integration seam should be after `build_arena_summary()` has produced a compact arena state and before `strategy_arena.py` applies new knob updates. The pilot should consume summaries, not raw market scans, and all accepted decisions should be written back as explicit arena events.

## Go/No-Go Criteria

Go:

- Pilot-assisted bots increase `ever_profitable` share and profit capture rate over several episodes.
- Costs remain small relative to simulated bankroll and expected edge.
- Rejected-action rate trends down as prompts and schemas improve.

No-go:

- The pilot mostly restates dashboard metrics.
- It increases trade count without improving executable returns.
- It produces frequent stale, invalid, or over-budget actions.
- Deterministic counterfactuals outperform it at lower cost.
