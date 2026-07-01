"""
Side-by-side dry-run strategy arena.

Runs every pulse profile against the same live scanner output with isolated
bankroll, open positions, and resolved P&L. This is simulation only: it does
not submit additional execution plans or paper-trader orders.
"""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta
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
    _review_profit_threshold,
    _stop_return_pct,
)


ARENA_STATE_FILE = ROOT / "sessions" / "strategy_arena.json"
ARENA_EVENTS_FILE = ROOT / "sessions" / "strategy_arena_events.jsonl"
ARENA_VERSION = 1
MAX_RESOLVED_PER_RUN = 1500
MIN_ARENA_TRADE_USD = 3.0
MIN_ARENA_HOLD_SECONDS = 3
MAX_ARENA_TRADE_FRACTION = 0.38
MAX_ARENA_YOLO_TRADE_FRACTION = 0.72
MAX_ARENA_LOW_PRICE_TRADE_FRACTION = 0.18
ARENA_REENTRY_COOLDOWN_SECONDS = 180
ARENA_LOSS_REENTRY_COOLDOWN_SECONDS = 360
ARENA_MAX_SPREAD_TRAP_COST_PCT = 1.10
ARENA_MIN_SPREAD_TRAP_NET_COVERAGE = 0.35
ARENA_MIN_STRONG_PRESSURE_SCORE = 1.20
BOOK_PRESSURE_PROBE_PROFILES = {profile.name for profile in PROFILES}
BOOK_PRESSURE_PROBE_MAX_USD = 3.0
MICRO_PROFIT_MIN_USD = 0.003
MICRO_PROFIT_MAX_USD = 0.08
MICRO_PROFIT_FRACTION = 0.00018
TRAILING_PROFIT_RETAIN_FRACTION = 0.55
STALL_LOSS_REVIEW_MIN = 18
STALL_FLAT_REVIEW_MIN = 36
STABILITY_MIN_RESOLVED = 60
STABILITY_ROLLING_WINDOW = 30
ARENA_IDLE_UNFREEZE_CYCLES = 8
ARENA_IDLE_UNFREEZE_FULL_CYCLES = 28
ARENA_HOLD_JITTER_COEFFICIENT = 0.18
ARENA_HOLD_JITTER_MAX_SECONDS = 12
ARENA_MIN_REVIEW_SECONDS = 3
ERA_MEMORY_VERSION = 1
ERA_MEMORY_MAX_SNAPSHOTS = 48
ERA_MEMORY_MIN_RESOLVED = 6
ERA_MEMORY_MIN_SCORE = 0.18
ERA_MEMORY_BLEND_WEIGHT = 0.30
MIN_YOLO_BOTS_PER_EPISODE = 2
MANUAL_YOLO_RISK_TIER = "manual_yolo"
BROKE_FLOOR_USD = float(PULSE_RESET_BANKROLL_FLOOR_USD)
EXECUTABLE_EXIT_SOURCES = {"clob_live_book", "cache_side_quote", "cache_token_quote"}
EXECUTABLE_EXIT_TYPES = {"best_bid", "best_ask"}
DEFAULT_KNOBS = {
    "size_multiplier": 1.0,
    "hold_multiplier": 1.0,
    "take_profit_multiplier": 1.0,
    "stop_loss_multiplier": 1.0,
    "entry_strictness": 1.0,
    "yolo_multiplier": 1.0,
}
KNOB_LIMITS = {
    "size_multiplier": (0.30, 1.45),
    "hold_multiplier": (0.45, 1.80),
    "take_profit_multiplier": (0.55, 2.20),
    "stop_loss_multiplier": (0.45, 1.45),
    "entry_strictness": (0.45, 1.80),
    "yolo_multiplier": (0.35, 3.75),
}
RISK_TIER_CONFIG = {
    "cautious": {"weight": 0.16, "yolo_range": (0.45, 0.85)},
    "balanced": {"weight": 0.34, "yolo_range": (0.85, 1.25)},
    "aggressive": {"weight": 0.32, "yolo_range": (1.25, 2.15)},
    "yolo": {"weight": 0.18, "yolo_range": (2.15, 3.50)},
}
MAX_SHARED_BUCKETS = 250
SHARED_SIZE_MAX_UP = 0.35
SHARED_SIZE_MAX_DOWN = 0.35
SHARED_NEGATIVE_SUPPORT = 3
SHARED_NEGATIVE_SCORE = -0.30
SHARED_SUCCESS_BROADCAST_LIMIT = 3
SHARED_SUCCESS_BROADCAST_MAX_WEIGHT = 0.06
KNOB_VARIANT_VERSION = 2
PROFILE_KNOB_BIASES = {
    "trend_continuation": {
        "size_multiplier": 1.08,
        "hold_multiplier": 1.35,
        "take_profit_multiplier": 1.22,
        "stop_loss_multiplier": 0.98,
        "entry_strictness": 1.05,
    },
    "mean_reversion": {
        "size_multiplier": 0.92,
        "hold_multiplier": 1.10,
        "take_profit_multiplier": 0.95,
        "stop_loss_multiplier": 1.08,
        "entry_strictness": 0.92,
    },
    "pressure_follow_9s": {
        "size_multiplier": 1.15,
        "hold_multiplier": 1.10,
        "take_profit_multiplier": 1.05,
        "stop_loss_multiplier": 0.88,
        "entry_strictness": 0.84,
    },
    "pressure_fade_9s": {
        "size_multiplier": 0.88,
        "hold_multiplier": 0.82,
        "take_profit_multiplier": 0.90,
        "stop_loss_multiplier": 0.92,
        "entry_strictness": 0.78,
    },
    "spread_snap_8s": {
        "size_multiplier": 0.76,
        "hold_multiplier": 0.65,
        "take_profit_multiplier": 0.75,
        "stop_loss_multiplier": 0.72,
        "entry_strictness": 1.20,
    },
    "micro_breakout_8s": {
        "size_multiplier": 1.25,
        "hold_multiplier": 1.00,
        "take_profit_multiplier": 1.35,
        "stop_loss_multiplier": 0.90,
        "entry_strictness": 1.18,
    },
    "snapback_12s": {
        "size_multiplier": 0.98,
        "hold_multiplier": 1.00,
        "take_profit_multiplier": 1.05,
        "stop_loss_multiplier": 1.00,
        "entry_strictness": 1.00,
    },
    "cheap_convex_14s": {
        "size_multiplier": 0.70,
        "hold_multiplier": 1.50,
        "take_profit_multiplier": 1.65,
        "stop_loss_multiplier": 1.15,
        "entry_strictness": 0.74,
    },
    "deep_book_follow_16s": {
        "size_multiplier": 1.32,
        "hold_multiplier": 1.40,
        "take_profit_multiplier": 1.08,
        "stop_loss_multiplier": 1.05,
        "entry_strictness": 1.12,
    },
    "wide_probe_8s": {
        "size_multiplier": 0.64,
        "hold_multiplier": 0.62,
        "take_profit_multiplier": 0.85,
        "stop_loss_multiplier": 0.80,
        "entry_strictness": 0.55,
    },
    "wall_fade_15s": {
        "size_multiplier": 0.95,
        "hold_multiplier": 1.28,
        "take_profit_multiplier": 1.00,
        "stop_loss_multiplier": 1.08,
        "entry_strictness": 1.05,
    },
    "noise_chaser_10s": {
        "size_multiplier": 1.45,
        "hold_multiplier": 0.85,
        "take_profit_multiplier": 0.72,
        "stop_loss_multiplier": 0.70,
        "entry_strictness": 0.45,
    },
    "liquidity_squeeze_11s": {
        "size_multiplier": 1.22,
        "hold_multiplier": 1.10,
        "take_profit_multiplier": 1.30,
        "stop_loss_multiplier": 0.95,
        "entry_strictness": 1.30,
    },
}


