"""
Signal Processing & Trade Decision Logic
=========================================
Filters raw scanner signals into actionable trade commands,
applying bankroll management, risk limits, and position sizing.
"""

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from config import (
    BANKROLL,
    ENTRY_SIZE,
    COOLDOWN_MINUTES,
    PULSE_CASH_USAGE_FRACTION,
    PULSE_LEVERAGE_MULTIPLIER,
    ROOT,
    TRADE_LOG,
    SIGNALS_DIR,
)
from pulse_tuner import choose_profile, recommend_trade_policy, recommend_trade_size

PULSE_MIN_PRICE = Decimal("0.02")
TRADEABLE_SIGNAL_SUBTYPES = {"price_move", "book_pressure"}
PULSE_MARKET_COOLDOWN_MINUTES = 0
LEARNING_STATE_FILE = ROOT / "sessions" / "dry_run_learning.json"


def load_latest_signals() -> dict:
    """Load the most recent scanner output."""
    latest = SIGNALS_DIR / "latest_signals.json"
    if not latest.exists():
        return {"pulse_signals": [], "velocity_signals": []}
    with open(latest) as f:
        return json.load(f)


def load_trade_history() -> list[dict]:
    """Load trade history from JSONL log."""
    if not TRADE_LOG.exists():
        return []
    trades = []
    with open(TRADE_LOG) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    trades.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return trades


def get_recent_market_trades(market_slug: str, minutes: int = COOLDOWN_MINUTES) -> list[dict]:
    """Get trades for a market within the cooldown window."""
    trades = load_trade_history()
    cutoff = datetime.now(timezone.utc).timestamp() - (minutes * 60)
    return [
        t for t in trades
        if t.get("market_slug") == market_slug
        and t.get("timestamp_epoch", 0) > cutoff
    ]


def count_open_positions(balance_info: dict) -> int:
    """Count open positions from paper account balance data."""
    positions = balance_info.get("data", [])
    if isinstance(positions, list):
        return len(positions)
    return 0


