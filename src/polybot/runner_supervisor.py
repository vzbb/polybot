#!/usr/bin/env python3
"""
Persistent supervisor for the unified trading runner.

Launches the worker in daemon mode, restarts it when it exits unexpectedly,
and keeps dashboard state pointed at the supervisor PID instead of the worker.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
LOG_DIR = ROOT / "logs"
STATE_FILE = ROOT / ".dashboard_state.json"
SUPERVISOR_PID_ENV = "BOT_SUPERVISOR_PID"

_running = True


def log_event(msg: str) -> None:
    ts = datetime.now(timezone.utc).isoformat()
    entry = f"[{ts}] [SUPERVISOR] {msg}"
    print(entry, flush=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_DIR / "runner_supervisor.log", "a") as f:
        f.write(entry + "\n")


def handle_shutdown(signum, frame):  # noqa: ARG001
    global _running
    _running = False
    log_event(f"Shutdown signal received: {signum}")


signal.signal(signal.SIGINT, handle_shutdown)
signal.signal(signal.SIGTERM, handle_shutdown)


def write_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2))


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def update_state(**changes) -> None:
    state = load_state()
    state.update(changes)
    write_state(state)


def build_child_cmd(interval: int, dry_run: bool) -> list[str]:
    cmd = [
        sys.executable,
        str(ROOT / "unified_runner.py"),
        "--daemon",
        "--interval",
        str(interval),
    ]
    if dry_run:
        cmd.append("--dry-run")
    return cmd


def launch_worker(interval: int, dry_run: bool) -> subprocess.Popen:
    env = os.environ.copy()
    env[SUPERVISOR_PID_ENV] = str(os.getpid())
    with open(LOG_DIR / "runner_worker.log", "a") as log_file:
        proc = subprocess.Popen(
            build_child_cmd(interval, dry_run),
            cwd=str(ROOT),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    update_state(
        bot_running=True,
        dry_run=dry_run,
        pid=os.getpid(),
        supervisor_pid=os.getpid(),
        worker_pid=proc.pid,
        start_time=load_state().get("start_time") or time.time(),
    )
    log_event(f"Launched worker pid={proc.pid}")
    return proc


def terminate_worker(proc: subprocess.Popen | None) -> None:
    if not proc or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    except Exception as exc:
        log_event(f"Worker termination error: {exc}")


def supervise(interval: int, dry_run: bool, restart_delay: float) -> int:
    update_state(
        bot_running=True,
        dry_run=dry_run,
        pid=os.getpid(),
        supervisor_pid=os.getpid(),
        worker_pid=None,
        start_time=load_state().get("start_time") or time.time(),
    )

    worker = None
    exit_code = 0
    try:
        while _running:
            worker = launch_worker(interval=interval, dry_run=dry_run)
            worker_exit = worker.wait()
            if not _running:
                break
            log_event(f"Worker exited with code {worker_exit}; restarting in {restart_delay:.1f}s")
            update_state(worker_pid=None, bot_running=True, pid=os.getpid(), supervisor_pid=os.getpid())
            time.sleep(restart_delay)
        return exit_code
    finally:
        terminate_worker(worker)
        state = load_state()
        state["bot_running"] = False
        state["worker_pid"] = None
        state["pid"] = os.getpid()
        state["supervisor_pid"] = os.getpid()
        state["start_time"] = None
        write_state(state)
        log_event("Supervisor stopped.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Supervisor for unified runner")
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--restart-delay", type=float, default=3.0)
    args = parser.parse_args()
    raise SystemExit(supervise(args.interval, args.dry_run, args.restart_delay))


if __name__ == "__main__":
    main()
