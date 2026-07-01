#!/usr/bin/env python3
"""
Polymarket News-Scalp Bot — Web Dashboard + Control Panel
==========================================================
Flask app serving a single-page dashboard on port 8765.
Reads bot state from files (logs, signals, trade history) and
MCP paper trader snapshots. Provides control actions.
"""
import json
import logging
import os
import signal
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from flask import Flask, jsonify, request, render_template

from config import BANKROLL, ROOT as PROJECT_ROOT
from strategy_presets import (
    command_count_since,
    load_presets,
    save_presets,
    get_preset_by_name,
    load_sessions,
    save_sessions,
    get_next_run_number,
    build_strategy_comparison,
    StrategyPreset,
)
from strategy_learner import build_learning_summary, reset_learning_episode, session_learning_stats
from strategy_arena import build_arena_summary, reset_arena_state, start_new_arena_episode

# ── Paths ───────────────────────────────────────────────────────
ROOT = PROJECT_ROOT
LOG_DIR = ROOT / "logs"
SIGNALS_DIR = ROOT / "signals_out"
TRADE_LOG = ROOT / "trade_history.jsonl"
SCALP_LOG = ROOT / "scalp_history.jsonl"
BALANCE_FILE = SIGNALS_DIR / "paper_balance.json"
SIGNALS_FILE = SIGNALS_DIR / "latest_signals.json"
STATE_FILE = ROOT / ".dashboard_state.json"
PID_FILE = ROOT / ".bot_pid"
ISRAEL_DASHBOARD_FILE = ROOT / "trade_commands" / "israel_dashboard.json"
LATEST_COMMANDS_FILE = ROOT / "trade_commands" / "latest_commands.json"
LATEST_DECISION_FILE = SIGNALS_DIR / "latest_trade_decision.json"
DRY_RUN_INTERVAL_SECONDS = 4

PAPER_DB = Path(os.path.expanduser("~/.pm-trader/default/paper.db"))
BACKUP_DIR = ROOT / "backups" / "runtime"
RUNTIME_BACKUP_PATHS = (
    ("dashboard_state", STATE_FILE),
    ("dry_run_learning", ROOT / "sessions" / "dry_run_learning.json"),
    ("dry_run_learning_events", ROOT / "sessions" / "dry_run_learning_events.jsonl"),
    ("episode_events", ROOT / "sessions" / "episode_events.jsonl"),
    ("learning_summary", ROOT / "sessions" / "learning_summary.json"),
    ("pulse_tuner", ROOT / "sessions" / "pulse_tuner.json"),
    ("strategy_arena", ROOT / "sessions" / "strategy_arena.json"),
    ("strategy_arena_events", ROOT / "sessions" / "strategy_arena_events.jsonl"),
    ("runs", ROOT / "sessions" / "runs.json"),
    ("trade_history", ROOT / "trade_history.jsonl"),
    ("scalp_history", ROOT / "scalp_history.jsonl"),
    ("latest_commands", ROOT / "trade_commands" / "latest_commands.json"),
    ("commands_history", ROOT / "trade_commands" / "commands_history.jsonl"),
    ("latest_signals", ROOT / "signals_out" / "latest_signals.json"),
    ("latest_trade_decision", ROOT / "signals_out" / "latest_trade_decision.json"),
    ("paper_db", PAPER_DB),
)

def classify_headline_openrouter(
    headline: str,
    context: str,
    watchlist_labels: list[str],
) -> dict:
    """Classify a news headline via OpenRouter free model.

    Returns a dict with: is_geopolitical, is_sports, matched_labels,
    urgency, confidence, reasoning. Falls back to conservative defaults
    if the LLM call fails.
    """
    labels_str = ", ".join(watchlist_labels) if watchlist_labels else "any"
    context_notes = {
        "israel_iran_monitor": (
            "Watch for: nuclear threats, missile strikes, invasion, "
            "regime change, ceasefire, diplomatic shifts, military clashes."
        ),
        "general": "Classify any market-moving news.",
    }
    context_note = context_notes.get(context, context_notes["general"])

    system_prompt = (
        "You are a financial news classifier for a Polymarket trading bot. "
        "Your job is to determine if a headline is (a) geopolitical news relevant to "
        "specific prediction markets, or (b) sports/entertainment noise that looks "
        "similar but has no market impact.\n\n"
        f"Task context: {context_note}\n\n"
        f"Relevant markets: {labels_str}\n\n"
        "Return ONLY a JSON object with these exact keys:\n"
        '  "is_geopolitical": boolean,\n'
        '  "is_sports": boolean,\n'
        '  "matched_labels": ["<label>", ...] (from markets list, empty if none),\n'
        '  "urgency": "high" | "medium" | "low",\n'
        '  "confidence": 0.0-1.0,\n'
        '  "reasoning": "one short sentence"\n\n'
        "Rules:\n"
        "- Sports + politics (e.g. athlete protest at sports event) → is_sports=false, is_geopolitical=true\n"
        "- Pure sports scores/transfers → is_sports=true, is_geopolitical=false\n"
        "- Match the label that is most directly affected by the headline\n"
        "- Do NOT invent labels not in the provided markets list\n"
    )
    user_prompt = f'Headline: "{headline}"\nMarkets: {labels_str}'

    try:
        import os
        import urllib.request
        base_url = os.environ.get(
            "OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"
        )
        api_key = os.environ.get("OPENROUTER_API_KEY", "")
        if not api_key:
            logger.warning("OPENROUTER_API_KEY missing, using fallback classification")
            return _fallback_classify(headline, watchlist_labels)

        payload = json.dumps({
            "model": "stepfun/step-3.7-flash:free",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.1,
            "max_tokens": 200,
        }).encode()

        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            body = json.loads(resp.read().decode())

        content = (
            body.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
        )
        # Strip code fences if present
        if content.startswith("```"):
            content = content.split("\n", 1)[-1]
            if content.endswith("```"):
                content = content[:-3]
            content = content.strip()

        parsed = json.loads(content)
        # Validate required keys
        if "is_geopolitical" not in parsed:
            raise ValueError("missing is_geopolitical")
        parsed.setdefault("is_sports", False)
        parsed.setdefault("matched_labels", [])
        parsed.setdefault("urgency", "low")
        parsed.setdefault("confidence", 0.5)
        parsed.setdefault("reasoning", "")
        return parsed

    except Exception as e:
        logger.debug(f"OpenRouter classify failed: {e}")
        return _fallback_classify(headline, watchlist_labels)


