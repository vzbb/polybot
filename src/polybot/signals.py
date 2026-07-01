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
TRADEABLE_SIGNAL_SUBTYPES = {"price_move", "book_pressure", "trend_move"}
PULSE_MARKET_COOLDOWN_MINUTES = 0
BOOK_PRESSURE_IMPLIED_MOVE_MULTIPLIER = 0.12
MAX_BOOK_PRESSURE_IMPLIED_MOVE_PCT = 1.25
BOOK_PRESSURE_PROBE_MAX_FRACTION = 0.06
BOOK_PRESSURE_PROBE_MAX_ENTRY_FRACTION = 0.20
COUNTERFACTUAL_SIDE_SCORE_EDGE_WEIGHT = 1.0
COUNTERFACTUAL_SIDE_SCORE_TARGET_WEIGHT = 0.35
COUNTERFACTUAL_SIDE_SCORE_IMBALANCE_WEIGHT = 0.12
COUNTERFACTUAL_SIDE_SCORE_TREND_WEIGHT = 0.22
MIN_SIDE_TREND_SAMPLES = 3
MIN_SIDE_TREND_PERSISTENCE = -0.25
MIN_SIDE_TREND_SLOPE_PCT_PER_MIN = -0.10
MIN_SIDE_TREND_IMBALANCE_OVERRIDE = 0.18
MAX_EXPLORATORY_PRESSURE_SPREAD = 0.022
MAX_EXPLORATORY_PRESSURE_SPREAD_COST_PCT = 4.25
MIN_EXPLORATORY_PRESSURE_SCORE = 0.90
MIN_EXPLORATORY_PRESSURE_IMBALANCE = 0.55
MIN_NET_EDGE_FRACTION_OF_TARGET = 1.0
MAX_SPREAD_TRAP_COST_PCT = 1.10
MIN_SPREAD_TRAP_NET_COVERAGE = 0.35
MIN_STRONG_PRESSURE_SCORE = 1.20
MAX_NEAR_BREAKEVEN_SPREAD_COST_PCT = 0.30
MIN_NEAR_BREAKEVEN_PRESSURE_SCORE = 0.55
MIN_NEAR_BREAKEVEN_EDGE_COVERAGE = 0.75
MIN_SELECTED_SIDE_IMBALANCE = -0.10
MIN_SPREAD_BACKED_IMBALANCE = 0.12
MIN_SPREAD_COVERAGE_MULTIPLIER = 2.25
MIN_TAKE_PROFIT_SPREAD_MULTIPLIER = 1.20
MIN_STOP_LOSS_SPREAD_MULTIPLIER = 1.35
MIN_NET_MOVE_TO_TAKE_PROFIT_COVERAGE = 0.90
CONTROLLER_MAX_TRADE_FRACTION = 0.38
CONTROLLER_LOW_PRICE_MAX_TRADE_FRACTION = 0.18
LEARNING_STATE_FILE = ROOT / "sessions" / "dry_run_learning.json"
ARENA_STATE_FILE = ROOT / "sessions" / "strategy_arena.json"
SHARED_SIZE_MAX_UP = 0.35
SHARED_SIZE_MAX_DOWN = 0.35
SHARED_NEGATIVE_SUPPORT = 3
SHARED_NEGATIVE_SCORE = -0.30
REENTRY_COOLDOWN_SECONDS = 180


def _as_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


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


def _normalized_tradeable_signals(signals: dict) -> list[dict]:
    """Merge pulse and velocity scans into one normalized candidate stream."""
    merged: list[dict] = []
    for source_name, raw_signals in (
        ("pulse", signals.get("pulse_signals") or []),
        ("velocity", signals.get("velocity_signals") or []),
    ):
        for sig in raw_signals:
            normalized = dict(sig)
            normalized.setdefault("signal_family", source_name)
            if source_name == "velocity":
                normalized.setdefault("signal_type", "velocity")
                normalized["signal_subtype"] = "price_move"
                direction = str(normalized.get("direction", "up") or "up").strip().lower()
                direction_sign = -1.0 if direction == "down" else 1.0
                pressure_score = abs(_as_float(normalized.get("book_pressure_score"), 0.0))
                if pressure_score > 0:
                    normalized["pressure_alignment"] = round(direction_sign * pressure_score, 6)
                elif normalized.get("book_imbalance") is not None:
                    normalized["pressure_alignment"] = round(
                        direction_sign * abs(_as_float(normalized.get("book_imbalance"), 0.0)),
                        6,
                    )
                else:
                    normalized.setdefault("pressure_alignment", 0.0)
                normalized.setdefault(
                    "regime_hint",
                    "momentum" if float(normalized.get("pressure_alignment", 0) or 0) >= 0 else "reversion",
                )
            merged.append(normalized)
    return merged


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