def dry_run_open_exposure() -> Decimal:
    """Estimate capital currently committed by unresolved dry-run positions."""
    if not LEARNING_STATE_FILE.exists():
        return Decimal("0")
    try:
        payload = json.loads(LEARNING_STATE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return Decimal("0")
    exposure = Decimal("0")
    for position in payload.get("open_positions", []) or []:
        try:
            exposure += Decimal(str(position.get("amount_usd", 0) or 0))
        except Exception:
            continue
    return exposure


def _opposite_outcome(outcome: str) -> str:
    return "No" if str(outcome).strip().lower() == "yes" else "Yes"


def _outcome_key(outcome: str) -> str:
    return str(outcome or "").strip().lower()


def _edge_per_min(change_pct: float, hold_seconds: int = 180) -> float:
    minutes = max(hold_seconds / 60.0, 1e-6)
    return abs(change_pct) / minutes


def _pulse_reason(sig: dict, side_outcome: str, side_price: float, edge_per_min: float) -> str:
    direction = sig.get("direction", "up")
    profile_name = sig.get("pulse_profile", "pulse")
    hold_seconds = int(sig.get("hold_seconds", 180))
    direction_model = sig.get("direction_model", "continuation")
    hold_label = f"{hold_seconds}s" if hold_seconds < 60 else f"{hold_seconds//60}m"
    return (
        f"{profile_name}/{direction_model} pulse {direction} {sig.get('change_pct', 0):.1f}% over "
        f"{hold_label} -> {side_outcome}@{side_price:.4f} "
        f"(~{edge_per_min:.2f}%/min)"
    )


def _side_price(sig: dict, side_outcome: str, base_price: Decimal) -> float:
    signal_outcome = str(sig.get("outcome", "Yes")).strip().lower()
    opposite_outcome = str(sig.get("opposite_outcome") or _opposite_outcome(signal_outcome)).strip().lower()
    requested = side_outcome.strip().lower()
    if requested == signal_outcome:
        return float(base_price)
    if requested == opposite_outcome and sig.get("opposite_price") is not None:
        return float(sig["opposite_price"])
    return float(1.0 - float(base_price))


def _side_market(sig: dict, side_outcome: str, base_price: Decimal) -> dict:
    """Return side-specific token/quote data for the selected trade outcome."""
    side_key = _outcome_key(side_outcome)
    signal_key = _outcome_key(sig.get("outcome", "Yes"))
    opposite_key = _outcome_key(sig.get("opposite_outcome") or _opposite_outcome(signal_key))

    token_map = {
        _outcome_key(k): str(v)
        for k, v in (sig.get("outcome_token_map") or {}).items()
        if v
    }
    quote_map = {
        _outcome_key(k): (v or {})
        for k, v in (sig.get("outcome_quote_map") or {}).items()
    }
    price_map = {
        _outcome_key(k): float(v)
        for k, v in (sig.get("outcome_price_map") or {}).items()
        if v is not None
    }

    if signal_key and signal_key not in token_map and sig.get("token_id"):
        token_map[signal_key] = str(sig.get("token_id"))
    if opposite_key and opposite_key not in token_map and sig.get("opposite_token_id"):
        token_map[opposite_key] = str(sig.get("opposite_token_id"))

    if signal_key and signal_key not in quote_map:
        quote_map[signal_key] = {
            "best_bid": sig.get("best_bid"),
            "best_ask": sig.get("best_ask"),
            "spread": sig.get("spread"),
            "bid_depth": sig.get("bid_depth"),
            "ask_depth": sig.get("ask_depth"),
        }
    if opposite_key and opposite_key not in quote_map:
        quote_map[opposite_key] = {
            "best_bid": sig.get("opposite_best_bid"),
            "best_ask": sig.get("opposite_best_ask"),
            "spread": sig.get("opposite_spread"),
            "bid_depth": sig.get("opposite_bid_depth"),
            "ask_depth": sig.get("opposite_ask_depth"),
        }

    midpoint = price_map.get(side_key)
    if midpoint is None:
        midpoint = _side_price(sig, side_outcome, base_price)

    quote = quote_map.get(side_key) or {}
    best_bid = quote.get("best_bid")
    best_ask = quote.get("best_ask")
    spread = quote.get("spread")
    entry_price = float(best_ask) if best_ask is not None else float(midpoint)

    return {
        "outcome": side_outcome,
        "outcome_key": side_key,
        "token_id": token_map.get(side_key, ""),
        "midpoint": float(midpoint),
        "entry_price": entry_price,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "spread": spread,
        "bid_depth": quote.get("bid_depth"),
        "ask_depth": quote.get("ask_depth"),
        "quote": quote,
    }


def _build_pulse_trade(sig: dict, balance: dict, profile: dict, position_count: int, max_positions: int) -> Optional[dict]:
    min_volume = float(profile["min_volume"])
    min_liquidity = float(profile["min_liquidity"])
    max_price = Decimal(str(profile["max_price"]))
    direction_model = str(profile.get("direction_model") or "continuation")
    regime = str(profile.get("regime") or "momentum")

    signal_subtype = str(sig.get("signal_subtype") or "").strip().lower()
    if signal_subtype not in TRADEABLE_SIGNAL_SUBTYPES:
        return None
    if sig.get("volume", 0) < min_volume:
        return None
    if sig.get("liquidity", 0) < min_liquidity:
        return None

    policy = recommend_trade_policy(profile=profile, signal=sig)
    target_edge_per_min = float(policy["recommended_min_edge_per_min"])
    min_equilibrium_score = float(policy["recommended_min_equilibrium_score"])
    min_move_pct = float(policy["recommended_min_move_pct"])
    min_pressure_alignment = float(policy["recommended_min_pressure_alignment"])
    max_spread = float(policy["recommended_max_spread"])
    take_profit_pct = float(policy["recommended_take_profit_pct"])
    stop_loss_pct = float(policy["recommended_stop_loss_pct"])
    hold_seconds = int(policy["recommended_hold_seconds"])

    change_pct = float(sig.get("change_pct", 0) or 0)
    if signal_subtype == "book_pressure":
        change_pct = max(change_pct, abs(float(sig.get("book_pressure_score", 0) or 0)) * 2.5)
    if change_pct < min_move_pct:
        return None
    spread = float(sig.get("spread", 0) or 0)
    if max_spread > 0 and spread > max_spread:
        return None

    pressure_alignment = float(sig.get("pressure_alignment", 0) or 0)
    if signal_subtype != "book_pressure":
        if regime == "momentum" and pressure_alignment < min_pressure_alignment:
            return None
        if regime == "fade" and pressure_alignment > min_pressure_alignment:
            return None

    edge_per_min = _edge_per_min(change_pct, hold_seconds)
    if regime == "momentum":
        edge_per_min = edge_per_min * (1.0 + max(pressure_alignment, 0.0))
    else:
        edge_per_min = edge_per_min * (1.0 + abs(min(pressure_alignment, 0.0)))
    equilibrium_score = float(sig.get("equilibrium_score", 0) or 0)
    if equilibrium_score < min_equilibrium_score:
        return None

    base_price = Decimal(str(sig.get("new_price", 0)))
    if base_price < PULSE_MIN_PRICE or base_price > max_price:
        return None

    recent = get_recent_market_trades(sig["slug"], minutes=PULSE_MARKET_COOLDOWN_MINUTES)
    if recent:
        return None

    if position_count >= max_positions:
        return None

    direction = str(sig.get("direction", "up")).lower()
    signal_outcome = str(sig.get("outcome", "Yes"))
    opposite_outcome = str(sig.get("opposite_outcome") or _opposite_outcome(signal_outcome))
    if signal_subtype == "book_pressure":
        pressure = float(sig.get("book_pressure_score", 0) or 0)
        direction = "up" if pressure >= 0 else "down"
    if direction_model == "reversion":
        side_outcome = opposite_outcome if direction == "up" else signal_outcome
    else:
        side_outcome = signal_outcome if direction == "up" else opposite_outcome
    side = _side_market(sig, side_outcome, base_price)
    side_price = side["entry_price"]
    side_midpoint = side["midpoint"]
    side_spread = float(side["spread"] if side["spread"] is not None else spread)

    if max_spread > 0 and side_spread > max_spread:
        return None

    if side_price < float(PULSE_MIN_PRICE) or side_price > float(max_price):
        return None

    sizing = recommend_trade_size(profile=profile, signal=sig)
    amount_usd = float(sizing.get("recommended_amount_usd", ENTRY_SIZE))
    multiplier = float(sizing.get("recommended_multiplier", 1.0))
    shares = float(Decimal(str(amount_usd)) / Decimal(str(side_price))) if side_price > 0 else 0
    if shares < 1:
        return None

    return {
        "action": "buy",
        "market_slug": sig["slug"],
        "condition_id": sig.get("condition_id", ""),
        "outcome": side_outcome,
        "side_outcome": side_outcome,
        "side_price": round(side_price, 6),
        "side_midpoint": round(side_midpoint, 6),
        "side_token_id": side["token_id"],
        "price": round(side_price, 6),
        "shares": round(shares, 2),
        "amount_usd": amount_usd,
        "recommended_amount_usd": round(amount_usd, 2),
        "recommended_multiplier": round(multiplier, 3),
        "size_reason": sizing.get("reason", ""),
        "policy_reason": policy.get("reason", ""),
        "bankroll_start": float(balance.get("starting_balance", float(BANKROLL))),
        "signal_type": "pulse",
        "signal_subtype": sig.get("signal_subtype", ""),
        "strategy_family": regime,
        "strategy_mode": "pulse",
        "pulse_profile": profile["name"],
        "direction_model": direction_model,
        "hold_seconds": hold_seconds,
        "take_profit_pct": take_profit_pct,
        "stop_loss_pct": stop_loss_pct,
        "min_equilibrium_score": min_equilibrium_score,
        "direction": direction,
        "momentum_pct": change_pct,
        "equilibrium_score": round(equilibrium_score, 4),
        "expected_edge_per_min": round(edge_per_min, 4),
        "target_edge_met": edge_per_min >= target_edge_per_min,
        "reason": _pulse_reason(sig, side_outcome, side_price, edge_per_min),
        "question": sig["question"],
        "metadata": {
            "scanner_signal_type": sig.get("signal_type", "pulse"),
            "scanner_signal_subtype": sig.get("signal_subtype", ""),
            "strategy_family": regime,
            "price_source": sig.get("price_source", ""),
            "market_direction": direction,
            "direction_model": direction_model,
            "signal_outcome": signal_outcome,
            "side_outcome": side_outcome,
            "side_price": round(side_price, 6),
            "side_midpoint": round(side_midpoint, 6),
            "token_id": side["token_id"],
            "side_token_id": side["token_id"],
            "signal_token_id": sig.get("token_id", ""),
            "outcome_token_map": sig.get("outcome_token_map", {}),
            "book_pressure_score": sig.get("book_pressure_score", 0),
            "book_imbalance": side["quote"].get("imbalance", sig.get("book_imbalance", 0)),
            "spread": side_spread,
            "best_bid": side["best_bid"],
            "best_ask": side["best_ask"],
            "bid_depth": side["bid_depth"],
            "ask_depth": side["ask_depth"],
            "signal_best_bid": sig.get("best_bid"),
            "signal_best_ask": sig.get("best_ask"),
            "equilibrium_score": round(equilibrium_score, 4),
            "hold_seconds": hold_seconds,
            "take_profit_pct": take_profit_pct,
            "stop_loss_pct": stop_loss_pct,
            "min_equilibrium_score": min_equilibrium_score,
            "expected_edge_per_min": round(edge_per_min, 4),
            "target_edge_per_min": target_edge_per_min,
            "target_edge_met": edge_per_min >= target_edge_per_min,
            "strategy_mode": "pulse",
            "pulse_profile": profile["name"],
            "recommended_amount_usd": round(amount_usd, 2),
            "recommended_multiplier": round(multiplier, 3),
            "size_reason": sizing.get("reason", ""),
            "policy_reason": policy.get("reason", ""),
            "bankroll_start": float(balance.get("starting_balance", float(BANKROLL))),
            "recommended_hold_seconds": hold_seconds,
            "recommended_take_profit_pct": take_profit_pct,
            "recommended_stop_loss_pct": stop_loss_pct,
            "recommended_min_edge_per_min": target_edge_per_min,
            "recommended_min_equilibrium_score": min_equilibrium_score,
            "recommended_min_move_pct": min_move_pct,
            "recommended_min_pressure_alignment": min_pressure_alignment,
            "recommended_max_spread": max_spread,
            "target_pnl_usd": policy.get("target_pnl_usd", 0),
            "target_return_pct": policy.get("target_return_pct", 0),
            "target_bankroll_pnl_per_min": policy.get("target_bankroll_pnl_per_min", 0),
            "profit_floor_pct": policy.get("profit_floor_pct", take_profit_pct),
        },
    }


def generate_trade_commands(balance: dict) -> dict:
    """
    Full pipeline: load signals → filter → produce pulse trade commands.

    Args:
        balance: Paper account balance info from MCP get_balance

    Returns:
        Dict with trade_commands list and metadata
    """
    signals = load_latest_signals()
    selection = choose_profile(signals)
    profile = selection["chosen"]
    profile_summary = selection["ranked"]
    profile_name = profile["name"]
    size_recommendation = selection.get("recommended_trade_size") or {}
    policy_recommendation = selection.get("recommended_trade_policy") or {}
    effective_hold_seconds = int(policy_recommendation.get("recommended_hold_seconds", profile["hold_seconds"]))

    traded_slugs: set[str] = set()
    trades: list[dict] = []
    pulse_signals = signals.get("pulse_signals") or signals.get("velocity_signals", [])
    tradeable_signals = [
        sig for sig in pulse_signals
        if str(sig.get("signal_subtype") or "").strip().lower() in TRADEABLE_SIGNAL_SUBTYPES
    ]
    skipped_book_pressure = sum(
        1 for sig in pulse_signals
        if str(sig.get("signal_subtype") or "").strip().lower() == "book_pressure"
    )

    # Rank strongest relative moves first, but cap the book so the prototype
    # stays legible and avoids overtrading on noise.
    ranked = sorted(
        tradeable_signals,
        key=lambda s: (
            float(s.get("equilibrium_score", 0) or 0),
            _edge_per_min(float(s.get("change_pct", 0) or 0), effective_hold_seconds),
            float(s.get("pressure_alignment", 0) or 0),
            float(s.get("volume", 0) or 0),
            float(s.get("liquidity", 0) or 0),
        ),
        reverse=True,
    )

    for sig in ranked:
        if len(trades) >= profile["max_trades"]:
            break
        if sig["slug"] in traded_slugs:
            continue
        enriched_sig = {
            **sig,
            "pulse_profile": profile_name,
            "direction_model": profile.get("direction_model", "continuation"),
            "hold_seconds": profile["hold_seconds"],
        }
        trade = _build_pulse_trade(
            enriched_sig,
            balance,
            profile,
            len(trades) + len(balance.get("data", [])),
            profile["max_trades"],
        )
        if trade:
            trades.append(trade)
            traded_slugs.add(trade["market_slug"])

    cash = Decimal(str(balance.get("cash", float(BANKROLL))))
    open_exposure = dry_run_open_exposure()
    gross_budget = min(cash, BANKROLL) * PULSE_CASH_USAGE_FRACTION * PULSE_LEVERAGE_MULTIPLIER
    cash_budget = max(Decimal("0"), gross_budget - open_exposure)
    budgeted_trades: list[dict] = []
    budget_spend = Decimal("0")
    skipped_budget = 0
    min_trade_amount = Decimal(str(ENTRY_SIZE)) * Decimal("0.5")
    for trade in trades:
        trade_amount = Decimal(str(trade.get("amount_usd", 0)))
        if budgeted_trades and budget_spend + trade_amount > cash_budget:
            skipped_budget += 1
            continue
        if not budgeted_trades and trade_amount > cash_budget:
            if cash_budget < min_trade_amount:
                skipped_budget += 1
                continue
            trade["amount_usd"] = float(round(cash_budget, 2))
            trade["recommended_amount_usd"] = float(round(cash_budget, 2))
            trade["shares"] = round(float(cash_budget / Decimal(str(trade["price"]))), 2)
            trade_amount = cash_budget
        budgeted_trades.append(trade)
        budget_spend += trade_amount
    trades = budgeted_trades
    drawdown = (BANKROLL - cash - Decimal(str(balance.get("positions_value", 0)))) / BANKROLL * 100
    raw_trade_count = len(ranked)
    target_met_count = sum(
        1 for s in ranked
        if _edge_per_min(float(s.get("change_pct", 0) or 0), int(profile["hold_seconds"])) >= float(profile["min_edge_per_min"])
    )

    return {
        "trade_commands": trades,
        "total_trades": len(trades),
        "cash_remaining": float(cash),
        "drawdown_pct": float(drawdown),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "signal_summary": {
            "pulse": len(signals.get("pulse_signals", [])),
            "raw_trade_candidates": raw_trade_count,
            "target_met_candidates": target_met_count,
            "book_pressure_skipped": skipped_book_pressure,
            "active_preset": "pulse",
            "pulse_profile": profile_name,
            "direction_model": profile.get("direction_model", "continuation"),
            "strategy_family": profile.get("regime", ""),
            "pulse_profile_reason": selection["reason"],
            "pulse_profile_ranked": profile_summary[:4],
            "filtered_trades": len(trades),
            "budget_skipped": skipped_budget,
            "cash_budget_usd": float(round(cash_budget, 2)),
            "budget_spend_usd": float(round(budget_spend, 2)),
            "open_exposure_usd": float(round(open_exposure, 2)),
            "gross_budget_usd": float(round(gross_budget, 2)),
            "leverage_multiplier": float(PULSE_LEVERAGE_MULTIPLIER),
            "strategy_mode": "pulse",
            "target_edge_per_min": policy_recommendation.get("recommended_min_edge_per_min", profile["min_edge_per_min"]),
            "min_equilibrium_score": policy_recommendation.get("recommended_min_equilibrium_score", profile.get("min_equilibrium_score", 0)),
            "min_move_pct": policy_recommendation.get("recommended_min_move_pct", profile.get("min_move_pct", 0)),
            "min_pressure_alignment": policy_recommendation.get("recommended_min_pressure_alignment", profile.get("min_pressure_alignment", 0)),
            "max_spread": policy_recommendation.get("recommended_max_spread", profile.get("max_spread", 0)),
            "take_profit_pct": policy_recommendation.get("recommended_take_profit_pct", profile.get("take_profit_pct", 0)),
            "stop_loss_pct": policy_recommendation.get("recommended_stop_loss_pct", profile.get("stop_loss_pct", 0)),
            "hold_seconds": effective_hold_seconds,
            "target_pnl_usd": policy_recommendation.get("target_pnl_usd", 0),
            "target_return_pct": policy_recommendation.get("target_return_pct", 0),
            "target_bankroll_pnl_per_min": policy_recommendation.get("target_bankroll_pnl_per_min", 0),
            "profit_floor_pct": policy_recommendation.get("profit_floor_pct", 0),
            "book_pressure_skipped": skipped_book_pressure,
            "recommended_trade_size": size_recommendation,
            "recommended_trade_policy": policy_recommendation,
        },
    }


def log_trade(trade: dict, result: dict) -> None:
    """Append a trade execution result to the JSONL trade log."""
    entry = {
        **trade,
        "result": result,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "timestamp_epoch": datetime.now(timezone.utc).timestamp(),
    }
    with open(TRADE_LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")


if __name__ == "__main__":
    # Quick test: load signals and show what would trade
    import sys
    balance = {
        "cash": float(BANKROLL),
        "starting_balance": float(BANKROLL),
        "positions_value": 0.0,
        "data": [{"market_slug": "test"}],
    }
    commands = generate_trade_commands(balance)
    print(json.dumps(commands, indent=2))