def _fallback_classify(headline: str, watchlist_labels: list[str]) -> dict:
    """Keyword heuristic fallback when LLM is unavailable."""
    text = headline.lower()
    sports_terms = {
        "world cup", "fifa", "match", "lineup", "lineups", "prediction",
        "score", "tournament", "semi-final", "penalty", "goal", "salah",
        "stadium", "knockout", "highlights", "squad", "preview",
    }
    is_sports = any(t in text for t in sports_terms)
    geo_terms = {
        "iran", "israel", "netanyahu", "nuclear", "missile", "strike",
        "hezbollah", "hamas", "iaea", "ceasefire", "syria", "gaza",
        "invad", "regime", "knesset", "lebanon", "turkey", "turkey",
    }
    is_geo = any(t in text for t in geo_terms)
    matched = [
        lbl for lbl in watchlist_labels
        if any(t in text for t in geo_terms)
    ] if is_geo else []
    return {
        "is_geopolitical": is_geo and not is_sports,
        "is_sports": is_sports,
        "matched_labels": matched,
        "urgency": "high" if is_geo else "low",
        "confidence": 0.35,
        "reasoning": "fallback heuristic",
    }


SIGNALS_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.jinja_env.auto_reload = True


@app.after_request
def add_no_cache_headers(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

# ── State Management ────────────────────────────────────────────

def load_state() -> dict:
    """Load persistent dashboard state."""
    default = {
        "bot_running": False,
        "dry_run": True,
        "trade_size": 5.0,
        "start_time": None,
        "pid": None,
        # Strategy experiment fields
        "session_active": False,
        "session_run_number": 0,
        "active_preset": "",
        "session_bankroll_start": float(BANKROLL),
        "session_bankroll_current": float(BANKROLL),
        "session_trades": 0,
        "session_wins": 0,
        "session_losses": 0,
        "session_breakevens": 0,
        "episode_resets": 0,
        "last_episode_reset": None,
    }
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE) as f:
                return {**default, **json.load(f)}
        except (json.JSONDecodeError, IOError):
            pass
    return default


def save_state(state: dict):
    """Persist dashboard state."""
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def _clear_path(path: Path) -> None:
    with suppress(FileNotFoundError, IsADirectoryError, OSError):
        path.unlink()


def _truncate_json_file(path: Path, empty_payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(empty_payload, f, indent=2)


def _optional_float(value, default: Optional[float] = None) -> Optional[float]:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _optional_bool(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _backup_destination(root: Path, label: str, source: Path) -> Path:
    try:
        relative = source.resolve().relative_to(ROOT.resolve())
        return root / relative
    except ValueError:
        suffix = source.name or label
        return root / "external" / f"{label}_{suffix}"


def create_runtime_backup(reason: str = "manual") -> dict:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_root = BACKUP_DIR / timestamp
    backup_root.mkdir(parents=True, exist_ok=True)

    copied = []
    missing = []
    errors = []
    for label, source in RUNTIME_BACKUP_PATHS:
        try:
            if not source.exists() or not source.is_file():
                missing.append({"label": label, "path": str(source)})
                continue
            destination = _backup_destination(backup_root, label, source)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
            copied.append({
                "label": label,
                "source": str(source),
                "backup": str(destination),
                "bytes": destination.stat().st_size,
            })
        except OSError as exc:
            errors.append({"label": label, "path": str(source), "error": str(exc)})

    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "reason": reason,
        "root": str(ROOT),
        "backup_dir": str(backup_root),
        "copied": copied,
        "missing": missing,
        "errors": errors,
    }
    with open(backup_root / "manifest.json", "w") as f:
        json.dump(manifest, f, indent=2)
    return manifest


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(row[0]) for row in rows}


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(row[1]) for row in rows}


def reset_paper_db(bankroll: float) -> dict:
    if not PAPER_DB.exists():
        return {"ok": True, "skipped": True, "reason": "paper db missing"}

    conn = sqlite3.connect(str(PAPER_DB))
    try:
        tables = _table_names(conn)
        deleted_tables = []
        for table_name in ("trades", "positions", "orders", "fills"):
            if table_name in tables:
                conn.execute(f"DELETE FROM {table_name}")
                deleted_tables.append(table_name)

        account_reset = False
        if "account" in tables:
            columns = _table_columns(conn, "account")
            assignments = []
            values = []
            if "cash" in columns:
                assignments.append("cash = ?")
                values.append(float(bankroll))
            if "starting_balance" in columns:
                assignments.append("starting_balance = ?")
                values.append(float(bankroll))
            if "updated_at" in columns:
                assignments.append("updated_at = ?")
                values.append(datetime.now(timezone.utc).isoformat())
            if assignments:
                conn.execute(f"UPDATE account SET {', '.join(assignments)}", values)
                account_reset = True

        conn.commit()
        return {
            "ok": True,
            "skipped": False,
            "deleted_tables": deleted_tables,
            "account_reset": account_reset,
        }
    finally:
        conn.close()


