#!/usr/bin/env python3
"""
Israel/Iran Signal Generator
=============================
Domain-specific signal logic for Israel/Iran conflict markets.

Signal types:
  1. NEWS_SPIKE + FLAT_PRICE → BUY (information edge)
  2. PRICE_SPIKE + NO_NEWS   → FOLLOW (possible leak/smart money)
  3. PRICE_FADE_AFTER_SPIKE  → TAKE PROFIT (exit at +2-5%)
  4. PRICE_DROP_2PCT         → CUT LOSS

All signals are for $5 paper entries.
"""
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger("polymarket.israel_signals")

# ── Signal types ─────────────────────────────────────────────────

@dataclass
class IsraelSignal:
    """A trading signal for Israel/Iran conflict markets."""
    # Identity
    signal_type: str  # "news_buy", "leak_follow", "take_profit", "cut_loss"
    slug: str
    label: str
    outcome: str

    # Price data
    current_price: float
    change_pct: float
    volume: float

    # Trade parameters
    action: str  # "buy" or "sell"
    amount_usd: float = 5.0
    shares: float = 0.0

    # Context
    news_headline: str = ""
    news_source: str = ""
    news_matched_keywords: list[str] = field(default_factory=list)
    reason: str = ""
    urgency: str = "medium"  # high, medium, low

    # Metadata
    generated_at: str = ""
    trigger_detail: str = ""

    def __post_init__(self):
        if not self.generated_at:
            self.generated_at = datetime.now(timezone.utc).isoformat()
        if self.current_price > 0:
            self.shares = self.amount_usd / self.current_price

    def to_trade_command(self) -> dict:
        """Convert to a trade command for the paper trader."""
        return {
            "action": self.action,
            "market_slug": self.slug,
            "outcome": self.outcome,
            "amount_usd": self.amount_usd,
            "shares": round(self.shares, 2),
            "reason": self.reason,
            "signal_type": self.signal_type,
            "urgency": self.urgency,
            "generated_at": self.generated_at,
            "trigger_detail": self.trigger_detail,
        }

    def to_dict(self) -> dict:
        return {
            "signal_type": self.signal_type,
            "slug": self.slug,
            "label": self.label,
            "outcome": self.outcome,
            "current_price": round(self.current_price, 4),
            "change_pct": round(self.change_pct, 2),
            "volume": round(self.volume, 0),
            "action": self.action,
            "amount_usd": self.amount_usd,
            "shares": round(self.shares, 2),
            "news_headline": self.news_headline[:120],
            "news_source": self.news_source,
            "reason": self.reason,
            "urgency": self.urgency,
            "generated_at": self.generated_at,
            "trigger_detail": self.trigger_detail,
        }


# ── Keyword → Market mapping ────────────────────────────────────

# Maps news keywords to which watchlist event slugs they affect
KEYWORD_MARKET_MAP = {
    "netanyahu": [
        "netanyahu-out-before-2027",
    ],
    "israel": ["*"],  # all markets
    "iran": [
        "will-the-us-invade-iran-before-2027",
        "will-the-iranian-regime-fall-by-the-end-of-2026",
        "iran-nuke-before-2027",
        "iran-nuclear-test-before-2027",
    ],
    "strike": [
        "will-the-us-invade-iran-before-2027",
        "israel-x-turkey-military-clash-before-2027",
        "iran-nuclear-test-before-2027",
    ],
    "missile": [
        "will-the-us-invade-iran-before-2027",
        "israel-x-turkey-military-clash-before-2027",
        "iran-nuke-before-2027",
    ],
    "knesset": [
        "netanyahu-out-before-2027",
    ],
    "hezbollah": [
        "israel-x-turkey-military-clash-before-2027",
        "will-the-us-invade-iran-before-2027",
    ],
    "hamas": [
        "israel-and-syria-normalize-relations-in-2025",
        "israel-x-hamas-ceasefire-cancelled-by-october-31",
    ],
    "iaea": [
        "iran-nuke-before-2027",
        "iran-nuclear-test-before-2027",
    ],
    "nuclear": [
        "iran-nuke-before-2027",
        "iran-nuclear-test-before-2027",
        "will-the-us-invade-iran-before-2027",
    ],
    "ceasefire": [
        "israel-and-syria-normalize-relations-in-2025",
        "israel-x-hamas-ceasefire-cancelled-by-october-31",
        "will-the-iranian-regime-fall-by-the-end-of-2026",
    ],
    "syria": [
        "israel-and-syria-normalize-relations-in-2025",
        "will-the-iranian-regime-fall-by-the-end-of-2026",
    ],
    "gaza": [
        "israel-and-syria-normalize-relations-in-2025",
        "israel-x-hamas-ceasefire-cancelled-by-october-31",
        "netanyahu-out-before-2027",
    ],
}

