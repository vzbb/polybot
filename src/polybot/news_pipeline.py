"""
News Pipeline — RSS Feed Monitor + Entity Extraction
=====================================================
Polls RSS feeds every 5 seconds, extracts headlines,
deduplicates, and scores urgency. Feeds into the market
cross-reference and signal generator.

No API keys required — all RSS feeds are freely accessible.
"""

import asyncio
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

import httpx

from config import (
    RSS_FEEDS,
    HIGH_URGENCY_KEYWORDS,
    MEDIUM_URGENCY_KEYWORDS,
)

logger = logging.getLogger("polymarket.news")


# ── Data Structures ────────────────────────────────────────────

@dataclass
class NewsItem:
    """A single news headline with metadata."""
    source: str
    title: str
    link: str
    published: datetime
    urgency_score: float = 0.0
    entities: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    direction_hint: Optional[str] = None  # "yes", "no", or None
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


# ── RSS Parsing ────────────────────────────────────────────────

def parse_rss(xml_bytes: bytes, source_name: str) -> list[NewsItem]:
    """
    Parse RSS/Atom feed XML into NewsItem list.
    Handles both RSS 2.0 and Atom formats.
    """
    items = []
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        logger.warning(f"XML parse error for {source_name}: {e}")
        return items

    # Namespace handling
    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "dc": "http://purl.org/dc/elements/1.1/",
        "media": "http://search.yahoo.com/mrss/",
    }

    # Try Atom first (entry elements)
    entries = root.findall(".//atom:entry", ns)
    if entries:
        for entry in entries:
            title_el = entry.find("atom:title", ns)
            link_el = entry.find("atom:link", ns)
            updated_el = entry.find("atom:updated", ns)

            title = title_el.text.strip() if title_el is not None and title_el.text else ""
            link = link_el.get("href", "") if link_el is not None else ""
            updated = updated_el.text if updated_el is not None and updated_el.text else ""

            if not title:
                continue

            published = _parse_timestamp(updated)
            items.append(NewsItem(
                source=source_name,
                title=title,
                link=link,
                published=published,
            ))
        return items

    # Try RSS 2.0 (item elements)
    rss_items = root.findall(".//item")
    if rss_items:
        for item in rss_items:
            title_el = item.find("title")
            link_el = item.find("link")
            pubdate_el = item.find("pubDate")
            dc_date = item.find("dc:date", ns)

            title = title_el.text.strip() if title_el is not None and title_el.text else ""
            link = link_el.text.strip() if link_el is not None and link_el.text else ""
            pubdate = pubdate_el.text if pubdate_el is not None and pubdate_el.text else ""
            if not pubdate and dc_date is not None:
                pubdate = dc_date.text or ""

            if not title:
                continue

            published = _parse_timestamp(pubdate)
            items.append(NewsItem(
                source=source_name,
                title=title,
                link=link,
                published=published,
            ))
        return items

    logger.debug(f"No recognized feed format for {source_name}")
    return items