def reset_runtime_state(
    bankroll: float,
    *,
    clear_paper_db: bool = False,
    yolo_multiplier: Optional[float] = None,
) -> dict:
    """Reset learner, arena, sessions, and command/trade artifacts to a clean slate."""
    # Stop the live loop first so it does not repopulate files while we clear them.
    with suppress(Exception):
        stop_bot()
    time.sleep(1)

    state = load_state()
    state["session_active"] = False
    state["session_run_number"] = 0
    state["active_preset"] = ""
    state["session_trades"] = 0
    state["session_wins"] = 0
    state["session_losses"] = 0
    state["session_breakevens"] = 0
    state["episode_resets"] = 0
    state["last_episode_reset"] = None
    state["session_bankroll_start"] = bankroll
    state["session_bankroll_current"] = bankroll
    save_state(state)

    # Session and arena state used by the learner and bot orchestration.
    _truncate_json_file(ROOT / "sessions" / "dry_run_learning.json", {"open_positions": [], "resolved_positions": [], "last_updated": None})
    _truncate_json_file(ROOT / "sessions" / "strategy_arena.json", {"version": 1, "bankroll_start": bankroll, "created_at": datetime.now(timezone.utc).isoformat(), "last_updated": datetime.now(timezone.utc).isoformat(), "cycles": 0, "shared_learning": {"version": 1, "samples": 0, "wins": 0, "losses": 0, "pnl": 0.0, "broadcasts": 0, "by_setup": {}, "by_market": {}, "recent_wins": [], "last_updated": None, "legacy_position_ids": []}, "runs": {}})
    _truncate_json_file(ROOT / "sessions" / "pulse_tuner.json", {})
    _truncate_json_file(ROOT / "sessions" / "learning_summary.json", {})
    _clear_path(ROOT / "sessions" / "dry_run_learning_events.jsonl")
    _clear_path(ROOT / "sessions" / "strategy_arena_events.jsonl")
    _clear_path(ROOT / "trade_history.jsonl")
    _clear_path(ROOT / "scalp_history.jsonl")
    _clear_path(ROOT / "trade_commands" / "commands_history.jsonl")
    _clear_path(LATEST_COMMANDS_FILE)
    _clear_path(LATEST_DECISION_FILE)
    _clear_path(SIGNALS_FILE)
    _clear_path(BALANCE_FILE)
    _clear_path(ISRAEL_DASHBOARD_FILE)
    paper_db_reset = None
    if clear_paper_db:
        paper_db_reset = reset_paper_db(bankroll)

    # Reset experiment session bookkeeping separately from operational state.
    save_sessions([])
    arena = reset_arena_state(bankroll, yolo_multiplier=yolo_multiplier)

    return {
        "ok": True,
        "message": "Fresh slate reset complete",
        "bankroll": bankroll,
        "arena": arena,
        "paper_db_reset": paper_db_reset,
    }


def is_bot_alive(pid: int | None) -> bool:
    """Check if the bot process is actually running."""
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def get_child_pid(parent_pid: int | None) -> int | None:
    """Best-effort lookup for a live child process of the supervisor."""
    if parent_pid is None:
        return None
    children_path = Path(f"/proc/{parent_pid}/task/{parent_pid}/children")
    try:
        raw = children_path.read_text().strip()
    except OSError:
        return None
    if not raw:
        return None
    for token in raw.split():
        try:
            child_pid = int(token)
        except ValueError:
            continue
        if is_bot_alive(child_pid):
            return child_pid
    return None


# ── Data Readers ────────────────────────────────────────────────

def read_balance() -> dict:
    """Read paper account balance from paper.db (preferred) or snapshot file."""
    # Try paper.db first for live data
    if PAPER_DB.exists():
        try:
            conn = sqlite3.connect(str(PAPER_DB))
            conn.row_factory = sqlite3.Row
            # Get account balance
            acc = conn.execute("SELECT * FROM account LIMIT 1").fetchone()
            if acc:
                cash = acc["cash"]
                starting = acc["starting_balance"]
                # Sum position costs
                pos_costs = conn.execute("SELECT COALESCE(SUM(total_cost), 0) FROM positions WHERE is_resolved = 0").fetchone()[0]
                # Sum realized PnL
                realized = conn.execute("SELECT COALESCE(SUM(realized_pnl), 0) FROM positions").fetchone()[0]
                pos_value = cash + pos_costs - starting + realized  # approximate
                conn.close()
                return {
                    "cash": round(cash, 2),
                    "starting_balance": starting,
                    "positions_value": round(pos_costs, 2),
                    "pnl": round(cash + pos_costs - starting + realized, 2),
                    "total_value": round(cash + pos_costs, 2),
                }
            conn.close()
        except Exception:
            pass

    # Fallback to snapshot file
    if BALANCE_FILE.exists():
        try:
            with open(BALANCE_FILE) as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    return {"cash": 0, "starting_balance": float(BANKROLL), "positions_value": 0, "pnl": 0}


def read_paper_db_positions() -> list[dict]:
    """Read open positions directly from paper.db."""
    if not PAPER_DB.exists():
        return []
    try:
        conn = sqlite3.connect(str(PAPER_DB))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM positions WHERE is_resolved = 0 ORDER BY total_cost DESC"
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def read_paper_db_trades(limit: int = 20) -> list[dict]:
    """Read recent trades directly from paper.db."""
    if not PAPER_DB.exists():
        return []
    try:
        conn = sqlite3.connect(str(PAPER_DB))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def read_trade_history(limit: int = 20) -> list[dict]:
    """Read last N trades from trade_history.jsonl."""
    trades = []
    files = sorted(
        [f for f in [TRADE_LOG, SCALP_LOG] if f.exists()],
        key=lambda x: x.stat().st_mtime,
        reverse=True,
    )
    for f in files:
        try:
            with open(f) as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        try:
                            trades.append(json.loads(line))
                        except json.JSONDecodeError:
                            pass
        except IOError:
            pass
    return trades[-limit:]


def read_latest_signals() -> dict:
    """Read latest generated signals."""
    if SIGNALS_FILE.exists():
        try:
            with open(SIGNALS_FILE) as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    return {"scanned": 0, "pulse_signals": [], "velocity_signals": []}


def read_latest_commands() -> list[dict]:
    """Read latest bot or monitor trade commands."""
    if not LATEST_COMMANDS_FILE.exists():
        return []
    try:
        with open(LATEST_COMMANDS_FILE) as f:
            payload = json.load(f)
    except (json.JSONDecodeError, IOError):
        return []
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if isinstance(payload.get("commands"), list):
            return payload["commands"]
        if isinstance(payload.get("signals"), list):
            return payload["signals"]
        if isinstance(payload.get("plan"), list):
            return payload["plan"]
    return []


def read_latest_decision() -> dict:
    """Read the latest raw-to-actionable trade decision funnel."""
    if not LATEST_DECISION_FILE.exists():
        return {
            "total_trades": 0,
            "signal_summary": {
                "raw_trade_candidates": 0,
                "target_met_candidates": 0,
                "filtered_trades": 0,
                "active_preset": "",
                "pulse_profile": "",
            },
        }
    try:
        with open(LATEST_DECISION_FILE) as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        return {
            "total_trades": 0,
            "signal_summary": {
                "raw_trade_candidates": 0,
                "target_met_candidates": 0,
                "filtered_trades": 0,
                "active_preset": "",
                "pulse_profile": "",
            },
        }


def read_bot_logs(lines: int = 200) -> str:
    """Read the most recent bot log file."""
    log_files = sorted(LOG_DIR.glob("bot_*.log"), key=lambda x: x.stat().st_mtime, reverse=True)
    if log_files:
        with open(log_files[0]) as f:
            all_lines = f.readlines()
            return "".join(all_lines[-lines:])
    return "No bot logs found."


