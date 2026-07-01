#!/usr/bin/env python3
"""
Polymarket Unified Trading Bot — Runner
=========================================
Orchestrates the full pipeline:
  1. Scan markets via Gamma API → detect signals
  2. Get paper account balance from saved state
  3. Generate filtered trade commands
  4. Build MCP-compatible execution plan
  5. Log everything

This script runs standalone. The execution plan it produces is then
consumed by the Hermes agent, which calls the Paper Trader MCP tools.

Usage:
  python unified_runner.py              # Single scan + plan generation
  python unified_runner.py --daemon     # Continuous loop (15-min intervals)
  python unified_runner.py --scan-only  # Only scan, no trade generation
  python unified_runner.py --dry-run    # Scan + plan, but don't save plan
"""

import argparse
import json
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# Ensure package root is on path
sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import (
    ROOT,
    LOG_DIR,
    SIGNALS_DIR,
    BANKROLL,
    ENTRY_SIZE,
    MAX_POSITIONS,
    BTC_SCAN_INTERVAL,
    PULSE_RESET_BANKROLL_FLOOR_USD,
)
from strategy_presets import (
    append_command_history,
    get_active_preset_from_state,
    get_next_run_number,
    get_preset_by_name,
    load_sessions,
    save_sessions,
)
from strategy_learner import run_learning_cycle, session_learning_stats

# Running flag for daemon mode
_running = True
DASHBOARD_STATE_FILE = ROOT / ".dashboard_state.json"
EPISODE_EVENTS_FILE = ROOT / "sessions" / "episode_events.jsonl"
SUPERVISOR_PID_ENV = "BOT_SUPERVISOR_PID"


def handle_shutdown(signum, frame):
    global _running
    _running = False
    print(f"\n[unified_runner] Shutdown signal received. Finishing current cycle...")


signal.signal(signal.SIGINT, handle_shutdown)
signal.signal(signal.SIGTERM, handle_shutdown)


def log_event(msg: str, level: str = "INFO") -> None:
    """Write a timestamped log entry."""
    ts = datetime.now(timezone.utc).isoformat()
    entry = f"[{ts}] [{level}] {msg}"
    print(entry, flush=True)

    # Also write to log file
    log_path = LOG_DIR / f"runner_{datetime.now().strftime('%Y%m%d')}.log"
    with open(log_path, "a") as f:
        f.write(entry + "\n")


def sync_dashboard_bot_state(running: bool, dry_run: bool = False) -> None:
    """Keep the dashboard's bot state aligned with this daemon."""
    state = {}
    if DASHBOARD_STATE_FILE.exists():
        try:
            with open(DASHBOARD_STATE_FILE) as f:
                state = json.load(f)
        except (json.JSONDecodeError, IOError):
            state = {}
    supervisor_pid = os.environ.get(SUPERVISOR_PID_ENV)
    if supervisor_pid:
        try:
            supervisor_pid_int = int(supervisor_pid)
        except ValueError:
            supervisor_pid_int = None
    else:
        supervisor_pid_int = None

    state["bot_running"] = running
    state["dry_run"] = dry_run
    state["worker_pid"] = os.getpid() if running else None
    state["supervisor_pid"] = supervisor_pid_int
    state["pid"] = supervisor_pid_int or (os.getpid() if running else None)
    state.setdefault("trade_size", float(ENTRY_SIZE))
    if running and not state.get("start_time"):
        state["start_time"] = time.time()
    elif not running:
        state["start_time"] = None
    DASHBOARD_STATE_FILE.write_text(json.dumps(state, indent=2))


def _load_dashboard_state() -> dict:
    if DASHBOARD_STATE_FILE.exists():
        try:
            return json.loads(DASHBOARD_STATE_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save_dashboard_state(state: dict) -> None:
    DASHBOARD_STATE_FILE.write_text(json.dumps(state, indent=2))


def _append_episode_event(payload: dict) -> None:
    EPISODE_EVENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    event = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **payload,
    }
    with open(EPISODE_EVENTS_FILE, "a") as f:
        f.write(json.dumps(event, default=str) + "\n")