# All watchlist event slugs
ALL_WATCHLIST_SLUGS = [
    "will-the-us-invade-iran-before-2027",
    "will-the-iranian-regime-fall-by-the-end-of-2026",
    "netanyahu-out-before-2027",
    "iran-nuke-before-2027",
    "iran-nuclear-test-before-2027",
    "israel-and-syria-normalize-relations-in-2025",
    "israel-x-turkey-military-clash-before-2027",
    "israel-x-hamas-ceasefire-cancelled-by-october-31",
]


class IsraelSignalGenerator:
    """Generates trading signals by combining news and price data."""

    def __init__(self):
        # Position tracker: slug -> entry_price
        self.positions: dict[str, float] = {}
        # Cooldown: slug -> last_trade_time
        self.cooldowns: dict[str, float] = {}
        self.cooldown_seconds = 300  # 5 min between trades on same market
        # Signal history
        self.signal_history: list[dict] = []

    def update_position(self, slug: str, entry_price: float, entered: bool = True):
        """Track an open position."""
        if entered:
            self.positions[slug] = entry_price
            self.cooldowns[slug] = time.time()
        elif slug in self.positions:
            del self.positions[slug]

    def _resolve_markets(self, matched_labels: list[str], matched_keywords: list[str] | None = None) -> list[str]:
        """Map LLM labels or legacy keywords to affected market slugs."""
        # LLM-provided labels are highest priority
        label_to_slug = {
            "US invades Iran": ["will-the-us-invade-iran-before-2027"],
            "Iran regime falls": ["will-the-iranian-regime-fall-by-the-end-of-2026"],
            "Netanyahu out 2026": ["netanyahu-out-before-2027"],
            "Iran nuke by 2027": ["iran-nuke-before-2027"],
            "Iran nuclear test": ["iran-nuclear-test-before-2027"],
            "Israel-Syria normalize": ["israel-and-syria-normalize-relations-in-2025"],
            "Israel-Turkey clash": ["israel-x-turkey-military-clash-before-2027"],
            "Hamas ceasefire cancelled": ["israel-x-hamas-ceasefire-cancelled-by-october-31"],
        }
        slugs: set[str] = set()
        for label in matched_labels:
            slugs.update(label_to_slug.get(label, []))
        if not slugs and matched_keywords:
            # Fallback to legacy keyword mapping
            for kw in matched_keywords:
                kw_lower = kw.lower()
                mapped = KEYWORD_MARKET_MAP.get(kw_lower, [])
                if "*" in mapped:
                    slugs.update(ALL_WATCHLIST_SLUGS)
                else:
                    slugs.update(mapped)
        if not slugs:
            return list(ALL_WATCHLIST_SLUGS)
        return list(slugs)

    def _is_cooling_down(self, slug: str) -> bool:
        last = self.cooldowns.get(slug, 0)
        return (time.time() - last) < self.cooldown_seconds

    # ── SIGNAL 1: News spike + flat price → BUY ──────────────────

    # Sports terms that create false positives with geopolitical keywords
    SPORTS_NOISE = {
        "world cup", "fifa", "match", "lineup", "lineups", "prediction",
        "how to watch", "salah", "goal", "stadium", "score", "tournament",
        "semi-final", "quarter-final", "penalty", "kickoff", "goalkeeper",
        "hat-trick", "group stage", "round of 16", "knockout",
        "preview", "highlights", "winner", "draw", "squad",
    }

    def _is_sports_noise(self, headline: str) -> bool:
        """Reject sports headlines that contain geopolitical keywords."""
        hl = headline.lower()
        return any(term in hl for term in self.SPORTS_NOISE)

    def signal_news_buy(
        self,
        news_headline: str,
        news_source: str,
        matched_keywords: list[str],
        watchlist_snapshots: dict,
        matched_labels: list[str] | None = None,
    ) -> list[IsraelSignal]:
        """
        News detected with urgency keywords + market price is flat.
        Information edge — we know before the crowd moves the price.
        """
        # Reject sports headlines that trigger on geopolitical keywords
        if self._is_sports_noise(news_headline):
            logger.debug(f"Rejected sports noise: {news_headline[:70]}")
            return []

        signals = []
        affected_slugs = self._resolve_markets(matched_labels or [], matched_keywords)

        for slug in affected_slugs:
            if self._is_cooling_down(slug):
                continue
            if slug in self.positions:
                continue  # already have position

            snap = watchlist_snapshots.get(slug)
            if not snap or snap.current_price <= 0:
                continue

            # Market must be flat (< 1% move) AND price between 0.02-0.95
            if abs(snap.change_30s) >= 1.0:
                continue
            if snap.current_price < 0.02 or snap.current_price > 0.95:
                continue

            # Determine direction: negative news → Yes on "bad" outcome
            # Most of our markets are "bad things happening" → Yes
            negative_kw = {"strike", "missile", "nuclear", "clash", "invade", "attack"}
            positive_kw = {"ceasefire", "normalize", "deal", "peace"}

            has_negative = any(kw in negative_kw for kw in matched_keywords)
            has_positive = any(kw in positive_kw for kw in matched_keywords)

            if has_negative and not has_positive:
                outcome = "Yes"  # bad event happening
            elif has_positive and not has_negative:
                outcome = "Yes"  # positive event happening
            else:
                outcome = snap.outcome

            signal = IsraelSignal(
                signal_type="news_buy",
                slug=slug,
                label=snap.label,
                outcome=outcome,
                current_price=snap.current_price,
                change_pct=snap.change_30s,
                volume=snap.volume,
                action="buy",
                amount_usd=5.0,
                news_headline=news_headline,
                news_source=news_source,
                news_matched_keywords=matched_keywords,
                reason=f"News edge: {news_headline[:80]}",
                urgency="high" if has_negative else "medium",
                trigger_detail=f"News: '{news_headline[:60]}...' + flat price "
                              f"({snap.change_30s:+.2f}%) → BUY {outcome}",
            )
            signals.append(signal)

        return signals

    # ── SIGNAL 2: Price spike + no news → FOLLOW ─────────────────

    def signal_leak_follow(
        self,
        spikes: list[dict],
        recent_news_count: int,
        watchlist_snapshots: dict,
    ) -> list[IsraelSignal]:
        """
        Price spike >3% with no recent news → possible leak/smart money.
        Follow the direction.
        """
        if recent_news_count > 0:
            return []  # only fires when there's NO news

        signals = []
        for spike in spikes:
            slug = spike["slug"]
            if self._is_cooling_down(slug):
                continue
            if slug in self.positions:
                continue

            snap = watchlist_snapshots.get(slug)
            if not snap:
                continue

            # Buy in the direction of the spike
            outcome = spike["outcome"]
            if spike["direction"] == "down":
                outcome = "No" if outcome == "Yes" else "Yes"

            signal = IsraelSignal(
                signal_type="leak_follow",
                slug=slug,
                label=spike["label"],
                outcome=outcome,
                current_price=snap.current_price,
                change_pct=spike["change_pct"],
                volume=snap.volume,
                action="buy",
                amount_usd=5.0,
                reason=f"Possible leak: {spike['change_pct']:+.2f}% with no news",
                urgency="high",
                trigger_detail=f"Price spike {spike['change_pct']:+.2f}% "
                              f"({spike['direction']}) with ZERO news → FOLLOW",
            )
            signals.append(signal)

        return signals

    # ── SIGNAL 3: Take profit (exit at +2-5%) ────────────────────

    def signal_take_profit(
        self,
        watchlist_snapshots: dict,
        target_pct: float = 2.0,
    ) -> list[IsraelSignal]:
        """Exit positions that are up 2% or more."""
        signals = []
        for slug, entry_price in list(self.positions.items()):
            snap = watchlist_snapshots.get(slug)
            if not snap or snap.current_price <= 0:
                continue
            if entry_price <= 0:
                continue

            pnl_pct = ((snap.current_price - entry_price) / entry_price) * 100
            if pnl_pct >= target_pct:
                signal = IsraelSignal(
                    signal_type="take_profit",
                    slug=slug,
                    label=snap.label,
                    outcome=snap.outcome,
                    current_price=snap.current_price,
                    change_pct=snap.change_30s,
                    volume=snap.volume,
                    action="sell",
                    amount_usd=0,  # sell all shares
                    reason=f"Profit target hit: +{pnl_pct:.1f}%",
                    urgency="high",
                    trigger_detail=f"PNL +{pnl_pct:.1f}% ≥ {target_pct}% → TAKE PROFIT",
                )
                signals.append(signal)

        return signals

    # ── SIGNAL 4: Cut loss (exit at -2%) ─────────────────────────

    def signal_cut_loss(
        self,
        watchlist_snapshots: dict,
        max_loss_pct: float = -2.0,
    ) -> list[IsraelSignal]:
        """Exit positions that are down 2% or more."""
        signals = []
        for slug, entry_price in list(self.positions.items()):
            snap = watchlist_snapshots.get(slug)
            if not snap or snap.current_price <= 0:
                continue
            if entry_price <= 0:
                continue

            pnl_pct = ((snap.current_price - entry_price) / entry_price) * 100
            if pnl_pct <= max_loss_pct:
                signal = IsraelSignal(
                    signal_type="cut_loss",
                    slug=slug,
                    label=snap.label,
                    outcome=snap.outcome,
                    current_price=snap.current_price,
                    change_pct=snap.change_30s,
                    volume=snap.volume,
                    action="sell",
                    amount_usd=0,
                    reason=f"Stop loss: {pnl_pct:.1f}%",
                    urgency="high",
                    trigger_detail=f"PNL {pnl_pct:.1f}% ≤ {max_loss_pct}% → CUT LOSS",
                )
                signals.append(signal)

        return signals

    # ── Main generation ──────────────────────────────────────────

    def generate(
        self,
        watchlist_snapshots: dict,
        recent_news: list[dict] = None,
        spikes: list[dict] = None,
        news_count: int = 0,
    ) -> list[IsraelSignal]:
        """Run all signal generators and return actionable signals."""
        if recent_news is None:
            recent_news = []
        if spikes is None:
            spikes = []

        all_signals: list[IsraelSignal] = []

        # 1. Check for news-driven entry signals
        urgent_news = [
            n for n in recent_news
            if n.get("matched_labels") or n.get("matched_keywords")
        ]
        for news in urgent_news:
            signals = self.signal_news_buy(
                news_headline=news.get("title", ""),
                news_source=news.get("source", "unknown"),
                matched_keywords=news.get("matched_keywords", []),
                watchlist_snapshots=watchlist_snapshots,
                matched_labels=news.get("matched_labels") or [],
            )
            all_signals.extend(signals)

        # 2. Check for leak signals (no news + price spike)
        if not urgent_news:
            leak_signals = self.signal_leak_follow(
                spikes=spikes,
                recent_news_count=news_count,
                watchlist_snapshots=watchlist_snapshots,
            )
            all_signals.extend(leak_signals)

        # 3 & 4. Exit signals (take profit / cut loss)
        profit_signals = self.signal_take_profit(watchlist_snapshots)
        all_signals.extend(profit_signals)

        loss_signals = self.signal_cut_loss(watchlist_snapshots)
        all_signals.extend(loss_signals)

        # Deduplicate: one signal per slug per cycle
        seen = set()
        unique = []
        for s in all_signals:
            key = (s.slug, s.signal_type)
            if key not in seen:
                seen.add(key)
                unique.append(s)

        # Record history
        for s in unique:
            self.signal_history.append(s.to_dict())
        if len(self.signal_history) > 200:
            self.signal_history = self.signal_history[-200:]

        return unique

    def get_pnl_summary(self, watchlist_snapshots: dict) -> list[dict]:
        """Get P&L for all open positions."""
        positions = []
        for slug, entry_price in self.positions.items():
            snap = watchlist_snapshots.get(slug)
            if not snap:
                positions.append({
                    "slug": slug,
                    "entry_price": round(entry_price, 4),
                    "current_price": 0,
                    "pnl_pct": 0,
                    "status": "unknown",
                })
                continue

            pnl_pct = 0
            if entry_price > 0 and snap.current_price > 0:
                pnl_pct = ((snap.current_price - entry_price) / entry_price) * 100

            positions.append({
                "slug": slug,
                "label": snap.label,
                "outcome": snap.outcome,
                "entry_price": round(entry_price, 4),
                "current_price": round(snap.current_price, 4),
                "pnl_pct": round(pnl_pct, 2),
                "pnl_abs": round((snap.current_price - entry_price) * (5.0 / entry_price), 4) if entry_price > 0 else 0,
                "status": "open",
            })

        return positions