def dry_run_open_trade_keys() -> set[str]:
    """Return market/outcome keys for unresolved dry-run positions."""
    if not LEARNING_STATE_FILE.exists():
        return set()
    try:
        payload = json.loads(LEARNING_STATE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return set()
    keys: set[str] = set()
    for position in payload.get("open_positions", []) or []:
        slug = str(position.get("market_slug") or "").strip()
        side = str(position.get("side_outcome") or position.get("outcome") or "").strip().lower()
        if slug and side:
            keys.add(f"{slug}|{side}")
    return keys


def dry_run_open_probe_count() -> int:
    """Return count of unresolved controller fallback probes."""
    if not LEARNING_STATE_FILE.exists():
        return 0
    try:
        payload = json.loads(LEARNING_STATE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return 0
    count = 0
    for position in payload.get("open_positions", []) or []:
        metadata = position.get("metadata") or {}
        if metadata.get("book_pressure_probe_only") or metadata.get("probe_fallback"):
            count += 1
    return count


def dry_run_recently_resolved_trade_keys() -> set[str]:
    """Return market/outcome keys resolved within the re-entry cooldown."""
    if not LEARNING_STATE_FILE.exists():
        return set()
    try:
        payload = json.loads(LEARNING_STATE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return set()
    cutoff = datetime.now(timezone.utc).timestamp() - REENTRY_COOLDOWN_SECONDS
    keys: set[str] = set()
    for position in payload.get("resolved_positions", []) or []:
        exit_time = position.get("exit_time")
        if exit_time:
            try:
                ts = datetime.fromisoformat(str(exit_time).replace("Z", "+00:00")).timestamp()
            except ValueError:
                ts = None
            if ts is not None and ts < cutoff:
                continue
        slug = str(position.get("market_slug") or "").strip()
        side = str(position.get("side_outcome") or position.get("outcome") or "").strip().lower()
        if slug and side:
            keys.add(f"{slug}|{side}")
    return keys


def _opposite_outcome(outcome: str) -> str:
    return "No" if str(outcome).strip().lower() == "yes" else "Yes"


def _outcome_key(outcome: str) -> str:
    return str(outcome or "").strip().lower()


def _edge_per_min(change_pct: float, hold_seconds: int = 180) -> float:
    minutes = max(hold_seconds / 60.0, 1e-6)
    return abs(change_pct) / minutes


def _book_pressure_implied_move_pct(sig: dict) -> float:
    pressure = abs(float(sig.get("book_pressure_score", 0) or 0))
    return min(MAX_BOOK_PRESSURE_IMPLIED_MOVE_PCT, pressure * BOOK_PRESSURE_IMPLIED_MOVE_MULTIPLIER)


def _expected_move_pct(sig: dict) -> float:
    subtype = str(sig.get("signal_subtype") or "").strip().lower()
    if subtype == "trend_move":
        return max(
            abs(float(sig.get("change_pct", 0) or 0)),
            abs(float(sig.get("trend_delta_pct", 0) or 0)),
        )
    return abs(float(sig.get("change_pct", 0) or 0))


def _load_arena_shared_learning() -> dict:
    """Read the arena's shared outcome memory for legacy planner gating."""
    if not ARENA_STATE_FILE.exists():
        return {}
    try:
        state = json.loads(ARENA_STATE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    shared = state.get("shared_learning") or {}
    if not isinstance(shared, dict):
        return {}
    return shared


def _bucket_label(value: float, cuts: tuple[float, ...], labels: tuple[str, ...]) -> str:
    for cut, label in zip(cuts, labels):
        if value <= cut:
            return label
    return labels[-1]


def _record_bool(record: dict, key: str) -> bool:
    metadata = record.get("metadata") or {}
    return bool(record.get(key) or metadata.get(key))


def _record_value(record: dict, key: str, default=0.0):
    metadata = record.get("metadata") or {}
    return record.get(key, metadata.get(key, default))


def _setup_key(record: dict) -> str:
    subtype = str(_record_value(record, "signal_subtype", _record_value(record, "scanner_signal_subtype", "unknown")) or "unknown").lower()
    direction_model = str(_record_value(record, "direction_model", "unknown") or "unknown").lower()
    side = str(record.get("side_outcome") or record.get("outcome") or "").strip().lower() or "unknown"
    probe = "probe" if _record_bool(record, "near_breakeven_pressure_probe") else "edge"
    spread_cost = _as_float(_record_value(record, "spread_cost_pct", 0.0), 0.0)
    pressure = abs(_as_float(_record_value(record, "book_pressure_score", 0.0), 0.0))
    price = _as_float(record.get("entry_price", record.get("price", 0.0)), 0.0)
    spread_bucket = _bucket_label(spread_cost, (0.15, 0.35, 1.0), ("micro", "tight", "wide", "toxic"))
    pressure_bucket = _bucket_label(pressure, (0.35, 0.75, 1.25), ("lowp", "midp", "highp", "extp"))
    price_bucket = _bucket_label(price, (0.15, 0.35, 0.70), ("cheap", "mid", "core", "high"))
    return "|".join((subtype, direction_model, side, probe, spread_bucket, pressure_bucket, price_bucket))


def _market_key(record: dict) -> str:
    slug = str(record.get("market_slug") or record.get("slug") or "unknown").lower()
    side = str(record.get("side_outcome") or record.get("outcome") or "unknown").strip().lower()
    return f"{slug}|{side}"


def _bucket_score(bucket: Optional[dict]) -> tuple[float, int]:
    if not bucket:
        return 0.0, 0
    samples = int(bucket.get("samples", 0) or 0)
    if samples <= 0:
        return 0.0, 0
    wins = int(bucket.get("wins", 0) or 0)
    losses = int(bucket.get("losses", 0) or 0)
    pnl = _as_float(bucket.get("pnl"), 0.0)
    win_rate = (wins + 0.5) / max(wins + losses + 1.0, 1.0)
    win_score = (win_rate - 0.5) * 2.0
    expectancy_score = _clamp((pnl / max(samples, 1)) / 0.30, -1.0, 1.0)
    confidence = min(1.0, samples / 6.0)
    return round(_clamp((0.45 * win_score + 0.55 * expectancy_score) * confidence, -1.0, 1.0), 4), samples


def _shared_trade_prior(shared: dict, trade: dict) -> dict:
    setup_key = _setup_key(trade)
    market_key = _market_key(trade)
    setup_score, setup_samples = _bucket_score((shared.get("by_setup") or {}).get(setup_key))
    market_score, market_samples = _bucket_score((shared.get("by_market") or {}).get(market_key))
    score = round(_clamp((0.70 * setup_score) + (0.30 * market_score), -1.0, 1.0), 4)

    return {
        "score": score,
        "setup_key": setup_key,
        "market_key": market_key,
        "setup_samples": setup_samples,
        "market_samples": market_samples,
        "support": setup_samples + market_samples,
    }


def _apply_arena_shared_learning(trade: dict, shared: dict) -> tuple[Optional[dict], dict]:
    prior = _shared_trade_prior(shared, trade)
    adjusted = {**trade}
    metadata = dict(adjusted.get("metadata") or {})
    base_amount = _as_float(adjusted.get("amount_usd"), 0.0)
    price = _as_float(adjusted.get("price"), 0.0)
    factor = 1.0
    if prior["support"] >= SHARED_NEGATIVE_SUPPORT and prior["score"] <= SHARED_NEGATIVE_SCORE:
        metadata["arena_shared_learning"] = prior
        metadata["arena_shared_blocked"] = True
        metadata["arena_shared_block_reason"] = "negative_setup_prior"
        adjusted["metadata"] = metadata
        return None, prior
    if base_amount > 0 and price > 0:
        factor = _clamp(
            factor if factor != 1.0 else 1.0 + prior["score"] * 0.30,
            1.0 - SHARED_SIZE_MAX_DOWN,
            1.0 + SHARED_SIZE_MAX_UP,
        )
        amount = round(base_amount * factor, 2)
        adjusted["amount_usd"] = amount
        adjusted["recommended_amount_usd"] = amount
        adjusted["shares"] = round(amount / price, 6)

    metadata["arena_shared_learning"] = prior
    metadata["arena_shared_size_factor"] = round(factor, 4)
    metadata["arena_shared_base_amount_usd"] = round(base_amount, 4)
    adjusted["metadata"] = metadata
    adjusted["shared_learning_score"] = prior["score"]
    adjusted["shared_learning_support"] = prior["support"]
    adjusted["shared_size_factor"] = round(factor, 4)
    return adjusted, prior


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
    trend_map = {
        _outcome_key(k): (v or {})
        for k, v in (sig.get("outcome_trend_map") or {}).items()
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
        "trend": trend_map.get(side_key) or (sig.get("trend") if side_key == signal_key else {}) or {},
    }


def _book_pressure_direction(sig: dict) -> str:
    """Infer side-local book pressure direction without treating absolute score as signed."""
    direction = str(sig.get("direction") or "").strip().lower()
    if direction in {"up", "down"}:
        return direction

    pressure_direction = str(sig.get("pressure_direction") or "").strip().lower()
    if pressure_direction in {"up", "down"}:
        return pressure_direction

    imbalance = sig.get("book_imbalance")
    if imbalance is not None:
        try:
            return "up" if float(imbalance) >= 0 else "down"
        except (TypeError, ValueError):
            pass

    alignment = sig.get("pressure_alignment")
    if alignment is not None:
        try:
            return "up" if float(alignment) >= 0 else "down"
        except (TypeError, ValueError):
            pass

    return "up"


def _build_pulse_trade(
    sig: dict,
    balance: dict,
    profile: dict,
    position_count: int,
    max_positions: int,
    rejection_counts: Optional[dict[str, int]] = None,
) -> Optional[dict]:
    def reject(reason: str) -> None:
        if rejection_counts is not None:
            rejection_counts[reason] = int(rejection_counts.get(reason, 0) or 0) + 1
        return None

    min_volume = float(profile["min_volume"])
    min_liquidity = float(profile["min_liquidity"])
    max_price = Decimal(str(profile["max_price"]))
    direction_model = str(profile.get("direction_model") or "continuation")
    regime = str(profile.get("regime") or "momentum")
    profile_name = str(profile.get("name") or "")
    allow_book_pressure_probe = bool(profile.get("allow_book_pressure_probe")) or profile_name.endswith("_probe")

    signal_subtype = str(sig.get("signal_subtype") or "").strip().lower()
    if signal_subtype not in TRADEABLE_SIGNAL_SUBTYPES:
        return reject("unsupported_subtype")
    if signal_subtype == "book_pressure" and not allow_book_pressure_probe:
        return reject("book_pressure_not_allowed")
    if sig.get("volume", 0) < min_volume:
        return reject("min_volume")
    if sig.get("liquidity", 0) < min_liquidity:
        return reject("min_liquidity")

    policy = recommend_trade_policy(profile=profile, signal=sig)
    target_edge_per_min = float(policy["recommended_min_edge_per_min"])
    min_equilibrium_score = float(policy["recommended_min_equilibrium_score"])
    min_move_pct = float(policy["recommended_min_move_pct"])
    min_pressure_alignment = float(policy["recommended_min_pressure_alignment"])
    max_spread = float(policy["recommended_max_spread"])
    take_profit_pct = float(policy["recommended_take_profit_pct"])
    stop_loss_pct = float(policy["recommended_stop_loss_pct"])
    hold_seconds = int(policy["recommended_hold_seconds"])

    raw_change_pct = abs(float(sig.get("change_pct", 0) or 0))
    pressure_implied_move_pct = _book_pressure_implied_move_pct(sig) if signal_subtype == "book_pressure" else 0.0
    change_pct = raw_change_pct
    if signal_subtype == "book_pressure" and allow_book_pressure_probe:
        change_pct = max(raw_change_pct, pressure_implied_move_pct)
    elif signal_subtype == "trend_move":
        change_pct = max(raw_change_pct, abs(float(sig.get("trend_delta_pct", 0) or 0)))
    pressure_probe = signal_subtype == "book_pressure" and change_pct < min_move_pct
    if change_pct < min_move_pct and not pressure_probe:
        return reject("min_move")
    spread = float(sig.get("spread", 0) or 0)
    if max_spread > 0 and spread > max_spread:
        return reject("raw_spread")

    pressure_alignment = float(sig.get("pressure_alignment", 0) or 0)
    pressure_alignment_failed = False
    if signal_subtype != "book_pressure":
        pressure_alignment_failed = (
            (regime == "momentum" and pressure_alignment < min_pressure_alignment)
            or (regime == "fade" and pressure_alignment > min_pressure_alignment)
        )

    equilibrium_score = float(sig.get("equilibrium_score", 0) or 0)
    if equilibrium_score < min_equilibrium_score:
        return reject("equilibrium_score")

    base_price = Decimal(str(sig.get("new_price", 0)))
    if base_price < PULSE_MIN_PRICE or base_price > max_price:
        return reject("base_price")

    recent = get_recent_market_trades(sig["slug"], minutes=PULSE_MARKET_COOLDOWN_MINUTES)
    if recent:
        return reject("cooldown")

    if position_count >= max_positions:
        return reject("max_positions")

    direction = str(sig.get("direction", "up")).lower()
    signal_outcome = str(sig.get("outcome", "Yes"))
    opposite_outcome = str(sig.get("opposite_outcome") or _opposite_outcome(signal_outcome))
    if signal_subtype == "book_pressure":
        direction = _book_pressure_direction(sig)
    if direction_model == "reversion":
        preferred_side_outcome = opposite_outcome if direction == "up" else signal_outcome
    else:
        preferred_side_outcome = signal_outcome if direction == "up" else opposite_outcome

    candidate_models = []
    for model in ("continuation", "reversion"):
        side_outcome = (
            signal_outcome if direction == "up" else opposite_outcome
        ) if model == "continuation" else (
            opposite_outcome if direction == "up" else signal_outcome
        )
        if side_outcome and all(item["side_outcome"] != side_outcome for item in candidate_models):
            candidate_models.append({"model": model, "side_outcome": side_outcome})

    candidate_reasons: dict[str, int] = {}
    side_candidates: list[dict] = []
    strong_pressure = abs(float(sig.get("book_pressure_score", 0) or 0)) >= MIN_STRONG_PRESSURE_SCORE

    def reject_candidate(reason: str) -> None:
        candidate_reasons[reason] = int(candidate_reasons.get(reason, 0) or 0) + 1

    for candidate in candidate_models:
        candidate_model = candidate["model"]
        side_outcome = candidate["side_outcome"]
        side = _side_market(sig, side_outcome, base_price)
        side_price = side["entry_price"]
        side_midpoint = side["midpoint"]
        side_spread = float(side["spread"] if side["spread"] is not None else spread)
        raw_side_imbalance = side["quote"].get("imbalance")
        raw_book_imbalance = sig.get("book_imbalance")
        side_imbalance = _as_float(raw_side_imbalance, _as_float(raw_book_imbalance, 0.0))
        imbalance_known = raw_side_imbalance is not None or raw_book_imbalance is not None
        side_trend = side.get("trend") or {}
        side_trend_window = side_trend.get("window_6") or {}
        side_trend_samples = int(side_trend_window.get("samples", 0) or 0)
        side_trend_delta_pct = _as_float(side_trend_window.get("delta_pct"), 0.0)
        side_trend_slope = _as_float(side_trend_window.get("slope_pct_per_min"), 0.0)
        side_trend_persistence = _as_float(side_trend_window.get("persistence"), 0.0)

        if side["best_bid"] is None or side["best_ask"] is None:
            reject_candidate("no_executable_entry_quote")
            continue

        if max_spread > 0 and side_spread > max_spread:
            reject_candidate("side_spread")
            continue

        if side_price < float(PULSE_MIN_PRICE) or side_price > float(max_price):
            reject_candidate("side_price")
            continue

        spread_cost_pct = (side_spread / side_price * 100.0) if side_price > 0 else 999.0
        side_take_profit_pct = max(take_profit_pct, spread_cost_pct * MIN_TAKE_PROFIT_SPREAD_MULTIPLIER)
        side_stop_loss_pct = max(stop_loss_pct, spread_cost_pct * MIN_STOP_LOSS_SPREAD_MULTIPLIER)
        net_move_pct = change_pct - spread_cost_pct
        pressure_score_abs = abs(float(sig.get("book_pressure_score", 0) or 0))
        pressure_probe_imbalance_ok = (
            side_imbalance >= MIN_EXPLORATORY_PRESSURE_IMBALANCE
            or (not imbalance_known and pressure_score_abs >= MIN_STRONG_PRESSURE_SCORE)
        )
        exploratory_pressure_probe = (
            signal_subtype == "book_pressure"
            and allow_book_pressure_probe
            and side_spread <= MAX_EXPLORATORY_PRESSURE_SPREAD
            and spread_cost_pct <= MAX_EXPLORATORY_PRESSURE_SPREAD_COST_PCT
            and pressure_score_abs >= MIN_EXPLORATORY_PRESSURE_SCORE
            and pressure_probe_imbalance_ok
        )
        if signal_subtype == "book_pressure" and net_move_pct <= 0 and not exploratory_pressure_probe:
            reject_candidate("book_pressure_no_net_edge")
            continue

        pressure_fit = max(pressure_alignment, 0.0) if candidate_model == "continuation" else abs(min(pressure_alignment, 0.0))
        edge_per_min = _edge_per_min(max(0.0, net_move_pct), hold_seconds) * (1.0 + pressure_fit)
        if pressure_alignment_failed and candidate_model == direction_model and raw_change_pct < max(min_move_pct * 3.0, spread_cost_pct * 1.15):
            reject_candidate(f"pressure_alignment_{regime}")
            continue

        near_breakeven_pressure_probe = (
            signal_subtype == "book_pressure"
            and allow_book_pressure_probe
            and spread_cost_pct <= MAX_NEAR_BREAKEVEN_SPREAD_COST_PCT
            and change_pct >= spread_cost_pct * MIN_NEAR_BREAKEVEN_EDGE_COVERAGE
            and net_move_pct > 0
            and abs(float(sig.get("book_pressure_score", 0) or 0)) >= MIN_NEAR_BREAKEVEN_PRESSURE_SCORE
        )
        near_breakeven_pressure_probe = near_breakeven_pressure_probe or exploratory_pressure_probe
        spread_backed = change_pct >= spread_cost_pct * MIN_SPREAD_COVERAGE_MULTIPLIER
        profit_target_covered = net_move_pct >= side_take_profit_pct * MIN_NET_MOVE_TO_TAKE_PROFIT_COVERAGE
        if not near_breakeven_pressure_probe and not profit_target_covered:
            reject_candidate("profit_target_not_covered")
            continue
        if side_imbalance < MIN_SELECTED_SIDE_IMBALANCE and not near_breakeven_pressure_probe:
            reject_candidate("selected_side_imbalance")
            continue
        side_trend_against = (
            side_trend_samples >= MIN_SIDE_TREND_SAMPLES
            and side_trend_persistence < MIN_SIDE_TREND_PERSISTENCE
            and side_trend_slope < MIN_SIDE_TREND_SLOPE_PCT_PER_MIN
        )
        if (
            side_trend_against
            and side_imbalance < MIN_SIDE_TREND_IMBALANCE_OVERRIDE
            and not near_breakeven_pressure_probe
        ):
            reject_candidate("side_trend_against_entry")
            continue
        if (
            spread_cost_pct >= 0.45
            and side_imbalance < MIN_SPREAD_BACKED_IMBALANCE
            and not spread_backed
            and not near_breakeven_pressure_probe
        ):
            reject_candidate("spread_not_backed")
            continue
        if (
            not near_breakeven_pressure_probe
            and spread_cost_pct >= MAX_SPREAD_TRAP_COST_PCT
            and net_move_pct < max(0.08, spread_cost_pct * MIN_SPREAD_TRAP_NET_COVERAGE)
            and not (strong_pressure and side_imbalance >= MIN_SPREAD_BACKED_IMBALANCE)
        ):
            reject_candidate("spread_trap")
            continue
        if (
            not near_breakeven_pressure_probe
            and spread_cost_pct >= 0.45
            and net_move_pct <= 0
            and not (strong_pressure and side_imbalance >= MIN_SPREAD_BACKED_IMBALANCE)
        ):
            reject_candidate("negative_net_edge")
            continue
        if not near_breakeven_pressure_probe and edge_per_min < target_edge_per_min * MIN_NET_EDGE_FRACTION_OF_TARGET:
            reject_candidate("edge_per_min")
            continue

        model_bias = 1.12 if candidate_model == direction_model else 1.0
        side_score = (
            edge_per_min * COUNTERFACTUAL_SIDE_SCORE_EDGE_WEIGHT
            + (net_move_pct / max(side_take_profit_pct, 1e-9)) * COUNTERFACTUAL_SIDE_SCORE_TARGET_WEIGHT
            + max(side_imbalance, 0.0) * COUNTERFACTUAL_SIDE_SCORE_IMBALANCE_WEIGHT
            + max(side_trend_slope, 0.0) * COUNTERFACTUAL_SIDE_SCORE_TREND_WEIGHT
        ) * model_bias
        side_candidates.append({
            "model": candidate_model,
            "side_outcome": side_outcome,
            "side": side,
            "side_price": side_price,
            "side_midpoint": side_midpoint,
            "side_spread": side_spread,
            "side_imbalance": side_imbalance,
            "take_profit_pct": side_take_profit_pct,
            "stop_loss_pct": side_stop_loss_pct,
            "spread_cost_pct": spread_cost_pct,
            "net_move_pct": net_move_pct,
            "edge_per_min": edge_per_min,
            "near_breakeven_pressure_probe": near_breakeven_pressure_probe,
            "exploratory_pressure_probe": exploratory_pressure_probe,
            "spread_backed": spread_backed,
            "profit_target_covered": profit_target_covered,
            "side_trend_delta_pct": side_trend_delta_pct,
            "side_trend_slope_pct_per_min": side_trend_slope,
            "side_trend_persistence": side_trend_persistence,
            "side_trend_samples": side_trend_samples,
            "score": side_score,
        })

    if not side_candidates:
        if candidate_reasons:
            reason = max(candidate_reasons.items(), key=lambda item: item[1])[0]
            return reject(reason)
        return reject("no_viable_side")

    side_candidates.sort(key=lambda item: (item["score"], item["edge_per_min"], item["net_move_pct"]), reverse=True)
    chosen_side = side_candidates[0]
    side = chosen_side["side"]
    side_outcome = chosen_side["side_outcome"]
    selected_direction_model = chosen_side["model"]
    side_price = chosen_side["side_price"]
    side_midpoint = chosen_side["side_midpoint"]
    side_spread = chosen_side["side_spread"]
    side_imbalance = chosen_side["side_imbalance"]
    take_profit_pct = chosen_side["take_profit_pct"]
    stop_loss_pct = chosen_side["stop_loss_pct"]
    spread_cost_pct = chosen_side["spread_cost_pct"]
    net_move_pct = chosen_side["net_move_pct"]
    edge_per_min = chosen_side["edge_per_min"]
    near_breakeven_pressure_probe = chosen_side["near_breakeven_pressure_probe"]
    exploratory_pressure_probe = chosen_side["exploratory_pressure_probe"]
    spread_backed = chosen_side["spread_backed"]
    profit_target_covered = chosen_side["profit_target_covered"]
    side_trend_delta_pct = chosen_side["side_trend_delta_pct"]
    side_trend_slope = chosen_side["side_trend_slope_pct_per_min"]
    side_trend_persistence = chosen_side["side_trend_persistence"]
    side_trend_samples = chosen_side["side_trend_samples"]
    counterfactual_summary = [
        {
            "model": item["model"],
            "side_outcome": item["side_outcome"],
            "score": round(item["score"], 4),
            "edge_per_min": round(item["edge_per_min"], 4),
            "net_expected_move_pct": round(item["net_move_pct"], 4),
            "spread_cost_pct": round(item["spread_cost_pct"], 4),
            "take_profit_pct": round(item["take_profit_pct"], 4),
            "side_trend_delta_pct": round(item["side_trend_delta_pct"], 4),
            "side_trend_slope_pct_per_min": round(item["side_trend_slope_pct_per_min"], 4),
            "side_trend_persistence": round(item["side_trend_persistence"], 4),
        }
        for item in side_candidates[:2]
    ]

    sizing = recommend_trade_size(profile=profile, signal=sig)
    amount_usd = float(sizing.get("recommended_amount_usd", ENTRY_SIZE))
    multiplier = float(sizing.get("recommended_multiplier", 1.0))
    size_reason = sizing.get("reason", "")
    if signal_subtype == "book_pressure" and allow_book_pressure_probe:
        cash = float(balance.get("cash", balance.get("starting_balance", float(BANKROLL))) or float(BANKROLL))
        probe_cap = min(
            float(ENTRY_SIZE) * BOOK_PRESSURE_PROBE_MAX_ENTRY_FRACTION,
            cash * BOOK_PRESSURE_PROBE_MAX_FRACTION,
        )
        amount_usd = round(max(1.0, min(amount_usd, probe_cap)), 2)
        multiplier = round(amount_usd / max(float(ENTRY_SIZE), 1e-9), 4)
        size_reason = "book_pressure_probe"
    shares = float(Decimal(str(amount_usd)) / Decimal(str(side_price))) if side_price > 0 else 0
    if shares < 1:
        return reject("min_shares")

    reason_sig = {**sig, "direction_model": selected_direction_model}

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
        "size_reason": size_reason,
        "policy_reason": policy.get("reason", ""),
        "bankroll_start": float(balance.get("starting_balance", float(BANKROLL))),
        "signal_type": "pulse",
        "signal_subtype": sig.get("signal_subtype", ""),
        "strategy_family": regime,
        "strategy_mode": "pulse",
        "pulse_profile": profile["name"],
        "direction_model": selected_direction_model,
        "hold_seconds": hold_seconds,
        "take_profit_pct": take_profit_pct,
        "stop_loss_pct": stop_loss_pct,
        "min_equilibrium_score": min_equilibrium_score,
        "direction": direction,
        "momentum_pct": change_pct,
        "raw_change_pct": round(raw_change_pct, 4),
        "pressure_implied_move_pct": round(pressure_implied_move_pct, 4),
        "spread_cost_pct": round(spread_cost_pct, 4),
        "net_expected_move_pct": round(net_move_pct, 4),
        "near_breakeven_pressure_probe": near_breakeven_pressure_probe,
        "exploratory_pressure_probe": exploratory_pressure_probe,
        "book_pressure_probe_only": signal_subtype == "book_pressure" and allow_book_pressure_probe,
        "pressure_probe": pressure_probe,
        "selected_side_imbalance": round(side_imbalance, 6),
        "spread_backed": spread_backed,
        "equilibrium_score": round(equilibrium_score, 4),
        "expected_edge_per_min": round(edge_per_min, 4),
        "target_edge_met": edge_per_min >= target_edge_per_min,
        "profit_target_covered": profit_target_covered,
        "side_trend_delta_pct": round(side_trend_delta_pct, 4),
        "side_trend_slope_pct_per_min": round(side_trend_slope, 4),
        "side_trend_persistence": round(side_trend_persistence, 4),
        "side_trend_samples": side_trend_samples,
        "reason": _pulse_reason(reason_sig, side_outcome, side_price, edge_per_min),
        "question": sig["question"],
        "metadata": {
            "scanner_signal_type": sig.get("signal_type", "pulse"),
            "scanner_signal_subtype": sig.get("signal_subtype", ""),
            "strategy_family": regime,
            "price_source": sig.get("price_source", ""),
            "market_direction": direction,
            "direction_model": selected_direction_model,
            "profile_direction_model": direction_model,
            "signal_outcome": signal_outcome,
            "side_outcome": side_outcome,
            "preferred_side_outcome": preferred_side_outcome,
            "counterfactual_side_selection": selected_direction_model != direction_model,
            "counterfactual_side_candidates": counterfactual_summary,
            "side_price": round(side_price, 6),
            "side_midpoint": round(side_midpoint, 6),
            "token_id": side["token_id"],
            "side_token_id": side["token_id"],
            "signal_token_id": sig.get("token_id", ""),
            "outcome_token_map": sig.get("outcome_token_map", {}),
            "book_pressure_score": sig.get("book_pressure_score", 0),
            "book_imbalance": side["quote"].get("imbalance", sig.get("book_imbalance", 0)),
            "selected_side_imbalance": round(side_imbalance, 6),
            "spread": side_spread,
            "spread_cost_pct": round(spread_cost_pct, 4),
            "spread_backed": spread_backed,
            "raw_change_pct": round(raw_change_pct, 4),
            "pressure_implied_move_pct": round(pressure_implied_move_pct, 4),
            "net_expected_move_pct": round(net_move_pct, 4),
            "near_breakeven_pressure_probe": near_breakeven_pressure_probe,
            "exploratory_pressure_probe": exploratory_pressure_probe,
            "pressure_probe": pressure_probe,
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
            "profit_target_covered": profit_target_covered,
            "side_trend_delta_pct": round(side_trend_delta_pct, 4),
            "side_trend_slope_pct_per_min": round(side_trend_slope, 4),
            "side_trend_persistence": round(side_trend_persistence, 4),
            "side_trend_samples": side_trend_samples,
            "strategy_mode": "pulse",
            "pulse_profile": profile["name"],
            "recommended_amount_usd": round(amount_usd, 2),
            "recommended_multiplier": round(multiplier, 3),
            "size_reason": size_reason,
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
            "book_pressure_probe_only": signal_subtype == "book_pressure" and allow_book_pressure_probe,
        },
    }


def _cap_controller_trade(trade: dict, cash_budget: Decimal) -> Optional[dict]:
    price = _as_float(trade.get("price"), 0.0)
    amount = _as_float(trade.get("amount_usd"), 0.0)
    if price <= 0 or amount <= 0:
        return None
    max_fraction = CONTROLLER_LOW_PRICE_MAX_TRADE_FRACTION if price < 0.05 else CONTROLLER_MAX_TRADE_FRACTION
    cap = float(cash_budget) * max_fraction
    if amount <= cap:
        return trade
    capped = {**trade}
    metadata = dict(capped.get("metadata") or {})
    capped["amount_usd"] = round(max(1.0, cap), 2)
    capped["recommended_amount_usd"] = capped["amount_usd"]
    capped["shares"] = round(capped["amount_usd"] / price, 6)
    metadata["controller_risk_capped"] = True
    metadata["controller_risk_cap_usd"] = capped["amount_usd"]
    metadata["controller_pre_cap_amount_usd"] = round(amount, 2)
    capped["metadata"] = metadata
    return capped if capped["shares"] >= 1 else None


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
    shared_learning = _load_arena_shared_learning()

    traded_slugs: set[str] = set()
    open_trade_keys = dry_run_open_trade_keys()
    open_probe_count = dry_run_open_probe_count()
    recent_trade_keys = dry_run_recently_resolved_trade_keys()
    trades: list[dict] = []
    shared_blocked = 0
    shared_supported = 0
    shared_scores: list[float] = []
    shared_blocked_examples: list[dict] = []
    probe_fallback_used = False
    probe_candidates = 0
    probe_probe_candidates = 0
    rejection_counts: dict[str, int] = {}
    pulse_signals = _normalized_tradeable_signals(signals)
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
            _edge_per_min(_expected_move_pct(s), effective_hold_seconds),
            float(s.get("pressure_alignment", 0) or 0),
            float(s.get("volume", 0) or 0),
            float(s.get("liquidity", 0) or 0),
        ),
        reverse=True,
    )

    cash = Decimal(str(balance.get("cash", float(BANKROLL))))
    open_exposure = dry_run_open_exposure()
    gross_budget = min(cash, BANKROLL) * PULSE_CASH_USAGE_FRACTION * PULSE_LEVERAGE_MULTIPLIER
    cash_budget = max(Decimal("0"), gross_budget - open_exposure)

    for sig in ranked:
        if len(trades) >= profile["max_trades"]:
            break
        if sig["slug"] in traded_slugs:
            continue
        open_key = f"{sig['slug']}|{str(sig.get('outcome') or '').strip().lower()}"
        if open_key in open_trade_keys or open_key in recent_trade_keys:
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
            rejection_counts,
        )
        if not trade:
            continue

        trade, shared_prior = _apply_arena_shared_learning(trade, shared_learning)
        if shared_prior.get("support", 0) > 0:
            shared_supported += 1
            shared_scores.append(float(shared_prior.get("score", 0) or 0))
        if not trade:
            shared_blocked += 1
            if len(shared_blocked_examples) < 3:
                shared_blocked_examples.append({
                    "market_slug": sig.get("slug", ""),
                    "outcome": shared_prior.get("market_key", "").split("|")[-1],
                    "score": shared_prior.get("score", 0),
                    "support": shared_prior.get("support", 0),
                    "setup_key": shared_prior.get("setup_key", ""),
                })
            continue

        trades.append(trade)
        traded_slugs.add(trade["market_slug"])

    if not trades and open_probe_count < 1:
        probe_candidates = sum(1 for sig in ranked if str(sig.get("signal_subtype") or "").strip().lower() == "book_pressure")
        probe_pool = [
            sig for sig in ranked
            if str(sig.get("signal_subtype") or "").strip().lower() == "book_pressure"
            and float(sig.get("equilibrium_score", 0) or 0) >= 0.20
            and float(sig.get("spread", 0) or 0) <= 0.02
        ]
        relaxed_profile = dict(profile)
        relaxed_profile["name"] = f"{profile_name}_probe"
        relaxed_profile["min_move_pct"] = 0.0
        relaxed_profile["min_edge_per_min"] = 0.0
        relaxed_profile["min_equilibrium_score"] = max(0.05, float(profile.get("min_equilibrium_score", 0) or 0) * 0.5)
        relaxed_profile["max_trades"] = 1
        relaxed_profile["max_spread"] = max(float(profile.get("max_spread", 0) or 0), 0.02)
        probe_candidates_data: list[dict] = []
        for sig in probe_pool:
            probe_probe_candidates += 1
            open_key = f"{sig['slug']}|{str(sig.get('outcome') or '').strip().lower()}"
            if open_key in open_trade_keys or open_key in recent_trade_keys:
                continue
            enriched_sig = {
                **sig,
                "pulse_profile": relaxed_profile["name"],
                "direction_model": relaxed_profile.get("direction_model", profile.get("direction_model", "continuation")),
                "hold_seconds": max(6, min(int(profile.get("hold_seconds", 10)), 12)),
            }
            trade = _build_pulse_trade(
                enriched_sig,
                balance,
                relaxed_profile,
                len(trades) + len(balance.get("data", [])),
                1,
                rejection_counts,
            )
            if not trade:
                continue
            trade, shared_prior = _apply_arena_shared_learning(trade, shared_learning)
            if shared_prior.get("support", 0) > 0:
                shared_supported += 1
                shared_scores.append(float(shared_prior.get("score", 0) or 0))
            if not trade:
                shared_blocked += 1
                continue
            probe_candidates_data.append({
                "trade": trade,
                "shared_score": float(shared_prior.get("score", 0) or 0),
                "shared_support": int(shared_prior.get("support", 0) or 0),
                "equilibrium_score": float(sig.get("equilibrium_score", 0) or 0),
                "volume": float(sig.get("volume", 0) or 0),
                "liquidity": float(sig.get("liquidity", 0) or 0),
                "open_key": open_key,
            })

        if probe_candidates_data:
            probe_candidates_data.sort(
                key=lambda item: (
                    item["shared_score"],
                    item["shared_support"],
                    item["equilibrium_score"],
                    item["volume"],
                    item["liquidity"],
                ),
                reverse=True,
            )
            selected = probe_candidates_data[0]
            trade = selected["trade"]
            probe_fallback_used = True
            probe_amount = min(
                float(ENTRY_SIZE) * 0.17,
                float(cash_budget if cash_budget > 0 else cash) * 0.05,
            )
            trade["amount_usd"] = round(max(probe_amount, 1.0), 2)
            trade["recommended_amount_usd"] = trade["amount_usd"]
            probe_multiplier = round(trade["amount_usd"] / max(float(ENTRY_SIZE), 1e-9), 4)
            trade["recommended_multiplier"] = probe_multiplier
            trade["size_reason"] = "probe_size"
            trade["metadata"] = {
                **(trade.get("metadata") or {}),
                "probe_fallback": True,
                "probe_fallback_reason": "no_primary_trades",
                "probe_fallback_rank": 0,
                "probe_fallback_ranked_candidates": len(probe_candidates_data),
                "recommended_amount_usd": trade["amount_usd"],
                "recommended_multiplier": probe_multiplier,
                "size_reason": "probe_size",
            }
            if trade["price"] > 0:
                trade["shares"] = round(trade["amount_usd"] / trade["price"], 2)
            trades.append(trade)
            traded_slugs.add(trade["market_slug"])
            open_trade_keys.add(selected["open_key"])

    budgeted_trades: list[dict] = []
    budget_spend = Decimal("0")
    skipped_budget = 0
    min_trade_amount = Decimal(str(ENTRY_SIZE)) * Decimal("0.5")
    for trade in trades:
        trade = _cap_controller_trade(trade, cash_budget)
        if not trade:
            skipped_budget += 1
            continue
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
        if _edge_per_min(_expected_move_pct(s), int(profile["hold_seconds"])) >= float(profile["min_edge_per_min"])
    )

    return {
        "trade_commands": trades,
        "total_trades": len(trades),
        "cash_remaining": float(cash),
        "drawdown_pct": float(drawdown),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "signal_summary": {
            "pulse": len(signals.get("pulse_signals", [])),
            "velocity": len(signals.get("velocity_signals", [])),
            "tradeable": len(pulse_signals),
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
            "rejection_counts": dict(sorted(rejection_counts.items(), key=lambda item: item[1], reverse=True)[:10]),
            "rejected_total": sum(rejection_counts.values()),
            "budget_skipped": skipped_budget,
            "cash_budget_usd": float(round(cash_budget, 2)),
            "budget_spend_usd": float(round(budget_spend, 2)),
            "open_exposure_usd": float(round(open_exposure, 2)),
            "gross_budget_usd": float(round(gross_budget, 2)),
            "leverage_multiplier": float(PULSE_LEVERAGE_MULTIPLIER),
            "shared_learning_samples": int(shared_learning.get("samples", 0) or 0),
            "shared_learning_wins": int(shared_learning.get("wins", 0) or 0),
            "shared_learning_losses": int(shared_learning.get("losses", 0) or 0),
            "shared_learning_pnl": round(_as_float(shared_learning.get("pnl"), 0.0), 4),
            "shared_learning_supported": shared_supported,
            "shared_blocked": shared_blocked,
            "shared_min_score": round(min(shared_scores), 4) if shared_scores else 0,
            "shared_max_score": round(max(shared_scores), 4) if shared_scores else 0,
            "shared_blocked_examples": shared_blocked_examples,
            "probe_fallback_used": probe_fallback_used,
            "probe_candidates": probe_candidates,
            "probe_probe_candidates": probe_probe_candidates,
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