def _new_session(run_number: int, preset_name: str, bankroll: float) -> dict:
    preset = get_preset_by_name(preset_name)
    return {
        "run_number": run_number,
        "preset_name": preset_name,
        "start_time": datetime.now(timezone.utc).isoformat(),
        "end_time": None,
        "starting_bankroll": bankroll,
        "ending_bankroll": bankroll,
        "total_trades": 0,
        "wins": 0,
        "losses": 0,
        "breakevens": 0,
        "total_pnl": 0.0,
        "win_rate": 0.0,
        "reset_reason": "",
        "tags": preset.to_dict() if preset else {},
    }


def ensure_active_episode(preset_name: str) -> None:
    """Start a dry-run episode if the runner is active but no session exists."""
    state = _load_dashboard_state()
    if state.get("session_active"):
        return
    bankroll = float(state.get("session_bankroll_start", float(BANKROLL)))
    sessions = load_sessions()
    session = _new_session(get_next_run_number(sessions), preset_name or "pulse", bankroll)
    sessions.append(session)
    save_sessions(sessions)
    state.update({
        "session_active": True,
        "session_run_number": session["run_number"],
        "active_preset": preset_name or "pulse",
        "session_bankroll_start": bankroll,
        "session_bankroll_current": bankroll,
        "session_trades": 0,
        "session_wins": 0,
        "session_losses": 0,
        "session_breakevens": 0,
        "episode_resets": int(state.get("episode_resets", 0) or 0),
    })
    _save_dashboard_state(state)
    log_event(f"Episode {session['run_number']} started with bankroll ${bankroll:.2f}")


def sync_episode_accounting(preset_name: str) -> dict:
    """Update current episode stats and auto-reset when the floor is breached."""
    state = _load_dashboard_state()
    if not state.get("session_active"):
        ensure_active_episode(preset_name)
        state = _load_dashboard_state()

    sessions = load_sessions()
    current = next(
        (s for s in sessions if s.get("run_number") == state.get("session_run_number")),
        None,
    )
    if not current:
        ensure_active_episode(preset_name)
        return {"reset": False, "bankroll_current": float(BANKROLL)}

    learned = session_learning_stats(current.get("start_time", ""), preset_name)
    starting_bankroll = float(state.get("session_bankroll_start", current.get("starting_bankroll", float(BANKROLL))))
    bankroll_current = round(starting_bankroll + float(learned.get("pnl", 0.0)), 4)
    wins = int(learned.get("wins", 0) or 0)
    losses = int(learned.get("losses", 0) or 0)
    breakevens = int(learned.get("breakevens", 0) or 0)
    trades = int(learned.get("total_trades", 0) or 0)
    win_rate = round(wins / max(wins + losses, 1) * 100, 1)

    state.update({
        "session_trades": trades,
        "session_wins": wins,
        "session_losses": losses,
        "session_breakevens": breakevens,
        "session_bankroll_current": bankroll_current,
    })
    current.update({
        "ending_bankroll": bankroll_current,
        "total_trades": trades,
        "wins": wins,
        "losses": losses,
        "breakevens": breakevens,
        "total_pnl": round(bankroll_current - starting_bankroll, 4),
        "win_rate": win_rate,
    })

    reset_floor = float(PULSE_RESET_BANKROLL_FLOOR_USD)
    if bankroll_current > reset_floor:
        save_sessions(sessions)
        _save_dashboard_state(state)
        return {"reset": False, "bankroll_current": bankroll_current}

    current["end_time"] = datetime.now(timezone.utc).isoformat()
    current["reset_reason"] = "bankroll_floor"
    reset_count = int(state.get("episode_resets", 0) or 0) + 1
    event_payload = {
        "event": "episode_reset",
        "reason": "bankroll_floor",
        "run_number": current.get("run_number"),
        "preset_name": preset_name,
        "starting_bankroll": starting_bankroll,
        "ending_bankroll": bankroll_current,
        "floor": reset_floor,
        "trades": trades,
        "wins": wins,
        "losses": losses,
        "breakevens": breakevens,
        "pnl": round(bankroll_current - starting_bankroll, 4),
        "reset_count": reset_count,
    }
    _append_episode_event(event_payload)

    new_bankroll = float(BANKROLL)
    new_session = _new_session(get_next_run_number(sessions), preset_name or "pulse", new_bankroll)
    sessions.append(new_session)
    save_sessions(sessions)
    state.update({
        "session_active": True,
        "session_run_number": new_session["run_number"],
        "active_preset": preset_name or "pulse",
        "session_bankroll_start": new_bankroll,
        "session_bankroll_current": new_bankroll,
        "session_trades": 0,
        "session_wins": 0,
        "session_losses": 0,
        "session_breakevens": 0,
        "episode_resets": reset_count,
        "last_episode_reset": event_payload,
    })
    _save_dashboard_state(state)
    log_event(
        "Episode reset: "
        f"run={current.get('run_number')} ending=${bankroll_current:.2f}, "
        f"pnl=${bankroll_current - starting_bankroll:.2f}, "
        f"W/L/BE={wins}/{losses}/{breakevens}. "
        f"New run={new_session['run_number']} bankroll=${new_bankroll:.2f}",
        "WARN",
    )
    return {"reset": True, "bankroll_current": bankroll_current, "new_run": new_session["run_number"]}