# ── Standalone test ─────────────────────────────────────────────

def _test():
    logging.basicConfig(level=logging.INFO)
    gen = IsraelSignalGenerator()

    # Simulate a news event
    mock_news = [{
        "title": "IAEA reports Iran enriching uranium to 60% at Fordow",
        "source": "BBC",
        "matched_keywords": ["iaea", "iran", "nuclear"],
    }]

    # Simulate flat market snapshots
    from israel_watchlist import MarketSnapshot
    mock_snapshots = {
        "iran-nuke-before-2027": MarketSnapshot(
            slug="iran-nuke-before-2027",
            label="Iran nuke by 2027",
            outcome="Yes",
            current_price=0.065,
            prev_price=0.065,
            change_30s=0.0,
        ),
        "iran-nuclear-test-before-2027": MarketSnapshot(
            slug="iran-nuclear-test-before-2027",
            label="Iran nuclear test",
            outcome="Yes",
            current_price=0.078,
            prev_price=0.078,
            change_30s=0.0,
        ),
    }

    signals = gen.generate(
        watchlist_snapshots=mock_snapshots,
        recent_news=mock_news,
    )

    print(f"Generated {len(signals)} signals:")
    for s in signals:
        print(json.dumps(s.to_dict(), indent=2))


if __name__ == "__main__":
    _test()
