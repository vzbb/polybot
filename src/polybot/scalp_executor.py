"""
Scalp Executor — Execute Trades via Paper Trader MCP
=====================================================
Places $5 paper trades and manages timed exits.

IMPORTANT: This module is designed to be called from the main bot
which has access to the Hermes MCP tool interface. It does NOT
call MCP directly — instead it produces structured commands that
the bot runner executes via the MCP tools.

Execution Flow:
    1. Receive ScalpSignal
    2. Validate (cooldown, balance, risk)
    3. Execute entry via paper trader MCP (buy)
    4. Start hold timer (5-10 min)
    5. Exit via paper trader MCP (sell)
    6. Record result
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Optional

from config import (
    BANKROLL,
    ENTRY_SIZE,
    COOLDOWN_MINUTES,
    SCALP_HOLD_SECONDS,
    SCALP_HOLD_MAX_SECONDS,
    SCALP_LOG,
)

logger = logging.getLogger("polymarket.executor")


@dataclass
class ScalpResult:
    """Result of a completed scalp trade."""
    # Identity
    market_slug: str
    condition_id: str
    question: str
    outcome: str

    # Entry
    entry_price: float
    entry_shares: float
    entry_amount: float
    entry_time: str
    entry_epoch: float

    # Exit
    exit_price: Optional[float] = None
    exit_shares: Optional[float] = None
    exit_amount: Optional[float] = None
    exit_time: Optional[str] = None
    exit_epoch: Optional[float] = None

    # P&L
    pnl: Optional[float] = None
    pnl_pct: Optional[float] = None
    profit_target_hit: bool = False

    # Metadata
    signal_type: str = "news_scalp"
    urgency_score: float = 0.0
    match_score: float = 0.0
    hold_seconds: int = SCALP_HOLD_SECONDS
    news_title: str = ""
    news_source: str = ""
    matched_entities: list[str] = field(default_factory=list)

    # Status
    status: str = "entered"  # entered, held, exited, cancelled, error
    error_msg: Optional[str] = None

    # Account state
    cash_after: Optional[float] = None
    total_value_after: Optional[float] = None


class ScalpExecutor:
    """
    Manages scalp trade lifecycle: entry → hold → exit → record.

    This is the coordinator that the bot calls. It produces commands
    for the MCP layer and tracks state.
    """

    def __init__(
        self,
        entry_callback: Callable[[dict], Any] | None = None,
        exit_callback: Callable[[dict], Any] | None = None,
        balance_callback: Callable[[], dict] | None = None,
        cooldown_minutes: int = COOLDOWN_MINUTES,
    ):
        """
        Args:
            entry_callback: async function to execute a buy (receives trade dict)
            exit_callback: async function to execute a sell (receives trade dict)
            balance_callback: async function to get balance
            cooldown_minutes: cooldown between trades on same market
        """
        self._entry_cb = entry_callback
        self._exit_cb = exit_callback
        self._balance_cb = balance_callback
        self._cooldown_minutes = cooldown_minutes

        # Active scalps
        self.active_scalps: dict[str, ScalpResult] = {}  # keyed by condition_id
        self._recent_trades: dict[str, float] = {}        # market → last trade epoch

        # Stats
        self.stats = {
            "total_scalps": 0,
            "wins": 0,
            "losses": 0,
            "errors": 0,
            "total_pnl": 0.0,
            "best_scalp": 0.0,
            "worst_scalp": 0.0,
        }

    def is_cooling_down(self, market_slug: str) -> bool:
        """Check if a market is in cooldown."""
        last = self._recent_trades.get(market_slug, 0)
        if last == 0:
            return False
        return (time.time() - last) < (self._cooldown_minutes * 60)

    def record_cooldown(self, market_slug: str):
        """Record a trade time for cooldown."""
        self._recent_trades[market_slug] = time.time()

    def can_enter(self, signal) -> bool:
        """Check if we can enter a new scalp."""
        # Position limit
        if len(self.active_scalps) >= 3:
            logger.debug("Max concurrent scalps reached")
            return False

        # Cooldown
        if self.is_cooling_down(signal.market_slug):
            logger.debug(f"Market {signal.market_slug[:40]} in cooldown")
            return False

        return True

    async def enter(self, signal) -> Optional[ScalpResult]:
        """
        Execute entry via callback.

        The callback should be an async function that calls paper trader MCP buy.
        Returns ScalpResult on success, None on failure.
        """
        if not self._entry_cb:
            logger.error("No entry callback configured")
            return None

        logger.info(f"ENTER: {signal.outcome} on {signal.market_slug[:60]} @ ${signal.estimated_entry_price:.4f}")

        try:
            result = await self._entry_cb({
                "slug_or_id": signal.market_slug,
                "outcome": signal.outcome,
                "amount_usd": float(signal.amount_usd),
                "order_type": "fok",
            })
        except Exception as e:
            logger.error(f"Entry callback failed: {e}")
            return None

        # Build ScalpResult from entry
        now = datetime.now(timezone.utc)
        scalp = ScalpResult(
            market_slug=signal.market_slug,
            condition_id=signal.condition_id,
            question=signal.question,
            outcome=signal.outcome,
            entry_price=signal.estimated_entry_price,
            entry_shares=signal.shares,
            entry_amount=float(signal.amount_usd),
            entry_time=now.isoformat(),
            entry_epoch=now.timestamp(),
            signal_type=signal.signal_type,
            urgency_score=signal.urgency_score,
            match_score=signal.match_score,
            hold_seconds=signal.hold_seconds,
            news_title=signal.news_title,
            news_source=signal.news_source,
            matched_entities=signal.matched_entities,
            status="entered",
        )

        # Track active scalp
        self.active_scalps[signal.condition_id] = scalp
        self.record_cooldown(signal.market_slug)
        self.stats["total_scalps"] += 1

        return scalp

    async def exit(self, condition_id: str) -> Optional[ScalpResult]:
        """
        Exit a scalp position via callback.

        The callback should be an async function that calls paper trader MCP sell.
        """
        scalp = self.active_scalps.get(condition_id)
        if not scalp:
            logger.warning(f"No active scalp for {condition_id}")
            return None

        if not self._exit_cb:
            logger.error("No exit callback configured")
            return None

        logger.info(f"EXIT: {scalp.outcome} on {scalp.market_slug[:60]} after {scalp.hold_seconds}s")

        try:
            result = await self._exit_cb({
                "slug_or_id": scalp.market_slug,
                "outcome": scalp.outcome,
                "shares": scalp.entry_shares,
                "order_type": "fak",
            })
        except Exception as e:
            logger.error(f"Exit callback failed: {e}")
            scalp.status = "error"
            scalp.error_msg = str(e)
            self.stats["errors"] += 1
            return scalp

        now = datetime.now(timezone.utc)
        scalp.exit_time = now.isoformat()
        scalp.exit_epoch = now.timestamp()
        scalp.status = "exited"

        # Calculate P&L
        # For paper trader: entry cost = entry_shares * entry_price
        # Exit proceeds = entry_shares * exit_price (simplified)
        # Actual P&L tracking should use the real fill data from MCP
        if isinstance(result, dict):
            # Try to extract real fill data
            scalp.exit_price = result.get("avg_price", scalp.entry_price)
            scalp.exit_amount = result.get("total", scalp.entry_shares * scalp.exit_price)
        else:
            scalp.exit_price = scalp.entry_price
            scalp.exit_amount = scalp.entry_shares * scalp.entry_price

        # Simplified P&L: (exit_price - entry_price) * shares
        if scalp.exit_price and scalp.entry_price:
            scalp.pnl = (scalp.exit_price - scalp.entry_price) * scalp.entry_shares
            if scalp.entry_price > 0:
                scalp.pnl_pct = ((scalp.exit_price - scalp.entry_price) / scalp.entry_price) * 100

        if scalp.pnl and scalp.pnl > 0:
            self.stats["wins"] += 1
            if scalp.pnl > self.stats["best_scalp"]:
                self.stats["best_scalp"] = scalp.pnl
        elif scalp.pnl and scalp.pnl <= 0:
            self.stats["losses"] += 1
            if scalp.pnl < self.stats["worst_scalp"]:
                self.stats["worst_scalp"] = scalp.pnl

        self.stats["total_pnl"] += scalp.pnl or 0

        # Remove from active
        del self.active_scalps[condition_id]

        return scalp

    async def exit_all(self) -> list[ScalpResult]:
        """Exit all active scalps."""
        results = []
        for cid in list(self.active_scalps.keys()):
            result = await self.exit(cid)
            if result:
                results.append(result)
        return results

    async def get_balance_info(self) -> dict:
        """Get current balance via callback."""
        if self._balance_cb:
            try:
                return await self._balance_cb()
            except Exception as e:
                logger.error(f"Balance callback failed: {e}")
        return {}

    def active_count(self) -> int:
        return len(self.active_scalps)

    def get_summary(self) -> dict:
        """Get execution summary."""
        win_rate = 0.0
        total_closed = self.stats["wins"] + self.stats["losses"]
        if total_closed > 0:
            win_rate = self.stats["wins"] / total_closed * 100

        return {
            **self.stats,
            "active_scalps": len(self.active_scalps),
            "win_rate": round(win_rate, 1),
            "total_trades": total_closed,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }


def log_scalp_result(result: ScalpResult):
    """Append a scalp result to the JSONL log file."""
    entry = {
        "market_slug": result.market_slug,
        "condition_id": result.condition_id,
        "question": result.question,
        "outcome": result.outcome,
        "entry_price": result.entry_price,
        "entry_shares": result.entry_shares,
        "entry_amount": result.entry_amount,
        "entry_time": result.entry_time,
        "entry_epoch": result.entry_epoch,
        "exit_price": result.exit_price,
        "exit_amount": result.exit_amount,
        "exit_time": result.exit_time,
        "exit_epoch": result.exit_epoch,
        "pnl": result.pnl,
        "pnl_pct": result.pnl_pct,
        "hold_seconds": result.hold_seconds,
        "urgency_score": result.urgency_score,
        "match_score": result.match_score,
        "news_title": result.news_title,
        "news_source": result.news_source,
        "matched_entities": result.matched_entities,
        "status": result.status,
        "error_msg": result.error_msg,
    }
    with open(SCALP_LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")


# ── Standalone Test ─────────────────────────────────────────────

async def _test():
    """Test the executor with mock callbacks."""
    logging.basicConfig(level=logging.INFO)

    async def mock_entry(trade):
        print(f"  [MOCK] Buy: {trade['outcome']} on {trade['slug_or_id'][:50]}, ${trade['amount_usd']}")
        return {"ok": True, "avg_price": 0.65, "total": trade["amount_usd"]}

    async def mock_exit(trade):
        print(f"  [MOCK] Sell: {trade['outcome']} on {trade['slug_or_id'][:50]}, {trade['shares']} shares")
        return {"ok": True, "avg_price": 0.67, "total": trade["shares"] * 0.67}

    async def mock_balance():
        bankroll = float(BANKROLL)
        return {"cash": bankroll, "total_value": bankroll}

    from signal_generator import ScalpSignal
    from decimal import Decimal

    executor = ScalpExecutor(
        entry_callback=mock_entry,
        exit_callback=mock_exit,
        balance_callback=mock_balance,
    )

    # Simulate a signal
    signal = ScalpSignal(
        market_slug="will-fed-cut-rates-emergency",
        condition_id="0x1234",
        question="Will the Fed cut rates?",
        outcome="Yes",
        amount_usd=Decimal("5.0"),
        shares=7.69,
        estimated_entry_price=0.65,
        urgency_score=0.9,
        match_score=0.75,
        hold_seconds=300,
        news_title="Fed announces emergency rate cut",
        news_source="Reuters",
        matched_entities=["Fed"],
    )

    print("\n=== Scalp Executor Test ===")

    # Enter
    result = await executor.enter(signal)
    if result:
        print(f"  Entered: {result.outcome} @ ${result.entry_price}, {result.entry_shares} shares")
        log_scalp_result(result)

    # Hold (simulated)
    print(f"  Active scalps: {executor.active_count()}")

    # Exit
    result = await executor.exit("0x1234")
    if result:
        print(f"  Exited: P&L=${result.pnl:.2f} ({result.pnl_pct:.2f}%)")
        log_scalp_result(result)

    print(f"\n  Summary: {executor.get_summary()}")


if __name__ == "__main__":
    asyncio.run(_test())