def get_paper_balance_from_latest() -> dict:
    """
    Load paper account balance from the most recent balance snapshot.
    This is a best-effort read — the agent should update this file after
    calling mcp_polymarket_paper_get_balance.
    """
    balance_file = SIGNALS_DIR / "paper_balance.json"
    if balance_file.exists():
        with open(balance_file) as f:
            return json.load(f)

    # Fallback to the configured bankroll, not an old paper-account snapshot.
    bankroll = float(BANKROLL)
    return {
        "cash": bankroll,
        "starting_balance": bankroll,
        "positions_value": 0.0,
        "pnl": 0.0,
        "data": [],
    }


def save_latest_decision(commands: dict) -> None:
    """Persist the current decision funnel and actionable commands for the dashboard."""
    trade_commands_dir = ROOT / "trade_commands"
    trade_commands_dir.mkdir(parents=True, exist_ok=True)

    latest_commands_path = trade_commands_dir / "latest_commands.json"
    with open(latest_commands_path, "w") as f:
        json.dump(commands.get("trade_commands", []), f, indent=2)

    decision_path = SIGNALS_DIR / "latest_trade_decision.json"
    with open(decision_path, "w") as f:
        json.dump({
            "timestamp": commands.get("timestamp"),
            "total_trades": commands.get("total_trades", 0),
            "cash_remaining": commands.get("cash_remaining", 0),
            "drawdown_pct": commands.get("drawdown_pct", 0),
            "signal_summary": commands.get("signal_summary", {}),
        }, f, indent=2)


def do_scan() -> dict:
    """Execute market scan. Returns scan result or error dict."""
    from scanner import run_scan
    log_event("Starting market scan via Gamma API...")
    try:
        result = run_scan()
    except Exception as e:
        log_event(f"Scan failed: {e}", "ERROR")
        return {"error": str(e), "timestamp": datetime.now(timezone.utc).isoformat()}

    log_event(
        f"Scan complete: {result['scanned']} markets, "
        f"{len(result.get('pulse_signals', []))} pulse candidates, "
        f"{len(result.get('velocity_signals', []))} large moves"
    )
    return result


def do_plan() -> dict:
    """Generate execution plan from latest signals."""
    from signals import generate_trade_commands, load_latest_signals
    from paper_executor import build_execution_plan, save_execution_plan

    balance = get_paper_balance_from_latest()
    log_event(f"Using balance: cash=${balance['cash']:.2f}, P&L=${balance.get('pnl', 0):.2f}")

    commands = generate_trade_commands(balance)
    save_latest_decision(commands)
    plan = build_execution_plan(commands["trade_commands"])
    summary = commands.get("signal_summary", {})
    if summary.get("strategy_mode"):
        log_event(
            f"Strategy '{summary['strategy_mode']}': "
            f"{summary.get('raw_trade_candidates', 0)} raw candidates -> "
            f"{summary.get('filtered_trades', commands['total_trades'])} trades "
            f"(pace knob {summary.get('target_edge_per_min', 0)}%/min, "
            f"shared blocked {summary.get('shared_blocked', 0)})"
        )
        if summary.get("shared_blocked"):
            log_event(
                f"Shared learner vetoed {summary.get('shared_blocked', 0)} setup(s) "
                f"from {summary.get('shared_learning_samples', 0)} samples "
                f"(score floor {summary.get('shared_min_score', 0)})"
            )
    if summary.get("pulse_profile"):
        log_event(
            f"Pulse profile: {summary['pulse_profile']} "
            f"({summary.get('pulse_profile_reason', 'n/a')})"
        )

    if commands["total_trades"] > 0:
        log_event(f"Generated {commands['total_trades']} trade commands, spending ${plan['total_spend_usd']:.2f}")
        for i, cmd in enumerate(commands["trade_commands"]):
            log_event(f"  Trade {i+1}: {cmd['action']} {cmd['outcome']} on {cmd['market_slug']} — {cmd['reason']}")
    else:
        log_event("No actionable trades found this cycle.")

    return {
        "commands": commands,
        "plan": plan,
    }