def _blank_state(bankroll: Optional[float] = None) -> dict:
    now = _iso(_now())
    return {
        "version": ARENA_VERSION,
        "episode_number": 1,
        "bankroll_start": round(float(bankroll if bankroll is not None else BANKROLL), 4),
        "created_at": now,
        "last_updated": now,
        "cycles": 0,
        "shared_learning": _blank_shared_learning(),
        "era_memory": _blank_era_memory(),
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
    state.setdefault("episode_number", 1)
    state.setdefault("created_at", _iso(_now()))
    state.setdefault("last_updated", state.get("created_at"))
    state.setdefault("cycles", 0)
    _ensure_shared_learning(state)
    _ensure_era_memory(state)
    state.setdefault("runs", {})
    return state


def save_arena_state(state: dict) -> None:
    ARENA_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state["last_updated"] = _iso(_now())
    for run in (state.get("runs") or {}).values():
        run["resolved_positions"] = (run.get("resolved_positions") or [])[-MAX_RESOLVED_PER_RUN:]
    ARENA_STATE_FILE.write_text(json.dumps(state, indent=2))


def reset_arena_state(bankroll: Optional[float] = None, yolo_multiplier: Optional[float] = None) -> dict:
    state = _blank_state(bankroll)
    _ensure_runs(state)
    applied_yolo = _apply_episode_yolo_override(state, yolo_multiplier)
    save_arena_state(state)
    _append_event(
        "arena_reset",
        "arena",
        {
            "bankroll_start": state["bankroll_start"],
            "yolo_multiplier": applied_yolo,
        },
    )
    return build_arena_summary(state)


def start_new_arena_episode(
    bankroll: Optional[float] = None,
    preserve_memory: bool = True,
    yolo_multiplier: Optional[float] = None,
) -> dict:
    """Reset arena bankrolls and curves while optionally keeping learned memory."""
    now = _now()
    previous = load_arena_state()
    _ensure_runs(previous)
    _update_era_memory(previous, now)

    previous_summary = build_arena_summary(previous)
    episode_bankroll = round(float(bankroll if bankroll is not None else BANKROLL), 4)
    state = _blank_state(episode_bankroll)
    state["episode_number"] = int(previous.get("episode_number", 1) or 1) + 1
    state["previous_episode"] = {
        "episode_number": previous.get("episode_number", 1),
        "ended_at": _iso(now),
        "cycles": int(previous.get("cycles", 0) or 0),
        "leader": (previous_summary.get("leader") or {}).get("profile", ""),
        "leader_pnl": (previous_summary.get("leader") or {}).get("pnl", 0.0),
        "resolved": sum(int(row.get("resolved", 0) or 0) for row in previous_summary.get("rows", [])),
    }
    if preserve_memory:
        state["shared_learning"] = _ensure_shared_learning(previous)
        state["era_memory"] = _ensure_era_memory(previous)

    _ensure_runs(state)
    applied_yolo = _apply_episode_yolo_override(state, yolo_multiplier)
    save_arena_state(state)
    _append_event(
        "arena_episode_reset",
        "arena",
        {
            "episode_number": state["episode_number"],
            "bankroll_start": state["bankroll_start"],
            "preserve_memory": preserve_memory,
            "yolo_multiplier": applied_yolo,
            "previous_episode": state["previous_episode"],
        },
    )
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


def _blank_shared_learning() -> dict:
    return {
        "version": 1,
        "samples": 0,
        "wins": 0,
        "losses": 0,
        "pnl": 0.0,
        "broadcasts": 0,
        "by_setup": {},
        "by_market": {},
        "recent_wins": [],
        "last_updated": None,
    }


def _blank_era_memory() -> dict:
    return {
        "version": ERA_MEMORY_VERSION,
        "snapshots": [],
        "best_by_profile": {},
        "best_by_regime": {},
        "last_updated": None,
    }


def _ensure_shared_learning(state: dict) -> dict:
    shared = state.setdefault("shared_learning", _blank_shared_learning())
    shared.setdefault("version", 1)
    shared.setdefault("samples", 0)
    shared.setdefault("wins", 0)
    shared.setdefault("losses", 0)
    shared.setdefault("pnl", 0.0)
    shared.setdefault("broadcasts", 0)
    shared.setdefault("by_setup", {})
    shared.setdefault("by_market", {})
    shared.setdefault("recent_wins", [])
    shared.setdefault("last_updated", None)
    _trim_shared_buckets(shared)
    return shared


def _ensure_era_memory(state: dict) -> dict:
    memory = state.setdefault("era_memory", _blank_era_memory())
    memory.setdefault("version", ERA_MEMORY_VERSION)
    memory.setdefault("snapshots", [])
    memory.setdefault("best_by_profile", {})
    memory.setdefault("best_by_regime", {})
    memory.setdefault("last_updated", None)
    return memory


def _choose_risk_tier() -> str:
    roll = random.random()
    cumulative = 0.0
    for tier, config in RISK_TIER_CONFIG.items():
        cumulative += float(config["weight"])
        if roll <= cumulative:
            return tier
    return "balanced"


def _seed_yolo_multiplier(tier: str) -> float:
    low, high = RISK_TIER_CONFIG.get(tier, RISK_TIER_CONFIG["balanced"])["yolo_range"]
    return round(random.uniform(float(low), float(high)), 4)


def _assign_episode_risk(run: dict, tier: Optional[str] = None) -> None:
    tier_name = tier or _choose_risk_tier()
    knobs = _clamped_knobs(run.get("knobs") or DEFAULT_KNOBS)
    knobs["yolo_multiplier"] = _seed_yolo_multiplier(tier_name)
    run["knobs"] = _clamped_knobs(knobs)
    run["risk_tier"] = tier_name
    run["risk_seeded_at"] = _iso(_now())


def _apply_episode_yolo_override(state: dict, yolo_multiplier: Optional[float]) -> Optional[float]:
    if yolo_multiplier is None:
        return None

    low, high = KNOB_LIMITS["yolo_multiplier"]
    yolo = round(_clamp(_as_float(yolo_multiplier, 1.0), low, high), 4)
    episode = int(state.get("episode_number", 1) or 1)
    applied_at = _iso(_now())
    override = {
        "value": yolo,
        "risk_tier": MANUAL_YOLO_RISK_TIER,
        "episode_number": episode,
        "applied_at": applied_at,
    }
    for run in (state.get("runs") or {}).values():
        if run.get("status") == "retired":
            continue
        knobs = _clamped_knobs(run.get("knobs") or DEFAULT_KNOBS)
        knobs["yolo_multiplier"] = yolo
        run["knobs"] = _clamped_knobs(knobs)
        run["risk_tier"] = MANUAL_YOLO_RISK_TIER
        run["risk_seeded_at"] = applied_at
        run["manual_yolo_override"] = dict(override)

    state["episode_yolo_override"] = override
    state["risk_mix_seeded_episode"] = episode
    return yolo


def _ensure_episode_risk_mix(state: dict) -> None:
    episode = int(state.get("episode_number", 1) or 1)
    runs = [
        run for run in (state.get("runs") or {}).values()
        if run.get("status") != "retired"
    ]
    if not runs:
        return

    already_seeded = state.get("risk_mix_seeded_episode") == episode
    missing_seed = [run for run in runs if not run.get("risk_tier")]
    if already_seeded and not missing_seed:
        return

    for run in missing_seed:
        _assign_episode_risk(run)

    yolo_runs = [
        run for run in runs
        if run.get("risk_tier") == "yolo"
        or _as_float((run.get("knobs") or {}).get("yolo_multiplier"), 1.0) >= 2.15
    ]
    needed = max(0, min(MIN_YOLO_BOTS_PER_EPISODE, len(runs)) - len(yolo_runs))
    if needed:
        candidates = [run for run in runs if run not in yolo_runs]
        random.shuffle(candidates)
        for run in candidates[:needed]:
            _assign_episode_risk(run, "yolo")

    state["risk_mix_seeded_episode"] = episode


def _run_era_snapshot(run: dict, now: datetime) -> Optional[dict]:
    trusted = _trusted_resolved(run)
    resolved = len(trusted)
    if resolved < ERA_MEMORY_MIN_RESOLVED:
        return None

    pnl = _resolved_pnl(run)
    rolling = trusted[-STABILITY_ROLLING_WINDOW:]
    rolling_pnl = round(sum(_as_float(p.get("pnl"), 0.0) for p in rolling), 4)
    wins = sum(1 for p in trusted if _as_float(p.get("pnl"), 0.0) > 0)
    losses = sum(1 for p in trusted if _as_float(p.get("pnl"), 0.0) < 0)
    breakevens = sum(1 for p in trusted if _as_float(p.get("pnl"), 0.0) == 0.0)
    nonflat = max(resolved - breakevens, 1)
    win_rate = round(wins / nonflat * 100, 1) if resolved else 0.0
    regime = str((run.get("profile") or {}).get("regime") or "")
    profile_name = str(run.get("profile_name") or (run.get("profile") or {}).get("name") or "")
    knobs = dict(_ensure_knobs(run))
    score = round(
        pnl
        + (rolling_pnl * 1.35)
        + (resolved * 0.025)
        + (win_rate * 0.02)
        - (losses * 0.015),
        4,
    )
    if score < ERA_MEMORY_MIN_SCORE and rolling_pnl <= 0 and pnl <= 0:
        return None
    return {
        "snapshot_id": f"{profile_name}|{int(now.timestamp())}",
        "timestamp": _iso(now),
        "profile_name": profile_name,
        "regime": regime,
        "status": _status_for_run(run),
        "resolved": resolved,
        "wins": wins,
        "losses": losses,
        "breakevens": breakevens,
        "win_rate": win_rate,
        "pnl": round(pnl, 4),
        "rolling_pnl": rolling_pnl,
        "bankroll_current": round(_as_float(run.get("bankroll_current"), float(BANKROLL)), 4),
        "knobs": knobs,
        "score": score,
    }


def _store_era_snapshot(memory: dict, snapshot: dict) -> None:
    snapshots = memory.setdefault("snapshots", [])
    snapshot_id = snapshot.get("snapshot_id", "")
    if snapshot_id:
        snapshots[:] = [item for item in snapshots if item.get("snapshot_id") != snapshot_id]
    snapshots.append(snapshot)
    snapshots.sort(key=lambda item: (item.get("score", 0.0), item.get("resolved", 0), item.get("rolling_pnl", 0.0), item.get("pnl", 0.0)), reverse=True)
    del snapshots[ERA_MEMORY_MAX_SNAPSHOTS:]

    profile_key = snapshot.get("profile_name", "")
    regime_key = snapshot.get("regime", "")
    current_profile = memory.get("best_by_profile", {}).get(profile_key)
    if not current_profile or snapshot.get("score", 0.0) >= current_profile.get("score", 0.0):
        memory.setdefault("best_by_profile", {})[profile_key] = snapshot
    current_regime = memory.get("best_by_regime", {}).get(regime_key)
    if not current_regime or snapshot.get("score", 0.0) >= current_regime.get("score", 0.0):
        memory.setdefault("best_by_regime", {})[regime_key] = snapshot


def _apply_era_memory_bias(state: dict, run: dict, profile: PulseProfile) -> None:
    memory = _ensure_era_memory(state)
    if run.get("knob_history") or run.get("last_era_memory_applied"):
        return

    snapshot = memory.get("best_by_profile", {}).get(profile.name) or memory.get("best_by_regime", {}).get(profile.regime)
    if not snapshot:
        return

    current = _ensure_knobs(run)
    snapshot_knobs = snapshot.get("knobs") or {}
    blended = {
        name: (
            _as_float(current.get(name), default) * (1.0 - ERA_MEMORY_BLEND_WEIGHT)
            + _as_float(snapshot_knobs.get(name), current.get(name, default)) * ERA_MEMORY_BLEND_WEIGHT
        )
        for name, default in DEFAULT_KNOBS.items()
    }
    run["knobs"] = _clamped_knobs(blended)
    run["last_era_memory_applied"] = {
        "timestamp": _iso(_now()),
        "snapshot_id": snapshot.get("snapshot_id", ""),
        "profile_name": snapshot.get("profile_name", ""),
        "regime": snapshot.get("regime", ""),
        "score": snapshot.get("score", 0.0),
    }


def _update_era_memory(state: dict, now: datetime) -> int:
    memory = _ensure_era_memory(state)
    updates = 0
    for run in (state.get("runs") or {}).values():
        snapshot = _run_era_snapshot(run, now)
        if not snapshot:
            continue
        profile_name = snapshot.get("profile_name", "")
        regime = snapshot.get("regime", "")
        current_profile = memory.get("best_by_profile", {}).get(profile_name)
        current_regime = memory.get("best_by_regime", {}).get(regime)
        is_better = (
            not current_profile or snapshot["score"] >= current_profile.get("score", float("-inf"))
            or not current_regime or snapshot["score"] >= current_regime.get("score", float("-inf"))
        )
        if is_better:
            _store_era_snapshot(memory, snapshot)
            updates += 1

    if updates:
        memory["last_updated"] = _iso(now)
    return updates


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


def _merged_tradeable_signals(signals: dict) -> list[dict]:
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
            merged.append(normalized)
    return merged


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


def _apply_shared_learning_to_trade(trade: dict, shared: dict) -> Optional[dict]:
    prior = _shared_trade_prior(shared, trade)
    if prior["support"] >= SHARED_NEGATIVE_SUPPORT and prior["score"] <= SHARED_NEGATIVE_SCORE:
        return None
    price = _as_float(trade.get("price"), 0.0)
    amount = _as_float(trade.get("amount_usd"), 0.0)
    if price > 0 and amount > 0:
        factor = _clamp(
            1.0 + prior["score"] * 0.30,
            1.0 - SHARED_SIZE_MAX_DOWN,
            1.0 + SHARED_SIZE_MAX_UP,
        )
        amount = round(amount * factor, 2)
        trade = {**trade}
        trade["amount_usd"] = amount
        trade["recommended_amount_usd"] = amount
        trade["shares"] = round(amount / price, 6)
    else:
        trade = {**trade}

    metadata = dict(trade.get("metadata") or {})
    metadata["shared_learning"] = prior
    metadata["shared_size_factor"] = round(_as_float(trade.get("amount_usd"), 0.0) / max(_as_float(metadata.get("recommended_amount_usd"), _as_float(trade.get("amount_usd"), 0.0)), 1e-9), 4)
    trade["metadata"] = metadata
    trade["shared_learning_score"] = prior["score"]
    trade["shared_learning_support"] = prior["support"]
    return trade


def _update_shared_bucket(bucket: dict, position: dict, now: datetime) -> None:
    pnl = _as_float(position.get("pnl"), 0.0)
    bucket["samples"] = int(bucket.get("samples", 0) or 0) + 1
    bucket["wins"] = int(bucket.get("wins", 0) or 0) + (1 if pnl > 0 else 0)
    bucket["losses"] = int(bucket.get("losses", 0) or 0) + (1 if pnl < 0 else 0)
    bucket["pnl"] = round(_as_float(bucket.get("pnl"), 0.0) + pnl, 4)
    bucket["avg_pnl"] = round(bucket["pnl"] / max(int(bucket.get("samples", 0) or 0), 1), 4)
    bucket["last_updated"] = _iso(now)
    bucket["last_profile"] = position.get("arena_profile") or position.get("pulse_profile") or ""
    bucket["last_market_slug"] = position.get("market_slug", "")
    bucket["last_outcome"] = position.get("side_outcome") or position.get("outcome") or ""


def _trim_shared_buckets(shared: dict) -> None:
    for name in ("by_setup", "by_market"):
        buckets = shared.get(name) or {}
        if len(buckets) <= MAX_SHARED_BUCKETS:
            continue
        ranked = sorted(
            buckets.items(),
            key=lambda item: (int(item[1].get("samples", 0) or 0), abs(_as_float(item[1].get("pnl"), 0.0))),
            reverse=True,
        )
        shared[name] = dict(ranked[:MAX_SHARED_BUCKETS])


def _update_shared_learning(state: dict, resolved_positions: list[dict], now: datetime) -> dict:
    valid = [p for p in resolved_positions if p.get("pricing_valid") is True or _pricing_valid(p)]
    shared = _ensure_shared_learning(state)
    if not valid:
        return shared

    for position in valid:
        pnl = _as_float(position.get("pnl"), 0.0)
        shared["samples"] = int(shared.get("samples", 0) or 0) + 1
        shared["wins"] = int(shared.get("wins", 0) or 0) + (1 if pnl > 0 else 0)
        shared["losses"] = int(shared.get("losses", 0) or 0) + (1 if pnl < 0 else 0)
        shared["pnl"] = round(_as_float(shared.get("pnl"), 0.0) + pnl, 4)

        setup_key = _setup_key(position)
        market_key = _market_key(position)
        _update_shared_bucket(shared["by_setup"].setdefault(setup_key, {}), position, now)
        _update_shared_bucket(shared["by_market"].setdefault(market_key, {}), position, now)

        if pnl > 0:
            wins = shared.setdefault("recent_wins", [])
            wins.append({
                "timestamp": _iso(now),
                "profile": position.get("arena_profile") or position.get("pulse_profile") or "",
                "market_slug": position.get("market_slug", ""),
                "outcome": position.get("side_outcome") or position.get("outcome") or "",
                "pnl": round(pnl, 4),
                "return_pct": position.get("return_pct"),
                "setup_key": setup_key,
            })
            shared["recent_wins"] = wins[-20:]

    shared["last_updated"] = _iso(now)
    _trim_shared_buckets(shared)
    return shared


def _broadcast_success_knobs(state: dict, resolved_positions: list[dict], now: datetime) -> int:
    winners = sorted(
        [p for p in resolved_positions if _as_float(p.get("pnl"), 0.0) > 0 and (p.get("pricing_valid") is True or _pricing_valid(p))],
        key=lambda p: _as_float(p.get("pnl"), 0.0),
        reverse=True,
    )[:SHARED_SUCCESS_BROADCAST_LIMIT]
    if not winners:
        return 0

    updates = 0
    for winner in winners:
        winner_knobs = ((winner.get("metadata") or {}).get("arena_knobs") or {})
        if not winner_knobs:
            continue
        source_profile = winner.get("arena_profile") or winner.get("pulse_profile") or ""
        weight = min(
            SHARED_SUCCESS_BROADCAST_MAX_WEIGHT,
            max(0.015, _as_float(winner.get("pnl"), 0.0) / max(_as_float(winner.get("bankroll_start"), float(BANKROLL)), 1.0)),
        )
        for profile_name, run in (state.get("runs") or {}).items():
            if profile_name == source_profile:
                continue
            current = _ensure_knobs(run)
            blended = {
                name: (_as_float(current.get(name), default) * (1.0 - weight)) + (_as_float(winner_knobs.get(name), default) * weight)
                for name, default in DEFAULT_KNOBS.items()
            }
            run["knobs"] = _clamped_knobs(blended)
            run["shared_knob_updates"] = int(run.get("shared_knob_updates", 0) or 0) + 1
            run["last_shared_knob_update"] = {
                "timestamp": _iso(now),
                "source_profile": source_profile,
                "weight": round(weight, 4),
                "pnl": round(_as_float(winner.get("pnl"), 0.0), 4),
                "market_slug": winner.get("market_slug", ""),
            }
            updates += 1

    if updates:
        shared = _ensure_shared_learning(state)
        shared["broadcasts"] = int(shared.get("broadcasts", 0) or 0) + updates
        _append_event("shared_success_broadcast", "arena", {"updates": updates, "winners": len(winners)})
    return updates


def _new_run(profile: PulseProfile, bankroll_start: float) -> dict:
    run = {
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
        "last_opened_count": 0,
        "last_skipped_count": 0,
        "last_budget_skipped": 0,
        "last_budget_spend": 0.0,
        "last_cash_budget": round(float(bankroll_start), 4),
        "last_skip_reason": "",
        "shared_knob_updates": 0,
        "last_shared_knob_update": {},
        "knob_variant_version": KNOB_VARIANT_VERSION,
        "knobs": _profile_knob_bias(profile.name),
        "knob_history": [],
    }
    _assign_episode_risk(run)
    return run


def _ensure_runs(state: dict) -> None:
    bankroll_start = float(state.get("bankroll_start", float(BANKROLL)))
    runs = state.setdefault("runs", {})
    profile_names = {p.name for p in PROFILES}
    for profile in PROFILES:
        run = runs.get(profile.name)
        if not run:
            run = _new_run(profile, bankroll_start)
            runs[profile.name] = run
            _apply_era_memory_bias(state, run, profile)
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
        run.setdefault("last_opened_count", 0)
        run.setdefault("last_skipped_count", 0)
        run.setdefault("last_budget_skipped", 0)
        run.setdefault("last_budget_spend", 0.0)
        run.setdefault("last_cash_budget", 0.0)
        run.setdefault("last_skip_reason", "")
        run.setdefault("shared_knob_updates", 0)
        run.setdefault("last_shared_knob_update", {})
        _ensure_knobs(run)
        _ensure_profile_variant(run, profile)
        _apply_era_memory_bias(state, run, profile)

    _ensure_episode_risk_mix(state)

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


def _micro_profit_usd(position: dict) -> float:
    amount = _as_float(position.get("amount_usd"), 0.0)
    return round(max(MICRO_PROFIT_MIN_USD, min(MICRO_PROFIT_MAX_USD, amount * MICRO_PROFIT_FRACTION)), 4)


def _track_unrealized(position: dict, pnl: float, return_pct: float, stop_return_pct: float, now: datetime) -> None:
    best_pnl = _as_float(position.get("best_unrealized_pnl"), pnl)
    best_return = _as_float(position.get("best_return_pct"), return_pct)
    if pnl >= best_pnl:
        position["best_unrealized_pnl"] = round(pnl, 4)
        position["best_return_pct"] = round(return_pct, 4)
        position["best_unrealized_at"] = _iso(now)
    else:
        position["best_unrealized_pnl"] = round(best_pnl, 4)
        position["best_return_pct"] = round(best_return, 4)
    if pnl > 0:
        position["positive_review_count"] = int(position.get("positive_review_count", 0) or 0) + 1
        position["last_profitable_at"] = _iso(now)
    else:
        position["positive_review_count"] = 0
    position["last_unrealized_pnl"] = round(pnl, 4)
    position["last_return_pct"] = round(return_pct, 2)
    position["last_stop_return_pct"] = round(stop_return_pct, 2)
    position["last_review_at"] = _iso(now)


def _profit_exit_reason(position: dict, pnl: float, return_pct: float, due: bool) -> str:
    floor = _micro_profit_usd(position)
    if pnl >= floor and return_pct > 0:
        return "micro_take_profit"
    best_pnl = _as_float(position.get("best_unrealized_pnl"), 0.0)
    if due and best_pnl >= floor and pnl > 0 and pnl <= best_pnl * TRAILING_PROFIT_RETAIN_FRACTION:
        return "trailing_profit_lock"
    return ""


def _position_risk_context(position: dict) -> tuple[str, float, float]:
    metadata = position.get("metadata") or {}
    tier = str(position.get("risk_tier") or metadata.get("risk_tier") or "balanced").lower()
    yolo = _clamp(_as_float(position.get("yolo_multiplier", metadata.get("yolo_multiplier", 1.0)), 1.0), 0.35, 3.75)
    tier_multiplier = {
        "cautious": 0.70,
        "balanced": 1.00,
        "aggressive": 1.45,
        "yolo": 2.20,
    }.get(tier, 1.0)
    patience = _clamp((yolo ** 0.75) * tier_multiplier, 0.45, 4.75)
    return tier, yolo, patience


def _bot_exit_policy(
    position: dict,
    *,
    return_pct: float,
    stop_return_pct: float,
    take_profit_pct: float,
    stop_loss_pct: float,
    due: bool,
) -> str:
    if not due:
        return ""

    tier, yolo, patience = _position_risk_context(position)
    review_count = int(position.get("review_count", 0) or 0)
    loss_cut_pct = max(
        0.06,
        min(0.85, (stop_loss_pct if stop_loss_pct > 0 else 0.16) * (0.80 + patience * 0.26)),
    )
    flat_band_pct = max(
        0.015,
        min(0.11, (take_profit_pct if take_profit_pct > 0 else 0.12) * (0.16 + min(patience, 3.0) * 0.045)),
    )
    loss_reviews = max(1, int(round(3 + patience * 4.5)))
    flat_reviews = max(loss_reviews + 2, int(round(10 + patience * 7.0)))

    policy = {
        "risk_tier": tier,
        "yolo_multiplier": round(yolo, 4),
        "patience": round(patience, 4),
        "loss_cut_pct": round(loss_cut_pct, 4),
        "flat_band_pct": round(flat_band_pct, 4),
        "loss_reviews": loss_reviews,
        "flat_reviews": flat_reviews,
        "review_count": review_count,
        "raw_return_pct": round(return_pct, 4),
        "spread_adjusted_return_pct": round(stop_return_pct, 4),
    }
    position["last_exit_policy"] = policy

    if stop_return_pct <= -loss_cut_pct and review_count >= loss_reviews:
        return "policy_cut_loss"
    best_pnl = _as_float(position.get("best_unrealized_pnl"), 0.0)
    if return_pct < 0 and best_pnl <= 0 and review_count >= loss_reviews:
        return "capital_recycle_exit"
    if return_pct == 0 and best_pnl <= 0 and review_count >= flat_reviews:
        return "stale_no_edge_exit"
    return ""


def _profit_exit_hit(exit_reason: str) -> bool:
    return str(exit_reason or "") in {"take_profit", "micro_take_profit", "trailing_profit_lock", "review_profit"}


def _randomized_review_seconds(position: dict) -> tuple[int, int, int, int]:
    base = int(_as_float(position.get("planned_hold_seconds", position.get("hold_seconds")), MIN_ARENA_HOLD_SECONDS))
    base = max(ARENA_MIN_REVIEW_SECONDS, base)
    window = max(1, min(ARENA_HOLD_JITTER_MAX_SECONDS, int(round(base * ARENA_HOLD_JITTER_COEFFICIENT))))
    jitter = random.randint(-window, window)
    review_seconds = max(ARENA_MIN_REVIEW_SECONDS, base + jitter)
    return review_seconds, jitter, window, base


def _schedule_next_review(position: dict, now: datetime, reason: str) -> None:
    review_seconds, jitter, window, base = _randomized_review_seconds(position)
    position["review_after"] = _iso(now + timedelta(seconds=review_seconds))
    position["last_review_schedule"] = {
        "reason": reason,
        "base_seconds": base,
        "jitter_seconds": jitter,
        "jitter_window_seconds": window,
        "review_seconds": review_seconds,
        "scheduled_at": _iso(now),
    }


def _remove_fixed_hold_clock(position: dict, now: datetime, reason: str = "arena_open") -> None:
    base_hold = int(_as_float(position.get("planned_hold_seconds", position.get("hold_seconds")), MIN_ARENA_HOLD_SECONDS))
    max_hold = position.get("planned_max_hold_seconds", position.get("max_hold_seconds"))
    position["planned_hold_seconds"] = max(ARENA_MIN_REVIEW_SECONDS, base_hold)
    if max_hold is not None:
        position["planned_max_hold_seconds"] = int(_as_float(max_hold, position["planned_hold_seconds"]))
    position.pop("hold_seconds", None)
    position.pop("max_hold_seconds", None)
    position.pop("resolve_after", None)
    position.pop("max_resolve_after", None)
    position["timing_model"] = "price_action_review"
    position["fixed_hold_clock_removed"] = True
    _schedule_next_review(position, now, reason)


def _clamped_knobs(values: dict) -> dict:
    knobs = {}
    for name, default in DEFAULT_KNOBS.items():
        low, high = KNOB_LIMITS[name]
        knobs[name] = round(_clamp(_as_float(values.get(name), default), low, high), 4)
    return knobs


def _profile_knob_bias(profile_name: str) -> dict:
    return _clamped_knobs(PROFILE_KNOB_BIASES.get(profile_name, DEFAULT_KNOBS))


def _ensure_knobs(run: dict) -> dict:
    knobs = _clamped_knobs(run.get("knobs") or DEFAULT_KNOBS)
    run["knobs"] = knobs
    run.setdefault("knob_history", [])
    return knobs


def _ensure_profile_variant(run: dict, profile: PulseProfile) -> None:
    if int(run.get("knob_variant_version", 0) or 0) >= KNOB_VARIANT_VERSION:
        return

    current = _ensure_knobs(run)
    bias = _profile_knob_bias(profile.name)
    migrated = {}
    for name, default in DEFAULT_KNOBS.items():
        existing = _as_float(current.get(name), default)
        target = _as_float(bias.get(name), default)
        migrated[name] = (existing * 0.62) + (target * 0.38)

    run["knobs"] = _clamped_knobs(migrated)
    run["knob_variant_version"] = KNOB_VARIANT_VERSION
    run["last_knob_migration_at"] = _iso(_now())
    _append_event("knob_variant_migration", profile.name, {"knobs": dict(run["knobs"])})


def _apply_idle_unfreeze(run: dict, now: datetime) -> None:
    """Prevent losing profiles from learning permanent inactivity as their only policy."""
    if run.get("status") in {"broke", "retired"} or run.get("open_positions"):
        return
    idle_cycles = int(run.get("idle_cycles", 0) or 0)
    if idle_cycles < ARENA_IDLE_UNFREEZE_CYCLES:
        return

    intensity = _clamp(
        (idle_cycles - ARENA_IDLE_UNFREEZE_CYCLES + 1)
        / max(ARENA_IDLE_UNFREEZE_FULL_CYCLES - ARENA_IDLE_UNFREEZE_CYCLES + 1, 1),
        0.0,
        1.0,
    )
    knobs = _ensure_knobs(run)
    before = dict(knobs)
    yolo_floor = 0.85 + (1.95 * intensity)
    strictness_ceiling = 1.35 - (0.48 * intensity)
    size_floor = 0.45 + (0.30 * intensity)

    knobs["yolo_multiplier"] = max(_as_float(knobs.get("yolo_multiplier"), 1.0), yolo_floor)
    knobs["entry_strictness"] = min(_as_float(knobs.get("entry_strictness"), 1.0), strictness_ceiling)
    knobs["size_multiplier"] = max(_as_float(knobs.get("size_multiplier"), 1.0), size_floor)
    run["knobs"] = _clamped_knobs(knobs)

    if run["knobs"] != before:
        run["last_idle_unfreeze"] = {
            "timestamp": _iso(now),
            "idle_cycles": idle_cycles,
            "intensity": round(intensity, 4),
            "before": before,
            "after": dict(run["knobs"]),
        }
        if idle_cycles in {ARENA_IDLE_UNFREEZE_CYCLES, ARENA_IDLE_UNFREEZE_FULL_CYCLES} or idle_cycles % 10 == 0:
            _append_event("idle_unfreeze", str(run.get("profile_name") or ""), run["last_idle_unfreeze"])


def _tuned_profile(profile: PulseProfile, run: dict) -> dict:
    knobs = _ensure_knobs(run)
    tuned = profile.to_dict()
    yolo = _as_float(knobs.get("yolo_multiplier"), 1.0)
    yolo_gate = _clamp(yolo ** 0.62, 0.55, 3.05)
    strictness = knobs["entry_strictness"] / yolo_gate
    risk_expand = max(0.0, yolo - 1.0)
    risk_shrink = max(0.0, 1.0 - yolo)
    hold_risk = 1.0 - min(0.34, risk_expand * 0.09) + min(0.18, risk_shrink * 0.08)
    profit_risk = 1.0 + min(0.70, risk_expand * 0.20)
    loss_risk = 1.0 + min(0.80, risk_expand * 0.22)
    budget_slots = _clamp(yolo ** 1.18, 0.75, 5.25)
    depth_relax = _clamp(yolo ** 0.92, 1.0, 4.20)

    tuned["hold_seconds"] = max(MIN_ARENA_HOLD_SECONDS, int(round(profile.hold_seconds * knobs["hold_multiplier"] * hold_risk)))
    tuned["take_profit_pct"] = round(profile.take_profit_pct * knobs["take_profit_multiplier"] * profit_risk, 4)
    tuned["stop_loss_pct"] = round(profile.stop_loss_pct * knobs["stop_loss_multiplier"] * loss_risk, 4)
    tuned["min_edge_per_min"] = round(profile.min_edge_per_min * strictness, 4)
    tuned["min_equilibrium_score"] = round(profile.min_equilibrium_score * strictness, 4)
    tuned["min_move_pct"] = round(profile.min_move_pct * strictness, 4)
    tuned["min_pressure_alignment"] = round(profile.min_pressure_alignment / yolo_gate, 4)
    tuned["min_volume"] = round(profile.min_volume / depth_relax, 4)
    tuned["min_liquidity"] = round(profile.min_liquidity / depth_relax, 4)
    tuned["max_spread"] = round(max(0.004, profile.max_spread / max(strictness, 0.1)), 4)
    tuned["max_trades"] = max(1, int(round(profile.max_trades * max(1.0, budget_slots))))
    if yolo >= 2.5:
        aggression = _clamp((yolo - 2.5) / 1.25, 0.0, 1.0)
        bankroll_slots = max(1, int(_as_float(run.get("bankroll_start"), float(BANKROLL)) // MIN_ARENA_TRADE_USD))
        yolo_slot_floor = max(
            tuned["max_trades"],
            int(round(bankroll_slots * (0.62 + aggression * 0.28))),
        )
        tuned["allow_book_pressure_probe"] = True
        tuned["manual_yolo_mode"] = True
        tuned["hold_seconds"] = max(MIN_ARENA_HOLD_SECONDS, int(round(tuned["hold_seconds"] * (0.82 - aggression * 0.14))))
        tuned["min_edge_per_min"] = round(max(0.0, tuned["min_edge_per_min"] * (0.62 - aggression * 0.22)), 4)
        tuned["min_equilibrium_score"] = round(max(0.0, tuned["min_equilibrium_score"] * (0.58 - aggression * 0.18)), 4)
        tuned["min_move_pct"] = round(max(0.0, tuned["min_move_pct"] * (0.58 - aggression * 0.18)), 4)
        tuned["min_pressure_alignment"] = round(tuned["min_pressure_alignment"] * (0.62 - aggression * 0.20), 4)
        tuned["min_volume"] = round(max(0.0, tuned["min_volume"] * (0.52 - aggression * 0.18)), 4)
        tuned["min_liquidity"] = round(max(0.0, tuned["min_liquidity"] * (0.52 - aggression * 0.18)), 4)
        tuned["max_spread"] = round(max(tuned["max_spread"], min(0.12, profile.max_spread * (2.25 + aggression * 1.75))), 4)
        tuned["max_trades"] = max(
            tuned["max_trades"],
            int(round(max(2, profile.max_trades) * (2.0 + aggression * 2.0))),
            yolo_slot_floor,
        )
    tuned["yolo_multiplier"] = round(yolo, 4)
    tuned["risk_tier"] = run.get("risk_tier", "")
    return tuned


def _apply_knobs_to_trade(trade: dict, run: dict) -> dict:
    knobs = _ensure_knobs(run)
    tuned = {**trade}
    metadata = dict(tuned.get("metadata") or {})
    price = _as_float(tuned.get("price"), 0.0)
    yolo = _as_float(knobs.get("yolo_multiplier"), 1.0)
    amount = _as_float(tuned.get("amount_usd"), 0.0) * knobs["size_multiplier"] * yolo
    if price > 0 and amount > 0:
        tuned["amount_usd"] = round(amount, 2)
        tuned["recommended_amount_usd"] = round(amount, 2)
        tuned["shares"] = round(amount / price, 6)
    metadata["arena_knobs"] = dict(knobs)
    metadata["risk_tier"] = run.get("risk_tier", "")
    metadata["yolo_multiplier"] = round(yolo, 4)
    tuned["metadata"] = metadata
    return tuned


def _cap_arena_trade_risk(trade: dict, run: dict, bankroll_current: float) -> Optional[dict]:
    """Keep yolo experiments aggressive without letting one bad fill erase a bot."""
    price = _as_float(trade.get("price"), 0.0)
    amount = _as_float(trade.get("amount_usd"), 0.0)
    if price <= 0 or amount <= 0 or bankroll_current <= 0:
        return None

    yolo = _as_float((run.get("knobs") or {}).get("yolo_multiplier"), 1.0)
    max_fraction = MAX_ARENA_YOLO_TRADE_FRACTION if yolo >= 2.5 else MAX_ARENA_TRADE_FRACTION
    if price < 0.05:
        max_fraction = min(max_fraction, MAX_ARENA_LOW_PRICE_TRADE_FRACTION)
    cap = max(MIN_ARENA_TRADE_USD, bankroll_current * max_fraction)
    if amount <= cap:
        return trade

    capped = {**trade}
    metadata = dict(capped.get("metadata") or {})
    capped["amount_usd"] = round(cap, 2)
    capped["recommended_amount_usd"] = round(cap, 2)
    capped["shares"] = round(cap / price, 6)
    metadata["arena_risk_capped"] = True
    metadata["arena_risk_cap_usd"] = round(cap, 2)
    metadata["arena_pre_cap_amount_usd"] = round(amount, 2)
    capped["metadata"] = metadata
    return capped if capped["shares"] >= 1 else None


def _update_run_knobs(run: dict, resolved_now: list[dict], now: datetime) -> None:
    if not resolved_now:
        return

    knobs = _ensure_knobs(run)
    profile = run.get("profile") or {}
    profile_name = str(run.get("profile_name") or profile.get("name") or "")
    regime = str(profile.get("regime") or "")
    bias = _profile_knob_bias(profile_name)
    pnl = sum(_as_float(p.get("pnl"), 0.0) for p in resolved_now)
    wins = sum(1 for p in resolved_now if _as_float(p.get("pnl"), 0.0) > 0)
    losses = sum(1 for p in resolved_now if _as_float(p.get("pnl"), 0.0) < 0)
    stop_hits = sum(
        1 for p in resolved_now
        if str(p.get("exit_reason") or "") in {"stop_loss", "policy_cut_loss", "policy_bleed_exit", "capital_recycle_exit", "stale_no_edge_exit"}
    )
    tp_hits = sum(1 for p in resolved_now if _profit_exit_hit(str(p.get("exit_reason") or "")))
    avg_return = sum(_as_float(p.get("return_pct"), 0.0) for p in resolved_now) / max(len(resolved_now), 1)
    stop_share = stop_hits / max(len(resolved_now), 1)
    win_rate = wins / max(wins + losses, 1)

    if pnl > 0:
        knobs["size_multiplier"] *= 1.05 + min(0.06, avg_return / 100.0) + ((bias["size_multiplier"] - 1.0) * 0.025)
        knobs["take_profit_multiplier"] *= 1.03 + (0.03 if tp_hits else 0.0)
        knobs["entry_strictness"] *= 0.96 if win_rate >= 0.50 else 0.99
        knobs["hold_multiplier"] *= 0.96 if tp_hits else (1.03 if regime == "fade" else 1.01)
        knobs["stop_loss_multiplier"] *= 0.98 if stop_share < 0.34 else 1.01
        knobs["yolo_multiplier"] *= 1.04 + min(0.10, max(avg_return, 0.0) / 80.0)
    elif pnl == 0:
        flat_pressure = min(0.08, 0.015 * max(len(resolved_now), 1))
        knobs["size_multiplier"] *= 1.01 + flat_pressure
        knobs["entry_strictness"] *= 0.985
        knobs["hold_multiplier"] *= 1.015
        knobs["take_profit_multiplier"] *= 1.015 + flat_pressure
        knobs["yolo_multiplier"] *= 1.02 + flat_pressure
    else:
        loss_pressure = min(0.18, abs(pnl) / max(_as_float(run.get("bankroll_current"), float(BANKROLL)), 1.0))
        knobs["size_multiplier"] *= 0.92 - loss_pressure
        knobs["entry_strictness"] *= (1.05 + loss_pressure) if regime == "momentum" else (1.01 + (loss_pressure * 0.5))
        knobs["stop_loss_multiplier"] *= 0.98 if stop_hits and regime == "momentum" else 1.03
        knobs["take_profit_multiplier"] *= 1.02 if regime == "fade" and stop_hits else 0.99
        knobs["hold_multiplier"] *= 0.88 if stop_hits and regime == "momentum" else (1.05 if stop_hits and regime == "fade" else 0.99)
        knobs["yolo_multiplier"] *= max(0.72, 0.90 - loss_pressure)

    if wins and not losses:
        knobs["entry_strictness"] *= 0.98
        knobs["yolo_multiplier"] *= 1.03
    if losses and not wins:
        knobs["entry_strictness"] *= 1.02
        knobs["yolo_multiplier"] *= 0.97

    for name, default in DEFAULT_KNOBS.items():
        knobs[name] = (_as_float(knobs.get(name), default) * 0.96) + (_as_float(bias.get(name), default) * 0.04)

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
    held_reviews = 0

    for position in run.get("open_positions", []) or []:
        if (
            position.get("resolve_after")
            or position.get("max_resolve_after")
            or position.get("hold_seconds")
            or position.get("max_hold_seconds")
        ):
            _remove_fixed_hold_clock(position, now, "migrate_fixed_hold_clock")
        review_at = _parse_dt(position.get("review_after"))
        due = bool(review_at and review_at <= now)
        exit_quote = _exit_quote(position, cache, quote_cache)

        if not _quote_is_executable(exit_quote):
            if due:
                position["last_resolution_error"] = "executable bid/ask review not available"
                unresolved_due += 1
                _schedule_next_review(position, now, "missing_exit_quote")
            still_open.append(position)
            continue

        exit_price = float(exit_quote["price"])
        entry_price = _as_float(position.get("entry_price"), 0.0)
        shares = _as_float(position.get("shares"), 0.0)
        side = str(position.get("action") or "buy").lower()
        direction = 1 if side == "buy" else -1
        pnl = (exit_price - entry_price) * shares * direction
        return_pct = ((exit_price - entry_price) / entry_price * 100 * direction) if entry_price > 0 else 0.0
        stop_return_pct, entry_exit_baseline = _stop_return_pct(position, exit_price, entry_price, direction)
        take_profit_pct = _as_float(position.get("take_profit_pct"), 0.0)
        stop_loss_pct = _as_float(position.get("stop_loss_pct"), 0.0)
        review_profit_pct = _review_profit_threshold(take_profit_pct)
        _track_unrealized(position, pnl, return_pct, stop_return_pct, now)

        exit_reason = ""
        if take_profit_pct > 0 and return_pct >= take_profit_pct:
            exit_reason = "take_profit"
        elif (profit_reason := _profit_exit_reason(position, pnl, return_pct, due)):
            exit_reason = profit_reason
        elif stop_loss_pct > 0 and stop_return_pct <= -stop_loss_pct:
            exit_reason = "stop_loss"
        elif due and return_pct >= review_profit_pct:
            exit_reason = "review_profit"

        if not exit_reason:
            if due:
                held_reviews += 1
                position["last_review_at"] = _iso(now)
                position["review_count"] = int(position.get("review_count", 0) or 0) + 1
                position["last_review_reason"] = "held_for_exit_edge"
                position["entry_exit_baseline"] = round(entry_exit_baseline, 6) if entry_exit_baseline else position.get("entry_exit_baseline")
                exit_reason = _bot_exit_policy(
                    position,
                    return_pct=return_pct,
                    stop_return_pct=stop_return_pct,
                    take_profit_pct=take_profit_pct,
                    stop_loss_pct=stop_loss_pct,
                    due=due,
                )
                if exit_reason:
                    position["last_review_reason"] = exit_reason
            if not exit_reason:
                if due:
                    _schedule_next_review(position, now, "policy_hold")
                still_open.append(position)
                continue

        resolved = {
            **position,
            "status": "resolved",
            "exit_reason": exit_reason,
            "exit_time": _iso(now),
            "resolved_at": _iso(now),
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
            "stop_return_pct": round(stop_return_pct, 2),
            "entry_exit_baseline": round(entry_exit_baseline, 6) if entry_exit_baseline else None,
            "best_unrealized_pnl": round(_as_float(position.get("best_unrealized_pnl"), pnl), 4),
            "best_return_pct": round(_as_float(position.get("best_return_pct"), return_pct), 4),
            "ever_profitable": _as_float(position.get("best_unrealized_pnl"), pnl) > 0,
            "missed_profit_usd": round(max(0.0, _as_float(position.get("best_unrealized_pnl"), pnl) - max(pnl, 0.0)), 4),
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
        "held_reviews": held_reviews,
        "positions": resolved_now,
        "pnl": round(sum(_as_float(p.get("pnl"), 0.0) for p in resolved_now), 4),
        "wins": sum(1 for p in resolved_now if p.get("win")),
        "losses": sum(1 for p in resolved_now if not p.get("win")),
    }


def _tradeable_signals(signals: dict) -> list[dict]:
    pulse_signals = _merged_tradeable_signals(signals)
    return [
        s for s in pulse_signals
        if str(s.get("signal_subtype") or "").strip().lower() in TRADEABLE_SIGNAL_SUBTYPES
    ]


def _signal_rank_key(sig: dict, profile: PulseProfile) -> tuple:
    subtype = str(sig.get("signal_subtype") or "").strip().lower()
    measured = 1 if subtype in {"price_move", "trend_move"} else 0
    change_pct = abs(_as_float(sig.get("change_pct"), 0.0))
    if subtype == "trend_move":
        change_pct = max(change_pct, abs(_as_float(sig.get("trend_delta_pct"), 0.0)))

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
        measured,
        change_pct,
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


def _cap_book_pressure_probe(trade: dict, remaining: float, cap_usd: Optional[float] = None) -> Optional[dict]:
    price = _as_float(trade.get("price"), 0.0)
    if price <= 0:
        return None
    cap = _as_float(cap_usd, BOOK_PRESSURE_PROBE_MAX_USD)
    metadata = dict(trade.get("metadata") or {})
    if metadata.get("exploratory_pressure_probe"):
        cap = min(cap, BOOK_PRESSURE_PROBE_MAX_USD)
    raw_amount = min(_as_float(trade.get("amount_usd"), 0.0), cap)
    if raw_amount <= 0 or remaining < MIN_ARENA_TRADE_USD:
        return None
    amount = min(max(MIN_ARENA_TRADE_USD, raw_amount), remaining)
    capped = {**trade}
    capped["amount_usd"] = round(amount, 2)
    capped["recommended_amount_usd"] = round(amount, 2)
    capped["shares"] = round(amount / price, 6)
    capped["size_reason"] = "book_pressure_probe"
    metadata["book_pressure_probe_only"] = True
    metadata["probe_size_cap_usd"] = round(cap, 4)
    capped["metadata"] = metadata
    return capped if capped["shares"] >= 1 else None


def _book_pressure_probe_cap(run: dict, remaining: float) -> float:
    yolo = _as_float((run.get("knobs") or {}).get("yolo_multiplier"), 1.0)
    if yolo >= 3.0:
        return remaining
    if yolo >= 2.5:
        return max(BOOK_PRESSURE_PROBE_MAX_USD, remaining * 0.62)
    return BOOK_PRESSURE_PROBE_MAX_USD


def _recent_exit_cooldown_active(run: dict, market_slug: str, now: datetime) -> bool:
    if not market_slug:
        return False
    for position in reversed((run.get("resolved_positions") or [])[-80:]):
        if str(position.get("market_slug") or "") != market_slug:
            continue
        exit_time = _parse_dt(position.get("exit_time"))
        if not exit_time:
            continue
        age = max(0.0, (now - exit_time).total_seconds())
        cooldown = (
            ARENA_LOSS_REENTRY_COOLDOWN_SECONDS
            if _as_float(position.get("pnl"), 0.0) < 0
            else ARENA_REENTRY_COOLDOWN_SECONDS
        )
        yolo = _as_float((run.get("knobs") or {}).get("yolo_multiplier"), 1.0)
        if yolo >= 2.5:
            cooldown = max(30.0, cooldown * 0.18)
        if age < cooldown:
            return True
    return False


def _spread_trap_reason(trade: dict, run: dict) -> str:
    metadata = trade.get("metadata") or {}
    spread_cost = _as_float(trade.get("spread_cost_pct", metadata.get("spread_cost_pct")), 0.0)
    net_move = _as_float(trade.get("net_expected_move_pct", metadata.get("net_expected_move_pct")), 0.0)
    pressure = abs(_as_float(metadata.get("book_pressure_score", trade.get("book_pressure_score")), 0.0))
    near_breakeven = bool(trade.get("near_breakeven_pressure_probe") or metadata.get("near_breakeven_pressure_probe"))
    yolo = _as_float((run.get("knobs") or {}).get("yolo_multiplier"), 1.0)
    strong_pressure = pressure >= ARENA_MIN_STRONG_PRESSURE_SCORE

    if near_breakeven:
        return ""
    if spread_cost >= ARENA_MAX_SPREAD_TRAP_COST_PCT and net_move < max(0.08, spread_cost * ARENA_MIN_SPREAD_TRAP_NET_COVERAGE) and not strong_pressure:
        return "spread_not_covered"
    if spread_cost >= 0.45 and net_move <= 0 and not strong_pressure:
        return "negative_after_spread"
    if yolo >= 2.5 and spread_cost >= 0.75 and net_move < spread_cost * 0.20 and pressure < 0.85:
        return "yolo_spread_trap"
    return ""


def _record_cycle_stats(
    run: dict,
    *,
    opened: int,
    skipped: int,
    budget_skipped: int,
    cooldown_skipped: int = 0,
    spread_trap_skipped: int = 0,
    budget_spend: float,
    cash_budget: float,
) -> None:
    run["last_opened_count"] = int(opened)
    run["last_skipped_count"] = int(skipped)
    run["last_budget_skipped"] = int(budget_skipped)
    run["last_cooldown_skipped"] = int(cooldown_skipped)
    run["last_spread_trap_skipped"] = int(spread_trap_skipped)
    run["last_budget_spend"] = round(float(budget_spend), 4)
    run["last_cash_budget"] = round(float(cash_budget), 4)


def _open_positions_for_profile(run: dict, profile: PulseProfile, signals: dict, now: datetime, shared: dict) -> dict:
    tradeable = _tradeable_signals(signals)
    run["last_signal_count"] = len(tradeable)

    if run.get("status") in {"broke", "retired"}:
        run["last_skip_reason"] = run.get("status")
        _record_cycle_stats(run, opened=0, skipped=0, budget_skipped=0, budget_spend=0.0, cash_budget=0.0)
        return {"opened": 0, "skipped": 0, "budget_skipped": 0}

    bankroll_current = _refresh_bankroll(run)
    open_positions = run.get("open_positions") or []
    exposure = _open_exposure(run)
    cash_budget = max(0.0, bankroll_current - exposure)
    _apply_idle_unfreeze(run, now)
    tuned_profile = _tuned_profile(profile, run)
    max_positions = max(1, int(tuned_profile.get("max_trades") or profile.max_trades or 1))
    if len(open_positions) >= max_positions:
        run["last_skip_reason"] = "max_open_positions"
        _record_cycle_stats(run, opened=0, skipped=0, budget_skipped=0, budget_spend=0.0, cash_budget=cash_budget)
        return {"opened": 0, "skipped": 0, "budget_skipped": 0}

    if cash_budget < MIN_ARENA_TRADE_USD:
        run["last_skip_reason"] = "bankroll_committed"
        _record_cycle_stats(
            run,
            opened=0,
            skipped=len(tradeable),
            budget_skipped=len(tradeable),
            budget_spend=0.0,
            cash_budget=cash_budget,
        )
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
    cooldown_skipped = 0
    spread_trap_skipped = 0
    rejection_counts: dict[str, int] = {}
    budget_spend = 0.0
    yolo = _as_float((run.get("knobs") or {}).get("yolo_multiplier"), 1.0)
    high_yolo = yolo >= 2.5
    allow_book_pressure = bool(tuned_profile.get("allow_book_pressure_probe")) or profile.name in BOOK_PRESSURE_PROBE_PROFILES

    for sig in ranked:
        if len(open_positions) + len(opened) >= max_positions:
            break
        if str(sig.get("slug") or "") in existing_slugs:
            skipped += 1
            continue
        if _recent_exit_cooldown_active(run, str(sig.get("slug") or ""), now):
            skipped += 1
            cooldown_skipped += 1
            continue
        signal_subtype = str(sig.get("signal_subtype") or "").strip().lower()
        book_pressure_probe = (
            signal_subtype == "book_pressure"
            and allow_book_pressure
        )
        if signal_subtype == "book_pressure" and not book_pressure_probe:
            skipped += 1
            continue
        if book_pressure_probe and open_positions and not high_yolo:
            skipped += 1
            continue

        enriched = {
            **sig,
            "pulse_profile": profile.name,
            "direction_model": tuned_profile.get("direction_model", profile.direction_model),
            "hold_seconds": tuned_profile.get("hold_seconds", profile.hold_seconds),
        }
        effective_profile = dict(tuned_profile)
        if book_pressure_probe:
            effective_profile["allow_book_pressure_probe"] = True
            effective_profile["max_trades"] = 1
            effective_profile["min_move_pct"] = 0.0
            effective_profile["min_edge_per_min"] = 0.0
            effective_profile["min_equilibrium_score"] = max(0.05, _as_float(effective_profile.get("min_equilibrium_score"), 0.0) * 0.5)
        trade = _build_pulse_trade(
            enriched,
            balance,
            effective_profile,
            len(open_positions) + len(opened),
            max_positions,
            rejection_counts,
        )
        if not trade:
            skipped += 1
            continue

        trade = _apply_shared_learning_to_trade(trade, shared)
        if not trade:
            skipped += 1
            continue

        spread_trap = _spread_trap_reason(trade, run)
        if spread_trap:
            skipped += 1
            spread_trap_skipped += 1
            continue

        trade = _apply_knobs_to_trade(trade, run)
        trade = _cap_arena_trade_risk(trade, run, bankroll_current)
        if not trade:
            budget_skipped += 1
            continue

        remaining = cash_budget - budget_spend
        if book_pressure_probe:
            trade = _cap_book_pressure_probe(trade, remaining, _book_pressure_probe_cap(run, remaining))
            if not trade:
                budget_skipped += 1
                continue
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
            "risk_tier": run.get("risk_tier", ""),
            "yolo_multiplier": (trade.get("metadata") or {}).get("yolo_multiplier"),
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
        position["risk_tier"] = run.get("risk_tier", "")
        position["yolo_multiplier"] = (trade.get("metadata") or {}).get("yolo_multiplier")
        position["bankroll_start"] = round(_as_float(run.get("bankroll_start"), float(BANKROLL)), 4)
        position["arena_bankroll_at_entry"] = round(bankroll_current, 4)
        position["arena_cycle"] = int(run.get("cycle_count", 0) or 0)
        _remove_fixed_hold_clock(position, now, "arena_open")
        opened.append(position)
        existing_slugs.add(position.get("market_slug", ""))
        budget_spend += trade_amount
        _append_event("opened", profile.name, {
            "market_slug": position.get("market_slug"),
            "outcome": position.get("side_outcome") or position.get("outcome"),
            "entry_price": position.get("entry_price"),
            "amount_usd": position.get("amount_usd"),
            "planned_hold_seconds": position.get("planned_hold_seconds"),
            "review_after": position.get("review_after"),
        })

    if opened:
        run["open_positions"] = open_positions + opened
        run["opened_total"] = int(run.get("opened_total", 0) or 0) + len(opened)
        run["last_opened_at"] = _iso(now)
        run["last_skip_reason"] = ""
        run["idle_cycles"] = 0
    elif budget_skipped:
        run["last_skip_reason"] = "budget"
        if not open_positions:
            run["idle_cycles"] = int(run.get("idle_cycles", 0) or 0) + 1
    elif cooldown_skipped:
        run["last_skip_reason"] = "reentry_cooldown"
        if not open_positions:
            run["idle_cycles"] = int(run.get("idle_cycles", 0) or 0) + 1
    elif spread_trap_skipped:
        run["last_skip_reason"] = "spread_trap"
        if not open_positions:
            run["idle_cycles"] = int(run.get("idle_cycles", 0) or 0) + 1
    elif skipped:
        run["last_skip_reason"] = "filters"
        if not open_positions:
            run["idle_cycles"] = int(run.get("idle_cycles", 0) or 0) + 1
    else:
        run["last_skip_reason"] = "no_signals"
        if not open_positions:
            run["idle_cycles"] = int(run.get("idle_cycles", 0) or 0) + 1

    _record_cycle_stats(
        run,
        opened=len(opened),
        skipped=skipped,
        budget_skipped=budget_skipped,
        cooldown_skipped=cooldown_skipped,
        spread_trap_skipped=spread_trap_skipped,
        budget_spend=budget_spend,
        cash_budget=cash_budget,
    )
    run["last_rejection_counts"] = dict(sorted(rejection_counts.items(), key=lambda item: item[1], reverse=True)[:10])
    run["last_rejected_total"] = sum(rejection_counts.values())
    return {
        "opened": len(opened),
        "skipped": skipped,
        "budget_skipped": budget_skipped,
        "cooldown_skipped": cooldown_skipped,
        "spread_trap_skipped": spread_trap_skipped,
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
        "held_reviews": 0,
        "pnl": 0.0,
        "runs": {},
    }
    profile_by_name = {profile.name: profile for profile in PROFILES}
    resolved_by_name: dict[str, dict] = {}
    resolved_positions: list[dict] = []

    for name, run in state.get("runs", {}).items():
        profile = profile_by_name.get(name)
        if not profile:
            continue
        run["cycle_count"] = int(run.get("cycle_count", 0) or 0) + 1

        resolved = _resolve_positions(run, cache, now, quote_cache)
        resolved_by_name[name] = resolved
        resolved_positions.extend(resolved.get("positions") or [])
        _refresh_bankroll(run)
        run["status"] = _status_for_run(run)

        cycle["resolved"] += resolved["resolved"]
        cycle["unresolved_due"] += resolved["unresolved_due"]
        cycle["held_reviews"] += resolved.get("held_reviews", 0)
        cycle["pnl"] += resolved["pnl"]

    shared = _update_shared_learning(state, resolved_positions, now)
    shared_broadcast_updates = _broadcast_success_knobs(state, resolved_positions, now)
    era_memory_updates = _update_era_memory(state, now)

    for name, run in state.get("runs", {}).items():
        profile = profile_by_name.get(name)
        if not profile:
            continue
        resolved = resolved_by_name.get(name, {"resolved": 0, "held_reviews": 0, "pnl": 0.0})
        opened = _open_positions_for_profile(run, profile, signals, now, shared)
        _refresh_bankroll(run)
        run["status"] = _status_for_run(run)

        cycle["opened"] += opened["opened"]
        cycle["runs"][name] = {
            "opened": opened["opened"],
            "resolved": resolved["resolved"],
            "held_reviews": resolved.get("held_reviews", 0),
            "pnl": resolved["pnl"],
            "status": run["status"],
            "bankroll_current": run["bankroll_current"],
        }

    state["last_cycle"] = {
        **cycle,
        "pnl": round(cycle["pnl"], 4),
        "shared_samples": shared.get("samples", 0),
        "shared_broadcast_updates": shared_broadcast_updates,
        "era_memory_updates": era_memory_updates,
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


def _shared_learning_summary(shared: dict) -> dict:
    setup_rows = []
    for key, bucket in (shared.get("by_setup") or {}).items():
        score, support = _bucket_score(bucket)
        setup_rows.append({
            "key": key,
            "score": score,
            "samples": support,
            "wins": int(bucket.get("wins", 0) or 0),
            "losses": int(bucket.get("losses", 0) or 0),
            "pnl": round(_as_float(bucket.get("pnl"), 0.0), 4),
            "avg_pnl": round(_as_float(bucket.get("avg_pnl"), 0.0), 4),
            "last_profile": bucket.get("last_profile", ""),
            "last_market_slug": bucket.get("last_market_slug", ""),
        })
    setup_rows.sort(key=lambda item: (item["score"], item["samples"], item["pnl"]), reverse=True)

    return {
        "samples": int(shared.get("samples", 0) or 0),
        "wins": int(shared.get("wins", 0) or 0),
        "losses": int(shared.get("losses", 0) or 0),
        "pnl": round(_as_float(shared.get("pnl"), 0.0), 4),
        "broadcasts": int(shared.get("broadcasts", 0) or 0),
        "last_updated": shared.get("last_updated"),
        "top_setups": setup_rows[:8],
        "recent_wins": (shared.get("recent_wins") or [])[-10:],
    }


def _era_memory_summary(memory: dict) -> dict:
    snapshots = sorted(
        memory.get("snapshots") or [],
        key=lambda item: (
            item.get("score", 0.0),
            item.get("resolved", 0),
            item.get("rolling_pnl", 0.0),
            item.get("pnl", 0.0),
        ),
        reverse=True,
    )
    return {
        "version": int(memory.get("version", ERA_MEMORY_VERSION) or ERA_MEMORY_VERSION),
        "count": len(snapshots),
        "last_updated": memory.get("last_updated"),
        "top_eras": snapshots[:8],
        "best_by_profile": memory.get("best_by_profile", {}),
        "best_by_regime": memory.get("best_by_regime", {}),
    }


def _run_row(run: dict) -> dict:
    trusted = _trusted_resolved(run)
    open_positions = run.get("open_positions") or []
    knobs = _ensure_knobs(run)
    knob_history = run.get("knob_history") or []
    knob_samples = sum(int(item.get("samples", 0) or 0) for item in knob_history)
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
        "last_opened_count": int(run.get("last_opened_count", 0) or 0),
        "last_skipped_count": int(run.get("last_skipped_count", 0) or 0),
        "last_budget_skipped": int(run.get("last_budget_skipped", 0) or 0),
        "last_cooldown_skipped": int(run.get("last_cooldown_skipped", 0) or 0),
        "last_spread_trap_skipped": int(run.get("last_spread_trap_skipped", 0) or 0),
        "last_rejection_counts": run.get("last_rejection_counts") or {},
        "last_rejected_total": int(run.get("last_rejected_total", 0) or 0),
        "last_budget_spend": round(_as_float(run.get("last_budget_spend"), 0.0), 4),
        "last_cash_budget": round(_as_float(run.get("last_cash_budget"), 0.0), 4),
        "opened_total": int(run.get("opened_total", 0) or 0),
        "resolved_total": int(run.get("resolved_total", 0) or 0),
        "hold_seconds": (run.get("profile") or {}).get("hold_seconds"),
        "max_trades": (run.get("profile") or {}).get("max_trades"),
        "regime": (run.get("profile") or {}).get("regime"),
        "risk_tier": run.get("risk_tier", ""),
        "yolo_multiplier": round(_as_float(knobs.get("yolo_multiplier"), 1.0), 4),
        "knobs": dict(knobs),
        "knob_updates": len(knob_history),
        "knob_samples": knob_samples,
        "shared_knob_updates": int(run.get("shared_knob_updates", 0) or 0),
        "last_shared_knob_update": run.get("last_shared_knob_update") or {},
        "knob_variant_version": int(run.get("knob_variant_version", 0) or 0),
        "last_knob_update": (knob_history or [{}])[-1],
    }


def build_arena_summary(state: Optional[dict] = None) -> dict:
    state = state or load_arena_state()
    _ensure_runs(state)
    shared = _ensure_shared_learning(state)
    memory = _ensure_era_memory(state)
    rows = [_run_row(run) for run in (state.get("runs") or {}).values()]
    rows.sort(key=lambda item: (item["bankroll_current"], item["pnl"], item["resolved"]), reverse=True)

    leader = rows[0] if rows else None
    laggard = rows[-1] if rows else None
    all_resolved = []
    all_open = []
    for run in (state.get("runs") or {}).values():
        profile_name = run.get("profile_name", "")
        all_open.extend({
            **p,
            "arena_profile": profile_name or p.get("arena_profile", ""),
        } for p in (run.get("open_positions") or []))
        all_resolved.extend({
            **p,
            "arena_profile": profile_name or p.get("arena_profile", ""),
        } for p in _trusted_resolved(run))
    all_open.sort(key=lambda p: p.get("opened_at") or "", reverse=True)
    all_resolved.sort(key=lambda p: p.get("exit_time") or "", reverse=True)

    leader_curve = []
    if leader:
        leader_run = (state.get("runs") or {}).get(leader["profile"])
        if leader_run:
            leader_curve = _equity_curve(leader_run)
    equity_curves = [
        {
            "profile": row["profile"],
            "status": row["status"],
            "pnl": row["pnl"],
            "bankroll_current": row["bankroll_current"],
            "curve": _equity_curve((state.get("runs") or {}).get(row["profile"], {})),
        }
        for row in rows
    ]

    return {
        "version": ARENA_VERSION,
        "episode_number": int(state.get("episode_number", 1) or 1),
        "bankroll_start": round(_as_float(state.get("bankroll_start"), float(BANKROLL)), 4),
        "created_at": state.get("created_at"),
        "updated_at": state.get("last_updated"),
        "previous_episode": state.get("previous_episode", {}),
        "episode_yolo_override": state.get("episode_yolo_override", {}),
        "cycles": int(state.get("cycles", 0) or 0),
        "profile_count": len(rows),
        "active_count": sum(1 for r in rows if r["status"] in {"active", "stabilizing", "critical"}),
        "broke_count": sum(1 for r in rows if r["status"] == "broke"),
        "stabilizing_count": sum(1 for r in rows if r["status"] == "stabilizing"),
        "leader": leader,
        "laggard": laggard,
        "rows": rows,
        "shared_learning": _shared_learning_summary(shared),
        "era_memory": _era_memory_summary(memory),
        "last_cycle": state.get("last_cycle", {}),
        "open_position_count": len(all_open),
        "recent_resolved_count": len(all_resolved),
        "open_positions": all_open[:40],
        "recent_resolved": all_resolved[:20],
        "leader_equity_curve": leader_curve,
        "equity_curves": equity_curves,
    }
