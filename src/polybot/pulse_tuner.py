"""
Pulse strategy tuner.

Selects among a small set of pulse profiles using live dry-run history.
This is intentionally simple: a lightweight bandit-like scorer that favors
profiles with better realized expectancy while still exploring under-tested
profiles.
"""

from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

from config import ROOT, ENTRY_SIZE, BANKROLL, TARGET_HOURLY_PROFIT_USD, PULSE_PACE_MULTIPLIER


STATE_FILE = ROOT / "sessions" / "pulse_tuner.json"
LEARNING_FILE = ROOT / "sessions" / "dry_run_learning.json"
ARENA_STATE_FILE = ROOT / "sessions" / "strategy_arena.json"
ROLLING_WINDOW_RESOLVED = 60
MIN_SIZE_MULTIPLIER = 0.6
MAX_SIZE_MULTIPLIER = 3.2
BOOK_PRESSURE_IMPLIED_MOVE_MULTIPLIER = 0.12
MAX_BOOK_PRESSURE_IMPLIED_MOVE_PCT = 1.25
TARGET_BANKROLL_PNL_PER_MIN = float(TARGET_HOURLY_PROFIT_USD) / (float(BANKROLL) * 60.0)
PACE_MULTIPLIER = float(PULSE_PACE_MULTIPLIER)
AGGRESSION_MULTIPLIER = 4.0
EXECUTABLE_EXIT_SOURCES = {"clob_live_book", "cache_side_quote", "cache_token_quote"}
EXECUTABLE_EXIT_TYPES = {"best_bid", "best_ask"}


def _pricing_valid(position: dict) -> bool:
    return (
        str(position.get("exit_price_source") or "") in EXECUTABLE_EXIT_SOURCES
        and str(position.get("exit_price_type") or "") in EXECUTABLE_EXIT_TYPES
    )


@dataclass(frozen=True)
class PulseProfile:
    name: str
    direction_model: str
    regime: str
    hold_seconds: int
    min_edge_per_min: float
    min_equilibrium_score: float
    min_move_pct: float
    min_pressure_alignment: float
    max_spread: float
    take_profit_pct: float
    stop_loss_pct: float
    min_volume: float
    min_liquidity: float
    max_price: float
    max_trades: int
    description: str

    def to_dict(self) -> dict:
        return asdict(self)


