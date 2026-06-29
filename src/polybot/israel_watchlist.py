#!/usr/bin/env python3
"""
Israel/Iran Conflict Market Watchlist
======================================
Hardcoded list of 8 focused markets. Pulls live prices from Gamma API
every 30 seconds via event slugs. Stores history for velocity detection.
"""
import json
import logging
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger("polymarket.israel_watchlist")

# ── Watchlist — 8 core Israel/Iran markets ──────────────────────
# Each entry maps to a Gamma event slug + outcome to watch.
# Event slugs found via: GET /events?tag=geopolitics

WATCHLIST = [
    {
        "event_slug": "will-the-us-invade-iran-before-2027",
        "label": "US invades Iran",
        "watch_outcome": "Yes",
        "reason": "Escalation trigger — highest volume ($38.8M)",
    },
    {
        "event_slug": "will-the-iranian-regime-fall-by-the-end-of-2026",
        "label": "Iran regime falls",
        "watch_outcome": "Yes",
        "reason": "Regime change catalyst ($20.8M)",
    },
    {
        "event_slug": "netanyahu-out-before-2027",
        "label": "Netanyahu out 2026",
        "watch_outcome": "Yes",
        "reason": "Leadership stability ($1.7M, nested market)",
    },
    {
        "event_slug": "iran-nuke-before-2027",
        "label": "Iran nuke by 2027",
        "watch_outcome": "Yes",
        "reason": "Nuclear breakout ($984K)",
    },
    {
        "event_slug": "iran-nuclear-test-before-2027",
        "label": "Iran nuclear test",
        "watch_outcome": "Yes",
        "reason": "Imminent nuclear signal ($213K)",
    },
    {
        "event_slug": "israel-and-syria-normalize-relations-in-2025",
        "label": "Israel-Syria normalize",
        "watch_outcome": "Yes",
        "reason": "Diplomatic shift — multi-date event",
    },
    {
        "event_slug": "israel-x-turkey-military-clash-before-2027",
        "label": "Israel-Turkey clash",
        "watch_outcome": "Yes",
        "reason": "Military escalation ($222K)",
    },
    {
        "event_slug": "israel-x-hamas-ceasefire-cancelled-by-october-31",
        "label": "Hamas ceasefire cancelled",
        "watch_outcome": "Yes",
        "reason": "Ceasefire breakdown ($4M)",
    },
]

# ── Price data ──────────────────────────────────────────────────

GAMMA_EVENT_URL = "https://gamma-api.polymarket.com/events/slug/{}"


@dataclass
class PricePoint:
    slug: str
    label: str
    outcome: str
    price: float
    timestamp: float


@dataclass
class MarketSnapshot:
    slug: str
    label: str
    outcome: str
    current_price: float
    prev_price: Optional[float] = None
    change_30s: float = 0.0
    change_30s_abs: float = 0.0
    volume: float = 0.0
    last_update: float = 0.0
    history: list[PricePoint] = field(default_factory=list)
    max_history: int = 60


