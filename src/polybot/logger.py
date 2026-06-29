"""
Logger — Scalp Trade Analytics & Reporting
============================================
Tracks every scalp: entry, exit, P&L, news source, and performance
metrics. Generates daily summaries and trade logs.
"""

import json
import logging
import os
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from config import SCALP_LOG, LOG_DIR
from strategy_presets import (
    load_presets,
    get_preset_by_name,
    load_sessions,
    save_sessions,
    build_strategy_comparison,
    SessionRun,
    StrategyPreset,
    get_next_run_number,
)

logger = logging.getLogger("polymarket.logger")


@dataclass
class DailyReport:
    """Daily performance summary."""
    date: str
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    errors: int = 0
    total_pnl: float = 0.0
    avg_pnl: float = 0.0
    best_trade: float = 0.0
    worst_trade: float = 0.0
    win_rate: float = 0.0
    total_volume: float = 0.0  # Total amount traded
    avg_hold_seconds: float = 0.0
    top_sources: dict[str, int] = None  # news source → trade count
    strategy_tag: dict = None            # {news_source, event_type, hold_time, signal_type}

    def __post_init__(self):
        if self.top_sources is None:
            self.top_sources = {}
        if self.strategy_tag is None:
            self.strategy_tag = {}


class ScalpLogger:
    """Reads and analyzes the scalp history log."""

    def __init__(self, log_path: Path = SCALP_LOG):
        self.log_path = log_path

    def read_all_scalps(self) -> list[dict]:
        """Read all scalp entries from the JSONL log."""
        if not self.log_path.exists():
            return []
        entries = []
        with open(self.log_path) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
        return entries

    def get_daily_reports(self, days: int = 7) -> list[DailyReport]:
        """Generate daily reports for the last N days."""
        entries = self.read_all_scalps()
        if not entries:
            return []

        # Group by date
        by_date = defaultdict(list)
        for entry in entries:
            # Extract date from entry_time or exit_time
            ts = entry.get("entry_epoch") or entry.get("entry_time", "")
            if isinstance(ts, str):
                date = ts[:10]
            else:
                try:
                    date = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
                except Exception:
                    continue
            by_date[date].append(entry)

        reports = []
        for date in sorted(by_date.keys(), reverse=True)[:days]:
            day_entries = by_date[date]
            trades = [e for e in day_entries if e.get("status") in ("exited",)]
            wins = [e for e in trades if (e.get("pnl") or 0) > 0]
            losses = [e for e in trades if (e.get("pnl") or 0) <= 0]
            errors = [e for e in day_entries if e.get("status") == "error"]

            pnls = [e.get("pnl", 0) or 0 for e in trades]
            total_pnl = sum(pnls)

            # Source breakdown
            sources = defaultdict(int)
            for e in day_entries:
                src = e.get("news_source", "unknown")
                sources[src] += 1

            # Hold times
            hold_times = [e.get("hold_seconds", 0) or 0 for e in trades]

            report = DailyReport(
                date=date,
                total_trades=len(trades),
                wins=len(wins),
                losses=len(losses),
                errors=len(errors),
                total_pnl=round(total_pnl, 4),
                avg_pnl=round(total_pnl / len(trades), 4) if trades else 0.0,
                best_trade=round(max(pnls), 4) if pnls else 0.0,
                worst_trade=round(min(pnls), 4) if pnls else 0.0,
                win_rate=round(len(wins) / len(trades) * 100, 1) if trades else 0.0,
                total_volume=round(sum(e.get("entry_amount", 0) or 0 for e in trades), 2),
                avg_hold_seconds=round(sum(hold_times) / len(hold_times), 0) if hold_times else 0,
                top_sources=dict(sorted(sources.items(), key=lambda x: x[1], reverse=True)[:5]),
            )
            reports.append(report)

        return reports

    def get_all_time_stats(self) -> dict:
        """Get all-time performance statistics."""
        entries = self.read_all_scalps()
        trades = [e for e in entries if e.get("status") in ("exited",)]
        if not trades:
            return {"total_trades": 0, "message": "No completed trades yet"}

        pnls = [e.get("pnl", 0) or 0 for e in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]

        # Calculate streaks
        current_streak = 0
        max_win_streak = 0
        max_loss_streak = 0
        for pnl in reversed(pnls):
            if pnl > 0:
                if current_streak >= 0:
                    current_streak += 1
                else:
                    current_streak = 1
            else:
                if current_streak <= 0:
                    current_streak -= 1
                else:
                    current_streak = -1
            max_win_streak = max(max_win_streak, current_streak)
            max_loss_streak = min(max_loss_streak, current_streak)

        total_pnl = sum(pnls)
        avg_pnl = total_pnl / len(pnls) if pnls else 0

        # Urgency analysis
        high_urgency = [e for e in trades if (e.get("urgency_score") or 0) >= 0.8]
        med_urgency = [e for e in trades if 0.6 <= (e.get("urgency_score") or 0) < 0.8]
        low_urgency = [e for e in trades if (e.get("urgency_score") or 0) < 0.6]

        return {
            "total_trades": len(trades),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(len(wins) / len(trades) * 100, 1),
            "total_pnl": round(total_pnl, 4),
            "avg_pnl": round(avg_pnl, 4),
            "best_trade": round(max(pnls), 4),
            "worst_trade": round(min(pnls), 4),
            "max_win_streak": abs(max_win_streak),
            "max_loss_streak": abs(max_loss_streak),
            "best_source": self._best_source(entries),
            "urgency_breakdown": {
                "high": {"count": len(high_urgency), "win_rate": round(len([e for e in high_urgency if (e.get("pnl") or 0) > 0]) / max(len(high_urgency), 1) * 100, 1)},
                "medium": {"count": len(med_urgency), "win_rate": round(len([e for e in med_urgency if (e.get("pnl") or 0) > 0]) / max(len(med_urgency), 1) * 100, 1)},
                "low": {"count": len(low_urgency), "win_rate": round(len([e for e in low_urgency if (e.get("pnl") or 0) > 0]) / max(len(low_urgency), 1) * 100, 1)},
            },
        }

    # ── Strategy Tagging & Session Tracking ─────────────────────────

    def tag_trade(self, entry: dict, tags: dict) -> dict:
        """Add strategy tags to a trade record in-place."""
        entry["strategy_tags"] = {
            "news_source": tags.get("news_source", ""),
            "event_type": tags.get("event_type", ""),
            "hold_time": tags.get("hold_time", ""),
            "signal_type": tags.get("signal_type", ""),
        }
        return entry

    def get_trades_by_tag(self, axis: str) -> dict:
        """Group completed trades by a specific strategy tag axis."""
        entries = self.read_all_scalps()
        completed = [e for e in entries if e.get("status") in ("exited",)]
        grouped = defaultdict(lambda: {"total_pnl": 0.0, "trades": 0, "wins": 0, "losses": 0})
        for e in completed:
            tags = e.get("strategy_tags", {})
            key = tags.get(axis, "untagged")
            pnl = e.get("pnl", 0) or 0
            grouped[key]["total_pnl"] += pnl
            grouped[key]["trades"] += 1
            if pnl > 0:
                grouped[key]["wins"] += 1
            else:
                grouped[key]["losses"] += 1
        # Compute win rates
        for key in grouped:
            t = grouped[key]["trades"]
            grouped[key]["win_rate"] = round(grouped[key]["wins"] / max(t, 1) * 100, 1)
            grouped[key]["avg_pnl"] = round(grouped[key]["total_pnl"] / max(t, 1), 4)
        return dict(grouped)

    def get_strategy_breakdown(self) -> dict:
        """Get full strategy breakdown across all 4 tag axes."""
        return {
            "by_news_source": self.get_trades_by_tag("news_source"),
            "by_event_type": self.get_trades_by_tag("event_type"),
            "by_hold_time": self.get_trades_by_tag("hold_time"),
            "by_signal_type": self.get_trades_by_tag("signal_type"),
        }

    @staticmethod
    def start_session(preset_name: str, bankroll: float = 60.0) -> dict:
        """Start a new paper trading session."""
        from strategy_presets import (
            get_preset_by_name,
            load_sessions,
            save_sessions,
            get_next_run_number,
            ensure_sessions_dir,
        )
        ensure_sessions_dir()
        preset = get_preset_by_name(preset_name)
        sessions = load_sessions()
        run_number = get_next_run_number(sessions)

        session = {
            "run_number": run_number,
            "preset_name": preset_name,
            "start_time": datetime.now(timezone.utc).isoformat(),
            "end_time": None,
            "starting_bankroll": bankroll,
            "ending_bankroll": bankroll,
            "total_trades": 0,
            "wins": 0,
            "losses": 0,
            "total_pnl": 0.0,
            "win_rate": 0.0,
            "tags": preset.to_dict() if preset else {},
        }
        sessions.append(session)
        save_sessions(sessions)
        return session

    @staticmethod
    def end_session(run_number: int, ending_balance: float, trade_count: int = 0,
                    wins: int = 0, losses: int = 0) -> Optional[dict]:
        """End a session run and record final stats."""
        from strategy_presets import load_sessions, save_sessions
        sessions = load_sessions()
        for s in sessions:
            if s.get("run_number") == run_number:
                s["end_time"] = datetime.now(timezone.utc).isoformat()
                s["ending_bankroll"] = ending_balance
                s["total_trades"] = trade_count
                s["wins"] = wins
                s["losses"] = losses
                s["total_pnl"] = ending_balance - s.get("starting_bankroll", 60.0)
                s["win_rate"] = round(wins / max(trade_count, 1) * 100, 1)
                save_sessions(sessions)
                return s
        return None

    @staticmethod
    def get_sessions() -> list[dict]:
        """Get all session runs."""
        from strategy_presets import load_sessions
        return load_sessions()

    @staticmethod
    def get_comparison() -> dict:
        """Get strategy comparison across all completed sessions."""
        from strategy_presets import load_sessions, build_strategy_comparison
        sessions = [s for s in load_sessions() if s.get("end_time")]
        return build_strategy_comparison(sessions)

    def _best_source(self, entries: list[dict]) -> str:
        """Find the news source with the best win rate."""
        by_source = defaultdict(list)
        for e in entries:
            if e.get("status") == "exited":
                by_source[e.get("news_source", "unknown")].append(e.get("pnl") or 0)

        best = ("none", 0.0, 0)
        for src, pnls in by_source.items():
            if len(pnls) >= 3:  # Min 3 trades to count
                wr = len([p for p in pnls if p > 0]) / len(pnls) * 100
                if wr > best[1]:
                    best = (src, wr, len(pnls))

        return f"{best[0]} ({best[1]:.0f}% WR, {best[2]} trades)" if best[0] != "none" else "insufficient data"

    def print_summary(self):
        """Print a formatted performance summary."""
        stats = self.get_all_time_stats()
        reports = self.get_daily_reports(days=3)

        print("\n" + "=" * 60)
        print("  POLYMARKET NEWS SCALP BOT — PERFORMANCE")
        print("=" * 60)

        if stats.get("total_trades", 0) == 0:
            print("  No completed trades yet. Start the bot to begin!")
            return

        print(f"\n  📊 ALL-TIME STATS")
        print(f"  {'Total Trades:':<20} {stats['total_trades']}")
        print(f"  {'Win Rate:':<20} {stats['win_rate']}%")
        print(f"  {'Total P&L:':<20} ${stats['total_pnl']:.4f}")
        print(f"  {'Avg P&L/Trade:':<20} ${stats['avg_pnl']:.4f}")
        print(f"  {'Best Trade:':<20} ${stats['best_trade']:.4f}")
        print(f"  {'Worst Trade:':<20} ${stats['worst_trade']:.4f}")
        print(f"  {'Max Win Streak:':<20} {stats['max_win_streak']}")
        print(f"  {'Max Loss Streak:':<20} {stats['max_loss_streak']}")
        print(f"  {'Best Source:':<20} {stats['best_source']}")

        if reports:
            print(f"\n  📅 RECENT DAYS")
            for r in reports:
                print(f"\n  {r.date}: {r.total_trades} trades, {r.win_rate}% WR, P&L=${r.total_pnl:.4f}")
                if r.top_sources:
                    top_src = list(r.top_sources.keys())[0]
                    print(f"    Top source: {top_src}")
        print()


# ── Standalone Test ─────────────────────────────────────────────

def _test():
    logger = ScalpLogger()
    logger.print_summary()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    _test()
