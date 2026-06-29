#!/usr/bin/env python3
"""
Paper Trader Execution Layer
==============================
Bridges signal-generated trade commands to the Paper Trader MCP.

Since MCP tools can only be invoked by the Hermes agent, this module
produces structured "execution scripts" that are easy for the agent
to consume and route to mcp_polymarket_paper_* tools.

MCP Tools Used (called by agent, not this module):
  - mcp_polymarket_paper_buy(slug_or_id, outcome, amount_usd, order_type)
  - mcp_polymarket_paper_sell(slug_or_id, outcome, shares, order_type)
  - mcp_polymarket_paper_get_balance(account)
  - mcp_polymarket_paper_portfolio(account)
  - mcp_polymarket_paper_stats(account)
  - mcp_polymarket_paper_check_orders(account)
  - mcp_polymarket_paper_cancel_all_orders(account)
"""

import json
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Optional

from config import (
    BANKROLL,
    ENTRY_SIZE,
    MAX_POSITIONS,
    MAX_DRAWDOWN_PCT,
    TRADE_LOG,
    SIGNALS_DIR,
    LOG_DIR,
)


def format_trade_for_mcp(trade: dict) -> dict:
    """
    Convert an internal trade command into the exact parameters
    needed by an MCP tool call.

    Returns a dict suitable for:
      mcp_polymarket_paper_buy(**result)
    """
    if trade["action"] == "buy":
        return {
            "tool": "mcp_polymarket_paper_buy",
            "params": {
                "slug_or_id": trade["market_slug"],
                "outcome": trade["outcome"],
                "amount_usd": trade["amount_usd"],
                "order_type": "fok",
            },
            "reason": trade["reason"],
        }
    elif trade["action"] == "sell":
        return {
            "tool": "mcp_polymarket_paper_sell",
            "params": {
                "slug_or_id": trade["market_slug"],
                "outcome": trade["outcome"],
                "shares": trade.get("shares", 0),
                "order_type": "fok",
            },
            "reason": trade["reason"],
        }
    raise ValueError(f"Unknown action: {trade['action']}")


def build_execution_plan(trade_commands: list[dict]) -> dict:
    """
    Build a full execution plan from trade commands.

    Returns a dict that the agent can iterate over:
      {
        "plan": [
          {"tool": "mcp_polymarket_paper_buy", "params": {...}, "reason": "..."},
          ...
        ],
        "metadata": {...}
      }
    """
    plan = []
    total_spend = Decimal("0")

    for trade in trade_commands:
        mcp_call = format_trade_for_mcp(trade)
        plan.append(mcp_call)
        total_spend += Decimal(str(trade["amount_usd"]))

    return {
        "plan": plan,
        "total_trades": len(plan),
        "total_spend_usd": float(total_spend),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "instructions": (
            "For each item in 'plan', call the specified tool with the given params. "
            "Record results and append to trade log."
        ),
    }


def load_pending_plan() -> Optional[dict]:
    """Load the most recent execution plan waiting to be executed."""
    plan_path = SIGNALS_DIR / "execution_plan.json"
    if plan_path.exists():
        with open(plan_path) as f:
            return json.load(f)
    return None


def save_execution_plan(plan: dict) -> Path:
    """Save an execution plan for the agent to consume."""
    plan_path = SIGNALS_DIR / "execution_plan.json"
    with open(plan_path, "w") as f:
        json.dump(plan, f, indent=2)
    return plan_path


def mark_trade_executed(trade_index: int, result: dict) -> None:
    """Mark a specific trade as executed in the plan, with its result."""
    plan = load_pending_plan()
    if not plan:
        return

    if "execution_results" not in plan:
        plan["execution_results"] = []

    plan["execution_results"].append({
        "index": trade_index,
        "result": result,
        "executed_at": datetime.now(timezone.utc).isoformat(),
    })

    with open(SIGNALS_DIR / "execution_plan.json", "w") as f:
        json.dump(plan, f, indent=2)

    # Also log to trade history
    trade = plan["plan"][trade_index]
    log_entry = {
        "tool": trade["tool"],
        "params": trade["params"],
        "reason": trade["reason"],
        "result": result,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "timestamp_epoch": datetime.now(timezone.utc).timestamp(),
    }
    with open(TRADE_LOG, "a") as f:
        f.write(json.dumps(log_entry) + "\n")


def get_execution_status() -> dict:
    """Get current execution status (pending, completed, failed)."""
    plan = load_pending_plan()
    if not plan:
        return {"status": "no_plan", "message": "No execution plan found."}

    total = len(plan["plan"])
    executed = len(plan.get("execution_results", []))
    pending = total - executed

    return {
        "status": "complete" if pending == 0 else "in_progress",
        "total_trades": total,
        "executed": executed,
        "pending": pending,
        "generated_at": plan.get("generated_at"),
    }


if __name__ == "__main__":
    # Standalone: load latest signals and produce execution plan
    from signals import load_latest_signals, generate_trade_commands

    # Mock balance (real balance comes from MCP)
    mock_balance = {
        "cash": float(BANKROLL),
        "starting_balance": float(BANKROLL),
        "positions_value": 0.0,
        "data": [{"market_slug": "test"}],
    }

    commands = generate_trade_commands(mock_balance)
    plan = build_execution_plan(commands["trade_commands"])
    path = save_execution_plan(plan)

    print(json.dumps({
        "status": "ok",
        "plan_path": str(path),
        "plan_summary": {
            "total_trades": plan["total_trades"],
            "total_spend_usd": plan["total_spend_usd"],
            "generated_at": plan["generated_at"],
        },
    }, indent=2))