class IsraelWatchlist:
    """Manages the Israel/Iran market watchlist with price tracking."""

    def __init__(self):
        self.watchlist = WATCHLIST
        self.snapshots: dict[str, MarketSnapshot] = {}
        self._init_snapshots()

    def _init_snapshots(self):
        for m in self.watchlist:
            slug = m["event_slug"]
            self.snapshots[slug] = MarketSnapshot(
                slug=slug,
                label=m["label"],
                outcome=m["watch_outcome"],
                current_price=0.0,
            )

    def _fetch_single(self, event_slug: str) -> dict | None:
        """Fetch event data from Gamma API via curl subprocess."""
        url = GAMMA_EVENT_URL.format(event_slug)
        try:
            result = subprocess.run(
                ["curl", "-s", "--max-time", "8", url],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode != 0 or not result.stdout:
                logger.warning(f"curl failed for {event_slug}: {result.stderr[:100]}")
                return None
            data = json.loads(result.stdout)
            if "error" in data:
                logger.warning(f"API error for {event_slug}: {data['error']}")
                return None
            return data
        except subprocess.TimeoutExpired:
            logger.warning(f"Timeout fetching {event_slug}")
            return None
        except json.JSONDecodeError as e:
            logger.warning(f"JSON parse error for {event_slug}: {e}")
            return None

    def _find_best_market(self, markets: list, target_outcome: str = "Yes") -> tuple[float, float]:
        """
        Find the best market from an event's market list.
        For multi-outcome events (like "Netanyahu out by...?"), pick the
        highest-volume market that has non-zero, non-1.0 prices (unresolved).
        Returns (price, volume).
        """
        best_price = 0.0
        best_volume = 0.0

        for mkt in markets:
            outcomes_raw = mkt.get("outcomePrices", "[]")
            if isinstance(outcomes_raw, str):
                outcomes = json.loads(outcomes_raw)
            else:
                outcomes = outcomes_raw

            vol = float(mkt.get("volume", 0))
            outcome_idx = 0 if target_outcome == "Yes" else 1

            if len(outcomes) > outcome_idx:
                try:
                    price = float(outcomes[outcome_idx])
                except (ValueError, TypeError):
                    price = 0.0
            else:
                price = 0.0

            # Skip resolved/near-resolved markets (price 0.0 or 1.0 exactly)
            # These are already settled and won't move
            if price <= 0.0 or price >= 1.0:
                continue

            # Prefer market with highest volume among active ones
            if vol > best_volume:
                best_volume = vol
                best_price = price

        return best_price, best_volume

    def fetch_prices(self) -> dict[str, MarketSnapshot]:
        """Fetch current prices for all watched markets from Gamma API."""
        for market in self.watchlist:
            event_slug = market["event_slug"]
            data = self._fetch_single(event_slug)
            if data is None:
                continue

            snap = self.snapshots[event_slug]
            markets_list = data.get("markets", [])
            if not markets_list:
                continue

            # Find best market by volume (handles multi-outcome events)
            new_price, volume = self._find_best_market(
                markets_list, target_outcome=market["watch_outcome"]
            )

            snap.volume = volume
            snap.prev_price = snap.current_price
            snap.last_update = time.time()

            # Calculate 30s change
            if snap.prev_price and snap.prev_price > 0:
                snap.change_30s_abs = new_price - snap.prev_price
                snap.change_30s = (snap.change_30s_abs / snap.prev_price) * 100
            else:
                snap.change_30s = 0.0
                snap.change_30s_abs = 0.0

            snap.current_price = new_price

            # Store history
            snap.history.append(PricePoint(
                slug=event_slug,
                label=snap.label,
                outcome=snap.outcome,
                price=new_price,
                timestamp=time.time(),
            ))
            if len(snap.history) > snap.max_history:
                snap.history = snap.history[-snap.max_history:]

        return self.snapshots

    def get_all_snapshots(self) -> list[dict]:
        """Return all snapshots as dicts for display/export."""
        results = []
        for slug, snap in self.snapshots.items():
            results.append({
                "slug": snap.slug,
                "label": snap.label,
                "outcome": snap.outcome,
                "price": round(snap.current_price, 4),
                "change_30s_pct": round(snap.change_30s, 2),
                "volume": round(snap.volume, 0),
                "last_update": snap.last_update,
            })
        return results

    def price_velocity(self, slug: str, window_seconds: int = 30) -> float:
        """Calculate price velocity over a time window. Returns % change."""
        snap = self.snapshots.get(slug)
        if not snap or len(snap.history) < 2:
            return 0.0

        now = time.time()
        cutoff = now - window_seconds
        old_prices = [p for p in snap.history if p.timestamp >= cutoff]
        if len(old_prices) < 2:
            return 0.0

        oldest = old_prices[0].price
        newest = old_prices[-1].price
        if oldest > 0:
            return ((newest - oldest) / oldest) * 100
        return 0.0

    def get_spikes(self, threshold_pct: float = 3.0) -> list[dict]:
        """Detect markets with price spikes above threshold in last 30s."""
        spikes = []
        for slug, snap in self.snapshots.items():
            if abs(snap.change_30s) >= threshold_pct:
                spikes.append({
                    "slug": slug,
                    "label": snap.label,
                    "outcome": snap.outcome,
                    "price": snap.current_price,
                    "change_pct": round(snap.change_30s, 2),
                    "direction": "up" if snap.change_30s > 0 else "down",
                })
        spikes.sort(key=lambda x: abs(x["change_pct"]), reverse=True)
        return spikes

    def get_flat_markets(self, threshold_pct: float = 0.5) -> list[dict]:
        """Find markets with very little price movement (flat)."""
        flat = []
        for slug, snap in self.snapshots.items():
            if abs(snap.change_30s) < threshold_pct and snap.current_price > 0:
                flat.append({
                    "slug": slug,
                    "label": snap.label,
                    "price": snap.current_price,
                })
        return flat

    def to_json(self) -> dict:
        """Export current state as JSON."""
        return {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "markets": self.get_all_snapshots(),
            "spikes": self.get_spikes(),
            "flat": self.get_flat_markets(),
        }


# ── Standalone test ─────────────────────────────────────────────

def _test():
    logging.basicConfig(level=logging.INFO)
    wl = IsraelWatchlist()
    print(f"Loaded {len(wl.watchlist)} markets")
    print("\nFetching prices...")
    wl.fetch_prices()

    for slug, snap in wl.snapshots.items():
        price_str = f"${snap.current_price:.4f}" if snap.current_price > 0 else "N/A"
        print(f"  {snap.label:<25} {price_str:>10}  vol=${snap.volume:,.0f}")

    print(f"\nSpikes: {wl.get_spikes()}")
    print(f"Flat: {len(wl.get_flat_markets())} markets")


if __name__ == "__main__":
    _test()
