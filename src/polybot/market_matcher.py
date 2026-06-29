"""
Market Matcher — Cross-Reference News → Polymarket Markets
===========================================================
Matches news entities/keywords against active Polymarket markets
using the Gamma API search. Finds the best market to scalp for
each breaking news item.

Strategy: For each news item, find markets where the question
contains entities from the headline. Rank by volume + liquidity.
"""

import asyncio
import json
import logging
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import httpx

from config import (
    GAMMA_SEARCH_URL,
    GAMMA_MARKETS_URL,
    MIN_MARKET_VOLUME,
    MIN_MARKET_LIQUIDITY,
    SKIP_KEYWORDS,
    MARKET_REFRESH_INTERVAL,
)

logger = logging.getLogger("polymarket.matcher")


@dataclass
class MarketMatch:
    """A matched market for a news item."""
    slug: str
    question: str
    condition_id: str
    outcomes: list[str]
    outcome_prices: list[float]
    volume: float
    liquidity: float
    end_date: str
    match_score: float          # 0-1 relevance score
    matched_entities: list[str]  # Which entities matched
    news_item: "NewsItem | None" = None  # Back-reference


class MarketCache:
    """In-memory cache of active markets, refreshed periodically."""

    def __init__(self):
        self.markets: list[dict] = []
        self._last_refresh: float = 0
        self._by_slug: dict[str, dict] = {}
        self._by_condition: dict[str, dict] = {}

    @property
    def age_seconds(self) -> float:
        if self._last_refresh == 0:
            return float("inf")
        return time.time() - self._last_refresh

    @property
    def stale(self) -> bool:
        return self.age_seconds > MARKET_REFRESH_INTERVAL

    def update(self, markets: list[dict]):
        self.markets = markets
        self._last_refresh = time.time()
        self._by_slug = {
            m.get("slug", "") or m.get("slug", ""): m 
            for m in markets if (m.get("slug") or m.get("slug"))
        }
        self._by_condition = {
            m.get("condition_id", "") or m.get("conditionId", ""): m 
            for m in markets if (m.get("condition_id") or m.get("conditionId"))
        }

    def get_by_slug(self, slug: str) -> dict | None:
        return self._by_slug.get(slug)

    def get_by_condition(self, cid: str) -> dict | None:
        return self._by_condition.get(cid)


def _should_skip_market(question: str, slug: str) -> bool:
    """Filter out meme / low-signal markets."""
    combined = (question + " " + slug).lower()
    for kw in SKIP_KEYWORDS:
        if kw in combined:
            return True
    return False


def _score_match(question: str, slug: str, entities: list[str], keywords: list[str]) -> tuple[float, list[str]]:
    """
    Score how well a market matches news entities/keywords.
    Returns (score 0-1, matched_entities).

    Scoring:
        - Exact entity match in question: +0.25 per entity
        - Partial/substring match: +0.15
        - Entity in slug: +0.1
        - Keyword match: +0.1 per keyword
    """
    question_lower = question.lower()
    slug_lower = slug.lower()
    score = 0.0
    matched = []

    for entity in entities:
        entity_lower = entity.lower()
        # Exact word match in question
        if re.search(r'\b' + re.escape(entity_lower) + r'\b', question_lower):
            score += 0.25
            matched.append(entity)
        # Substring match in question
        elif entity_lower in question_lower:
            score += 0.15
            matched.append(entity)
        # Match in slug
        elif entity_lower in slug_lower:
            score += 0.10
            matched.append(entity)

    # Keyword bonus
    for kw in keywords:
        if kw.lower() in question_lower:
            score += 0.10

    return min(score, 1.0), matched