PROFILES: list[PulseProfile] = [
    PulseProfile(
        name="trend_continuation",
        direction_model="continuation",
        regime="momentum",
        hold_seconds=36,
        min_edge_per_min=0.05,
        min_equilibrium_score=0.10,
        min_move_pct=0.12,
        min_pressure_alignment=0.00,
        max_spread=0.042,
        take_profit_pct=0.18,
        stop_loss_pct=0.22,
        min_volume=25_000,
        min_liquidity=5_000,
        max_price=0.95,
        max_trades=4,
        description="follow confirmed directional moves with aligned pressure",
    ),
    PulseProfile(
        name="mean_reversion",
        direction_model="reversion",
        regime="fade",
        hold_seconds=13,
        min_edge_per_min=0.09,
        min_equilibrium_score=0.20,
        min_move_pct=0.24,
        min_pressure_alignment=-0.06,
        max_spread=0.026,
        take_profit_pct=0.28,
        stop_loss_pct=0.24,
        min_volume=25_000,
        min_liquidity=5_000,
        max_price=0.95,
        max_trades=4,
        description="fade stretched moves when pressure disagrees",
    ),
    PulseProfile(
        name="pressure_follow_9s",
        direction_model="continuation",
        regime="momentum",
        hold_seconds=12,
        min_edge_per_min=0.10,
        min_equilibrium_score=0.12,
        min_move_pct=0.18,
        min_pressure_alignment=0.02,
        max_spread=0.022,
        take_profit_pct=0.22,
        stop_loss_pct=0.18,
        min_volume=15_000,
        min_liquidity=3_000,
        max_price=0.95,
        max_trades=4,
        description="ride short book-pressure bursts before they mean-revert",
    ),
    PulseProfile(
        name="pressure_fade_9s",
        direction_model="reversion",
        regime="fade",
        hold_seconds=9,
        min_edge_per_min=0.08,
        min_equilibrium_score=0.12,
        min_move_pct=0.16,
        min_pressure_alignment=-0.02,
        max_spread=0.022,
        take_profit_pct=0.20,
        stop_loss_pct=0.18,
        min_volume=15_000,
        min_liquidity=3_000,
        max_price=0.95,
        max_trades=4,
        description="fade short book-pressure bursts when they look crowded",
    ),
    PulseProfile(
        name="spread_snap_8s",
        direction_model="continuation",
        regime="momentum",
        hold_seconds=8,
        min_edge_per_min=0.05,
        min_equilibrium_score=0.08,
        min_move_pct=0.08,
        min_pressure_alignment=0.00,
        max_spread=0.012,
        take_profit_pct=0.10,
        stop_loss_pct=0.10,
        min_volume=10_000,
        min_liquidity=2_000,
        max_price=0.95,
        max_trades=3,
        description="only touch very tight books and demand immediate snap",
    ),
    PulseProfile(
        name="micro_breakout_8s",
        direction_model="continuation",
        regime="momentum",
        hold_seconds=14,
        min_edge_per_min=0.16,
        min_equilibrium_score=0.24,
        min_move_pct=0.30,
        min_pressure_alignment=0.08,
        max_spread=0.032,
        take_profit_pct=0.38,
        stop_loss_pct=0.24,
        min_volume=25_000,
        min_liquidity=5_000,
        max_price=0.95,
        max_trades=4,
        description="fast continuation only when move and pressure both agree",
    ),
    PulseProfile(
        name="snapback_12s",
        direction_model="reversion",
        regime="fade",
        hold_seconds=12,
        min_edge_per_min=0.12,
        min_equilibrium_score=0.18,
        min_move_pct=0.30,
        min_pressure_alignment=-0.08,
        max_spread=0.032,
        take_profit_pct=0.32,
        stop_loss_pct=0.24,
        min_volume=25_000,
        min_liquidity=5_000,
        max_price=0.95,
        max_trades=4,
        description="fade sharper short-horizon dislocations",
    ),
    PulseProfile(
        name="cheap_convex_14s",
        direction_model="continuation",
        regime="momentum",
        hold_seconds=20,
        min_edge_per_min=0.18,
        min_equilibrium_score=0.10,
        min_move_pct=0.35,
        min_pressure_alignment=0.03,
        max_spread=0.045,
        take_profit_pct=0.60,
        stop_loss_pct=0.32,
        min_volume=10_000,
        min_liquidity=2_000,
        max_price=0.35,
        max_trades=3,
        description="let cheap contracts move; cut quickly when they do not",
    ),
    PulseProfile(
        name="deep_book_follow_16s",
        direction_model="continuation",
        regime="momentum",
        hold_seconds=22,
        min_edge_per_min=0.09,
        min_equilibrium_score=0.16,
        min_move_pct=0.16,
        min_pressure_alignment=0.04,
        max_spread=0.022,
        take_profit_pct=0.22,
        stop_loss_pct=0.16,
        min_volume=100_000,
        min_liquidity=20_000,
        max_price=0.95,
        max_trades=4,
        description="prefer deeper markets where pressure has real size behind it",
    ),
    PulseProfile(
        name="wide_probe_8s",
        direction_model="reversion",
        regime="fade",
        hold_seconds=8,
        min_edge_per_min=0.04,
        min_equilibrium_score=0.05,
        min_move_pct=0.05,
        min_pressure_alignment=-0.20,
        max_spread=0.055,
        take_profit_pct=0.18,
        stop_loss_pct=0.16,
        min_volume=5_000,
        min_liquidity=1_000,
        max_price=0.95,
        max_trades=4,
        description="high-volume experimental probe for broad exploration",
    ),
    PulseProfile(
        name="wall_fade_15s",
        direction_model="reversion",
        regime="fade",
        hold_seconds=15,
        min_edge_per_min=0.07,
        min_equilibrium_score=0.22,
        min_move_pct=0.14,
        min_pressure_alignment=-0.04,
        max_spread=0.026,
        take_profit_pct=0.24,
        stop_loss_pct=0.18,
        min_volume=40_000,
        min_liquidity=8_000,
        max_price=0.95,
        max_trades=4,
        description="fade crowded top-of-book walls that stop progressing",
    ),
    PulseProfile(
        name="noise_chaser_10s",
        direction_model="continuation",
        regime="momentum",
        hold_seconds=14,
        min_edge_per_min=0.06,
        min_equilibrium_score=0.06,
        min_move_pct=0.10,
        min_pressure_alignment=-0.02,
        max_spread=0.040,
        take_profit_pct=0.20,
        stop_loss_pct=0.20,
        min_volume=5_000,
        min_liquidity=1_000,
        max_price=0.95,
        max_trades=4,
        description="deliberately permissive baseline to test if noise has edge",
    ),
    PulseProfile(
        name="liquidity_squeeze_11s",
        direction_model="continuation",
        regime="momentum",
        hold_seconds=18,
        min_edge_per_min=0.11,
        min_equilibrium_score=0.30,
        min_move_pct=0.20,
        min_pressure_alignment=0.10,
        max_spread=0.035,
        take_profit_pct=0.34,
        stop_loss_pct=0.22,
        min_volume=50_000,
        min_liquidity=4_000,
        max_price=0.95,
        max_trades=4,
        description="attack stronger imbalance pockets with less resting depth",
    ),
]


