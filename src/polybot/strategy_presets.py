"""
Strategy Presets — Systematic Experimentation Config System
============================================================
Defines strategy presets for the dashboard's experiment runner.
Each preset maps to four tag axes: news_source, event_type, hold_time, signal_type.

The user runs ~10 paper trading sessions with different preset combinations
against a $95 bankroll, then evaluates which strategies show consistent profit.
"""

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
import json

ROOT = Path(__file__).resolve().parent
PRESETS_FILE = ROOT / ".strategy_presets.json"
SESSIONS_DIR = ROOT / "sessions"
STATE_FILE = ROOT / ".dashboard_state.json"
COMMAND_HISTORY_FILE = ROOT / "trade_commands" / "commands_history.jsonl"


@dataclass
class StrategyPreset:
    """A named strategy preset with tag axis values."""
    name: str
    description: str
    news_source: str       # e.g. "geopolitical", "crypto", "disaster", "politics"
    event_type: str        # e.g. "conflict", "market", "natural", "political"
    signal_type: str       # e.g. "velocity", "longshot", "urgency", "favorite_lay"
    hold_time: str         # e.g. "5min", "10min", "30min"
    news_keywords: list[str] = field(default_factory=list)
    min_urgency: float = 0.0
    max_price: float = 0.95
    trade_size: float = 5.0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "StrategyPreset":
        return cls(**{k: d.get(k) for k in [
            "name", "description", "news_source", "event_type",
            "signal_type", "hold_time", "news_keywords", "min_urgency",
            "max_price", "trade_size"
        ]})


@dataclass
class SessionRun:
    """Tracks a single paper trading run/session."""
    run_number: int                # 1-10
    preset_name: str
    start_time: str
    end_time: Optional[str] = None
    starting_bankroll: float = 60.0
    ending_bankroll: float = 0.0
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    total_pnl: float = 0.0
    win_rate: float = 0.0
    tags: dict = field(default_factory=lambda: {
        "news_source": "",
        "event_type": "",
        "hold_time": "",
        "signal_type": "",
    })

    def to_dict(self) -> dict:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "SessionRun":
        return cls(**{k: d.get(k) for k in [
            "run_number", "preset_name", "start_time", "end_time",
            "starting_bankroll", "ending_bankroll", "total_trades",
            "wins", "losses", "total_pnl", "win_rate", "tags",
        ]})


# ── Built-in Presets ────────────────────────────────────────────

BUILTIN_PRESETS: list[StrategyPreset] = [
    StrategyPreset(
        name="pulse",
        description="Momentum pulse scanner → side-aware trades → 3-min hold",
        news_source="pulse",
        event_type="momentum",
        signal_type="pulse",
        hold_time="3min",
        news_keywords=[],
        min_urgency=0.0,
        max_price=0.95,
        trade_size=5.0,
    ),
]


# ── Persistence Helpers ─────────────────────────────────────────

def load_presets() -> list[dict]:
    """Load presets from file, fall back to built-in defaults."""
    if PRESETS_FILE.exists():
        try:
            with open(PRESETS_FILE) as f:
                custom = json.load(f)
                if custom:
                    return custom
        except (json.JSONDecodeError, IOError):
            pass
    # Return built-in defaults
    return [p.to_dict() for p in BUILTIN_PRESETS]


def save_presets(presets: list[dict]) -> None:
    """Save custom presets to file."""
    with open(PRESETS_FILE, "w") as f:
        json.dump(presets, f, indent=2)


def get_preset_by_name(name: str) -> Optional[StrategyPreset]:
    """Look up a preset by name from built-in or saved presets."""
    all_presets = load_presets()
    for p in all_presets:
        if p["name"] == name:
            return StrategyPreset.from_dict(p)
    return None


def load_sessions() -> list[dict]:
    """Load all saved session runs."""
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    sessions_file = SESSIONS_DIR / "runs.json"
    if sessions_file.exists():
        try:
            with open(sessions_file) as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    return []


def save_sessions(sessions: list[dict]) -> None:
    """Save session runs to disk."""
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    sessions_file = SESSIONS_DIR / "runs.json"
    with open(sessions_file, "w") as f:
        json.dump(sessions, f, indent=2)


def get_next_run_number(sessions: list[dict]) -> int:
    """Get the next run number (1-10 based)."""
    if not sessions:
        return 1
    return max(s.get("run_number", 0) for s in sessions) + 1


def build_strategy_comparison(sessions: list[dict]) -> dict:
    """
    Build a strategy comparison table grouped by each tag axis.
    Returns P&L, win rate, trade count grouped by news_source, event_type, 
    hold_time, and signal_type.
    """
    if not sessions:
        return {"by_news_source": {}, "by_event_type": {}, "by_hold_time": {}, "by_signal_type": {}}

    def group_by(sessions, axis):
        grouped = {}
        for s in sessions:
            tags = s.get("tags", {})
            key = tags.get(axis, "unknown")
            if key not in grouped:
                grouped[key] = {"total_pnl": 0.0, "total_trades": 0, "wins": 0, "losses": 0}
            grouped[key]["total_pnl"] += s.get("total_pnl", 0.0)
            grouped[key]["total_trades"] += s.get("total_trades", 0)
            grouped[key]["wins"] += s.get("wins", 0)
            grouped[key]["losses"] += s.get("losses", 0)
        # Add win_rate
        for key in grouped:
            total = grouped[key]["total_trades"]
            grouped[key]["win_rate"] = round(grouped[key]["wins"] / max(total, 1) * 100, 1)
        return grouped

    return {
        "by_news_source": group_by(sessions, "news_source"),
        "by_event_type": group_by(sessions, "event_type"),
        "by_hold_time": group_by(sessions, "hold_time"),
        "by_signal_type": group_by(sessions, "signal_type"),
    }