def save_balance_snapshot(balance: dict) -> None:
    """Save current paper balance for the next cycle."""
    balance_file = SIGNALS_DIR / "paper_balance.json"
    with open(balance_file, "w") as f:
        json.dump(balance, f, indent=2)


def run_cycle(save_plan: bool = True, dry_run: bool = False) -> dict:
    """
    Execute one full cycle: scan → plan → (optional) save.

    Returns the execution plan for the agent to consume.
    """
    sync_dashboard_bot_state(True, dry_run=dry_run)
    scan_result = do_scan()
    if "error" in scan_result:
        return {"error": scan_result["error"]}

    plan_result = do_plan()
    preset = get_active_preset_from_state()
    preset_name = preset.name if preset else ""
    ensure_active_episode(preset_name or "pulse")
    append_command_history(
        plan_result["commands"]["trade_commands"],
        dry_run=not save_plan,
        preset_name=preset_name,
    )
    learning = run_learning_cycle(
        plan_result["commands"]["trade_commands"],
        dry_run=not save_plan,
        preset_name=preset_name,
    )
    opened = learning["opened"].get("opened", 0)
    resolved = learning["resolved"].get("resolved", 0)
    unresolved_due = learning["resolved"].get("unresolved_due", 0)
    held_reviews = learning["resolved"].get("held_reviews", 0)
    if opened or resolved or unresolved_due or held_reviews:
        log_event(
            "Dry-run learner: "
            f"opened={opened}, resolved={resolved}, "
            f"held={held_reviews}, "
            f"unresolved_due={unresolved_due}, "
            f"resolved_pnl=${learning['resolved'].get('pnl', 0):.4f}"
        )

    arena = {}
    try:
        from strategy_arena import run_strategy_arena

        arena = run_strategy_arena(scan_result)
        arena_cycle = arena.get("last_cycle", {})
        leader = arena.get("leader") or {}
        log_event(
            "Arena: "
            f"profiles={arena.get('profile_count', 0)}, "
            f"active={arena.get('active_count', 0)}, "
            f"opened={arena_cycle.get('opened', 0)}, "
            f"resolved={arena_cycle.get('resolved', 0)}, "
            f"leader={leader.get('profile', 'n/a')} "
            f"${float(leader.get('bankroll_current', 0) or 0):.2f}"
        )
    except Exception as e:
        log_event(f"Arena cycle failed: {e}", "ERROR")

    plan = plan_result["plan"]
    episode = sync_episode_accounting(preset_name or "pulse")

    if save_plan and plan["total_trades"] > 0:
        from paper_executor import save_execution_plan
        path = save_execution_plan(plan)
        log_event(f"Execution plan saved to {path}")
    elif plan["total_trades"] == 0:
        # Clear any stale plan
        plan_path = SIGNALS_DIR / "execution_plan.json"
        if plan_path.exists():
            plan_path.unlink()

    return {
        "scan": {
            "scanned": scan_result.get("scanned", 0),
            "pulse": len(scan_result.get("pulse_signals", [])),
            "velocity": len(scan_result.get("velocity_signals", [])),
        },
        "plan": {
            "total_trades": plan["total_trades"],
            "total_spend_usd": plan["total_spend_usd"],
        },
        "learning": {
            "opened": opened,
            "resolved": resolved,
            "unresolved_due": unresolved_due,
            "held_reviews": held_reviews,
        },
        "arena": {
            "profiles": arena.get("profile_count", 0),
            "active": arena.get("active_count", 0),
            "opened": (arena.get("last_cycle") or {}).get("opened", 0),
            "resolved": (arena.get("last_cycle") or {}).get("resolved", 0),
            "leader": (arena.get("leader") or {}).get("profile", ""),
            "leader_bankroll": (arena.get("leader") or {}).get("bankroll_current", 0),
        },
        "episode": episode,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def daemon_mode(interval: int = BTC_SCAN_INTERVAL, dry_run: bool = False):
    """
    Continuous scanning loop.

    Args:
        interval: Seconds between scan cycles (default: 900 = 15 min)
    """
    log_event(
        f"Starting daemon mode — interval={interval}s ({interval/60:.0f} min), "
        f"dry_run={dry_run}"
    )
    sync_dashboard_bot_state(True, dry_run=dry_run)
    cycle = 0

    while _running:
        cycle += 1
        log_event(f"=== Cycle {cycle} ===")
        try:
            result = run_cycle(save_plan=not dry_run, dry_run=dry_run)
            log_event(f"Cycle {cycle} complete: {json.dumps(result)}")
        except Exception as e:
            log_event(f"Cycle {cycle} error: {e}", "ERROR")

        # Sleep with periodic wake-ups to check shutdown flag
        sleep_end = time.time() + interval
        while _running and time.time() < sleep_end:
            time.sleep(min(5, sleep_end - time.time()))

    log_event("Daemon stopped.")
    supervisor_pid = os.environ.get(SUPERVISOR_PID_ENV)
    if supervisor_pid:
        # A supervisor owns lifecycle state; leave its controller PID intact.
        try:
            supervisor_pid_int = int(supervisor_pid)
        except ValueError:
            supervisor_pid_int = None
        state = {}
        if DASHBOARD_STATE_FILE.exists():
            try:
                with open(DASHBOARD_STATE_FILE) as f:
                    state = json.load(f)
            except (json.JSONDecodeError, IOError):
                state = {}
        state["bot_running"] = False
        state["dry_run"] = dry_run
        state["worker_pid"] = None
        state["supervisor_pid"] = supervisor_pid_int
        state["pid"] = supervisor_pid_int
        state["start_time"] = None
        DASHBOARD_STATE_FILE.write_text(json.dumps(state, indent=2))
    else:
        sync_dashboard_bot_state(False, dry_run=dry_run)


def print_status():
    """Print current bot status."""
    from signals import load_latest_signals
    from paper_executor import get_execution_status, load_pending_plan

    signals = load_latest_signals()
    exec_status = get_execution_status()
    balance = get_paper_balance_from_latest()

    print(json.dumps({
        "bot_status": "running" if _running else "stopped",
        "balance": balance,
        "last_signals": {
            "timestamp": signals.get("timestamp"),
            "pulse": len(signals.get("pulse_signals", [])),
            "velocity": len(signals.get("velocity_signals", [])),
        },
        "execution": exec_status,
        "config": {
            "bankroll": float(BANKROLL),
            "entry_size": float(ENTRY_SIZE),
            "max_positions": MAX_POSITIONS,
            "scan_interval_s": BTC_SCAN_INTERVAL,
        },
    }, indent=2))


def main():
    parser = argparse.ArgumentParser(
        description="Polymarket Unified Trading Bot — International CLOB v2"
    )
    parser.add_argument(
        "--daemon", action="store_true",
        help="Run continuously with 15-min scan intervals"
    )
    parser.add_argument(
        "--scan-only", action="store_true",
        help="Only scan markets, skip trade plan generation"
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Scan + plan, but do not save execution plan"
    )
    parser.add_argument(
        "--status", action="store_true",
        help="Print current bot status"
    )
    parser.add_argument(
        "--interval", type=int, default=BTC_SCAN_INTERVAL,
        help=f"Scan interval in seconds (default: {BTC_SCAN_INTERVAL}s = 15min)"
    )

    args = parser.parse_args()

    if args.status:
        print_status()
        return

    if args.scan_only:
        result = do_scan()
        print(json.dumps(result, indent=2))
        return

    if args.daemon:
        daemon_mode(interval=args.interval, dry_run=args.dry_run)
        return

    # Default: single cycle
    save_plan = not args.dry_run
    result = run_cycle(save_plan=save_plan, dry_run=args.dry_run)

    if "error" in result:
        print(json.dumps(result, indent=2))
        sys.exit(1)

    print(json.dumps(result, indent=2))
    log_event("Single cycle complete. Run with --daemon for continuous mode.")


if __name__ == "__main__":
    main()