def _load_learning() -> dict:
    if not LEARNING_FILE.exists():
        return {}
    try:
        return json.loads(LEARNING_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _load_arena() -> dict:
    if not ARENA_STATE_FILE.exists():
        return {}
    try:
        return json.loads(ARENA_STATE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _load_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _merged_tradeable_signals(signals: Optional[dict]) -> list[dict]:
    if not signals:
        return []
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
                pressure_score = abs(float(normalized.get("book_pressure_score", 0) or 0))
                if pressure_score > 0:
                    normalized["pressure_alignment"] = round(direction_sign * pressure_score, 6)
                elif normalized.get("book_imbalance") is not None:
                    normalized["pressure_alignment"] = round(
                        direction_sign * abs(float(normalized.get("book_imbalance", 0) or 0)),
                        6,
                    )
                else:
                    normalized.setdefault("pressure_alignment", 0.0)
            merged.append(normalized)
    return merged


def _save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


def _profile_stats_from_learning(profile_name: str) -> dict:
    learning = _load_learning()
    resolved_positions = [
        p for p in learning.get("resolved_positions", [])
        if _pricing_valid(p)
    ]
    open_positions = learning.get("open_positions", [])
    positions = resolved_positions + open_positions
    family_aliases = {
        "trend_continuation": {"trend_continuation", "fast_sniper", "balanced_pulse", "momentum_breakout"},
        "mean_reversion": {"mean_reversion", "tight_reversion"},
    }
    aliases = family_aliases.get(profile_name, {profile_name})
    subset = [
        p for p in positions
        if p.get("strategy_family") in aliases or p.get("pulse_profile") in aliases
    ]
    total = len(subset)
    resolved = [p for p in subset if p.get("status") == "resolved"]
    wins = [p for p in resolved if p.get("win")]
    breakevens = [p for p in resolved if float(p.get("pnl", 0) or 0) == 0.0]
    losses = [p for p in resolved if float(p.get("pnl", 0) or 0) < 0.0]
    pnl = sum(float(p.get("pnl", 0) or 0) for p in resolved)
    rolling = [
        p for p in sorted(
            [p for p in resolved_positions if p.get("status") == "resolved"],
            key=lambda p: p.get("exit_time") or "",
        )[-ROLLING_WINDOW_RESOLVED:]
        if p.get("strategy_family") in aliases or p.get("pulse_profile") in aliases
    ]
    rolling_wins = [p for p in rolling if p.get("win")]
    rolling_breakevens = [p for p in rolling if float(p.get("pnl", 0) or 0) == 0.0]
    rolling_losses = [p for p in rolling if float(p.get("pnl", 0) or 0) < 0.0]
    rolling_pnl = sum(float(p.get("pnl", 0) or 0) for p in rolling)
    resolved_nonflat = max(len(resolved) - len(breakevens), 1)
    rolling_nonflat = max(len(rolling) - len(rolling_breakevens), 1)
    return {
        "total": total,
        "resolved": len(resolved),
        "wins": len(wins),
        "losses": len(losses),
        "breakevens": len(breakevens),
        "pnl": pnl,
        "win_rate": (len(wins) / resolved_nonflat * 100.0) if resolved else 0.0,
        "resolved_win_rate": (len(wins) / len(resolved) * 100.0) if resolved else 0.0,
        "avg_pnl": (pnl / len(resolved)) if resolved else 0.0,
        "rolling_total": len(rolling),
        "rolling_wins": len(rolling_wins),
        "rolling_losses": len(rolling_losses),
        "rolling_breakevens": len(rolling_breakevens),
        "rolling_pnl": rolling_pnl,
        "rolling_win_rate": (len(rolling_wins) / rolling_nonflat * 100.0) if rolling else 0.0,
        "rolling_resolved_win_rate": (len(rolling_wins) / len(rolling) * 100.0) if rolling else 0.0,
        "rolling_avg_pnl": (rolling_pnl / len(rolling)) if rolling else 0.0,
    }


def _profile_stats_from_arena(profile_name: str) -> dict:
    arena = _load_arena()
    runs = arena.get("runs") or {}
    if not runs:
        return {
            "total": 0,
            "resolved": 0,
            "wins": 0,
            "losses": 0,
            "breakevens": 0,
            "pnl": 0.0,
            "win_rate": 0.0,
            "resolved_win_rate": 0.0,
            "avg_pnl": 0.0,
            "rolling_total": 0,
            "rolling_wins": 0,
            "rolling_losses": 0,
            "rolling_breakevens": 0,
            "rolling_pnl": 0.0,
            "rolling_win_rate": 0.0,
            "rolling_resolved_win_rate": 0.0,
            "rolling_avg_pnl": 0.0,
        }

    resolved_positions = []
    open_positions = []
    for run in runs.values():
        if run.get("profile_name") != profile_name:
            continue
        resolved_positions.extend(
            p for p in (run.get("resolved_positions") or [])
            if _pricing_valid(p)
        )
        open_positions.extend(run.get("open_positions") or [])

    positions = resolved_positions + open_positions
    total = len(positions)
    resolved = [p for p in positions if p.get("status") == "resolved"]
    wins = [p for p in resolved if p.get("win")]
    breakevens = [p for p in resolved if float(p.get("pnl", 0) or 0) == 0.0]
    losses = [p for p in resolved if float(p.get("pnl", 0) or 0) < 0.0]
    pnl = sum(float(p.get("pnl", 0) or 0) for p in resolved)
    rolling = [
        p for p in sorted(
            [p for p in resolved_positions if p.get("status") == "resolved"],
            key=lambda p: p.get("exit_time") or "",
        )[-ROLLING_WINDOW_RESOLVED:]
    ]
    rolling_wins = [p for p in rolling if p.get("win")]
    rolling_breakevens = [p for p in rolling if float(p.get("pnl", 0) or 0) == 0.0]
    rolling_losses = [p for p in rolling if float(p.get("pnl", 0) or 0) < 0.0]
    rolling_pnl = sum(float(p.get("pnl", 0) or 0) for p in rolling)
    resolved_nonflat = max(len(resolved) - len(breakevens), 1)
    rolling_nonflat = max(len(rolling) - len(rolling_breakevens), 1)
    return {
        "total": total,
        "resolved": len(resolved),
        "wins": len(wins),
        "losses": len(losses),
        "breakevens": len(breakevens),
        "pnl": pnl,
        "win_rate": (len(wins) / resolved_nonflat * 100.0) if resolved else 0.0,
        "resolved_win_rate": (len(wins) / len(resolved) * 100.0) if resolved else 0.0,
        "avg_pnl": (pnl / len(resolved)) if resolved else 0.0,
        "rolling_total": len(rolling),
        "rolling_wins": len(rolling_wins),
        "rolling_losses": len(rolling_losses),
        "rolling_breakevens": len(rolling_breakevens),
        "rolling_pnl": rolling_pnl,
        "rolling_win_rate": (len(rolling_wins) / rolling_nonflat * 100.0) if rolling else 0.0,
        "rolling_resolved_win_rate": (len(rolling_wins) / len(rolling) * 100.0) if rolling else 0.0,
        "rolling_avg_pnl": (rolling_pnl / len(rolling)) if rolling else 0.0,
    }


def _merge_stats(local: dict, arena: dict) -> dict:
    merged = dict(local)
    for key in ("total", "resolved", "wins", "losses", "breakevens", "pnl", "rolling_total", "rolling_wins", "rolling_losses", "rolling_breakevens", "rolling_pnl"):
        merged[key] = float(local.get(key, 0) or 0) + float(arena.get(key, 0) or 0) if key in {"pnl", "rolling_pnl"} else int(local.get(key, 0) or 0) + int(arena.get(key, 0) or 0)

    resolved = int(merged["resolved"])
    wins = int(merged["wins"])
    losses = int(merged["losses"])
    breakevens = int(merged["breakevens"])
    rolling_total = int(merged["rolling_total"])
    rolling_wins = int(merged["rolling_wins"])
    rolling_losses = int(merged["rolling_losses"])
    rolling_breakevens = int(merged["rolling_breakevens"])
    pnl = float(merged["pnl"])
    rolling_pnl = float(merged["rolling_pnl"])
    resolved_nonflat = max(resolved - breakevens, 1)
    rolling_nonflat = max(rolling_total - rolling_breakevens, 1)
    merged["win_rate"] = (wins / resolved_nonflat * 100.0) if resolved else 0.0
    merged["resolved_win_rate"] = (wins / resolved * 100.0) if resolved else 0.0
    merged["avg_pnl"] = (pnl / resolved) if resolved else 0.0
    merged["rolling_win_rate"] = (rolling_wins / rolling_nonflat * 100.0) if rolling_total else 0.0
    merged["rolling_resolved_win_rate"] = (rolling_wins / rolling_total * 100.0) if rolling_total else 0.0
    merged["rolling_avg_pnl"] = (rolling_pnl / rolling_total) if rolling_total else 0.0
    return merged


def _live_profile_stats(profile: PulseProfile, signals: Optional[dict]) -> dict:
    if not signals:
        return {"matches": 0, "live_score": 0.0}

    pulse_signals = _merged_tradeable_signals(signals)
    tradeable = [
        s for s in pulse_signals
        if str(s.get("signal_subtype") or "").strip().lower() == "price_move"
    ]

    matches = 0
    live_score = 0.0
    for sig in tradeable:
        change_pct = abs(float(sig.get("change_pct", 0) or 0))
        pressure_alignment = float(sig.get("pressure_alignment", 0) or 0)
        equilibrium_score = float(sig.get("equilibrium_score", 0) or 0)
        if change_pct < profile.min_move_pct:
            continue

        if profile.regime == "momentum":
            if pressure_alignment < profile.min_pressure_alignment:
                continue
            matches += 1
            live_score += equilibrium_score + max(pressure_alignment, 0.0)
        else:
            if pressure_alignment > profile.min_pressure_alignment:
                continue
            matches += 1
            live_score += equilibrium_score + abs(min(pressure_alignment, 0.0))

    return {
        "matches": matches,
        "live_score": live_score,
    }


def _load_size_math() -> dict:
    learning = _load_learning()
    model = learning.get("size_math") or {}
    weights = model.get("weights") or {}
    return {
        "samples": int(model.get("samples", 0) or 0),
        "ema_target": float(model.get("ema_target", 0.0) or 0.0),
        "ema_abs_target": float(model.get("ema_abs_target", 0.0) or 0.0),
        "weights": {k: float(v) for k, v in weights.items()},
    }


def _load_policy_math() -> dict:
    learning = _load_learning()
    model = learning.get("policy_math") or {}
    heads = model.get("heads") or {}
    return {
        "samples": int(model.get("samples", 0) or 0),
        "heads": {
            name: {k: float(v) for k, v in (weights or {}).items()}
            for name, weights in heads.items()
        },
    }


def _coerce_profile(profile: PulseProfile | dict) -> PulseProfile:
    if isinstance(profile, PulseProfile):
        return profile
    allowed = PulseProfile.__dataclass_fields__.keys()
    return PulseProfile(**{k: v for k, v in (profile or {}).items() if k in allowed})


def _signal_features(signal: Optional[dict], profile: PulseProfile) -> dict[str, float]:
    if not signal:
        return {
            "bias": 1.0,
            "regime_fade": 1.0 if profile.regime == "fade" else 0.0,
            "regime_momentum": 1.0 if profile.regime == "momentum" else 0.0,
            "direction_reversion": 1.0 if profile.direction_model == "reversion" else 0.0,
            "direction_continuation": 1.0 if profile.direction_model == "continuation" else 0.0,
            "equilibrium_score": 0.0,
            "pressure_alignment": 0.0,
            "book_pressure_score": 0.0,
            "spread_inverse": 0.0,
            "move_strength": 0.0,
            "hold_bias": 0.0,
            "direction_hint": 0.0,
        }

    spread = float(signal.get("spread", 0) or 0)
    move_pct = float(signal.get("change_pct", 0) or 0)
    pressure_alignment = float(signal.get("pressure_alignment", 0) or 0)
    book_pressure = float(signal.get("book_pressure_score", 0) or 0)
    equilibrium = float(signal.get("equilibrium_score", 0) or 0)
    hold_seconds = float(signal.get("hold_seconds", profile.hold_seconds) or profile.hold_seconds)
    direction = str(signal.get("direction", "up")).lower()

    return {
        "bias": 1.0,
        "regime_fade": 1.0 if profile.regime == "fade" else 0.0,
        "regime_momentum": 1.0 if profile.regime == "momentum" else 0.0,
        "direction_reversion": 1.0 if profile.direction_model == "reversion" else 0.0,
        "direction_continuation": 1.0 if profile.direction_model == "continuation" else 0.0,
        "equilibrium_score": max(0.0, min(1.0, equilibrium / 3.0)),
        "pressure_alignment": max(-1.0, min(1.0, pressure_alignment + book_pressure * 0.1)),
        "book_pressure_score": max(-1.0, min(1.0, book_pressure / 2.0)),
        "spread_inverse": max(0.0, 1.0 - min(1.0, spread / 0.02)),
        "move_strength": max(0.0, min(1.0, abs(move_pct) / 5.0)),
        "hold_bias": max(0.0, 1.0 - min(1.0, hold_seconds / 300.0)),
        "direction_hint": 1.0 if direction == "up" else 0.0,
    }


def _predict_size_multiplier(profile: PulseProfile | dict, signal: Optional[dict] = None) -> tuple[float, str]:
    profile = _coerce_profile(profile)
    stats = _profile_stats_from_learning(profile.name)
    rolling_n = int(stats.get("rolling_total", 0) or 0)
    rolling_win_rate = float(stats.get("rolling_win_rate", 0.0) or 0.0)
    rolling_avg_pnl = float(stats.get("rolling_avg_pnl", 0.0) or 0.0)
    confidence = min(1.0, rolling_n / float(ROLLING_WINDOW_RESOLVED))

    profile_bias = 0.12 if profile.regime == "fade" else 0.0
    performance_signal = (max(-1.0, min(1.0, rolling_avg_pnl / 0.03)) * 0.35) + (max(-1.0, min(1.0, (rolling_win_rate - 50.0) / 20.0)) * 0.25)

    model = _load_size_math()
    weights = model["weights"]
    features = _signal_features(signal, profile)
    learned_signal = sum(float(weights.get(k, 0.0)) * float(v) for k, v in features.items())

    raw = (1.0 + (confidence * (profile_bias + performance_signal)) + (0.35 * learned_signal)) * AGGRESSION_MULTIPLIER
    clamped = max(MIN_SIZE_MULTIPLIER, min(MAX_SIZE_MULTIPLIER, raw))
    if clamped > 1.1:
        reason = "size_up"
    elif clamped < 0.9:
        reason = "size_down"
    else:
        reason = "size_flat"
    return round(clamped, 3), reason


def recommend_trade_size(profile: PulseProfile | dict, signal: Optional[dict] = None) -> dict:
    profile = _coerce_profile(profile)
    multiplier, reason = _predict_size_multiplier(profile, signal)
    base = float(ENTRY_SIZE)
    amount = round(base * multiplier, 2)
    return {
        "base_amount_usd": round(base, 2),
        "recommended_amount_usd": amount,
        "recommended_multiplier": multiplier,
        "reason": reason,
    }


def _policy_features(signal: Optional[dict], profile: PulseProfile) -> dict[str, float]:
    features = _signal_features(signal, profile)
    if not signal:
        return {
            **features,
            "take_profit_hit": 0.0,
            "stop_loss_hit": 0.0,
            "positive_return": 0.0,
            "negative_return": 0.0,
        }

    exit_reason = str(signal.get("exit_reason") or "").lower()
    return {
        **features,
        "take_profit_hit": 1.0 if exit_reason == "take_profit" else 0.0,
        "stop_loss_hit": 1.0 if exit_reason == "stop_loss" else 0.0,
        "positive_return": 1.0 if float(signal.get("return_pct", 0) or 0) > 0 else 0.0,
        "negative_return": 1.0 if float(signal.get("return_pct", 0) or 0) < 0 else 0.0,
    }


def _predict_policy_adjustment(profile: PulseProfile | dict, signal: Optional[dict] = None) -> dict:
    profile = _coerce_profile(profile)
    stats = _profile_stats_from_learning(profile.name)
    confidence = min(1.0, float(stats.get("rolling_total", 0) or 0) / float(ROLLING_WINDOW_RESOLVED))
    learned = _load_policy_math()
    features = _policy_features(signal, profile)
    heads = learned["heads"]

    def score(head: str) -> float:
        weights = heads.get(head, {})
        return sum(float(weights.get(k, 0.0)) * float(v) for k, v in features.items())

    hold_score = score("hold_seconds")
    tp_score = score("take_profit_pct")
    sl_score = score("stop_loss_pct")
    gate_score = score("entry_strictness")

    hold_mult = max(0.7, min(1.45, 1.0 + (hold_score * 0.25) + (confidence * 0.10)))
    tp_mult = max(0.7, min(1.45, 1.0 + (tp_score * 0.20) + (confidence * 0.05)))
    sl_mult = max(0.7, min(1.45, 1.0 + (sl_score * 0.20) + (confidence * 0.05)))
    gate_mult = max(0.7, min(1.35, 1.0 + (gate_score * 0.20) + (confidence * 0.05)))

    return {
        "hold_multiplier": round(hold_mult, 3),
        "take_profit_multiplier": round(tp_mult, 3),
        "stop_loss_multiplier": round(sl_mult, 3),
        "entry_strictness_multiplier": round(gate_mult, 3),
    }


def recommend_trade_policy(profile: PulseProfile | dict, signal: Optional[dict] = None) -> dict:
    profile = _coerce_profile(profile)
    size = recommend_trade_size(profile, signal)
    policy = _predict_policy_adjustment(profile, signal)
    hold_scale = 2.75 if profile.regime == "momentum" else 1.00
    hold_seconds = max(8, int(round(profile.hold_seconds * policy["hold_multiplier"] * hold_scale)))
    take_profit_pct = round(profile.take_profit_pct * policy["take_profit_multiplier"], 4)
    stop_loss_pct = round(profile.stop_loss_pct * policy["stop_loss_multiplier"], 4)
    strictness = policy["entry_strictness_multiplier"]

    pace_relax = max(1.0, PACE_MULTIPLIER)
    min_edge_per_min = round(profile.min_edge_per_min * strictness * 0.70 / pace_relax, 4)
    min_equilibrium_score = round(max(0.0, profile.min_equilibrium_score * (0.70 + (strictness - 1.0) * 0.20) / (pace_relax ** 0.35)), 4)
    min_move_pct = round(max(0.0, profile.min_move_pct * (0.60 + (strictness - 1.0) * 0.20) / (pace_relax ** 0.55)), 4)
    min_pressure_alignment = round(profile.min_pressure_alignment * (0.80 + (strictness - 1.0) * 0.10), 4)
    max_spread = round(max(0.007, profile.max_spread * (2.6 - strictness) * (pace_relax ** 0.25)), 4)
    target_pnl_usd = round(float(BANKROLL) * TARGET_BANKROLL_PNL_PER_MIN * (hold_seconds / 60.0), 4)
    target_return_pct = round((target_pnl_usd / max(float(size["recommended_amount_usd"]), 1e-9)) * 100.0, 4)
    profit_floor_pct = max(take_profit_pct, min(target_return_pct, profile.take_profit_pct * 1.8))
    risk_floor_pct = max(0.01, min(profit_floor_pct * 0.90, stop_loss_pct * 1.15))

    if strictness > 1.05:
        reason = "tighten_entry"
    elif strictness < 0.95:
        reason = "loosen_entry"
    else:
        reason = "steady_entry"

    return {
        **size,
        "recommended_hold_seconds": hold_seconds,
        "recommended_take_profit_pct": round(profit_floor_pct, 4),
        "recommended_stop_loss_pct": round(risk_floor_pct, 4),
        "recommended_min_edge_per_min": min_edge_per_min,
        "recommended_min_equilibrium_score": min_equilibrium_score,
        "recommended_min_move_pct": min_move_pct,
        "recommended_min_pressure_alignment": min_pressure_alignment,
        "recommended_max_spread": max_spread,
        "entry_strictness_multiplier": strictness,
        "target_pnl_usd": target_pnl_usd,
        "target_return_pct": target_return_pct,
        "target_bankroll_pnl_per_min": TARGET_BANKROLL_PNL_PER_MIN,
        "profit_floor_pct": round(profit_floor_pct, 4),
        "reason": reason,
        "aggression_multiplier": AGGRESSION_MULTIPLIER,
        "pace_multiplier": PACE_MULTIPLIER,
    }


def rank_profiles(signals: Optional[dict] = None) -> list[dict]:
    ranked = []
    total_samples = 0
    raw_stats = {}
    for profile in PROFILES:
        local_stats = _profile_stats_from_learning(profile.name)
        arena_stats = _profile_stats_from_arena(profile.name)
        stats = _merge_stats(local_stats, arena_stats) if arena_stats.get("resolved") else local_stats
        live = _live_profile_stats(profile, signals)
        raw_stats[profile.name] = stats
        total_samples += stats["resolved"]
        stats["live_matches"] = live["matches"]
        stats["live_score"] = round(live["live_score"], 4)

    for profile in PROFILES:
        stats = raw_stats[profile.name]
        n = stats["resolved"]
        rolling_n = stats.get("rolling_total", 0)
        win_rate = stats["win_rate"]
        avg_pnl = stats["avg_pnl"]
        rolling_win_rate = stats.get("rolling_win_rate", 0.0)
        rolling_avg_pnl = stats.get("rolling_avg_pnl", 0.0)
        live_score = stats.get("live_score", 0.0)
        # Exploration bonus for under-sampled profiles.
        explore = 0.35 * math.sqrt(math.log(total_samples + 2) / (n + 1))
        rolling_weight = 0.60 if rolling_n >= 10 else 0.35
        lifetime_weight = 1.0 - rolling_weight
        if rolling_n >= 6 and rolling_avg_pnl < 0:
            live_weight = 0.02
        elif n >= 12:
            live_weight = 0.06
        elif n >= 6:
            live_weight = 0.10
        else:
            live_weight = 0.16
        momentum_bonus = 0.0
        if profile.regime == "momentum":
            momentum_bonus = min(1.5, (live["matches"] * 0.10) + max(0.0, live_score * 0.12))
        elif live["matches"] > 0:
            momentum_bonus = max(0.0, live_score * 0.04)
        score = (
            (rolling_avg_pnl * 2.0 + (rolling_win_rate / 100.0))
            * rolling_weight
            + (avg_pnl * 2.0 + (win_rate / 100.0)) * lifetime_weight
            + explore
            + (live_score * live_weight)
            + momentum_bonus
        )
        ranked.append({
            "profile": profile.to_dict(),
            "stats": stats,
            "score": round(score, 4),
            "explore": round(explore, 4),
            "rolling_weight": rolling_weight,
            "live_weight": live_weight,
            "momentum_bonus": round(momentum_bonus, 4),
        })

    ranked.sort(key=lambda item: item["score"], reverse=True)
    return ranked


def choose_profile(signals: Optional[dict] = None) -> dict:
    """Choose the next pulse profile using current learning state."""
    state = _load_state()
    ranked = rank_profiles(signals)
    if len(ranked) == 1:
        choice = ranked[0]
        chosen_reason = "single"
    else:
        gap = ranked[0]["score"] - ranked[1]["score"]
        depth = int(ranked[0]["stats"].get("resolved", 0) or 0) + int(ranked[1]["stats"].get("resolved", 0) or 0)
        choice = ranked[0]
        if gap >= 0.05:
            chosen_reason = "exploit"
        elif depth < 12:
            choice = random.choice(ranked[:2])
            chosen_reason = "near_tie_explore"
        else:
            chosen_reason = "stable_top"

    # Promote/demote based on rolling recent history when the gap is weak.
    if len(ranked) > 1:
        top = ranked[0]
        second = ranked[1]
        top_roll = top["stats"].get("rolling_avg_pnl", 0.0)
        second_roll = second["stats"].get("rolling_avg_pnl", 0.0)
        if abs(top_roll - second_roll) > 0.02 and top_roll < second_roll:
            choice = second
            chosen_reason = "rolling_demote"

    momentum_candidates = [
        candidate for candidate in ranked
        if candidate["profile"].get("regime") == "momentum"
    ]
    if momentum_candidates:
        ride_candidates = [
            candidate for candidate in momentum_candidates
            if candidate["profile"].get("name") != "spread_snap_8s"
            and int(candidate["profile"].get("hold_seconds", 0) or 0) >= 14
        ] or momentum_candidates
        best_momentum = max(
            ride_candidates,
            key=lambda item: (
                item["stats"].get("live_matches", 0),
                item["stats"].get("live_score", 0.0),
                item["score"],
            ),
        )
        tape_is_active = any(
            candidate["stats"].get("live_matches", 0) > 0
            or candidate["stats"].get("live_score", 0.0) > 0
            for candidate in momentum_candidates
        )
        if tape_is_active and (
            choice["profile"].get("regime") != "momentum"
            or best_momentum["stats"].get("live_matches", 0) >= 1
            or best_momentum["stats"].get("live_score", 0.0) >= 0.35
        ):
            choice = best_momentum
            chosen_reason = "momentum_override"

    state["chosen_profile"] = choice["profile"]["name"]
    state["chosen_reason"] = chosen_reason
    state["ranked_profiles"] = ranked
    _save_state(state)
    policy_recommendation = recommend_trade_policy(PulseProfile(**choice["profile"]), None)
    if signals:
        pulse_signals = _merged_tradeable_signals(signals)
        tradeable = [
            s for s in pulse_signals
            if str(s.get("signal_subtype") or "").strip().lower() == "price_move"
        ]
        if tradeable:
            best_signal = max(
                tradeable,
                key=lambda s: (
                    float(s.get("equilibrium_score", 0) or 0),
                    float(s.get("change_pct", 0) or 0),
                    float(s.get("pressure_alignment", 0) or 0),
                    float(s.get("volume", 0) or 0),
                    float(s.get("liquidity", 0) or 0),
                ),
            )
            policy_recommendation = recommend_trade_policy(PulseProfile(**choice["profile"]), best_signal)
    return {
        "chosen": choice["profile"],
        "reason": chosen_reason,
        "ranked": ranked,
        "recommended_trade_policy": policy_recommendation,
        "recommended_trade_size": {
            "base_amount_usd": policy_recommendation["base_amount_usd"],
            "recommended_amount_usd": policy_recommendation["recommended_amount_usd"],
            "recommended_multiplier": policy_recommendation["recommended_multiplier"],
            "reason": policy_recommendation["reason"],
        },
    }


def current_profile_name() -> str:
    state = _load_state()
    return str(state.get("chosen_profile") or "trend_continuation")


def current_profile() -> PulseProfile:
    name = current_profile_name()
    for profile in PROFILES:
        if profile.name == name:
            return profile
    return PROFILES[0]
