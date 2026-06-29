#!/usr/bin/env python3
"""
Polymarket News-Driven Scalping Bot — Main Orchestrator
=========================================================
Core event loop that ties together:
  1. News Pipeline     (RSS feed polling, entity extraction)
  2. Market Matcher    (cross-reference news → markets)
  3. Signal Generator  (score urgency, determine direction)
  4. Scalp Executor    (entry + timed exit callbacks)
  5. Logger            (trade tracking + analytics)

ARCHITECTURE:
  ┌─────────────┐    ┌──────────────┐    ┌──────────────┐
  │ News Pipeline│───▶│Market Matcher│───▶│Signal Gen    │
  │ (RSS polls) │    │ (cache+API)  │    │ (score+dir)  │
  └─────────────┘    └──────────────┘    └──────┬───────┘
                                                │
                   ┌──────────────┐    ┌───────▼───────┐
                   │   Logger     │◀───│Scalp Executor │
                   │ (JSONL,stats)│    │ (entry→exit)  │
                   └──────────────┘    └───────────────┘

EXECUTION MODES:
  --dry-run      : Full pipeline except execution (signal output only)
  --mcp          : Execute via MCP paper trader (Hermes agent calls)
  --backtest     : Simulate execution from historical news

USAGE:
  python bot.py --dry-run          # Test the signal pipeline
  python bot.py --once             # Single scan cycle
  python bot.py                    # Continuous loop (needs MCP integration)
"""

import asyncio
import json
import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx

from config import (
    NEWS_POLL_INTERVAL,
    NEWS_MAX_AGE_SECONDS,
    MARKET_REFRESH_INTERVAL,
    ENTRY_SIZE,
    MAX_POSITIONS,
    SCALP_LOG,
    LOG_DIR,
    ROOT,
)

from news_pipeline import NewsPipeline, NewsItem, score_urgency
from market_matcher import MarketMatcher, MarketMatch
from signal_generator import SignalGenerator, ScalpSignal
from scalp_executor import ScalpExecutor, ScalpResult, log_scalp_result
from logger import ScalpLogger
from strategy_presets import (
    append_command_history,
    filter_commands_for_preset,
    get_active_preset_from_state,
)

# ── Logging Setup ───────────────────────────────────────────────

def setup_logging(level: int = logging.INFO):
    """Configure structured logging to file + console."""
    log_file = LOG_DIR / f"bot_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"

    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )

    # File handler
    fh = logging.FileHandler(log_file)
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)

    # Console handler
    ch = logging.StreamHandler()
    ch.setLevel(level)
    ch.setFormatter(fmt)

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.addHandler(fh)
    root.addHandler(ch)

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    return log_file


# ── Trade Command Queue ─────────────────────────────────────────

class TradeCommandQueue:
    """
    Thread-safe queue of trade commands for the MCP execution layer.
    The Hermes agent reads from this queue and executes MCP calls.
    """
    def __init__(self, output_dir: Path | None = None):
        self._queue: asyncio.Queue[dict] = asyncio.Queue()
        self.output_dir = output_dir or (ROOT / "trade_commands")
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._pending: list[dict] = []

    async def put(self, command: dict):
        """Add a trade command to the queue."""
        await self._queue.put(command)
        self._pending.append(command)
        # Also write to disk for agent consumption
        self._flush_to_disk()

    async def get(self) -> dict | None:
        """Get next trade command (non-blocking)."""
        try:
            return self._queue.get_nowait()
        except asyncio.QueueEmpty:
            return None

    def _flush_to_disk(self):
        """Write pending commands to the latest_commands.json file."""
        path = self.output_dir / "latest_commands.json"
        with open(path, "w") as f:
            json.dump(self._pending[-20:], f, indent=2)  # Keep last 20

    def get_pending(self) -> list[dict]:
        return list(self._pending)

    def mark_executed(self, command_id: str):
        self._pending = [c for c in self._pending if c.get("id") != command_id]