class MarketMatcher:
    """
    Cross-references news items against active Polymarket markets.
    Uses local cache + Gamma API search for targeted lookups.
    """

    def __init__(self, client: httpx.AsyncClient | None = None):
        self._client = client
        self._own_client = False
        self.cache = MarketCache()

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(20.0),
                headers={
                    "User-Agent": "PolymarketMatcher/1.0",
                    "Accept-Encoding": "gzip, deflate",  # Avoid brotli issues
                },
            )
            self._own_client = True
        return self._client

    async def close(self):
        if self._own_client and self._client:
            await self._client.aclose()

    async def refresh_cache(self) -> int:
        """Fetch all active markets and update local cache."""
        client = await self._get_client()
        try:
            resp = await client.get(GAMMA_MARKETS_URL)
            resp.raise_for_status()
            markets = resp.json()
            if isinstance(markets, list):
                self.cache.update(markets)
                logger.info(f"Market cache refreshed: {len(markets)} markets")
                return len(markets)
        except Exception as e:
            logger.warning(f"Market cache refresh failed: {e}")
        return len(self.cache.markets)

    async def search_markets(self, query: str, limit: int = 10) -> list[dict]:
        """Search Polymarket markets via Gamma API."""
        client = await self._get_client()
        try:
            params = {
                "closed": "false",
                "limit": limit,
                "sort_by": "volume",
            }
            # Gamma API doesn't have a direct text search endpoint,
            # so we filter locally from cache or try the markets endpoint
            resp = await client.get(GAMMA_SEARCH_URL, params=params)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list):
                # Filter locally for matching markets
                query_lower = query.lower()
                matching = []
                for m in data:
                    question = (m.get("question") or "").lower()
                    slug = (m.get("slug") or "").lower()
                    if query_lower in question or query_lower in slug:
                        matching.append(m)
                    if len(matching) >= limit:
                        break
                return matching
            return []
        except Exception as e:
            logger.debug(f"Market search failed for '{query}': {e}")
            return []

    def _normalize_market(self, market: dict) -> dict:
        """Normalize Gamma API field names (camelCase → snake_case)."""
        return {
            "question": market.get("question") or "",
            "slug": market.get("slug") or "",
            "condition_id": market.get("condition_id") or market.get("conditionId") or "",
            "outcomes": market.get("outcomes") or "[]",
            "outcome_prices": market.get("outcome_prices") or market.get("outcomePrices") or "[]",
            "volume": float(market.get("volume") or 0),
            "liquidity": float(market.get("liquidity") or 0),
            "end_date": market.get("end_date") or market.get("endDate") or "",
            "active": market.get("active", True),
            "closed": market.get("closed", False),
        }

    def match_locally(self, news_item: "NewsItem", min_volume: float = MIN_MARKET_VOLUME) -> list[MarketMatch]:
        """
        Match a news item against the local market cache.

        Returns markets sorted by (match_score * volume) descending.
        """
        if not news_item.entities and not news_item.keywords:
            return []

        # Ensure cache is populated
        if not self.cache.markets:
            return []

        matches = []
        for raw_market in self.cache.markets:
            market = self._normalize_market(raw_market)
            question = market["question"]
            slug = market["slug"]
            volume = market["volume"]
            liquidity = market["liquidity"]

            if volume < min_volume or liquidity < MIN_MARKET_LIQUIDITY:
                continue
            if not question:
                continue
            if _should_skip_market(question, slug):
                continue

            score, matched = _score_match(
                question, slug,
                news_item.entities, 
                news_item.keywords or [],
            )

            if score > 0 and matched:
                outcomes_raw = market["outcomes"]
                prices_raw = market["outcome_prices"]

                try:
                    outcomes = json.loads(outcomes_raw) if isinstance(outcomes_raw, str) else outcomes_raw
                    prices = json.loads(prices_raw) if isinstance(prices_raw, str) else prices_raw
                    prices = [float(p) for p in prices]
                except Exception:
                    outcomes = ["Yes", "No"]
                    prices = [0.5, 0.5]

                matches.append(MarketMatch(
                    slug=slug,
                    question=question,
                    condition_id=market["condition_id"],
                    outcomes=outcomes,
                    outcome_prices=prices,
                    volume=volume,
                    liquidity=liquidity,
                    end_date=market["end_date"],
                    match_score=score,
                    matched_entities=matched,
                    news_item=news_item,
                ))

        # Sort by composite score: match_score * log(volume)
        matches.sort(
            key=lambda m: m.match_score * math.log(m.volume + 1),
            reverse=True,
        )
        return matches[:5]

    async def match_news(self, news_item: "NewsItem") -> list[MarketMatch]:
        """
        Full matching pipeline: local cache + API search.
        Returns the best market matches for a news item.
        """
        # Refresh cache if stale
        if self.cache.stale:
            await self.refresh_cache()

        # Local match first (fast)
        local = self.match_locally(news_item)
        if local:
            logger.info(
                f"Matched '{news_item.title[:80]}' → {len(local)} markets "
                f"(top: {local[0].slug[:50]}, score={local[0].match_score:.2f})"
            )
            return local

        # Fallback: API search per entity
        all_matches = []
        seen_slugs = set()
        for entity in news_item.entities[:3]:  # Search top 3 entities
            results = await self.search_markets(entity, limit=5)
            for market in results:
                slug = market.get("slug", "")
                if slug in seen_slugs:
                    continue
                seen_slugs.add(slug)

                market = self._normalize_market(market)
                question = market["question"]
                volume = market["volume"]
                if volume < MIN_MARKET_VOLUME:
                    continue
                if _should_skip_market(question, slug):
                    continue

                score, matched = _score_match(question, slug, news_item.entities, [])
                if score > 0:
                    outcomes_raw = market["outcomes"]
                    prices_raw = market["outcome_prices"]
                    try:
                        outcomes = json.loads(outcomes_raw) if isinstance(outcomes_raw, str) else outcomes_raw
                        prices = json.loads(prices_raw) if isinstance(prices_raw, str) else prices_raw
                        prices = [float(p) for p in prices]
                    except Exception:
                        outcomes = ["Yes", "No"]
                        prices = [0.5, 0.5]

                    all_matches.append(MarketMatch(
                        slug=slug,
                        question=question,
                        condition_id=market["condition_id"],
                        outcomes=outcomes,
                        outcome_prices=prices,
                        volume=volume,
                        liquidity=market["liquidity"],
                        end_date=market["end_date"],
                        match_score=score,
                        matched_entities=matched,
                        news_item=news_item,
                    ))

        all_matches.sort(
            key=lambda m: m.match_score * math.log(m.volume + 1),
            reverse=True,
        )
        return all_matches[:5]


# ── Standalone Test ─────────────────────────────────────────────

async def _test():
    from news_pipeline import NewsItem
    logging.basicConfig(level=logging.INFO)

    matcher = MarketMatcher()
    await matcher.refresh_cache()
    print(f"\n=== Market Matcher Test ===")
    print(f"Cache size: {len(matcher.cache.markets)} markets")

    # Simulated news item
    test_news = NewsItem(
        source="Reuters",
        title="Trump announces new tariffs on China imports",
        link="https://example.com/test",
        published=datetime.now(timezone.utc),
        urgency_score=0.85,
        entities=["Trump", "China"],
        keywords=[("HIGH", "announces")],
        direction_hint="yes",
    )

    matches = await matcher.match_news(test_news)
    print(f"\nMatches for: '{test_news.title}'")
    for m in matches:
        print(f"  [{m.match_score:.2f}] {m.slug[:70]}")
        print(f"    Prices: {dict(zip(m.outcomes, m.outcome_prices))}")
        print(f"    Vol: ${m.volume:,.0f}  Liq: ${m.liquidity:,.0f}")

    await matcher.close()


if __name__ == "__main__":
    asyncio.run(_test())
