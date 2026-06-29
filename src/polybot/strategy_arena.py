"""
Side-by-side dry-run strategy arena.

Runs every pulse profile against the same live scanner output with isolated
bankroll, open positions, and resolved P&L. This is simulation only: it does
not submit additional execution plans or paper-trader orders.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Optional

from config import BANKROLL, ROOT, PULSE_RESET_BANKROLL_FLOOR_USD
from pulse_tuner import PROFILES, PulseProfile
from signals import (
    TRADEABLE_SIGNAL_SUBTYPES,
    _build_pulse_trade,
    _edge_per_min,
    load_latest_signals,
)
from strategy_learner import (
    _as_float,
    _exit_quote,
    _iso,
    _load_market_cache,
    _now,
    _parse_dt,
    _position_from_command,
    _pricing_valid,
)


ARENA_STATE_FILE = ROOT / "sessions" / "strategy_arena.json"
ARENA_EVENTS_FILE = ROOT / "sessions" / "strategy_arena_events.jsonl"
ARENA_VERSION = 1
MAX_RESOLVED_PER_RUN = 1500
MIN_ARENA_TRADE_USD = 3.0
STABILITY_MIN_RESOLVED = 60
STABILITY_ROLLING_WINDOW = 30
BROKE_FLOOR_USD = float(PULSE_RESET_BANKROLL_FLOOR_USD)
EXECUTABLE_EXIT_SOURCES = {"clob_live_book", "cache_side_quote", "cache_token_quote"}
EXECUTABLE_EXIT_TYPES = {"best_bid", "best_ask"}
DEFAULT_KNOBS = {
    "size_multiplier": 1.0,
    "hold_multiplier": 1.0,
    "take_profit_multiplier": 1.0,
    "stop_loss_multiplier": 1.0,
    "entry_strictness": 1.0,
}
KNOB_LIMITS = {
    "size_multiplier": (0.30, 1.45),
    "hold_multiplier": (0.45, 1.80),
    "take_profit_multiplier": (0.55, 2.20),
    "stop_loss_multiplier": (0.45, 1.45),
    "entry_strictness": (0.45, 1.80),
}


def _blank_state(bankroll: Optional[float] = None) -> dict:
    now = _iso(_now())
    return {
        "version": ARENA_VERSION,
        "bankroll_start": round(float(bankroll if bankroll is not None else BANKROLL), 4),
        "created_at": now,
        "last_updated": now,
        "cycles": 0,
        "runs": {},
    }


def load_arena_state() -> dict:
    if ARENA_STATE_FILE.exists():
        try:
            state = json.loads(ARENA_STATE_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            state = _blank_state()
    else:
        state = _blank_state()
    state.setdefault("version", ARENA_VERSION)
    state.setdefault("bankroll_start", float(BANKROLL))
    state.setdefault("created_at", _iso(_now()))
    state.setdefault("last_updated", state.get("created_at"))
    state.setdefault("cycles", 0)
    state.setdefault("runs", {})
    return state


def save_arena_state(state: dict) -> None:
    ARENA_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state["last_updated"] = _iso(_now())
    for run in (state.get("runs") or {}).values():
        run["resolved_positions"] = (run.get("resolved_positions") or [])[-MAX_RESOLVED_PER_RUN:]
    ARENA_STATE_FILE.write_text(json.dumps(state, indent=2))


def reset_arena_state(bankroll: Optional[float] = None) -> dict:
    state = _blank_state(bankroll)
    _ensure_runs(state)
    save_arena_state(state)
    _append_event("arena_reset", "arena", {"bankroll_start": state["bankroll_start"]})
    return build_arena_summary(state)


def _append_event(event_type: str, profile_name: str, payload: dict) -> None:
    ARENA_EVENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    event = {
        "event": event_type,
        "timestamp": _iso(_now()),
        "profile": profile_name,
        "payload": payload,
    }
    with open(ARENA_EVENTS_FILE, "a") as f:
        f.write(json.dumps(event, default=str) + "\n")


def _new_run(profile: PulseProfile, bankroll_start: float) -> dict:
    return {
        "profile_name": profile.name,
        "profile": profile.to_dict(),
        "status": "active",
        "bankroll_start": round(float(bankroll_start), 4),
        "bankroll_current": round(float(bankroll_start), 4),
        "open_positions": [],
        "resolved_positions": [],
        "cycle_count": 0,
        "opened_total": 0,
        "resolved_total": 0,
        "last_opened_at": None,
        "last_resolved_at": None,
        "last_signal_count": 0,
        "last_skip_reason": "",
        "knobs": dict(DEFAULT_KNOBS),
        "knob_history": [],
    }


def _ensure_runs(state: dict) -> None:
    bankroll_start = float(state.get("bankroll_start", float(BANKROLL)))
    runs = state.setdefault("runs", {})
    profile_names = {p.name for p in PROFILES}
    for profile in PROFILES:
        run = runs.get(profile.name)
        if not run:
            runs[profile.name] = _new_run(profile, bankroll_start)
            continue
        run.setdefault("profile_name", profile.name)
        run["profile"] = profile.to_dict()
        run.setdefault("status", "active")
        run.setdefault("bankroll_start", bankroll_start)
        run.setdefault("bankroll_current", bankroll_start)
        run.setdefault("open_positions", [])
        run.setdefault("resolved_positions", [])
        run.setdefault("cycle_count", 0)
        run.setdefault("opened_total", len(run.get("open_positions") or []))
        run.setdefault("resolved_total", len(run.get("resolved_positions") or []))
        run.setdefault("last_opened_at", None)
        run.setdefault("last_resolved_at", None)
        run.setdefault("last_signal_count", 0)
        run.setdefault("last_skip_reason", "")
        _ensure_knobs(run)

    for name, run in runs.items():
        if name not in profile_names and run.get("status") != "retired":
            run["status"] = "retired"


def _quote_is_executable(exit_quote: Optional[dict]) -> bool:
    if not exit_quote:
        return False
    return (
        str(exit_quote.get("source") or "") in EXECUTABLE_EXIT_SOURCES
        and str(exit_quote.get("price_type") or "") in EXECUTABLE_EXIT_TYPES
        and exit_quote.get("price") is not None
    )


def _trusted_resolved(run: dict) -> list[dict]:
    return [
        p for p in (run.get("resolved_positions") or [])
        if p.get("pricing_valid") is True or _pricing_valid(p)
    ]


def _resolved_pnl(run: dict) -> float:
    return round(sum(_as_float(p.get("pnl"), 0.0) for p in _trusted_resolved(run)), 4)


def _open_exposure(run: dict) -> float:
    return round(sum(_as_float(p.get("amount_usd"), 0.0) for p in (run.get("open_positions") or [])), 4)


def _refresh_bankroll(run: dict) -> float:
    bankroll = round(_as_float(run.get("bankroll_start"), float(BANKROLL)) + _resolved_pnl(run), 4)
    run["bankroll_current"] = bankroll
    return bankroll


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _ensure_knobs(run: dict) -> dict:
    knobs = dict(DEFAULT_KNOBS)
    existing = run.get("knobs") or {}
    for name, default in DEFAULT_KNOBS.items():
        low, high = KNOB_LIMITS[name]
        knobs[name] = round(_clamp(_as_float(existing.get(name), default), low, high), 4)
    run["knobs"] = knobs
    run.setdefault("knob_history", [])
    return knobs


def _tuned_profile(profile: PulseProfile, run: dict) -> dict:
    knobs = _ensure_knobs(run)
    tuned = profile.to_dict()
    strictness = knobs["entry_strictness"]
    tuned["hold_seconds"] = max(4, int(round(profile.hold_seconds * knobs["hold_multiplier"])))
    tuned["take_profit_pct"] = round(profile.take_profit_pct * knobs["take_profit_multiplier"], 4)
    tuned["stop_loss_pct"] = round(profile.stop_loss_pct * knobs["stop_loss_multiplier"], 4)
    tuned["min_edge_per_min"] = round(profile.min_edge_per_min * strictness, 4)
    tuned["min_equilibrium_score"] = round(profile.min_equilibrium_score * strictness, 4)
    tuned["min_move_pct"] = round(profile.min_move_pct * strictness, 4)
    tuned["max_spread"] = round(max(0.004, profile.max_spread / max(strictness, 0.1)), 4)
    return tuned


def _apply_knobs_to_trade(trade: dict, run: dict) -> dict:
    knobs = _ensure_knobs(run)
    tuned = {**trade}
    metadata = dict(tuned.get("metadata") or {})
    price = _as_float(tuned.get("price"), 0.0)
    amount = _as_float(tuned.get("amount_usd"), 0.0) * knobs["size_multiplier"]
    if price > 0 and amount > 0:
        tuned["amount_usd"] = round(amount, 2)
        tuned["recommended_amount_usd"] = round(amount, 2)
        tuned["shares"] = round(amount / price, 6)
    metadata["arena_knobs"] = dict(knobs)
    tuned["metadata"] = metadata
    return tuned


def _update_run_knobs(run: dict, resolved_now: list[dict], now: datetime) -> None:
    if not resolved_now:
        return

    knobs = _ensure_knobs(run)
    pnl = sum(_as_float(p.get("pnl"), 0.0) for p in resolved_now)
    wins = sum(1 for p in resolved_now if _as_float(p.get("pnl"), 0.0) > 0)
    losses = sum(1 for p in resolved_now if _as_float(p.get("pnl"), 0.0) < 0)
    stop_hits = sum(1 for p in resolved_now if str(p.get("exit_reason") or "") == "stop_loss")
    tp_hits = sum(1 for p in resolved_now if str(p.get("exit_reason") or "") == "take_profit")
    avg_return = sum(_as_float(p.get("return_pct"), 0.0) for p in resolved_now) / max(len(resolved_now), 1)

    if pnl > 0:
        knobs["size_multiplier"] *= 1.08 + min(0.08, avg_return / 100.0)
        knobs["take_profit_multiplier"] *= 1.04 + (0.02 if tp_hits else 0.0)
        knobs["entry_strictness"] *= 0.96
        knobs["hold_multiplier"] *= 0.98 if tp_hits else 1.02
        knobs["stop_loss_multiplier"] *= 0.98
    else:
        loss_pressure = min(0.18, abs(pnl) / max(_as_float(run.get("bankroll_current"), float(BANKROLL)), 1.0))
        knobs["size_multiplier"] *= 0.90 - loss_pressure
        knobs["entry_strictness"] *= 1.08 + loss_pressure
        knobs["stop_loss_multiplier"] *= 0.95 if stop_hits else 1.03
        knobs["take_profit_multiplier"] *= 0.98
        knobs["hold_multiplier"] *= 0.92 if stop_hits else 0.98

    if wins and not losses:
        knobs["entry_strictness"] *= 0.98
    if losses and not wins:
        knobs["entry_strictness"] *= 1.02

    for name, (low, high) in KNOB_LIMITS.items():
        knobs[name] = round(_clamp(_as_float(knobs.get(name), DEFAULT_KNOBS[name]), low, high), 4)

    run["knobs"] = knobs
    history = run.setdefault("knob_history", [])
    history.append({
        "timestamp": _iso(now),
        "samples": len(resolved_now),
        "pnl": round(pnl, 4),
        "wins": wins,
        "losses": losses,
        "take_profit_hits": tp_hits,
        "stop_loss_hits": stop_hits,
        "knobs": dict(knobs),
    })
    run["knob_history"] = history[-80:]


def _status_for_run(run: dict) -> str:
    current = _refresh_bankroll(run)
    open_count = len(run.get("open_positions") or [])
    if current <= BROKE_FLOOR_USD and open_count == 0:
        return "broke"
    if current <= BROKE_FLOOR_USD:
        return "critical"

    trusted = _trusted_resolved(run)
    if len(trusted) >= STABILITY_MIN_RESOLVED:
        rolling = trusted[-STABILITY_ROLLING_WINDOW:]
        rolling_pnl = sum(_as_float(p.get("pnl"), 0.0) for p in rolling)
        rolling_losses = sum(1 for p in rolling if _as_float(p.get("pnl"), 0.0) < 0)
        if rolling_pnl > 0 and rolling_losses <= max(1, len(rolling) // 3):
            return "stabilizing"
    return "active"


def _resolve_positions(run: dict, cache: dict, now: datetime, quote_cache: dict[str, Optional[dict]]) -> dict:
    still_open: list[dict] = []
    resolved_now: list[dict] = []
    unresolved_due = 0

    for position in run.get("open_positions", []) or []:
        due_at = _parse_dt(position.get("resolve_after"))
        due = bool(due_at and due_at <= now)
        exit_quote = _exit_quote(position, cache, quote_cache)

        if not _quote_is_executable(exit_quote):
            if due:
                position["last_resolution_error"] = "executable bid/ask exit not available"
                unresolved_due += 1
            still_open.append(position)
            continue

        exit_price = float(exit_quote["price"])
        entry_price = _as_float(position.get("entry_price"), 0.0)
        shares = _as_float(position.get("shares"), 0.0)
        side = str(position.get("action") or "buy").lower()
        direction = 1 if side == "buy" else -1
        pnl = (exit_price - entry_price) * shares * direction
        return_pct = ((exit_price - entry_price) / entry_price * 100 * direction) if entry_price > 0 else 0.0
        take_profit_pct = _as_float(position.get("take_profit_pct"), 0.0)
        stop_loss_pct = _as_float(position.get("stop_loss_pct"), 0.0)

        exit_reason = ""
        if take_profit_pct > 0 and return_pct >= take_profit_pct:
            exit_reason = "take_profit"
        elif stop_loss_pct > 0 and return_pct <= -stop_loss_pct:
            exit_reason = "stop_loss"
        elif due:
            exit_reason = "hold_expired"

        if not exit_reason:
            still_open.append(position)
            continue

        resolved = {
            **position,
            "status": "resolved",
            "exit_reason": exit_reason,
            "exit_time": _iso(now),
            "exit_price": round(exit_price, 6),
            "exit_price_type": exit_quote.get("price_type", ""),
            "exit_price_source": exit_quote.get("source", ""),
            "exit_token_id": exit_quote.get("token_id", ""),
            "exit_best_bid": round(_as_float(exit_quote.get("best_bid"), 0.0), 6)
            if exit_quote.get("best_bid") is not None else None,
            "exit_best_ask": round(_as_float(exit_quote.get("best_ask"), 0.0), 6)
            if exit_quote.get("best_ask") is not None else None,
            "exit_spread": round(_as_float(exit_quote.get("spread"), 0.0), 6)
            if exit_quote.get("spread") is not None else None,
            "exit_book_timestamp": exit_quote.get("book_timestamp"),
            "exit_book_hash": exit_quote.get("book_hash"),
            "price_delta": round(exit_price - entry_price, 6),
            "pnl": round(pnl, 4),
            "return_pct": round(return_pct, 2),
            "win": pnl > 0,
            "pricing_valid": True,
        }
        resolved_now.append(resolved)
        _append_event("resolved", run.get("profile_name", ""), {
            "market_slug": resolved.get("market_slug"),
            "outcome": resolved.get("side_outcome") or resolved.get("outcome"),
            "exit_reason": exit_reason,
            "pnl": resolved["pnl"],
            "return_pct": resolved["return_pct"],
        })

    if resolved_now:
        run["last_resolved_at"] = _iso(now)
        run["resolved_total"] = int(run.get("resolved_total", 0) or 0) + len(resolved_now)
        _update_run_knobs(run, resolved_now, now)

    run["open_positions"] = still_open
    run["resolved_positions"] = (run.get("resolved_positions") or []) + resolved_now

    return {
        "resolved": len(resolved_now),
        "unresolved_due": unresolved_due,
        "pnl": round(sum(_as_float(p.get("pnl"), 0.0) for p in resolved_now), 4),
        "wins": sum(1 for p in resolved_now if p.get("win")),
        "losses": sum(1 for p in resolved_now if not p.get("win")),
    }


def _tradeable_signals(signals: dict) -> list[dict]:
    pulse_signals = signals.get("pulse_signals") or signals.get("velocity_signals") or []
    return [
        s for s in pulse_signals
        if str(s.get("signal_subtype") or "").strip().lower() in TRADEABLE_SIGNAL_SUBTYPES
    ]


def _signal_rank_key(sig: dict, profile: PulseProfile) -> tuple:
    subtype = str(sig.get("signal_subtype") or "").strip().lower()
    change_pct = abs(_as_float(sig.get("change_pct"), 0.0))
    if subtype == "book_pressure":
        change_pct = max(change_pct, abs(_as_float(sig.get("book_pressure_score"), 0.0)) * 2.5)

    pressure = _as_float(sig.get("pressure_alignment"), 0.0)
    pressure_score = _as_float(sig.get("book_pressure_score"), 0.0)
    if profile.regime == "momentum":
        pressure_fit = max(pressure, 0.0) + max(pressure_score, 0.0) * 0.10
    else:
        pressure_fit = abs(min(pressure, 0.0)) + abs(min(pressure_score, 0.0)) * 0.10

    spread = max(_as_float(sig.get("spread"), 0.0), 0.0)
    tightness = max(0.0, 1.0 - spread / max(profile.max_spread, 1e-6))
    edge = _edge_per_min(change_pct, profile.hold_seconds)
    return (
        _as_float(sig.get("equilibrium_score"), 0.0) + pressure_fit,
        edge,
        tightness,
        _as_float(sig.get("volume"), 0.0),
        _as_float(sig.get("liquidity"), 0.0),
    )


def _trim_trade_to_budget(trade: dict, remaining: float) -> Optional[dict]:
    if remaining < MIN_ARENA_TRADE_USD:
        return None
    price = _as_float(trade.get("price"), 0.0)
    if price <= 0:
        return None
    trimmed = {**trade}
    amount = round(float(remaining), 2)
    trimmed["amount_usd"] = amount
    trimmed["recommended_amount_usd"] = amount
    trimmed["shares"] = round(amount / price, 6)
    metadata = dict(trimmed.get("metadata") or {})
    metadata["budget_trimmed"] = True
    metadata["budget_trimmed_to_usd"] = amount
    trimmed["metadata"] = metadata
    return trimmed if trimmed["shares"] >= 1 else None


def _open_positions_for_profile(run: dict, profile: PulseProfile, signals: dict, now: datetime) -> dict:
    tradeable = _tradeable_signals(signals)
    run["last_signal_count"] = len(tradeable)

    if run.get("status") in {"broke", "retired"}:
        run["last_skip_reason"] = run.get("status")
        return {"opened": 0, "skipped": 0, "budget_skipped": 0}

    bankroll_current = _refresh_bankroll(run)
    open_positions = run.get("open_positions") or []
    tuned_profile = _tuned_profile(profile, run)
    max_positions = max(1, int(tuned_profile.get("max_trades") or profile.max_trades or 1))
    if len(open_positions) >= max_positions:
        run["last_skip_reason"] = "max_open_positions"
        return {"opened": 0, "skipped": 0, "budget_skipped": 0}

    exposure = _open_exposure(run)
    cash_budget = max(0.0, bankroll_current - exposure)
    if cash_budget < MIN_ARENA_TRADE_USD:
        run["last_skip_reason"] = "bankroll_committed"
        return {"opened": 0, "skipped": len(tradeable), "budget_skipped": len(tradeable)}

    ranked = sorted(
        tradeable,
        key=lambda s: _signal_rank_key(s, profile),
        reverse=True,
    )

    balance = {
        "cash": bankroll_current,
        "starting_balance": run.get("bankroll_start", float(BANKROLL)),
        "positions_value": 0.0,
        "data": open_positions,
    }
    existing_slugs = {str(p.get("market_slug") or "") for p in open_positions}
    opened: list[dict] = []
    skipped = 0
    budget_skipped = 0
    budget_spend = 0.0

    for sig in ranked:
        if len(open_positions) + len(opened) >= max_positions:
            break
        if str(sig.get("slug") or "") in existing_slugs:
            skipped += 1
            continue

        enriched = {
            **sig,
            "pulse_profile": profile.name,
            "direction_model": tuned_profile.get("direction_model", profile.direction_model),
            "hold_seconds": tuned_profile.get("hold_seconds", profile.hold_seconds),
        }
        trade = _build_pulse_trade(
            enriched,
            balance,
            tuned_profile,
            len(open_positions) + len(opened),
            max_positions,
        )
        if not trade:
            skipped += 1
            continue

        trade = _apply_knobs_to_trade(trade, run)

        remaining = cash_budget - budget_spend
        trade_amount = _as_float(trade.get("amount_usd"), 0.0)
        if trade_amount > remaining:
            trade = _trim_trade_to_budget(trade, remaining)
            if not trade:
                budget_skipped += 1
                continue
            trade_amount = _as_float(trade.get("amount_usd"), 0.0)

        metadata = dict(trade.get("metadata") or {})
        metadata.update({
            "arena_profile": profile.name,
            "arena_bankroll_start": run.get("bankroll_start", float(BANKROLL)),
            "arena_bankroll_current": bankroll_current,
            "arena_open_exposure": exposure,
        })
        trade["metadata"] = metadata
        trade["arena_profile"] = profile.name
        trade["bankroll_start"] = run.get("bankroll_start", float(BANKROLL))

        position = _position_from_command(trade, f"arena:{profile.name}", now)
        if not position:
            skipped += 1
            continue

        position["preset_name"] = "arena"
        position["arena_profile"] = profile.name
        position["pulse_profile"] = profile.name
        position["bankroll_start"] = round(_as_float(run.get("bankroll_start"), float(BANKROLL)), 4)
        position["arena_bankroll_at_entry"] = round(bankroll_current, 4)
        position["arena_cycle"] = int(run.get("cycle_count", 0) or 0)
        opened.append(position)
        existing_slugs.add(position.get("market_slug", ""))
        budget_spend += trade_amount
        _append_event("opened", profile.name, {
            "market_slug": position.get("market_slug"),
            "outcome": position.get("side_outcome") or position.get("outcome"),
            "entry_price": position.get("entry_price"),
            "amount_usd": position.get("amount_usd"),
            "hold_seconds": position.get("hold_seconds"),
        })

    if opened:
        run["open_positions"] = open_positions + opened
        run["opened_total"] = int(run.get("opened_total", 0) or 0) + len(opened)
        run["last_opened_at"] = _iso(now)
        run["last_skip_reason"] = ""
    elif budget_skipped:
        run["last_skip_reason"] = "budget"
    elif skipped:
        run["last_skip_reason"] = "filters"
    else:
        run["last_skip_reason"] = "no_signals"

    return {
        "opened": len(opened),
        "skipped": skipped,
        "budget_skipped": budget_skipped,
        "budget_spend": round(budget_spend, 4),
        "cash_budget": round(cash_budget, 4),
    }


def run_strategy_arena(signals: Optional[dict] = None) -> dict:
    """Advance every profile one cycle using the same scanner output."""
    now = _now()
    state = load_arena_state()
    _ensure_runs(state)
    state["cycles"] = int(state.get("cycles", 0) or 0) + 1
    signals = signals or load_latest_signals()
    cache = _load_market_cache()
    quote_cache: dict[str, Optional[dict]] = {}

    cycle = {
        "opened": 0,
        "resolved": 0,
        "unresolved_due": 0,
        "pnl": 0.0,
        "runs": {},
    }
    profile_by_name = {profile.name: profile for profile in PROFILES}

    for name, run in state.get("runs", {}).items():
        profile = profile_by_name.get(name)
        if not profile:
            continue
        run["cycle_count"] = int(run.get("cycle_count", 0) or 0) + 1

        resolved = _resolve_positions(run, cache, now, quote_cache)
        _refresh_bankroll(run)
        run["status"] = _status_for_run(run)
        opened = _open_positions_for_profile(run, profile, signals, now)
        _refresh_bankroll(run)
        run["status"] = _status_for_run(run)

        cycle["opened"] += opened["opened"]
        cycle["resolved"] += resolved["resolved"]
        cycle["unresolved_due"] += resolved["unresolved_due"]
        cycle["pnl"] += resolved["pnl"]
        cycle["runs"][name] = {
            "opened": opened["opened"],
            "resolved": resolved["resolved"],
            "pnl": resolved["pnl"],
            "status": run["status"],
            "bankroll_current": run["bankroll_current"],
        }

    state["last_cycle"] = {
        **cycle,
        "pnl": round(cycle["pnl"], 4),
        "timestamp": _iso(now),
    }
    save_arena_state(state)
    return build_arena_summary(state)


def _equity_curve(run: dict) -> list[dict]:
    curve = []
    running = 0.0
    wins = 0
    losses = 0
    for idx, position in enumerate(_trusted_resolved(run), start=1):
        running += _as_float(position.get("pnl"), 0.0)
        if position.get("win"):
            wins += 1
        elif _as_float(position.get("pnl"), 0.0) < 0:
            losses += 1
        curve.append({
            "index": idx,
            "timestamp": position.get("exit_time") or position.get("opened_at") or "",
            "pnl": round(running, 4),
            "wins": wins,
            "losses": losses,
            "win_rate": round(wins / max(wins + losses, 1) * 100, 1),
        })
    return curve


def _run_row(run: dict) -> dict:
    trusted = _trusted_resolved(run)
    open_positions = run.get("open_positions") or []
    knobs = _ensure_knobs(run)
    wins = sum(1 for p in trusted if p.get("win"))
    breakevens = sum(1 for p in trusted if _as_float(p.get("pnl"), 0.0) == 0.0)
    losses = sum(1 for p in trusted if _as_float(p.get("pnl"), 0.0) < 0.0)
    nonflat = max(len(trusted) - breakevens, 1)
    pnl = _resolved_pnl(run)
    bankroll = _refresh_bankroll(run)
    rolling = trusted[-STABILITY_ROLLING_WINDOW:]
    rolling_pnl = round(sum(_as_float(p.get("pnl"), 0.0) for p in rolling), 4)
    return {
        "profile": run.get("profile_name", ""),
        "status": _status_for_run(run),
        "bankroll_start": round(_as_float(run.get("bankroll_start"), float(BANKROLL)), 4),
        "bankroll_current": bankroll,
        "pnl": pnl,
        "open": len(open_positions),
        "open_exposure": _open_exposure(run),
        "available_budget": round(max(0.0, bankroll - _open_exposure(run)), 4),
        "resolved": len(trusted),
        "raw_resolved": len(run.get("resolved_positions") or []),
        "wins": wins,
        "losses": losses,
        "breakevens": breakevens,
        "win_rate": round(wins / nonflat * 100, 1) if trusted else 0.0,
        "avg_pnl": round(pnl / max(len(trusted), 1), 4),
        "rolling_pnl": rolling_pnl,
        "last_opened_at": run.get("last_opened_at"),
        "last_resolved_at": run.get("last_resolved_at"),
        "last_skip_reason": run.get("last_skip_reason", ""),
        "last_signal_count": int(run.get("last_signal_count", 0) or 0),
        "opened_total": int(run.get("opened_total", 0) or 0),
        "resolved_total": int(run.get("resolved_total", 0) or 0),
        "hold_seconds": (run.get("profile") or {}).get("hold_seconds"),
        "max_trades": (run.get("profile") or {}).get("max_trades"),
        "regime": (run.get("profile") or {}).get("regime"),
        "knobs": dict(knobs),
        "knob_updates": len(run.get("knob_history") or []),
        "last_knob_update": (run.get("knob_history") or [{}])[-1],
    }


def build_arena_summary(state: Optional[dict] = None) -> dict:
    state = state or load_arena_state()
    _ensure_runs(state)
    rows = [_run_row(run) for run in (state.get("runs") or {}).values()]
    rows.sort(key=lambda item: (item["bankroll_current"], item["pnl"], item["resolved"]), reverse=True)

    leader = rows[0] if rows else None
    laggard = rows[-1] if rows else None
    all_resolved = []
    for run in (state.get("runs") or {}).values():
        all_resolved.extend({
            **p,
            "arena_profile": run.get("profile_name", p.get("arena_profile", "")),
        } for p in _trusted_resolved(run))
    all_resolved.sort(key=lambda p: p.get("exit_time") or "", reverse=True)

    leader_curve = []
    if leader:
        leader_run = (state.get("runs") or {}).get(leader["profile"])
        if leader_run:
            leader_curve = _equity_curve(leader_run)

    return {
        "version": ARENA_VERSION,
        "bankroll_start": round(_as_float(state.get("bankroll_start"), float(BANKROLL)), 4),
        "created_at": state.get("created_at"),
        "updated_at": state.get("last_updated"),
        "cycles": int(state.get("cycles", 0) or 0),
        "profile_count": len(rows),
        "active_count": sum(1 for r in rows if r["status"] in {"active", "stabilizing", "critical"}),
        "broke_count": sum(1 for r in rows if r["status"] == "broke"),
        "stabilizing_count": sum(1 for r in rows if r["status"] == "stabilizing"),
        "leader": leader,
        "laggard": laggard,
        "rows": rows,
        "last_cycle": state.get("last_cycle", {}),
        "recent_resolved": all_resolved[:20],
        "leader_equity_curve": leader_curve,
    }