# ── Main Bot ────────────────────────────────────────────────────

class NewsScalpBot:
    """
    Main orchestrator for the news-driven scalping bot.

    Lifecycle:
        1. Initialize all components
        2. Prime market cache
        3. Main loop: poll news → match markets → generate signals
        4. Signals go to trade queue for MCP execution
    """

    def __init__(
        self,
        dry_run: bool = False,
        continuous: bool = True,
        entry_callback=None,
        exit_callback=None,
        balance_callback=None,
        max_news_age_seconds: int = NEWS_MAX_AGE_SECONDS,
    ):
        self.dry_run = dry_run
        self.continuous = continuous
        self.max_news_age_seconds = max_news_age_seconds
        self._running = False

        # Shared HTTP client
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(20.0),
            follow_redirects=True,
            headers={
                "User-Agent": "PolymarketNewsScalpBot/1.0",
                "Accept-Encoding": "gzip, deflate",
            },
        )

        # Components
        self.news = NewsPipeline(client=self._http)
        self.matcher = MarketMatcher(client=self._http)
        self.signal_gen = SignalGenerator()
        self.executor = ScalpExecutor(
            entry_callback=entry_callback,
            exit_callback=exit_callback,
            balance_callback=balance_callback,
        )
        self.trade_queue = TradeCommandQueue()
        self.log_reader = ScalpLogger()

        # Stats
        self.cycle_count = 0
        self.signals_generated = 0
        self.start_time: Optional[float] = None

    async def initialize(self):
        """Prime caches and validate connectivity without consuming news."""
        logger = logging.getLogger("polymarket.bot")
        logger.info("="*50)
        logger.info("  News Scalp Bot Initializing...")
        logger.info("="*50)

        # Refresh market cache
        count = await self.matcher.refresh_cache()
        logger.info(f"Market cache: {count} active markets")

        # Quick connectivity test — fetch from a single feed without dedup
        test_items = await self.news.fetch_feed("Al Jazeera", 
            "https://www.aljazeera.com/xml/rss/all.xml")
        if test_items:
            for item in test_items[:3]:
                item.urgency_score, _ = score_urgency(item.title)
                logger.info(f"  [{item.urgency_score:.2f}] {item.source}: {item.title[:80]}")
        logger.info(f"Feed test: {len(test_items)} items (not consumed for dedup)")

        logger.info("Bot initialized. Ready to scalp.")

    async def _process_news_items(self, items: list[NewsItem]) -> list[dict]:
        """
        Process a batch of news items through the full pipeline.
        Returns list of trade commands.
        """
        commands = []
        logger = logging.getLogger("polymarket.bot")

        for item in items:
            # Skip very low-urgency items
            if item.urgency_score < 0.15:
                logger.debug(f"  Skip (low urgency {item.urgency_score:.2f}): {item.title[:60]}")
                continue

            # Match against markets
            matches = await self.matcher.match_news(item)
            if not matches:
                logger.debug(f"  Skip (no match): [{item.urgency_score:.2f}] {item.title[:60]}")
                continue

            # Generate signals from top match
            for match in matches[:2]:  # Top 2 matches per news item
                signal = self.signal_gen.generate(
                    match,
                    active_positions=self.executor.active_count(),
                )
                if signal is None:
                    continue

                self.signals_generated += 1

                # Build trade command
                command = {
                    "id": f"scalp_{int(time.time() * 1000)}_{len(commands)}",
                    "action": "buy",
                    "slug_or_id": signal.market_slug,
                    "outcome": signal.outcome,
                    "amount_usd": float(signal.amount_usd),
                    "shares": signal.shares,
                    "estimated_price": signal.estimated_entry_price,
                    "hold_seconds": signal.hold_seconds,
                    "order_type": "fok",
                    "metadata": {
                        "urgency_score": signal.urgency_score,
                        "match_score": signal.match_score,
                        "direction_hint": signal.direction_hint,
                        "news_title": signal.news_title[:120],
                        "news_source": signal.news_source,
                        "matched_entities": signal.matched_entities,
                        "signal_type": "news_scalp",
                        "generated_at": signal.generated_at,
                    },
                }

                preset = get_active_preset_from_state()
                filtered = filter_commands_for_preset([command], preset)
                if not filtered:
                    logger.debug(
                        "  Skip (active preset filter): %s",
                        command["metadata"]["news_title"][:60],
                    )
                    continue

                command = filtered[0]
                commands.append(command)
                await self.trade_queue.put(command)

                if not self.dry_run and self.executor.can_enter(signal):
                    result = await self.executor.enter(signal)
                    if result:
                        log_scalp_result(result)
                        # Schedule exit
                        asyncio.create_task(self._schedule_exit(signal.condition_id, signal.hold_seconds))

        return commands

    async def _schedule_exit(self, condition_id: str, hold_seconds: int):
        """Schedule an exit after hold_seconds."""
        logger = logging.getLogger("polymarket.bot")
        logger.info(f"Scheduled exit for {condition_id[:16]} in {hold_seconds}s")

        await asyncio.sleep(hold_seconds)

        result = await self.executor.exit(condition_id)
        if result:
            log_scalp_result(result)
            logger.info(
                f"Scalp complete: {result.outcome} on {result.market_slug[:40]} — "
                f"P&L=${result.pnl:.4f} ({result.pnl_pct:.2f}%)"
            )

    async def _scan_cycle(self):
        """Single scan cycle: poll news → process → generate signals."""
        logger = logging.getLogger("polymarket.bot")
        cycle_start = time.monotonic()

        # Refresh market cache if stale
        if self.matcher.cache.stale:
            await self.matcher.refresh_cache()

        # Poll news feeds
        t_news_start = time.monotonic()
        items = await self.news.poll_all(max_age=self.max_news_age_seconds)
        t_news = (time.monotonic() - t_news_start) * 1000

        # Process through pipeline
        t_proc_start = time.monotonic()
        commands = await self._process_news_items(items)
        t_proc = (time.monotonic() - t_proc_start) * 1000

        cycle_ms = (time.monotonic() - cycle_start) * 1000

        self.cycle_count += 1
        preset = get_active_preset_from_state()
        append_command_history(
            commands,
            dry_run=self.dry_run,
            preset_name=preset.name if preset else "",
        )
        logger.debug(
            f"Cycle #{self.cycle_count}: {len(items)} news → {len(commands)} signals "
            f"[news:{t_news:.0f}ms proc:{t_proc:.0f}ms total:{cycle_ms:.0f}ms]"
        )

        return len(commands)

    async def run_once(self):
        """Run a single scan-and-signal cycle."""
        await self.initialize()
        commands = await self._scan_cycle()

        logger = logging.getLogger("polymarket.bot")
        logger.info(f"\n{'='*50}")
        logger.info(f"  Scan complete: {commands} trade commands generated")
        logger.info(f"  Market cache: {len(self.matcher.cache.markets)} markets")
        logger.info(f"  News stats: {self.news.stats}")
        logger.info(f"  Active scalps: {self.executor.active_count()}")
        logger.info(f"  Trade commands: {self.trade_queue.output_dir}/latest_commands.json")
        logger.info(f"{'='*50}\n")

        return commands

    async def run_continuous(self):
        """Run the bot in continuous mode — polls every NEWS_POLL_INTERVAL seconds."""
        await self.initialize()
        self._running = True
        self.start_time = time.time()

        logger = logging.getLogger("polymarket.bot")
        logger.info(f"Starting continuous loop (poll every {NEWS_POLL_INTERVAL}s)...")
        logger.info("Press Ctrl+C to stop.\n")

        while self._running:
            try:
                commands = await self._scan_cycle()

                # Periodic summary
                if self.cycle_count % 12 == 0:  # Every ~60 seconds
                    elapsed = time.time() - self.start_time
                    logger.info(
                        f"  [{elapsed:.0f}s] {self.cycle_count} cycles, "
                        f"{self.signals_generated} signals, "
                        f"{self.executor.active_count()} active scalps, "
                        f"news:{self.news.stats}"
                    )

            except Exception as e:
                logger.error(f"Cycle error: {e}", exc_info=True)

            await asyncio.sleep(NEWS_POLL_INTERVAL)

    def stop(self):
        """Signal the bot to stop gracefully."""
        self._running = False

    async def shutdown(self):
        """Graceful shutdown — exit all positions and close connections."""
        logger = logging.getLogger("polymarket.bot")
        logger.info("Shutting down...")

        # Exit all open scalps
        if self.executor.active_count() > 0:
            logger.info(f"Exiting {self.executor.active_count()} active scalps...")
            results = await self.executor.exit_all()
            for r in results:
                log_scalp_result(r)
                logger.info(f"  Closed: {r.market_slug[:40]} P&L=${r.pnl:.4f}")

        # Print summary
        self.log_reader.print_summary()

        # Close connections
        await self.news.close()
        await self.matcher.close()
        await self._http.aclose()

        logger.info("Bot shutdown complete.")
        return self.executor.get_summary()

    async def get_status(self) -> dict:
        """Get current bot status for monitoring."""
        return {
            "running": self._running,
            "cycle_count": self.cycle_count,
            "signals_generated": self.signals_generated,
            "active_scalps": self.executor.active_count(),
            "uptime_seconds": time.time() - self.start_time if self.start_time else 0,
            "news_stats": self.news.stats,
            "market_cache": len(self.matcher.cache.markets),
            "market_cache_age": self.matcher.cache.age_seconds,
            "executor_stats": self.executor.get_summary(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }


# ── CLI Entry Point ─────────────────────────────────────────────

async def main():
    import argparse

    parser = argparse.ArgumentParser(
        description="Polymarket News-Driven Scalping Bot",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python bot.py --dry-run --once    # Test pipeline, single cycle
  python bot.py --dry-run            # Test pipeline continuously
  python bot.py --once               # Single cycle (needs MCP callbacks)
  python bot.py                      # Full continuous mode
        """,
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Run pipeline without executing trades",
    )
    parser.add_argument(
        "--once", action="store_true",
        help="Run a single scan cycle and exit",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true",
        help="Verbose logging (DEBUG level)",
    )
    parser.add_argument(
        "--json-status", action="store_true",
        help="Output bot status as JSON and exit",
    )
    parser.add_argument(
        "--max-age", type=int, default=NEWS_MAX_AGE_SECONDS,
        help=f"Max headline age in seconds (default: {NEWS_MAX_AGE_SECONDS})",
    )
    parser.add_argument(
        "--summary", action="store_true",
        help="Print trade history summary and exit",
    )
    args = parser.parse_args()

    # Just show summary
    if args.summary:
        log_reader = ScalpLogger()
        log_reader.print_summary()
        return

    # Setup logging
    log_level = logging.DEBUG if args.verbose else logging.INFO
    log_file = setup_logging(log_level)

    logger = logging.getLogger("polymarket.bot")
    logger.info(f"Log file: {log_file}")
    logger.info(f"Mode: {'DRY RUN' if args.dry_run else 'LIVE'} | "
                 f"{'Single cycle' if args.once else 'Continuous'}")

    bot = NewsScalpBot(
        dry_run=args.dry_run,
        continuous=not args.once,
        max_news_age_seconds=args.max_age,
    )

    # Handle signals for graceful shutdown
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, bot.stop)
        except NotImplementedError:
            pass  # Windows doesn't support add_signal_handler

    try:
        if args.json_status:
            await bot.initialize()
            status = await bot.get_status()
            print(json.dumps(status, indent=2))
        elif args.once:
            await bot.run_once()
        else:
            await bot.run_continuous()
    except KeyboardInterrupt:
        logger.info("Keyboard interrupt received")
    finally:
        await bot.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