def read_runner_logs(lines: int = 200) -> str:
    """Read the most recent runner log file."""
    log_files = sorted(LOG_DIR.glob("runner_*.log"), key=lambda x: x.stat().st_mtime, reverse=True)
    if log_files:
        with open(log_files[0]) as f:
            all_lines = f.readlines()
            return "".join(all_lines[-lines:])
    return ""


def sync_active_session_state(state: dict) -> dict:
    """Update active dry-run session counters from generated command history."""
    if not state.get("session_active"):
        return state

    sessions = load_sessions()
    current = next(
        (s for s in sessions if s.get("run_number") == state.get("session_run_number")),
        None,
    )
    if not current:
        return state

    learned = session_learning_stats(
        current.get("start_time", ""),
        state.get("active_preset", ""),
    )
    if learned.get("total_trades", 0) > 0:
        state["session_trades"] = learned["total_trades"]
        state["session_wins"] = learned["wins"]
        state["session_losses"] = learned["losses"]
        state["session_breakevens"] = learned.get("breakevens", 0)
        state["session_bankroll_current"] = round(
            float(state.get("session_bankroll_start", float(BANKROLL))) + learned["pnl"],
            4,
        )
        save_state(state)
        return state

    generated = command_count_since(
        current.get("start_time", ""),
        state.get("active_preset", ""),
    )
    if generated > state.get("session_trades", 0):
        state["session_trades"] = generated
        save_state(state)
    return state


def get_active_news() -> list[dict]:
    """Extract recent news items from bot logs."""
    log_text = read_bot_logs(100)
    headlines = []
    for line in log_text.split("\n"):
        if "urgency_score" in line or "[0." in line:
            if ":" in line:
                headlines.append({"text": line.strip(), "time": ""})
    return headlines[-10:]


def read_israel_dashboard() -> dict:
    """Read the Israel monitor dashboard state file."""
    if ISRAEL_DASHBOARD_FILE.exists():
        try:
            with open(ISRAEL_DASHBOARD_FILE) as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    return {
        "updated_at": None,
        "watchlist": [],
        "spikes": [],
        "positions": [],
        "recent_news": [],
        "recent_signals": [],
    }


def compute_win_stats(trades: list[dict]) -> dict:
    """Compute win rate and streak from trade history."""
    completed = [t for t in trades if t.get("result") and t["result"].get("ok")]
    total = len(completed)
    if total == 0:
        return {"win_rate": 0, "wins": 0, "losses": 0, "breakevens": 0, "total_trades": 0, "streak": 0}

    # Paper trader trades with pnl
    wins = 0
    losses = 0
    breakevens = 0
    for t in completed:
        result = t.get("result", {})
        pnl = result.get("pnl", result.get("profit", 0))
        if pnl and pnl > 0:
            wins += 1
        elif pnl and pnl < 0:
            losses += 1
        else:
            breakevens += 1

    # Streak from recent trades
    streak = 0
    for t in reversed(completed):
        result = t.get("result", {})
        pnl = result.get("pnl", result.get("profit", 0))
        if pnl and pnl > 0:
            if streak >= 0:
                streak += 1
            else:
                break
        elif pnl and pnl < 0:
            if streak <= 0:
                streak -= 1
            else:
                break
        else:
            continue

    return {
        "win_rate": round(wins / max(total - breakevens, 1) * 100, 1),
        "wins": wins,
        "losses": losses,
        "breakevens": breakevens,
        "total_trades": total,
        "streak": streak,
    }


def get_bot_status() -> dict:
    """Get comprehensive bot status."""
    state = load_state()
    supervisor_pid = state.get("supervisor_pid") or state.get("pid")
    worker_pid = state.get("worker_pid")
    alive = is_bot_alive(supervisor_pid)
    worker_alive = is_bot_alive(worker_pid)
    if alive and not worker_alive:
        worker_pid = get_child_pid(supervisor_pid) or worker_pid
        worker_alive = is_bot_alive(worker_pid)

    # Update state if process died
    if state.get("bot_running") and not alive:
        state["bot_running"] = False
        state["pid"] = None
        state["supervisor_pid"] = None
        state["worker_pid"] = None
        save_state(state)

    uptime = 0
    if alive and state.get("start_time"):
        uptime = time.time() - state["start_time"]

    return {
        "running": alive,
        "dry_run": state.get("dry_run", True),
        "trade_size": state.get("trade_size", 5.0),
        "uptime_seconds": int(uptime),
        "uptime_display": f"{int(uptime // 3600)}h {int((uptime % 3600) // 60)}m {int(uptime % 60)}s" if uptime > 0 else "stopped",
        "start_time": state.get("start_time"),
        "pid": supervisor_pid,
        "supervisor_pid": supervisor_pid,
        "worker_pid": worker_pid,
        "worker_running": worker_alive,
    }


# ── Bot Process Management ──────────────────────────────────────

def start_bot(dry_run: bool = True) -> dict:
    """Start the scanner experiment runner as a background process."""
    state = load_state()
    if not state.get("active_preset"):
        state["active_preset"] = "pulse"

    # Kill existing if any
    old_pid = state.get("supervisor_pid") or state.get("pid")
    if is_bot_alive(old_pid):
        return {"ok": False, "error": "Bot is already running"}

    # Build command
    cmd = [
        sys.executable, str(ROOT / "runner_supervisor.py"),
        "--interval", str(DRY_RUN_INTERVAL_SECONDS if dry_run else 900),
    ]
    if dry_run:
        cmd.append("--dry-run")

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        state["bot_running"] = True
        state["dry_run"] = dry_run
        state["pid"] = proc.pid
        state["supervisor_pid"] = proc.pid
        state["worker_pid"] = None
        state["start_time"] = time.time()
        save_state(state)

        return {"ok": True, "pid": proc.pid, "dry_run": dry_run}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def stop_bot() -> dict:
    """Stop the running bot process."""
    state = load_state()
    pid = state.get("supervisor_pid") or state.get("pid")
    worker_pid = state.get("worker_pid")

    if not pid or not is_bot_alive(pid):
        if worker_pid and is_bot_alive(worker_pid):
            try:
                os.kill(worker_pid, signal.SIGTERM)
                time.sleep(1.0)
                if is_bot_alive(worker_pid):
                    os.kill(worker_pid, signal.SIGKILL)
            except Exception:
                pass
        state["bot_running"] = False
        state["pid"] = None
        state["supervisor_pid"] = None
        state["worker_pid"] = None
        save_state(state)
        return {"ok": True, "message": "Bot was not running"}

    try:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except Exception:
            os.kill(pid, signal.SIGTERM)
        time.sleep(2.0)
        if is_bot_alive(pid):
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except Exception:
                os.kill(pid, signal.SIGKILL)
        if worker_pid and is_bot_alive(worker_pid):
            os.kill(worker_pid, signal.SIGKILL)
    except Exception as e:
        return {"ok": False, "error": str(e)}

    state["bot_running"] = False
    state["pid"] = None
    state["supervisor_pid"] = None
    state["worker_pid"] = None
    state["start_time"] = None
    save_state(state)
    return {"ok": True, "message": "Bot stopped"}