def _parse_timestamp(ts_str: str) -> datetime:
    """Parse various timestamp formats into UTC datetime."""
    if not ts_str:
        return datetime.now(timezone.utc)

    formats = [
        "%a, %d %b %Y %H:%M:%S %z",      # RSS pubDate
        "%a, %d %b %Y %H:%M:%S %Z",
        "%Y-%m-%dT%H:%M:%SZ",             # Atom
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%d %H:%M:%S",
    ]
    for fmt in formats:
        try:
            dt = datetime.strptime(ts_str.strip(), fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            continue

    return datetime.now(timezone.utc)


# ── Entity & Keyword Extraction ──────────────────────────────────

# Common entity patterns: people, countries, companies, crypto
ENTITY_PATTERNS = [
    # US political figures
    r"\b(Trump|Biden|Harris|Pelosi|McConnell|Schumer|McCarthy|DeSantis|Newsom|Abbott)\b",
    # World leaders
    r"\b(Putin|Zelenskyy?|Xi Jinping|Macron|Scholz|Sunak|Starmer|Netanyahu|Erdoğan|Modi)\b",
    # Federal institutions
    r"\b(Fed|Federal Reserve|ECB|SEC|CFTC|DOJ|FBI|CIA|NSA|Treasury|Congress|Senate|House|White House|Pentagon|NATO|UN|IMF|World Bank|IAEA)\b",
    # Countries / regions
    r"\b(Ukraine|Russia|China|Taiwan|Iran|Israel|Palestine|Gaza|North Korea|South Korea|Japan|India|Brazil|Mexico|Canada|UK|EU|European Union|Venezuela|Belarus)\b",
    # Crypto / assets
    r"\b(Bitcoin|BTC|Ethereum|ETH|Solana|SOL|crypto|cryptocurrency|stablecoin)\b",
    # Companies
    r"\b(Apple|Microsoft|Google|Amazon|Meta|Tesla|Nvidia|OpenAI|Anthropic)\b",
]

def extract_entities(text: str) -> list[str]:
    """Extract named entities from headline text."""
    entities = set()
    for pattern in ENTITY_PATTERNS:
        matches = re.findall(pattern, text, re.IGNORECASE)
        for m in matches:
            entities.add(m.strip())
    return sorted(entities)


def extract_keywords(text: str) -> list[str]:
    """Extract market-moving keywords from headline text."""
    found = []
    text_lower = text.lower()
    for kw in HIGH_URGENCY_KEYWORDS:
        if re.search(r'\b' + re.escape(kw) + r'\b', text_lower):
            found.append(("HIGH", kw))
    for kw in MEDIUM_URGENCY_KEYWORDS:
        if re.search(r'\b' + re.escape(kw) + r'\b', text_lower):
            found.append(("MEDIUM", kw))
    return found


def score_urgency(headline: str) -> tuple[float, Optional[str]]:
    """
    Score headline urgency 0.0-1.0 and determine direction hint.

    Urgency factors:
        - Presence of high/medium urgency keywords
        - Title capitalization (BREAKING prefix)
        - Entity count (more entities = more impact)
    """
    title_lower = headline.lower()
    score = 0.0
    direction = None

    # Breaking news prefix
    if "breaking" in title_lower[:30]:
        score += 0.3

    # High urgency keywords
    high_count = 0
    for kw in HIGH_URGENCY_KEYWORDS:
        if re.search(r'\b' + re.escape(kw) + r'\b', title_lower):
            high_count += 1
    score += min(high_count * 0.25, 0.6)

    # Medium urgency keywords
    medium_count = 0
    for kw in MEDIUM_URGENCY_KEYWORDS:
        if re.search(r'\b' + re.escape(kw) + r'\b', title_lower):
            medium_count += 1
    score += min(medium_count * 0.15, 0.3)

    # Entity boost
    entities = extract_entities(headline)
    score += min(len(entities) * 0.05, 0.15)

    # Direction detection
    positive_patterns = [
        r'\b(surge|soar|rally|jump|gain|win|pass|approve|sign|launch|beat|exceed|record)\b',
        r'\b(bullish|optimistic|upgrade|breakthrough)\b',
    ]
    negative_patterns = [
        r'\b(crash|plunge|tumble|fall|drop|sink|decline|reject|fail|miss|lose|loss)\b',
        r'\b(bearish|pessimistic|downgrade|warn|threat|risk)\b',
    ]
    pos_count = sum(1 for p in positive_patterns for m in re.finditer(p, title_lower))
    neg_count = sum(1 for p in negative_patterns for m in re.finditer(p, title_lower))

    if pos_count > neg_count and pos_count > 0:
        direction = "yes"
    elif neg_count > pos_count and neg_count > 0:
        direction = "no"

    return min(score, 1.0), direction


# ── Feed Fetcher ────────────────────────────────────────────────

class NewsPipeline:
    """
    Async RSS feed monitor. Polls feeds, extracts headlines,
    deduplicates, and scores urgency.
    """

    def __init__(self, client: httpx.AsyncClient | None = None):
        self._client = client
        self._own_client = False
        self._seen: set[str] = set()  # Deduplication by normalized title
        self._news_queue: asyncio.Queue[NewsItem] = asyncio.Queue(maxsize=500)
        self._stats = {"fetched": 0, "new": 0, "errors": 0, "feeds_ok": 0}

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(15.0),
                headers={
                    "User-Agent": "PolymarketNewsBot/1.0",
                    "Accept-Encoding": "gzip, deflate",
                },
                follow_redirects=True,
            )
            self._own_client = True
        return self._client

    async def close(self):
        if self._own_client and self._client:
            await self._client.aclose()

    async def fetch_feed(self, name: str, url: str) -> list[NewsItem]:
        """Fetch and parse a single RSS feed."""
        client = await self._get_client()
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            items = parse_rss(resp.content, name)
            self._stats["fetched"] += len(items)
            self._stats["feeds_ok"] += 1
            return items
        except Exception as e:
            logger.debug(f"Feed error {name}: {type(e).__name__}: {e}")
            self._stats["errors"] += 1
            return []

    def _normalize_title(self, title: str) -> str:
        """Normalize headline for deduplication."""
        return re.sub(r'\s+', ' ', title.lower().strip())[:120]

    async def process_items(self, items: list[NewsItem], max_age: int = 120) -> list[NewsItem]:
        """
        Process raw news items: deduplicate, score, extract entities.
        Only keep items newer than max_age seconds.
        """
        now = datetime.now(timezone.utc)
        new_items = []

        for item in items:
            # Age filter
            age = (now - item.published).total_seconds()
            if age > max_age:
                continue

            # Deduplication
            norm = self._normalize_title(item.title)
            if norm in self._seen:
                continue
            self._seen.add(norm)

            # Score and extract
            item.urgency_score, item.direction_hint = score_urgency(item.title)
            item.entities = extract_entities(item.title)
            item.keywords = [kw for _, kw in extract_keywords(item.title)]

            new_items.append(item)
            self._stats["new"] += 1

        return new_items

    async def poll_all(self, max_age: int = 120) -> list[NewsItem]:
        """Poll all configured RSS feeds concurrently."""
        client = await self._get_client()
        tasks = [self.fetch_feed(name, url) for name, url in RSS_FEEDS]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        all_items = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.debug(f"Feed {RSS_FEEDS[i][0]} raised {result}")
                continue
            all_items.extend(result)

        new_items = await self.process_items(all_items, max_age)

        # Queue urgent items
        for item in new_items:
            if item.urgency_score >= 0.5:
                try:
                    self._news_queue.put_nowait(item)
                except asyncio.QueueFull:
                    pass

        return new_items

    async def get_urgent_news(self) -> NewsItem | None:
        """Get the next urgent news item (non-blocking)."""
        try:
            return self._news_queue.get_nowait()
        except asyncio.QueueEmpty:
            return None

    @property
    def stats(self) -> dict:
        return dict(self._stats)


# ── Standalone Test ─────────────────────────────────────────────

async def _test():
    """Quick test of the news pipeline."""
    logging.basicConfig(level=logging.INFO)
    pipeline = NewsPipeline()
    items = await pipeline.poll_all(max_age=3600)  # 1 hour for testing
    print(f"\n=== News Pipeline Test ===")
    print(f"Stats: {pipeline.stats}")
    print(f"New items: {len(items)}")
    for item in sorted(items, key=lambda x: x.urgency_score, reverse=True)[:10]:
        print(f"  [{item.urgency_score:.2f}] {item.source}: {item.title[:100]}")
        if item.entities:
            print(f"    Entities: {', '.join(item.entities)}")
        if item.direction_hint:
            print(f"    Direction: {item.direction_hint}")
    await pipeline.close()


if __name__ == "__main__":
    asyncio.run(_test())