def ensure_sessions_dir():
    """Ensure sessions directory exists."""
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)


def get_active_preset_from_state() -> Optional[StrategyPreset]:
    """Return the dashboard-selected preset, if one is active."""
    if not STATE_FILE.exists():
        return None
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except (json.JSONDecodeError, IOError):
        return None

    preset_name = state.get("active_preset")
    if not preset_name:
        return None
    return get_preset_by_name(preset_name)


def parse_hold_seconds(hold_time: str) -> Optional[int]:
    """Convert preset hold strings like '5min' to seconds."""
    if not hold_time:
        return None
    value = hold_time.strip().lower()
    try:
        if value.endswith("min"):
            return int(float(value[:-3]) * 60)
        if value.endswith("m"):
            return int(float(value[:-1]) * 60)
        if value.endswith("sec"):
            return int(float(value[:-3]))
        if value.endswith("s"):
            return int(float(value[:-1]))
    except ValueError:
        return None
    return None


def _command_signal_type(command: dict) -> str:
    metadata = command.get("metadata") or {}
    return str(command.get("signal_type") or metadata.get("signal_type") or "").lower()


def _command_text(command: dict) -> str:
    metadata = command.get("metadata") or {}
    parts = [
        command.get("market_slug"),
        command.get("slug_or_id"),
        command.get("question"),
        command.get("reason"),
        command.get("trigger_detail"),
        metadata.get("news_title"),
        metadata.get("news_source"),
        " ".join(str(v) for v in metadata.get("matched_entities", []) or []),
    ]
    return " ".join(str(p) for p in parts if p).lower()


def command_matches_preset(command: dict, preset: Optional[StrategyPreset]) -> bool:
    """Return whether a generated command belongs in the active experiment."""
    if preset is None:
        return True

    signal_type = _command_signal_type(command)
    wanted = (preset.signal_type or "").lower()
    if wanted:
        if wanted == "velocity" and not signal_type.startswith("velocity"):
            return False
        elif wanted == "longshot" and signal_type != "longshot":
            return False
        elif wanted == "favorite_lay" and signal_type != "favorite_lay":
            return False
        elif wanted == "urgency" and signal_type not in {"news_scalp", "news_buy", "leak_follow"}:
            return False
        elif wanted not in {"velocity", "longshot", "favorite_lay", "urgency"} and signal_type != wanted:
            return False

    text = _command_text(command)
    if preset.news_keywords:
        if not any(str(keyword).lower() in text for keyword in preset.news_keywords):
            return False

    price = command.get("price", command.get("estimated_price"))
    if price is not None:
        try:
            if float(price) > float(preset.max_price):
                return False
        except (TypeError, ValueError):
            pass

    urgency = command.get("urgency_score") or (command.get("metadata") or {}).get("urgency_score")
    if urgency is not None:
        try:
            if float(urgency) < float(preset.min_urgency):
                return False
        except (TypeError, ValueError):
            pass

    return True


def apply_preset_to_command(command: dict, preset: Optional[StrategyPreset]) -> dict:
    """Apply preset sizing and hold-time values to a command copy."""
    if preset is None:
        return dict(command)

    updated = dict(command)
    amount = float(updated.get("amount_usd", preset.trade_size or 5.0))
    updated["amount_usd"] = amount

    price = updated.get("price", updated.get("estimated_price"))
    if price:
        try:
            updated["shares"] = round(amount / float(price), 2)
        except (TypeError, ValueError, ZeroDivisionError):
            pass

    hold_seconds = parse_hold_seconds(preset.hold_time)
    if hold_seconds:
        updated["hold_seconds"] = hold_seconds

    metadata = dict(updated.get("metadata") or {})
    metadata["active_preset"] = preset.name
    metadata["preset_tags"] = {
        "news_source": preset.news_source,
        "event_type": preset.event_type,
        "hold_time": preset.hold_time,
        "signal_type": preset.signal_type,
    }
    updated["metadata"] = metadata
    return updated


def filter_commands_for_preset(commands: list[dict], preset: Optional[StrategyPreset]) -> list[dict]:
    """Apply active preset filtering and command-level preset overrides."""
    filtered = []
    for command in commands:
        if command_matches_preset(command, preset):
            filtered.append(apply_preset_to_command(command, preset))
    return filtered


def append_command_history(commands: list[dict], dry_run: bool, preset_name: str = "") -> None:
    """Record command generation so dry-run sessions have measurable output."""
    COMMAND_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    pulse_profile = ""
    if commands:
        pulse_profile = str(commands[0].get("pulse_profile") or commands[0].get("metadata", {}).get("pulse_profile") or "")
    entry = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dry_run": dry_run,
        "preset": preset_name,
        "pulse_profile": pulse_profile,
        "total_signals": len(commands),
        "commands": commands,
    }
    with open(COMMAND_HISTORY_FILE, "a") as f:
        f.write(json.dumps(entry, default=str) + "\n")


def command_count_since(start_time: str, preset_name: str = "") -> int:
    """Count generated dry-run commands after a session start time."""
    if not COMMAND_HISTORY_FILE.exists() or not start_time:
        return 0
    try:
        start_dt = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
    except ValueError:
        return 0

    total = 0
    with open(COMMAND_HISTORY_FILE) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
                ts = datetime.fromisoformat(entry.get("generated_at", "").replace("Z", "+00:00"))
            except (json.JSONDecodeError, ValueError):
                continue
            if ts < start_dt:
                continue
            if preset_name and entry.get("preset") and entry.get("preset") != preset_name:
                continue
            total += int(entry.get("total_signals", 0))
    return total
