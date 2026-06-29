"""
Dry-run strategy learner.

Turns generated trade commands into simulated positions, re-prices them after
their configured hold period, and produces session-ready win/loss/P&L stats.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from config import CACHE_FILE, ROOT, BANKROLL, TARGET_HOURLY_PROFIT_USD, CLOB_HOST, CLOB_REQUEST_TIMEOUT
from strategy_presets import get_preset_by_name, parse_hold_seconds


SESSIONS_DIR = ROOT / "sessions"
LEARNING_STATE_FILE = SESSIONS_DIR / "dry_run_learning.json"
LEARNING_EVENTS_FILE = SESSIONS_DIR / "dry_run_learning_events.jsonl"
LEARNING_SUMMARY_FILE = SESSIONS_DIR / "learning_summary.json"

DEFAULT_HOLD_SECONDS = 600
DEFAULT_STRATEGY_HOLD_SECONDS = 180
REENTRY_COOLDOWN_SECONDS = 180
MAX_RESOLVED_POSITIONS = 1500
ROLLING_WINDOW_RESOLVED = 60
SIZE_MODEL_LR = 0.04
SIZE_MODEL_MAX_WEIGHT = 2.0
TARGET_BANKROLL_PNL_PER_MIN = float(TARGET_HOURLY_PROFIT_USD) / (float(BANKROLL) * 60.0)
EXECUTABLE_EXIT_SOURCES = {"clob_live_book", "cache_side_quote", "cache_token_quote"}
EXECUTABLE_EXIT_TYPES = {"best_bid", "best_ask"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_dt(value: str | None) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _load_state() -> dict:
    if LEARNING_STATE_FILE.exists():
        try:
            with open(LEARNING_STATE_FILE) as f:
                payload = json.load(f)
            payload.setdefault("open_positions", [])
            payload.setdefault("resolved_positions", [])
            return payload
        except (json.JSONDecodeError, IOError):
            pass
    return {"open_positions": [], "resolved_positions": [], "last_updated": None}


def _save_state(state: dict) -> None:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    state["last_updated"] = _iso(_now())
    state["resolved_positions"] = state.get("resolved_positions", [])[-MAX_RESOLVED_POSITIONS:]
    with open(LEARNING_STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def _append_event(event_type: str, payload: dict) -> None:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    event = {
        "event": event_type,
        "timestamp": _iso(_now()),
        "payload": payload,
    }
    with open(LEARNING_EVENTS_FILE, "a") as f:
        f.write(json.dumps(event, default=str) + "\n")


def _load_market_cache() -> dict:
    if CACHE_FILE.exists():
        try:
            with open(CACHE_FILE) as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    return {}


def _as_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _outcome_key(outcome: str) -> str:
    return str(outcome or "").strip().lower()


def _pricing_valid(position: dict) -> bool:
    return (
        str(position.get("exit_price_source") or "") in EXECUTABLE_EXIT_SOURCES
        and str(position.get("exit_price_type") or "") in EXECUTABLE_EXIT_TYPES
    )


def _command_signal_type(command: dict) -> str:
    metadata = command.get("metadata") or {}
    return str(command.get("signal_type") or metadata.get("signal_type") or "unknown")


def _command_market_slug(command: dict) -> str:
    return str(command.get("market_slug") or command.get("slug_or_id") or command.get("slug") or "")


def _hold_seconds_for_command(command: dict, preset_name: str = "") -> int:
    hold = command.get("hold_seconds")
    if hold:
        return max(1, int(_as_float(hold, DEFAULT_HOLD_SECONDS)))

    if command.get("strategy_mode") == "pulse":
        return DEFAULT_STRATEGY_HOLD_SECONDS

    metadata = command.get("metadata") or {}
    tags = metadata.get("preset_tags") or {}
    parsed = parse_hold_seconds(str(tags.get("hold_time") or ""))
    if parsed:
        return parsed

    preset = get_preset_by_name(preset_name) if preset_name else None
    parsed = parse_hold_seconds(preset.hold_time) if preset else None
    return parsed or DEFAULT_HOLD_SECONDS


def _position_key(command: dict, preset_name: str) -> str:
    pulse_profile = str(command.get("pulse_profile") or command.get("metadata", {}).get("pulse_profile") or "").lower()
    raw = "|".join([
        preset_name.lower(),
        pulse_profile,
        _command_market_slug(command).lower(),
        str(command.get("outcome", "")).lower(),
        _command_signal_type(command).lower(),
    ])
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _event_key(opened_at: str, command: dict, preset_name: str) -> str:
    pulse_profile = str(command.get("pulse_profile") or command.get("metadata", {}).get("pulse_profile") or "").lower()
    raw = "|".join([
        opened_at,
        preset_name.lower(),
        pulse_profile,
        _command_market_slug(command).lower(),
        str(command.get("outcome", "")).lower(),
        _command_signal_type(command).lower(),
    ])
    return hashlib.sha1(raw.encode()).hexdigest()[:20]


def _recently_resolved(state: dict, position_key: str, now: datetime) -> bool:
    for pos in reversed(state.get("resolved_positions", [])[-200:]):
        if pos.get("position_key") != position_key:
            continue
        exit_dt = _parse_dt(pos.get("exit_time"))
        if exit_dt and (now - exit_dt).total_seconds() < REENTRY_COOLDOWN_SECONDS:
            return True
    return False


def _default_size_math() -> dict:
    return {
        "samples": 0,
        "ema_target": 0.0,
        "ema_abs_target": 0.0,
        "weights": {
            "bias": 0.0,
            "regime_fade": 0.0,
            "regime_momentum": 0.0,
            "direction_reversion": 0.0,
            "direction_continuation": 0.0,
            "equilibrium_score": 0.0,
            "pressure_alignment": 0.0,
            "book_pressure_score": 0.0,
            "spread_inverse": 0.0,
            "move_strength": 0.0,
            "hold_bias": 0.0,
            "direction_hint": 0.0,
        },
    }


def _default_policy_math() -> dict:
    return {
        "samples": 0,
        "heads": {
            "hold_seconds": {
                "bias": 0.0,
                "regime_fade": 0.0,
                "regime_momentum": 0.0,
                "direction_reversion": 0.0,
                "direction_continuation": 0.0,
                "equilibrium_score": 0.0,
                "pressure_alignment": 0.0,
                "book_pressure_score": 0.0,
                "spread_inverse": 0.0,
                "move_strength": 0.0,
                "hold_bias": 0.0,
                "direction_hint": 0.0,
                "take_profit_hit": 0.0,
                "stop_loss_hit": 0.0,
                "positive_return": 0.0,
                "negative_return": 0.0,
            },
            "take_profit_pct": {
                "bias": 0.0,
                "regime_fade": 0.0,
                "regime_momentum": 0.0,
                "direction_reversion": 0.0,
                "direction_continuation": 0.0,
                "equilibrium_score": 0.0,
                "pressure_alignment": 0.0,
                "book_pressure_score": 0.0,
                "spread_inverse": 0.0,
                "move_strength": 0.0,
                "hold_bias": 0.0,
                "direction_hint": 0.0,
                "take_profit_hit": 0.0,
                "stop_loss_hit": 0.0,
                "positive_return": 0.0,
                "negative_return": 0.0,
            },
            "stop_loss_pct": {
                "bias": 0.0,
                "regime_fade": 0.0,
                "regime_momentum": 0.0,
                "direction_reversion": 0.0,
                "direction_continuation": 0.0,
                "equilibrium_score": 0.0,
                "pressure_alignment": 0.0,
                "book_pressure_score": 0.0,
                "spread_inverse": 0.0,
                "move_strength": 0.0,
                "hold_bias": 0.0,
                "direction_hint": 0.0,
                "take_profit_hit": 0.0,
                "stop_loss_hit": 0.0,
                "positive_return": 0.0,
                "negative_return": 0.0,
            },
            "entry_strictness": {
                "bias": 0.0,
                "regime_fade": 0.0,
                "regime_momentum": 0.0,
                "direction_reversion": 0.0,
                "direction_continuation": 0.0,
                "equilibrium_score": 0.0,
                "pressure_alignment": 0.0,
                "book_pressure_score": 0.0,
                "spread_inverse": 0.0,
                "move_strength": 0.0,
                "hold_bias": 0.0,
                "direction_hint": 0.0,
                "take_profit_hit": 0.0,
                "stop_loss_hit": 0.0,
                "positive_return": 0.0,
                "negative_return": 0.0,
            },
        },
    }


def _size_math_features(position: dict) -> dict[str, float]:
    regime = str(position.get("strategy_family") or position.get("pulse_profile") or "").lower()
    direction_model = str(position.get("direction_model") or "").lower()
    direction = 1.0 if str(position.get("side_outcome") or position.get("outcome") or "").strip().lower() == "yes" else 0.0
    spread = min(1.0, _as_float(position.get("spread"), 0.0) / 0.02)
    return {
        "bias": 1.0,
        "regime_fade": 1.0 if regime == "fade" else 0.0,
        "regime_momentum": 1.0 if regime == "momentum" else 0.0,
        "direction_reversion": 1.0 if direction_model == "reversion" else 0.0,
        "direction_continuation": 1.0 if direction_model == "continuation" else 0.0,
        "equilibrium_score": max(0.0, min(1.0, _as_float(position.get("equilibrium_score"), 0.0) / 3.0)),
        "pressure_alignment": max(-1.0, min(1.0, _as_float(position.get("book_pressure_score"), 0.0) + _as_float(position.get("book_imbalance"), 0.0) * 0.1)),
        "book_pressure_score": max(-1.0, min(1.0, _as_float(position.get("book_pressure_score"), 0.0) / 2.0)),
        "spread_inverse": max(0.0, 1.0 - spread),
        "move_strength": max(0.0, min(1.0, abs(_as_float(position.get("return_pct"), 0.0)) / 5.0)),
        "hold_bias": max(0.0, 1.0 - min(1.0, _as_float(position.get("hold_seconds"), DEFAULT_HOLD_SECONDS) / 300.0)),
        "direction_hint": direction,
    }


def _size_math_target(position: dict) -> float:
    hold_seconds = max(_as_float(position.get("hold_seconds"), DEFAULT_HOLD_SECONDS), 1.0)
    pnl = _as_float(position.get("pnl"), 0.0)
    bankroll_pct_per_min = (pnl / max(float(_as_float(position.get("bankroll_start"), float(BANKROLL))), 1.0)) / (hold_seconds / 60.0)
    target = bankroll_pct_per_min / TARGET_BANKROLL_PNL_PER_MIN
    return max(-1.0, min(1.0, target))


def _policy_math_features(position: dict) -> dict[str, float]:
    features = _size_math_features(position)
    exit_reason = str(position.get("exit_reason") or "").lower()
    return {
        **features,
        "take_profit_hit": 1.0 if exit_reason == "take_profit" else 0.0,
        "stop_loss_hit": 1.0 if exit_reason == "stop_loss" else 0.0,
        "positive_return": 1.0 if _as_float(position.get("return_pct"), 0.0) > 0 else 0.0,
        "negative_return": 1.0 if _as_float(position.get("return_pct"), 0.0) < 0 else 0.0,
    }


def _policy_math_targets(position: dict) -> dict[str, float]:
    hold_seconds = max(_as_float(position.get("hold_seconds"), DEFAULT_HOLD_SECONDS), 1.0)
    bankroll = max(_as_float(position.get("bankroll_start"), float(BANKROLL)), 1.0)
    pnl = _as_float(position.get("pnl"), 0.0)
    bankroll_pct_per_min = (pnl / bankroll) / (hold_seconds / 60.0)
    win_flag = 1.0 if _as_float(position.get("pnl"), 0.0) > 0 else 0.0
    loss_flag = 1.0 if _as_float(position.get("pnl"), 0.0) < 0 else 0.0
    take_profit_hit = 1.0 if str(position.get("exit_reason") or "").lower() == "take_profit" else 0.0
    stop_loss_hit = 1.0 if str(position.get("exit_reason") or "").lower() == "stop_loss" else 0.0
    objective_ratio = max(-1.0, min(1.0, bankroll_pct_per_min / TARGET_BANKROLL_PNL_PER_MIN))
    return {
        "hold_seconds": max(0.65, min(1.45, 1.0 + (objective_ratio * 0.15) + (0.10 * win_flag) - (0.10 * loss_flag) + (0.12 * take_profit_hit) - (0.12 * stop_loss_hit))),
        "take_profit_pct": max(0.70, min(1.80, 1.0 + (objective_ratio * 0.20) + (0.12 * win_flag) - (0.10 * loss_flag) + (0.08 * take_profit_hit) - (0.08 * stop_loss_hit))),
        "stop_loss_pct": max(0.55, min(1.20, 1.0 - (objective_ratio * 0.10) + (0.12 * loss_flag) - (0.08 * win_flag) + (0.08 * stop_loss_hit) - (0.08 * take_profit_hit))),
        "entry_strictness": max(0.70, min(1.35, 1.0 + (0.10 * loss_flag) - (0.08 * win_flag) + (0.05 * stop_loss_hit) - (0.05 * take_profit_hit) - (objective_ratio * 0.05))),
    }


def _dot(weights: dict, features: dict[str, float]) -> float:
    return sum(float(weights.get(key, 0.0)) * float(value) for key, value in features.items())


def _update_size_math(state: dict, resolved_positions: list[dict]) -> None:
    model = state.setdefault("size_math", _default_size_math())
    weights = model.setdefault("weights", {})
    for position in resolved_positions:
        features = _size_math_features(position)
        target = _size_math_target(position)
        prediction = _dot(weights, features)
        error = target - prediction
        for key, value in features.items():
            current = float(weights.get(key, 0.0))
            weights[key] = max(-SIZE_MODEL_MAX_WEIGHT, min(SIZE_MODEL_MAX_WEIGHT, current + SIZE_MODEL_LR * error * value))
        model["samples"] = int(model.get("samples", 0)) + 1
        model["ema_target"] = round(0.9 * float(model.get("ema_target", 0.0)) + 0.1 * target, 4)
        model["ema_abs_target"] = round(0.9 * float(model.get("ema_abs_target", 0.0)) + 0.1 * abs(target), 4)
    state["size_math"] = model


def _update_policy_math(state: dict, resolved_positions: list[dict]) -> None:
    model = state.setdefault("policy_math", _default_policy_math())
    heads = model.setdefault("heads", {})
    for position in resolved_positions:
        features = _policy_math_features(position)
        targets = _policy_math_targets(position)
        for head_name, target in targets.items():
            weights = heads.setdefault(head_name, {})
            prediction = _dot(weights, features)
            error = target - prediction
            for key, value in features.items():
                current = float(weights.get(key, 0.0))
                weights[key] = max(-SIZE_MODEL_MAX_WEIGHT, min(SIZE_MODEL_MAX_WEIGHT, current + SIZE_MODEL_LR * error * value))
            heads[head_name] = weights
        model["samples"] = int(model.get("samples", 0)) + 1
    state["policy_math"] = model


def _candidate_markets(position: dict, cache: dict) -> list[dict]:
    condition_id = str(position.get("condition_id") or "")
    slug = str(position.get("market_slug") or "")

    candidates = []
    if condition_id and condition_id in cache:
        candidates.append(cache[condition_id])
    candidates.extend(v for v in cache.values() if str(v.get("slug") or "") == slug)
    return candidates


def _side_token_id(position: dict, cache: dict) -> str:
    metadata = position.get("metadata") or {}
    token_id = str(position.get("side_token_id") or metadata.get("side_token_id") or "").strip()
    if token_id:
        return token_id

    outcome = _outcome_key(position.get("side_outcome") or position.get("outcome") or "")
    for market in _candidate_markets(position, cache):
        token_map = {
            _outcome_key(k): str(v)
            for k, v in (market.get("outcome_token_map") or {}).items()
            if v
        }
        if outcome in token_map:
            return token_map[outcome]

        outcomes = [_outcome_key(o) for o in (market.get("outcomes") or [])]
        token_ids = [str(t) for t in (market.get("clob_token_ids") or [])]
        if outcome in outcomes:
            idx = outcomes.index(outcome)
            if idx < len(token_ids):
                return token_ids[idx]

    # Old positions sometimes stored the signal token here. Use it only when
    # no side-aware mapping exists, and mark downstream pricing as best-effort.
    return str(position.get("token_id") or metadata.get("token_id") or "").strip()


def _level_tuple(level) -> Optional[tuple[float, float]]:
    try:
        if isinstance(level, dict):
            return float(level["price"]), float(level["size"])
        return float(getattr(level, "price")), float(getattr(level, "size"))
    except (KeyError, TypeError, ValueError):
        return None


def _live_clob_quote(token_id: str) -> Optional[dict]:
    token_id = str(token_id or "").strip()
    if not token_id:
        return None

    req = Request(
        f"{CLOB_HOST}/book?{urlencode({'token_id': token_id})}",
        headers={"User-Agent": "PolymarketBot/2.0 (DryRunLearner)"},
    )
    try:
        with urlopen(req, timeout=CLOB_REQUEST_TIMEOUT) as resp:
            book = json.load(resp)
    except Exception:
        return None

    bids = [level for level in (_level_tuple(x) for x in (book.get("bids") or [])) if level is not None]
    asks = [level for level in (_level_tuple(x) for x in (book.get("asks") or [])) if level is not None]
    if not bids or not asks:
        return None

    best_bid, bid_size = max(bids, key=lambda x: x[0])
    best_ask, ask_size = min(asks, key=lambda x: x[0])
    if best_ask < best_bid:
        return None

    return {
        "token_id": token_id,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "bid_size": bid_size,
        "ask_size": ask_size,
        "midpoint": (best_bid + best_ask) / 2.0,
        "spread": best_ask - best_bid,
        "book_timestamp": book.get("timestamp"),
        "book_hash": book.get("hash"),
        "source": "clob_live_book",
    }


def _cached_side_quote(position: dict, cache: dict) -> Optional[dict]:
    outcome = _outcome_key(position.get("side_outcome") or position.get("outcome") or "")
    token_id = _side_token_id(position, cache)

    for market in _candidate_markets(position, cache):
        quote_map = {
            _outcome_key(k): (v or {})
            for k, v in (market.get("outcome_quote_map") or {}).items()
        }
        quote = quote_map.get(outcome)
        if quote:
            return {
                "token_id": token_id,
                "best_bid": _as_float(quote.get("best_bid"), None),
                "best_ask": _as_float(quote.get("best_ask"), None),
                "bid_size": _as_float(quote.get("bid_depth"), None),
                "ask_size": _as_float(quote.get("ask_depth"), None),
                "midpoint": _as_float(quote.get("midpoint"), None),
                "spread": _as_float(quote.get("spread"), None),
                "book_timestamp": quote.get("book_timestamp"),
                "book_hash": quote.get("hash"),
                "source": "cache_side_quote",
            }

        token_quote_map = market.get("token_quote_map") or {}
        quote = token_quote_map.get(token_id) if token_id else None
        if quote:
            return {
                "token_id": token_id,
                "best_bid": _as_float(quote.get("best_bid"), None),
                "best_ask": _as_float(quote.get("best_ask"), None),
                "bid_size": _as_float(quote.get("bid_depth"), None),
                "ask_size": _as_float(quote.get("ask_depth"), None),
                "midpoint": _as_float(quote.get("midpoint"), None),
                "spread": _as_float(quote.get("spread"), None),
                "book_timestamp": quote.get("book_timestamp"),
                "book_hash": quote.get("hash"),
                "source": "cache_token_quote",
            }

    return None


def _midpoint_from_cache(position: dict, cache: dict) -> Optional[float]:
    outcome = _outcome_key(position.get("side_outcome") or position.get("outcome") or "")

    for market in _candidate_markets(position, cache):
        price_map = market.get("price_map") or {}
        if outcome in price_map:
            try:
                return float(price_map[outcome])
            except (TypeError, ValueError):
                pass

        prices = market.get("prices") or []
        outcomes = market.get("outcomes") or []
        try:
            prices = [float(p) for p in prices]
        except (TypeError, ValueError):
            continue
        if not prices:
            continue

        normalized_outcomes = [str(o).strip().lower() for o in outcomes]
        if outcome in normalized_outcomes:
            idx = normalized_outcomes.index(outcome)
            if idx < len(prices):
                return prices[idx]

    return None


def _exit_quote(position: dict, cache: dict, quote_cache: Optional[dict[str, Optional[dict]]] = None) -> Optional[dict]:
    token_id = _side_token_id(position, cache)
    quote = None
    if token_id:
        if quote_cache is not None and token_id in quote_cache:
            quote = quote_cache[token_id]
        else:
            quote = _live_clob_quote(token_id)
            if quote_cache is not None:
                quote_cache[token_id] = quote
    if quote is None:
        quote = _cached_side_quote(position, cache)

    action = str(position.get("action") or "buy").lower()
    if quote:
        price_key = "best_bid" if action == "buy" else "best_ask"
        price = quote.get(price_key)
        if price is not None:
            return {**quote, "price": float(price), "price_type": price_key}

    midpoint = _midpoint_from_cache(position, cache)
    if midpoint is None:
        return None
    return {
        "token_id": token_id,
        "price": midpoint,
        "price_type": "midpoint",
        "midpoint": midpoint,
        "source": "cache_midpoint_fallback",
    }


def _position_from_command(command: dict, preset_name: str, now: datetime) -> Optional[dict]:
    entry_price = command.get("price", command.get("estimated_price", command.get("current_price")))
    entry_price = _as_float(entry_price)
    if entry_price <= 0:
        return None

    amount_usd = _as_float(command.get("amount_usd"), 5.0)
    shares = _as_float(command.get("shares"), 0.0)
    if shares <= 0 and entry_price > 0:
        shares = amount_usd / entry_price
    bankroll_start = _as_float(command.get("bankroll_start"), float(BANKROLL))
    bankroll_target_pnl_per_min = _as_float(command.get("target_bankroll_pnl_per_min"), 0.001)

    hold_seconds = _hold_seconds_for_command(command, preset_name)
    opened_at = _iso(now)
    metadata = command.get("metadata") or {}
    tags = metadata.get("preset_tags") or {}
    preset = get_preset_by_name(preset_name) if preset_name else None
    if not tags and preset:
        tags = {
            "news_source": preset.news_source,
            "event_type": preset.event_type,
            "hold_time": preset.hold_time,
            "signal_type": preset.signal_type,
        }

    return {
        "id": _event_key(opened_at, command, preset_name),
        "position_key": _position_key(command, preset_name),
        "status": "open",
        "preset_name": preset_name,
        "tags": tags,
        "opened_at": opened_at,
        "resolve_after": _iso(datetime.fromtimestamp(now.timestamp() + hold_seconds, timezone.utc)),
        "hold_seconds": hold_seconds,
        "strategy_mode": command.get("strategy_mode", ""),
        "pulse_profile": command.get("pulse_profile", metadata.get("pulse_profile", "")),
        "direction_model": command.get("direction_model", metadata.get("direction_model", "")),
        "take_profit_pct": round(_as_float(command.get("take_profit_pct", metadata.get("take_profit_pct", 0))), 4),
        "stop_loss_pct": round(_as_float(command.get("stop_loss_pct", metadata.get("stop_loss_pct", 0))), 4),
        "min_equilibrium_score": round(_as_float(command.get("min_equilibrium_score", metadata.get("min_equilibrium_score", 0))), 4),
        "action": command.get("action", "buy"),
        "market_slug": _command_market_slug(command),
        "condition_id": command.get("condition_id", ""),
        "question": command.get("question", ""),
        "outcome": command.get("outcome", "Yes"),
        "side_outcome": command.get("side_outcome", command.get("outcome", "Yes")),
        "side_token_id": command.get("side_token_id", metadata.get("side_token_id", metadata.get("token_id", ""))),
        "signal_type": _command_signal_type(command),
        "signal_subtype": command.get("signal_subtype", metadata.get("scanner_signal_subtype", "")),
        "price_source": metadata.get("price_source", ""),
        "book_pressure_score": round(_as_float(metadata.get("book_pressure_score", 0)), 4),
        "book_imbalance": round(_as_float(metadata.get("book_imbalance", 0)), 6),
        "spread": round(_as_float(metadata.get("spread", 0)), 6),
        "reason": command.get("reason", ""),
        "entry_price": round(entry_price, 6),
        "entry_price_type": "best_ask" if str(command.get("action", "buy")).lower() == "buy" else "best_bid",
        "side_price": round(_as_float(command.get("side_price", entry_price), entry_price), 6),
        "side_midpoint": round(_as_float(command.get("side_midpoint", metadata.get("side_midpoint", entry_price)), entry_price), 6),
        "equilibrium_score": round(_as_float(command.get("equilibrium_score", metadata.get("equilibrium_score", 0))), 4),
        "amount_usd": round(amount_usd, 4),
        "shares": round(shares, 6),
        "bankroll_start": round(bankroll_start, 4),
        "target_bankroll_pnl_per_min": round(bankroll_target_pnl_per_min, 6),
        "metadata": metadata,
    }


def resolve_due_positions(now: Optional[datetime] = None) -> dict:
    """Resolve open dry-run positions whose hold period has elapsed."""
    now = now or _now()
    state = _load_state()
    cache = _load_market_cache()
    quote_cache: dict[str, Optional[dict]] = {}

    still_open: list[dict] = []
    resolved_now: list[dict] = []
    unresolved_due = 0

    for position in state.get("open_positions", []):
        due_at = _parse_dt(position.get("resolve_after"))
        due = bool(due_at and due_at <= now)

        exit = _exit_quote(position, cache, quote_cache)
        exit_price = exit.get("price") if exit else None
        if exit_price is None:
            if due:
                position["last_resolution_error"] = "market price not found in latest cache"
                unresolved_due += 1
            still_open.append(position)
            continue

        entry_price = _as_float(position.get("entry_price"))
        shares = _as_float(position.get("shares"))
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
            "exit_price_type": exit.get("price_type") if exit else "",
            "exit_price_source": exit.get("source") if exit else "",
            "exit_token_id": exit.get("token_id") if exit else "",
            "exit_best_bid": round(_as_float(exit.get("best_bid"), 0.0), 6) if exit and exit.get("best_bid") is not None else None,
            "exit_best_ask": round(_as_float(exit.get("best_ask"), 0.0), 6) if exit and exit.get("best_ask") is not None else None,
            "exit_spread": round(_as_float(exit.get("spread"), 0.0), 6) if exit and exit.get("spread") is not None else None,
            "exit_book_timestamp": exit.get("book_timestamp") if exit else "",
            "exit_book_hash": exit.get("book_hash") if exit else "",
            "price_delta": round(exit_price - entry_price, 6),
            "pnl": round(pnl, 4),
            "return_pct": round(return_pct, 2),
            "win": pnl > 0,
        }
        resolved["pricing_valid"] = _pricing_valid(resolved)
        resolved_now.append(resolved)

    if resolved_now or unresolved_due:
        state["open_positions"] = still_open
        state["resolved_positions"] = state.get("resolved_positions", []) + resolved_now
        valid_resolved = [p for p in resolved_now if _pricing_valid(p)]
        if valid_resolved:
            _update_size_math(state, valid_resolved)
            _update_policy_math(state, valid_resolved)
        _save_state(state)

    return {
        "resolved": len(resolved_now),
        "unresolved_due": unresolved_due,
        "pnl": round(sum(p.get("pnl", 0.0) for p in resolved_now), 4),
        "wins": sum(1 for p in resolved_now if p.get("win")),
        "losses": sum(1 for p in resolved_now if not p.get("win")),
    }


def record_dry_run_commands(
    commands: list[dict],
    dry_run: bool,
    preset_name: str = "",
    now: Optional[datetime] = None,
) -> dict:
    """Open simulated dry-run positions for newly generated commands."""
    if not dry_run or not commands:
        return {"opened": 0, "skipped": len(commands or [])}

    now = now or _now()
    state = _load_state()
    open_keys = {p.get("position_key") for p in state.get("open_positions", [])}
    opened: list[dict] = []
    skipped = 0

    for command in commands:
        key = _position_key(command, preset_name)
        if key in open_keys or _recently_resolved(state, key, now):
            skipped += 1
            continue

        position = _position_from_command(command, preset_name, now)
        if not position:
            skipped += 1
            continue

        state["open_positions"].append(position)
        open_keys.add(key)
        opened.append(position)
        _append_event("opened", position)

    if opened:
        _save_state(state)

    return {"opened": len(opened), "skipped": skipped}


def _summarize_positions(positions: list[dict]) -> dict:
    raw_resolved = [p for p in positions if p.get("status") == "resolved"]
    resolved = [p for p in raw_resolved if _pricing_valid(p)]
    open_count = sum(1 for p in positions if p.get("status") == "open")
    wins = sum(1 for p in resolved if p.get("win"))
    breakevens = sum(1 for p in resolved if _as_float(p.get("pnl")) == 0.0)
    losses = sum(1 for p in resolved if (_as_float(p.get("pnl")) < 0.0))
    non_breakeven = max(len(resolved) - breakevens, 0)
    pnl = sum(_as_float(p.get("pnl")) for p in resolved)
    avg_return = (
        sum(_as_float(p.get("return_pct")) for p in resolved) / len(resolved)
        if resolved else 0.0
    )
    return {
        "total": len(resolved) + open_count,
        "raw_total": len(positions),
        "open": open_count,
        "resolved": len(resolved),
        "raw_resolved": len(raw_resolved),
        "ignored_unpriced": len(raw_resolved) - len(resolved),
        "wins": wins,
        "losses": losses,
        "breakevens": breakevens,
        "win_rate": round(wins / max(non_breakeven, 1) * 100, 1),
        "resolved_win_rate": round(wins / max(len(resolved), 1) * 100, 1),
        "pnl": round(pnl, 4),
        "avg_return_pct": round(avg_return, 2),
    }


def _build_equity_curve(resolved_positions: list[dict]) -> list[dict]:
    ordered = sorted(
        [
            p for p in resolved_positions
            if _parse_dt(p.get("exit_time"))
        ],
        key=lambda p: _parse_dt(p.get("exit_time")) or _now(),
    )
    curve = []
    running_pnl = 0.0
    running_wins = 0
    running_losses = 0
    for idx, pos in enumerate(ordered, start=1):
        running_pnl += _as_float(pos.get("pnl"))
        if pos.get("win"):
            running_wins += 1
        else:
            running_losses += 1
        curve.append({
            "index": idx,
            "timestamp": pos.get("exit_time") or pos.get("opened_at") or "",
            "pnl": round(running_pnl, 4),
            "wins": running_wins,
            "losses": running_losses,
            "win_rate": round(running_wins / max(idx, 1) * 100, 1),
        })
    return curve


def _summary_for_positions(positions: list[dict]) -> dict:
    return _summarize_positions(positions)


def _group_positions(positions: list[dict], key_fn) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for position in positions:
        grouped[key_fn(position)].append(position)
    return grouped


def _rolling_window_positions(resolved_positions: list[dict]) -> list[dict]:
    ordered = sorted(
        [p for p in resolved_positions if _parse_dt(p.get("exit_time"))],
        key=lambda p: _parse_dt(p.get("exit_time")) or _now(),
    )
    return ordered[-ROLLING_WINDOW_RESOLVED:]


def _build_regime_history(resolved_positions: list[dict]) -> list[dict]:
    ordered = sorted(
        [p for p in resolved_positions if _parse_dt(p.get("exit_time"))],
        key=lambda p: _parse_dt(p.get("exit_time")) or _now(),
    )
    if not ordered:
        return []

    segments = []
    current_label = str(ordered[0].get("strategy_family") or ordered[0].get("pulse_profile") or "unknown")
    current_start = 0

    for idx, pos in enumerate(ordered[1:], start=1):
        label = str(pos.get("strategy_family") or pos.get("pulse_profile") or "unknown")
        if label == current_label:
            continue
        subset = ordered[current_start:idx]
        stats = _summarize_positions(subset)
        segments.append({
            "phase": current_label,
            "start_index": current_start + 1,
            "end_index": idx,
            "trades": stats["resolved"],
            "wins": stats["wins"],
            "losses": stats["losses"],
            "win_rate": stats["win_rate"],
            "pnl": stats["pnl"],
            "avg_return_pct": stats["avg_return_pct"],
        })
        current_label = label
        current_start = idx

    subset = ordered[current_start:]
    stats = _summarize_positions(subset)
    segments.append({
        "phase": current_label,
        "start_index": current_start + 1,
        "end_index": len(ordered),
        "trades": stats["resolved"],
        "wins": stats["wins"],
        "losses": stats["losses"],
        "win_rate": stats["win_rate"],
        "pnl": stats["pnl"],
        "avg_return_pct": stats["avg_return_pct"],
    })
    return segments


def build_learning_summary(save: bool = True) -> dict:
    """Build an aggregate learner summary for the dashboard."""
    state = _load_state()
    open_positions = state.get("open_positions", [])
    resolved_positions = state.get("resolved_positions", [])
    trusted_resolved = [p for p in resolved_positions if _pricing_valid(p)]
    all_positions = open_positions + trusted_resolved
    rolling_resolved = _rolling_window_positions(trusted_resolved)
    rolling_by_profile = _group_positions(
        rolling_resolved,
        lambda position: position.get("strategy_family")
        or position.get("pulse_profile")
        or "default",
    )

    by_preset: dict[str, list[dict]] = defaultdict(list)
    by_profile: dict[str, list[dict]] = defaultdict(list)
    by_signal_type: dict[str, list[dict]] = defaultdict(list)
    by_signal_subtype: dict[str, list[dict]] = defaultdict(list)
    for position in all_positions:
        by_preset[position.get("preset_name") or "none"].append(position)
        by_profile[position.get("pulse_profile") or "default"].append(position)
        by_signal_type[position.get("signal_type") or "unknown"].append(position)
        by_signal_subtype[position.get("signal_subtype") or "unknown"].append(position)

    summary = {
        "updated_at": _iso(_now()),
        "totals": _summarize_positions(all_positions),
        "pricing": {
            "trusted_resolved": len(trusted_resolved),
            "ignored_legacy_or_midpoint": len(resolved_positions) - len(trusted_resolved),
            "raw_resolved": len(resolved_positions),
            "open_positions": len(open_positions),
        },
        "by_preset": {k: _summarize_positions(v) for k, v in by_preset.items()},
        "by_pulse_profile": {k: _summarize_positions(v) for k, v in by_profile.items()},
        "by_signal_type": {k: _summarize_positions(v) for k, v in by_signal_type.items()},
        "by_signal_subtype": {k: _summarize_positions(v) for k, v in by_signal_subtype.items()},
        "equity_curve": _build_equity_curve(trusted_resolved),
        "phase_history": _build_regime_history(trusted_resolved),
        "rolling_window": {
            "size": len(rolling_resolved),
            "totals": _summary_for_positions(rolling_resolved),
            "by_pulse_profile": {k: _summarize_positions(v) for k, v in rolling_by_profile.items()},
        },
        "size_math": state.get("size_math", _default_size_math()),
        "policy_math": state.get("policy_math", _default_policy_math()),
        "open_positions": sorted(open_positions, key=lambda p: p.get("resolve_after") or "")[:12],
        "recent_resolved": sorted(
            trusted_resolved,
            key=lambda p: p.get("exit_time") or "",
            reverse=True,
        )[:12],
    }

    if save:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        with open(LEARNING_SUMMARY_FILE, "w") as f:
            json.dump(summary, f, indent=2)
    return summary


def run_learning_cycle(commands: list[dict], dry_run: bool, preset_name: str = "") -> dict:
    """Resolve mature positions, open positions for this cycle, and summarize."""
    resolved = resolve_due_positions()
    opened = record_dry_run_commands(commands, dry_run=dry_run, preset_name=preset_name)
    summary = build_learning_summary(save=True)
    return {
        "opened": opened,
        "resolved": resolved,
        "summary": summary,
    }


def session_learning_stats(start_time: str, preset_name: str = "") -> dict:
    """Return learner stats for positions opened after a session start time."""
    start_dt = _parse_dt(start_time)
    if not start_dt:
        return {
            "total_trades": 0,
            "open": 0,
            "resolved": 0,
            "wins": 0,
            "losses": 0,
            "breakevens": 0,
            "pnl": 0.0,
            "win_rate": 0.0,
        }

    state = _load_state()
    positions = []
    trusted_resolved = [p for p in state.get("resolved_positions", []) if _pricing_valid(p)]
    for position in state.get("open_positions", []) + trusted_resolved:
        opened_at = _parse_dt(position.get("opened_at"))
        if not opened_at or opened_at < start_dt:
            continue
        if preset_name and position.get("preset_name") and position.get("preset_name") != preset_name:
            continue
        positions.append(position)

    stats = _summarize_positions(positions)
    return {
        "total_trades": stats["total"],
        "open": stats["open"],
        "resolved": stats["resolved"],
        "wins": stats["wins"],
        "losses": stats["losses"],
        "breakevens": stats.get("breakevens", 0),
        "pnl": stats["pnl"],
        "win_rate": stats["win_rate"],
        "avg_return_pct": stats["avg_return_pct"],
    }