def force_scan() -> dict:
    """Run a single scanner experiment cycle."""
    cmd = [
        sys.executable, str(ROOT / "unified_runner.py"), "--dry-run",
    ]
    try:
        result = subprocess.run(
            cmd,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        return {
            "ok": True,
            "stdout": result.stdout[-2000:],
            "stderr": result.stderr[-1000:],
            "returncode": result.returncode,
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Scan timed out after 120s"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ── API Routes ──────────────────────────────────────────────────

@app.route("/")
def index():
    """Serve the single-page dashboard."""
    return render_template("index.html")


@app.route("/api/classify", methods=["POST"])
def api_classify():
    """LLM headline classification via OpenRouter.
    
    Request JSON:
        headline: str
        context: str (e.g. "israel_iran_monitor", "general")
        watchlist_labels: list[str] (market labels for routing)

    Response JSON:
        is_geopolitical: bool
        is_sports: bool
        matched_labels: list[str] (which watchlist markets this affects)
        urgency: str ("high", "medium", "low")
        confidence: float (0-1)
        reasoning: str (one-line explanation)
    """
    data = request.get_json(silent=True) or {}
    headline = (data.get("headline") or "").strip()
    context = data.get("context", "general")
    watchlist = data.get("watchlist_labels", [])

    if not headline:
        return jsonify({"error": "headline required"}), 400

    result = classify_headline_openrouter(
        headline=headline,
        context=context,
        watchlist_labels=watchlist,
    )
    return jsonify(result)


@app.route("/api/status")
def api_status():
    """Get bot status + balance + win stats."""
    balance = read_balance()
    trades = read_trade_history(50)
    win_stats = compute_win_stats(trades)
    bot_status = get_bot_status()
    signals = read_latest_signals()
    decision = read_latest_decision()
    learning = build_learning_summary(save=False)
    arena = build_arena_summary()
    state = sync_active_session_state(load_state())
    current_profile = (decision.get("signal_summary") or {}).get("pulse_profile", "")
    open_positions = read_paper_db_positions()

    # Extract recent signal summaries
    signal_summaries = []
    merged_signals = (signals.get("pulse_signals", []) or []) + (signals.get("velocity_signals", []) or [])
    for s in merged_signals[:12]:
        signal_summaries.append({
            "type": s.get("signal_subtype") or s.get("signal_type") or "signal",
            "market": s.get("slug", s.get("question", ""))[:60],
            "outcome": s.get("outcome", "Yes"),
            "price": s.get("price", s.get("new_price", 0)),
            "change_pct": s.get("change_pct", 0),
            "score": s.get("equilibrium_score", 0),
            "pressure": s.get("book_pressure_score", 0),
            "imbalance": s.get("book_imbalance", 0),
            "spread": s.get("spread", 0),
            "source": s.get("price_source", ""),
            "trend_delta_pct": s.get("trend_delta_pct", 0),
            "trend_slope_pct_per_min": s.get("trend_slope_pct_per_min", 0),
            "trend_persistence": s.get("trend_persistence", 0),
            "trend_sample_count": s.get("trend_sample_count", 0),
        })

    for c in read_latest_commands()[:10]:
        metadata = c.get("metadata") or {}
        signal_summaries.append({
            "type": c.get("signal_type") or metadata.get("signal_type") or c.get("action", "command"),
            "market": c.get("market_slug") or c.get("slug_or_id") or c.get("slug") or "",
            "outcome": c.get("outcome", ""),
            "price": c.get("price", c.get("estimated_price", c.get("current_price", 0))),
            "change_pct": c.get("change_pct", 0),
            "pressure": metadata.get("book_pressure_score", 0),
            "imbalance": metadata.get("book_imbalance", 0),
            "spread": metadata.get("spread", 0),
            "source": metadata.get("price_source", ""),
        })

    return jsonify({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "bot": bot_status,
        "balance": {
            "cash": balance.get("cash", 0),
            "starting_balance": balance.get("starting_balance", float(BANKROLL)),
            "positions_value": balance.get("positions_value", 0),
            "total_value": balance.get("total_value", balance.get("cash", 0) + balance.get("positions_value", 0)),
            "pnl": balance.get("pnl", 0),
        },
        "win_stats": win_stats,
        "signals": signal_summaries[:10],
        "decision": decision,
        "pulse_profile": current_profile,
        "learning": learning,
        "arena": arena,
        "signal_count": {
            "pulse": len(signals.get("pulse_signals", [])),
            "velocity": len(signals.get("velocity_signals", [])),
            "tradeable": len(merged_signals),
        },
        "open_positions": open_positions[:12],
        "strategy_session": {
            "active": state.get("session_active", False),
            "run_number": state.get("session_run_number", 0),
            "preset": state.get("active_preset", ""),
            "pulse_profile": current_profile,
            "bankroll_start": state.get("session_bankroll_start", float(BANKROLL)),
            "bankroll_current": state.get("session_bankroll_current", float(BANKROLL)),
            "pnl": state.get("session_bankroll_current", float(BANKROLL)) - state.get("session_bankroll_start", float(BANKROLL)),
            "trades": state.get("session_trades", 0),
            "wins": state.get("session_wins", 0),
            "losses": state.get("session_losses", 0),
            "breakevens": state.get("session_breakevens", 0),
            "episode_resets": state.get("episode_resets", 0),
            "last_episode_reset": state.get("last_episode_reset"),
        },
    })


@app.route("/api/trades")
def api_trades():
    """Get recent trade history from paper.db (preferred) or JSONL fallback."""
    db_trades = read_paper_db_trades(20)
    if db_trades:
        enriched = []
        for t in db_trades:
            enriched.append({
                "time": t.get("created_at", "")[:19],
                "action": t.get("side", ""),
                "market": t.get("market_slug", "")[:50],
                "outcome": t.get("outcome", ""),
                "amount": t.get("amount_usd", 0),
                "shares": t.get("shares", 0),
                "avg_price": t.get("avg_price", 0),
                "fee": t.get("fee", 0),
                "reason": f"{t.get('order_type', '')}",
                "result": "ok" if t.get("id") else "fail",
            })
        return jsonify({"trades": enriched})

    # Fallback to JSONL
    trades = read_trade_history(20)
    enriched = []
    for t in trades:
        enriched.append({
            "time": t.get("timestamp", "")[:19],
            "action": t.get("action", ""),
            "market": t.get("market_slug", "")[:50],
            "outcome": t.get("outcome", ""),
            "amount": t.get("amount_usd", 0),
            "reason": t.get("reason", t.get("signal_type", "")),
            "result": "ok" if t.get("result", {}).get("ok") else "fail",
        })
    return jsonify({"trades": enriched})


@app.route("/api/positions")
def api_positions():
    """Get open positions from paper.db with full details."""
    positions = read_paper_db_positions()
    if positions:
        enriched = []
        for p in positions:
            enriched.append({
                "market_slug": p.get("market_slug", ""),
                "question": p.get("market_question", "")[:80],
                "outcome": p.get("outcome", ""),
                "shares": round(p.get("shares", 0), 2),
                "avg_entry_price": round(p.get("avg_entry_price", 0), 4),
                "total_cost": round(p.get("total_cost", 0), 2),
                "realized_pnl": round(p.get("realized_pnl", 0), 2),
            })
        return jsonify({"positions": enriched, "source": "paper.db"})

    # Fallback
    balance = read_balance()
    positions = balance.get("data", [])
    return jsonify({"positions": positions, "source": "snapshot"})


@app.route("/api/logs")
def api_logs():
    """Get recent bot and runner logs."""
    lines = request.args.get("lines", 200, type=int)
    return jsonify({
        "bot_logs": read_bot_logs(lines),
        "runner_logs": read_runner_logs(lines),
    })


@app.route("/api/news")
def api_news():
    """Get active news headlines being monitored."""
    headlines = get_active_news()
    return jsonify({"headlines": headlines[-15:]})


@app.route("/api/israel")
def api_israel():
    """Get Israel/Iran conflict monitor dashboard data."""
    data = read_israel_dashboard()
    return jsonify(data)


@app.route("/api/control/start", methods=["POST"])
def api_start():
    """Start the bot."""
    data = request.get_json(silent=True) or {}
    dry_run = data.get("dry_run", True)
    result = start_bot(dry_run=dry_run)
    return jsonify(result)


@app.route("/api/control/stop", methods=["POST"])
def api_stop():
    """Stop the bot."""
    result = stop_bot()
    return jsonify(result)


@app.route("/api/control/dry-run", methods=["POST"])
def api_toggle_dry_run():
    """Toggle dry-run mode."""
    state = load_state()
    data = request.get_json(silent=True) or {}
    if "enabled" in data:
        state["dry_run"] = data["enabled"]
    else:
        state["dry_run"] = not state.get("dry_run", True)
    save_state(state)

    # If bot is running, restart with new mode
    old_pid = state.get("supervisor_pid") or state.get("pid")
    if is_bot_alive(old_pid):
        stop_bot()
        time.sleep(1)
        start_bot(dry_run=state["dry_run"])

    return jsonify({"ok": True, "dry_run": state["dry_run"]})


@app.route("/api/control/trade-size", methods=["POST"])
def api_set_trade_size():
    """Adjust trade size."""
    data = request.get_json(silent=True) or {}
    new_size = data.get("size", 5.0)
    new_size = max(1.0, min(float(new_size), 50.0))

    state = load_state()
    state["trade_size"] = new_size
    save_state(state)

    # Also update the config.py ENTRY_SIZE (simple find-and-replace)
    config_path = Path(__file__).resolve().parent / "config.py"
    if config_path.exists():
        content = config_path.read_text()
        # Replace the ENTRY_SIZE line
        import re
        content = re.sub(
            r'ENTRY_SIZE\s*=\s*Decimal\("[^"]*"\)',
            f'ENTRY_SIZE = Decimal("{new_size}")',
            content,
        )
        config_path.write_text(content)

    return jsonify({"ok": True, "trade_size": new_size})


@app.route("/api/control/scan", methods=["POST"])
def api_force_scan():
    """Force a scan cycle."""
    result = force_scan()
    return jsonify(result)


@app.route("/api/control/new-episode", methods=["POST"])
def api_new_episode():
    """Reset bot bankrolls and start a fresh episode without wiping learned memory."""
    data = request.get_json(silent=True) or {}
    state = sync_active_session_state(load_state())
    preset_name = state.get("active_preset") or "pulse"
    dry_run = bool(state.get("dry_run", True))
    was_running = is_bot_alive(state.get("supervisor_pid") or state.get("pid"))
    restart_bot = data.get("restart_bot")
    if restart_bot is None:
        restart_bot = was_running
    else:
        restart_bot = bool(restart_bot)

    from logger import ScalpLogger

    current_run_number = state.get("session_run_number", 0)
    previous_start_bankroll = float(state.get("session_bankroll_start", float(BANKROLL)))
    current_bankroll = float(
        state.get(
            "session_bankroll_current",
            previous_start_bankroll,
        )
    )
    new_bankroll = float(data.get("bankroll", float(BANKROLL)))
    current_trades = int(state.get("session_trades", 0) or 0)
    current_wins = int(state.get("session_wins", 0) or 0)
    current_losses = int(state.get("session_losses", 0) or 0)
    current_breakevens = int(state.get("session_breakevens", 0) or 0)
    yolo_multiplier = _optional_float(data.get("yolo_multiplier", data.get("yolo")))

    ended_session = None
    if state.get("session_active") and current_run_number:
        ended_session = ScalpLogger.end_session(
            run_number=current_run_number,
            ending_balance=current_bankroll,
            trade_count=current_trades,
            wins=current_wins,
            losses=current_losses,
        )

    if was_running:
        stop_bot()

    arena = start_new_arena_episode(
        new_bankroll,
        preserve_memory=True,
        yolo_multiplier=yolo_multiplier,
    )
    learning_reset = reset_learning_episode(preserve_models=True)
    session = ScalpLogger.start_session(preset_name, new_bankroll)
    sessions = load_sessions()
    for saved_session in sessions:
        if saved_session.get("run_number") == current_run_number:
            saved_session["reset_reason"] = "manual_episode_reset"
        if saved_session.get("run_number") == session["run_number"]:
            saved_session["start_reason"] = "manual_episode_reset"
            saved_session["arena_episode_number"] = arena.get("episode_number")
    save_sessions(sessions)

    state = load_state()
    state.update({
        "session_active": True,
        "session_run_number": session["run_number"],
        "active_preset": preset_name,
        "session_bankroll_start": new_bankroll,
        "session_bankroll_current": new_bankroll,
        "session_trades": 0,
        "session_wins": 0,
        "session_losses": 0,
        "session_breakevens": 0,
        "episode_resets": int(state.get("episode_resets", 0) or 0) + 1,
        "last_episode_reset": {
            "event": "manual_episode_reset",
            "reason": "manual",
            "previous_run_number": current_run_number,
            "new_run_number": session["run_number"],
            "starting_bankroll": previous_start_bankroll,
            "ending_bankroll": current_bankroll,
            "new_bankroll": new_bankroll,
            "arena_episode_number": arena.get("episode_number"),
            "yolo_multiplier": yolo_multiplier,
            "trades": current_trades,
            "wins": current_wins,
            "losses": current_losses,
            "breakevens": current_breakevens,
            "pnl": round(current_bankroll - previous_start_bankroll, 4),
            "reset_count": int(state.get("episode_resets", 0) or 0) + 1,
        },
    })
    save_state(state)

    restarted = False
    restart_error = None
    if restart_bot:
        start_result = start_bot(dry_run=dry_run)
        restarted = bool(start_result.get("ok"))
        if not restarted:
            restart_error = start_result.get("error", "failed to restart controller")

    message = f"Started Run {session['run_number']} with fresh bankroll ${new_bankroll:.2f}"
    if ended_session:
        message = f"Ended Run {ended_session['run_number']} and reset arena for Run {session['run_number']}"
    if yolo_multiplier is not None:
        message += f" · yolo {float(yolo_multiplier):.2f}x"
    if restarted:
        message += " · controller restarted"
    elif restart_bot:
        message += f" · restart failed: {restart_error}"

    return jsonify({
        "ok": True,
        "session": session,
        "ended_session": ended_session,
        "arena": arena,
        "learning_reset": learning_reset,
        "restarted": restarted,
        "restart_error": restart_error,
        "message": message,
    })


@app.route("/api/control/backup-reset", methods=["POST"])
def api_backup_reset():
    """Back up runtime learning/history files, wipe runtime state, and optionally restart."""
    data = request.get_json(silent=True) or {}
    bankroll = float(data.get("bankroll", float(BANKROLL)))
    yolo_multiplier = _optional_float(data.get("yolo_multiplier", data.get("yolo")))
    clear_paper_db = _optional_bool(data.get("clear_paper_db"), True)
    restart_bot = _optional_bool(data.get("restart_bot"), True)
    dry_run = _optional_bool(data.get("dry_run"), True)
    reason = str(data.get("reason") or "manual_backup_reset")
    preset_name = str(data.get("preset") or "pulse")

    backup = create_runtime_backup(reason=reason)
    result = reset_runtime_state(
        bankroll,
        clear_paper_db=clear_paper_db,
        yolo_multiplier=yolo_multiplier,
    )

    from logger import ScalpLogger

    session = ScalpLogger.start_session(preset_name, bankroll)
    state = load_state()
    state.update({
        "session_active": True,
        "session_run_number": session["run_number"],
        "active_preset": preset_name,
        "session_bankroll_start": bankroll,
        "session_bankroll_current": bankroll,
        "session_trades": 0,
        "session_wins": 0,
        "session_losses": 0,
        "session_breakevens": 0,
        "episode_resets": 0,
        "last_episode_reset": {
            "event": "backup_fresh_reset",
            "reason": reason,
            "new_run_number": session["run_number"],
            "new_bankroll": bankroll,
            "arena_episode_number": (result.get("arena") or {}).get("episode_number"),
            "yolo_multiplier": yolo_multiplier,
            "backup_dir": backup.get("backup_dir"),
            "paper_db_reset": result.get("paper_db_reset"),
        },
    })
    save_state(state)

    restarted = False
    restart_error = None
    if restart_bot:
        start_result = start_bot(dry_run=dry_run)
        restarted = bool(start_result.get("ok"))
        if not restarted:
            restart_error = start_result.get("error", "failed to restart controller")

    message = f"Backed up runtime state and started fresh Run {session['run_number']} at ${bankroll:.2f}"
    if yolo_multiplier is not None:
        message += f" · yolo {float(yolo_multiplier):.2f}x"
    if restarted:
        message += " · controller restarted"
    elif restart_bot:
        message += f" · restart failed: {restart_error}"

    return jsonify({
        "ok": True,
        "backup": backup,
        "reset": result,
        "session": session,
        "restarted": restarted,
        "restart_error": restart_error,
        "message": message,
    })


# ── Strategy Experimentation API ─────────────────────────────────

@app.route("/api/strategy/presets")
def api_strategy_presets():
    """List all available strategy presets."""
    presets = load_presets()
    state = load_state()
    return jsonify({
        "presets": presets,
        "active_preset": state.get("active_preset", ""),
    })


@app.route("/api/strategy/activate", methods=["POST"])
def api_strategy_activate():
    """Activate a strategy preset for the current session."""
    data = request.get_json(silent=True) or {}
    preset_name = "pulse"
    bankroll = float(data.get("bankroll", float(BANKROLL)))

    preset = get_preset_by_name(preset_name)
    if not preset:
        return jsonify({"ok": False, "error": f"Preset not found: {preset_name}"})

    state = load_state()
    state["active_preset"] = preset_name
    state["session_bankroll_start"] = bankroll
    state["session_bankroll_current"] = bankroll

    # Also update trade_size from preset
    if preset.trade_size:
        state["trade_size"] = preset.trade_size

    save_state(state)

    return jsonify({
        "ok": True,
        "preset": preset.to_dict(),
        "bankroll": bankroll,
        "message": f"Activated preset: {preset_name}",
    })


@app.route("/api/strategy/session/start", methods=["POST"])
def api_strategy_session_start():
    """Start a new paper trading session/run."""
    data = request.get_json(silent=True) or {}
    preset_name = "pulse"
    bankroll = float(data.get("bankroll", float(BANKROLL)))

    state = load_state()

    # Create session record
    import logging
    from logger import ScalpLogger
    session = ScalpLogger.start_session(preset_name, bankroll)

    # Update state
    state["session_active"] = True
    state["session_run_number"] = session["run_number"]
    state["active_preset"] = preset_name
    state["session_bankroll_start"] = bankroll
    state["session_bankroll_current"] = bankroll
    state["session_trades"] = 0
    state["session_wins"] = 0
    state["session_losses"] = 0
    state["session_breakevens"] = 0
    save_state(state)

    if not is_bot_alive(state.get("supervisor_pid") or state.get("pid")):
        start_bot(dry_run=True)

    return jsonify({
        "ok": True,
        "session": session,
        "message": f"Session Run {session['run_number']}/10 started — {preset_name}",
    })


@app.route("/api/strategy/session/end", methods=["POST"])
def api_strategy_session_end():
    """End the current session run."""
    state = sync_active_session_state(load_state())
    if not state.get("session_active"):
        return jsonify({"ok": False, "error": "No active session"})

    from logger import ScalpLogger
    session = ScalpLogger.end_session(
        run_number=state["session_run_number"],
        ending_balance=state.get("session_bankroll_current", float(BANKROLL)),
        trade_count=state.get("session_trades", 0),
        wins=state.get("session_wins", 0),
        losses=state.get("session_losses", 0),
    )

    state["session_active"] = False
    save_state(state)

    return jsonify({
        "ok": True,
        "session": session,
        "message": f"Session Run {state['session_run_number']} ended",
    })


@app.route("/api/strategy/sessions")
def api_strategy_sessions():
    """List all session runs with comparison data."""
    state = sync_active_session_state(load_state())
    sessions = load_sessions()
    comparison = build_strategy_comparison([s for s in sessions if s.get("end_time")])

    # Determine next run number
    next_run = get_next_run_number(sessions) if sessions else 1

    return jsonify({
        "sessions": sessions,
        "comparison": comparison,
        "next_run": next_run,
        "max_runs": 10,
        "learning": build_learning_summary(save=False),
        "pulse_profile": (read_latest_decision().get("signal_summary") or {}).get("pulse_profile", ""),
        "active": {
            "session_active": state.get("session_active", False),
            "run_number": state.get("session_run_number", 0),
            "active_preset": state.get("active_preset", ""),
            "pulse_profile": (read_latest_decision().get("signal_summary") or {}).get("pulse_profile", ""),
            "bankroll_start": state.get("session_bankroll_start", float(BANKROLL)),
            "bankroll_current": state.get("session_bankroll_current", float(BANKROLL)),
            "session_trades": state.get("session_trades", 0),
            "session_wins": state.get("session_wins", 0),
            "session_losses": state.get("session_losses", 0),
            "session_breakevens": state.get("session_breakevens", 0),
            "episode_resets": state.get("episode_resets", 0),
            "last_episode_reset": state.get("last_episode_reset"),
        },
    })


@app.route("/api/strategy/comparison")
def api_strategy_comparison():
    """Get P&L comparison grouped by each tag axis."""
    sessions = [s for s in load_sessions() if s.get("end_time")]
    comparison = build_strategy_comparison(sessions)
    return jsonify({
        "completed_sessions": len(sessions),
        "comparison": comparison,
    })


@app.route("/api/strategy/learning")
def api_strategy_learning():
    """Get dry-run learner state and recent resolved samples."""
    return jsonify(build_learning_summary(save=False))


@app.route("/api/strategy/arena")
def api_strategy_arena():
    """Get side-by-side strategy arena results."""
    return jsonify(build_arena_summary())


@app.route("/api/strategy/arena/reset", methods=["POST"])
def api_strategy_arena_reset():
    """Reset the side-by-side strategy arena."""
    data = request.get_json(silent=True) or {}
    bankroll = data.get("bankroll", float(BANKROLL))
    yolo_multiplier = _optional_float(data.get("yolo_multiplier", data.get("yolo")))
    return jsonify({
        "ok": True,
        "arena": reset_arena_state(float(bankroll), yolo_multiplier=yolo_multiplier),
        "message": "Strategy arena reset",
    })


@app.route("/api/strategy/session/update", methods=["POST"])
def api_strategy_session_update():
    """Update the current session's trade stats (called after each trade)."""
    data = request.get_json(silent=True) or {}
    state = load_state()

    if not state.get("session_active"):
        return jsonify({"ok": False, "error": "No active session"})

    # Update trade counts
    if "bankroll_current" in data:
        state["session_bankroll_current"] = float(data["bankroll_current"])
    if "add_trade" in data:
        state["session_trades"] = state.get("session_trades", 0) + 1
    if "add_win" in data:
        state["session_wins"] = state.get("session_wins", 0) + 1
    if "add_loss" in data:
        state["session_losses"] = state.get("session_losses", 0) + 1
    if "add_breakeven" in data:
        state["session_breakevens"] = state.get("session_breakevens", 0) + 1

    save_state(state)

    return jsonify({
        "ok": True,
        "session_trades": state["session_trades"],
        "session_wins": state["session_wins"],
        "session_losses": state["session_losses"],
        "session_breakevens": state.get("session_breakevens", 0),
        "bankroll_current": state["session_bankroll_current"],
        "pnl": state["session_bankroll_current"] - state["session_bankroll_start"],
    })


@app.route("/api/strategy/session/reset", methods=["POST"])
def api_strategy_session_reset():
    """Reset all session data."""
    bankroll = float(load_state().get("session_bankroll_start", float(BANKROLL)))
    result = reset_runtime_state(bankroll)
    return jsonify({
        "ok": True,
        "message": result["message"],
        "bankroll": bankroll,
    })


# ── Main ────────────────────────────────────────────────────────

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Polymarket Dashboard")
    parser.add_argument("--port", type=int, default=8765, help="Port to serve on")
    parser.add_argument("--host", type=str, default="0.0.0.0", help="Host to bind to")
    parser.add_argument("--debug", action="store_true", help="Enable debug mode")
    args = parser.parse_args()

    print(f"Polymarket Dashboard starting on http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=args.debug, threaded=True)


if __name__ == "__main__":
    main()
