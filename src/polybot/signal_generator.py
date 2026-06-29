"""
Signal Generator — News → Trade Signal
========================================
Takes a MarketMatch (news + market) and produces a concrete
trade signal with direction, entry price, size, and hold time.

Decision Logic:
    1. Match score must meet threshold
    2. Determine direction (Yes/No) from news sentiment + market state
    3. Pick outcome with best entry price
    4. Calculate shares for $5 entry
    5. Assign hold time based on urgency
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from config import (
    ENTRY_SIZE,
    URGENCY_THRESHOLD,
    MAX_ENTRY_PRICE,
    MIN_ENTRY_PRICE,
    SCALP_HOLD_SECONDS,
    SCALP_HOLD_MAX_SECONDS,
    MAX_POSITIONS,
)

logger = logging.getLogger("polymarket.signal")


@dataclass
class ScalpSignal:
    """A concrete trade signal ready for execution."""
    # Market identity
    market_slug: str
    condition_id: str
    question: str

    # Trade parameters
    outcome: str                # "Yes" or "No"
    action: str = "buy"         # Always "buy" for paper trader
    amount_usd: Decimal = field(default_factory=lambda: Decimal("5.0"))
    limit_price: Optional[float] = None  # Optional limit price

    # Calculated values
    shares: float = 0.0
    estimated_entry_price: float = 0.0

    # Metadata
    urgency_score: float = 0.0
    match_score: float = 0.0
    direction_hint: Optional[str] = None
    signal_type: str = "news_scalp"
    hold_seconds: int = SCALP_HOLD_SECONDS

    # Source
    news_title: str = ""
    news_source: str = ""
    matched_entities: list[str] = field(default_factory=list)

    # Timestamps
    generated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    generated_epoch: float = field(default_factory=lambda: datetime.now(timezone.utc).timestamp())


class SignalGenerator:
    """
    Generates scalp trade signals from market matches.
    Filters, scores, and produces executable trade commands.
    """

    def __init__(
        self,
        urgency_threshold: float = URGENCY_THRESHOLD,
        entry_size: Decimal = ENTRY_SIZE,
        max_entry_price: Decimal = MAX_ENTRY_PRICE,
        min_entry_price: Decimal = MIN_ENTRY_PRICE,
    ):
        self.urgency_threshold = urgency_threshold
        self.entry_size = entry_size
        self.max_entry_price = max_entry_price
        self.min_entry_price = min_entry_price

    def _determine_outcome(self, match, direction_hint: Optional[str]) -> str:
        """
        Determine which outcome to trade.

        Rules:
        - If direction_hint is "yes" and Yes price is in range → trade "Yes"
        - If direction_hint is "no" and No price is in range → trade "No"
        - If no clear hint, trade the closer-to-0.50 outcome (more volatile)
        - Fallback: prefer Yes if price is favorable
        """
        outcomes = match.outcomes
        prices = match.outcome_prices

        if len(outcomes) < 2 or len(prices) < 2:
            return "Yes"

        yes_idx = 0 if outcomes[0].lower() == "yes" else (1 if len(outcomes) > 1 and outcomes[1].lower() == "yes" else 0)
        no_idx = 1 - yes_idx

        yes_price = Decimal(str(prices[yes_idx]))
        no_price = Decimal(str(prices[no_idx]))

        # Direction-based selection
        if direction_hint == "yes" and self.min_entry_price <= yes_price <= self.max_entry_price:
            return "Yes"
        if direction_hint == "no" and self.min_entry_price <= no_price <= self.max_entry_price:
            return "No"

        # Prefer the outcome closer to 0.50 (more liquid/volatile)
        dist_yes = abs(yes_price - Decimal("0.50"))
        dist_no = abs(no_price - Decimal("0.50"))

        if dist_yes <= dist_no and self.min_entry_price <= yes_price <= self.max_entry_price:
            return "Yes"
        if dist_no < dist_yes and self.min_entry_price <= no_price <= self.max_entry_price:
            return "No"

        # Fallback: trade the cheaper side
        if yes_price <= self.max_entry_price:
            return "Yes"
        return "No"

    def _calculate_position(self, outcome: str, prices: list[float], outcomes: list[str]) -> tuple[float, float]:
        """
        Calculate shares and estimated entry price.

        Returns (shares, estimated_entry_price).
        For a $5 position: shares = $5 / price
        """
        yes_idx = 0 if outcomes[0].lower() == "yes" else 1
        no_idx = 1 - yes_idx

        entry_price = Decimal(str(prices[yes_idx])) if outcome == "Yes" else Decimal(str(prices[no_idx]))
        entry_price_f = float(entry_price)

        if entry_price == 0:
            return 0.0, 0.0

        shares = float(self.entry_size / entry_price)
        return round(shares, 2), entry_price_f

    def _calculate_hold_time(self, urgency_score: float) -> int:
        """
        Calculate hold time based on urgency.

        High urgency (0.9+): 5 minutes (fast scalp)
        Medium urgency (0.7-0.9): 7 minutes
        Low urgency (0.5-0.7): 10 minutes
        """
        if urgency_score >= 0.9:
            return 300  # 5 min
        elif urgency_score >= 0.7:
            return 420  # 7 min
        else:
            return 600  # 10 min

    def generate(self, match, active_positions: int = 0) -> Optional[ScalpSignal]:
        """
        Generate a scalp signal from a market match.

        Args:
            match: MarketMatch from market_matcher
            active_positions: Current number of open positions

        Returns:
            ScalpSignal if conditions are met, None otherwise
        """
        # Guard: max positions
        if active_positions >= MAX_POSITIONS:
            logger.debug(f"Max positions ({MAX_POSITIONS}) reached, skipping")
            return None

        # Guard: urgency threshold
        urgency = match.news_item.urgency_score if match.news_item else 0.5
        if urgency < self.urgency_threshold:
            logger.debug(f"Urgency {urgency:.2f} below threshold {self.urgency_threshold}")
            return None

        # Guard: match score
        if match.match_score < 0.15:
            logger.debug(f"Match score {match.match_score:.2f} too low")
            return None

        # Get direction hint from news item
        direction_hint = match.news_item.direction_hint if match.news_item else None

        # Determine outcome
        outcome = self._determine_outcome(match, direction_hint)

        # Calculate position
        shares, entry_price = self._calculate_position(outcome, match.outcome_prices, match.outcomes)

        if shares < 1:
            logger.debug(f"Shares {shares} too small")
            return None

        # Entry price guard
        if entry_price > float(self.max_entry_price) or entry_price < float(self.min_entry_price):
            logger.debug(f"Entry price {entry_price} out of range [{float(self.min_entry_price)}, {float(self.max_entry_price)}]")
            return None

        # Hold time
        hold_seconds = self._calculate_hold_time(urgency)

        signal = ScalpSignal(
            market_slug=match.slug,
            condition_id=match.condition_id,
            question=match.question,
            outcome=outcome,
            action="buy",
            amount_usd=self.entry_size,
            shares=shares,
            estimated_entry_price=entry_price,
            urgency_score=urgency,
            match_score=match.match_score,
            direction_hint=direction_hint,
            signal_type="news_scalp",
            hold_seconds=hold_seconds,
            news_title=match.news_item.title if match.news_item else "",
            news_source=match.news_item.source if match.news_item else "",
            matched_entities=match.matched_entities,
        )

        logger.info(
            f"SIGNAL: {outcome} on '{match.question[:60]}' "
            f"@ ${entry_price:.4f} x {shares:.1f} shares = ${float(self.entry_size):.2f} "
            f"[urgency={urgency:.2f}, match={match.match_score:.2f}, hold={hold_seconds}s]"
        )

        return signal


# ── Standalone Test ─────────────────────────────────────────────

def _test():
    from market_matcher import MarketMatch
    from news_pipeline import NewsItem

    gen = SignalGenerator()

    # Simulate a match
    news = NewsItem(
        source="Reuters",
        title="Fed announces emergency rate cut amid market turmoil",
        link="",
        published=datetime.now(timezone.utc),
        urgency_score=0.9,
        entities=["Fed", "Federal Reserve"],
        keywords=[("HIGH", "emergency"), ("HIGH", "announces")],
        direction_hint="yes",
    )

    match = MarketMatch(
        slug="will-fed-cut-rates-emergency-meeting",
        question="Will the Fed hold an emergency meeting this month?",
        condition_id="0x1234",
        outcomes=["Yes", "No"],
        outcome_prices=[0.65, 0.35],
        volume=50000.0,
        liquidity=10000.0,
        end_date="2026-07-31",
        match_score=0.75,
        matched_entities=["Fed"],
        news_item=news,
    )

    signal = gen.generate(match)
    print(f"\n=== Signal Generator Test ===")
    if signal:
        print(f"  Signal: {signal.outcome} on {signal.market_slug}")
        print(f"  Entry: ${signal.estimated_entry_price:.4f} x {signal.shares:.1f} shares")
        print(f"  Hold: {signal.hold_seconds}s")
        print(f"  Urgency: {signal.urgency_score:.2f}  Match: {signal.match_score:.2f}")
        print(f"  News: {signal.news_title[:80]}")
    else:
        print("  No signal generated (filtered out)")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    from datetime import datetime
    _test()
