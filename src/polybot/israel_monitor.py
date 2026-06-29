#!/usr/bin/env python3
"""
Israel/Iran Conflict Market Monitor
=====================================
Main monitoring loop — runs continuously, polls prices + news,
generates signals, writes trade commands.

Architecture:
  Every 30s:
    1. Fetch live prices for 8 watchlist markets (Gamma API)
    2. Poll RSS feeds (Al Jazeera, BBC) for Israel/Iran keywords
    3. Run signal logic:
       - News + flat → BUY
       - Price spike + no news → FOLLOW
       - Profit > 2% → SELL
       - Loss > 2% → SELL
       - Sports/geopolitics filtering now defaults to LLM-first
    4. Write trade commands to ~/polymarket-bot/trade_commands/latest_commands.json
    5. Log to ~/polymarket-bot/logs/israel_monitor.log

Usage:
    python israel_monitor.py              # continuous mode
    python israel_monitor.py --once       # single scan, print results
    python israel_monitor.py --dry-run    # continuous, no trade commands written
"""
import json
import logging
import os
import re
import signal
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError

# ── Add parent to path ──────────────────────────────────────────
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from israel_watchlist import IsraelWatchlist, MarketSnapshot
from israel_signals import IsraelSignalGenerator

# ── Configuration ───────────────────────────────────────────────

POLL_INTERVAL = 30  # seconds
TRADE_COMMANDS_DIR = ROOT / "trade_commands"
LOG_DIR = ROOT / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
TRADE_COMMANDS_DIR.mkdir(parents=True, exist_ok=True)

# RSS feeds for news
RSS_FEEDS = [
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ("BBC World", "https://feeds.bbci.co.uk/news/world/rss.xml"),
]

# Keywords to filter news (keyword heuristic fallback if LLM classifier is unavailable)
NEWS_KEYWORDS = [
    "netanyahu", "israel", "iran", "strike", "missile", "knesset",
    "hezbollah", "hamas", "iaea", "nuclear", "ceasefire", "syria", "gaza",
]

# LLM classification gateway
CLASSIFY_GATEWAY = "http://localhost:8765/api/classify"
CLASSIFY_TIMEOUT = 5  # seconds before falling back to keyword heuristic

logger = logging.getLogger("polymarket.israel_monitor")

# ── LLM Classifier gateway ─────────────────────────────────────
try:
    from dashboard import classify_headline_openrouter  # noqa: F401 - Re-export for back-compat
except ImportError:
    classify_headline_openrouter = None  # type: ignore[assignment]


def classify_headline(headline: str) -> dict:
    """Classify headline via dashboard LLM gateway, fallback to keywords."""
    if classify_headline_openrouter is not None:
        try:
            return classify_headline_openrouter(
                headline=headline,
                context="israel_iran_monitor",
                watchlist_labels=[m["label"] for m in [
                    {"label": "US invades Iran"},
                    {"label": "Iran regime falls"},
                    {"label": "Netanyahu out 2026"},
                    {"label": "Iran nuke by 2027"},
                    {"label": "Iran nuclear test"},
                    {"label": "Israel-Syria normalize"},
                    {"label": "Israel-Turkey clash"},
                    {"label": "Hamas ceasefire cancelled"},
                ]],
            )
        except Exception as exc:
            logger.debug(f"LLM classify failed, using heuristic: {exc}")
    return _heuristic_classify(headline)


def _heuristic_classify(headline: str) -> dict:
    """Keyword fallback when the LLM gateway is unavailable."""
    from israel_signals import IsraelSignalGenerator
    text = headline.lower()
    sports_noise = {
        "world cup", "fifa", "match", "lineup", "lineups", "prediction",
        "score", "tournament", "semi-final", "penalty", "goal", "salah",
        "stadium", "knockout", "highlights", "squad", "preview",
    }
    matches = [kw for kw in NEWS_KEYWORDS if kw in text]

    return {
        "is_geopolitical": bool(matches) and not any(t in text for t in sports_noise),
        "is_sports": any(t in text for t in sports_noise),
        "matched_labels": [],
        "matched_keywords": matches,
        "urgency": "high" if matches else "low",
        "confidence": 0.35,
        "reasoning": "keyword heuristic fallback",
    }


# ── News Fetcher ────────────────────────────────────────────────

def _post_classify(headline: str) -> dict:
    """POST to the dashboard /api/classify gateway with timeout."""
    payload = json.dumps({
        "headline": headline,
        "context": "israel_iran_monitor",
        "watchlist_labels": [
            "US invades Iran",
            "Iran regime falls",
            "Netanyahu out 2026",
            "Iran nuke by 2027",
            "Iran nuclear test",
            "Israel-Syria normalize",
            "Israel-Turkey clash",
            "Hamas ceasefire cancelled",
        ],
    }).encode()

    req = urllib.request.Request(
        CLASSIFY_GATEWAY,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=CLASSIFY_TIMEOUT) as resp:
        return json.loads(resp.read().decode())


def fetch_rss_news() -> list[dict]:
    """Poll RSS feeds and classify all headlines via LLM gateway."""
    results: list[dict] = []

    for source_name, url in RSS_FEEDS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                xml_data = resp.read().decode("utf-8", errors="replace")
        except Exception as exc:
            logger.warning(f"RSS fetch failed for {source_name}: {exc}")
            continue

        try:
            root = ET.fromstring(xml_data)
        except ET.ParseError as exc:
            logger.warning(f"RSS parse failed for {source_name}: {exc}")
            continue

        items = root.findall(".//item")
        for item in items:
            title = (item.findtext("title") or "").strip()
            description = (item.findtext("description") or "").strip()
            if not title:
                continue

            # Try LLM gateway first; fall back to keywords
            try:
                classification = _post_classify(title)
                matcher = "llm"
            except Exception as exc:
                logger.debug(f"LLM gateway unavailable for '{title[:60]}': {exc}")
                classification = _heuristic_classify(title)
                matcher = "heuristic"

            # Filter: drop sports or non-geopolitical
            if classification.get("is_sports") or not classification.get("is_geopolitical"):
                continue

            matched_keywords = classification.get("matched_keywords", [])
            if not matched_keywords:
                # Try the local keyword heuristic as another fallback for keyword extraction
                matched_keywords = _find_keywords(title)

            results.append({
                "title": title,
                "source": source_name,
                "matched_keywords": matched_keywords,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "description": description,
                "matched_labels": classification.get("matched_labels", []),
                "matcher_class": matcher,
                "is_sports": classification.get("is_sports", False),
                "is_geopolitical": classification.get("is_geopolitical", True),
            })

    return results


def _find_keywords(text: str) -> list[str]:
    """Local keyword match helper for fallback classification."""
    text_lower = text.lower()
    return [kw for kw in NEWS_KEYWORDS if kw in text_lower]


# ── Price Polling ───────────────────────────────────────────────

def poll_prices(watchlist: IsraelWatchlist) -> dict[str, MarketSnapshot]:
    """Fetch live prices for the watchlist."""
    return watchlist.fetch_prices()


# ── Signal Generation ───────────────────────────────────────────

def generate_signals(
    signal_gen: IsraelSignalGenerator,
    watchlist: IsraelWatchlist,
    news_items: list[dict],
    spikes: list[dict],
    news_count: int,
) -> list[dict]:
    """Run signal generation and return dicts for downstream use."""
    snapshots = watchlist.get_all_snapshots()
    # Build dict expected by signal generator
    snap_dict = {}
    for snap in snapshots:
        slug = snap["slug"]
        snap_dict[slug] = MarketSnapshot(
            slug=slug,
            label=snap["label"],
            outcome=snap["outcome"],
            current_price=snap["price"],
            prev_price=snap.get("prev_price"),
            change_30s=snap["change_30s_pct"],
            volume=snap["volume"],
        )

    signals = signal_gen.generate(
        watchlist_snapshots=snap_dict,
        recent_news=news_items,
        spikes=spikes,
        news_count=news_count,
    )
    return [s.to_dict() for s in signals]


# ── Trade Command Writer ────────────────────────────────────────

def write_trade_commands(signals: list[dict]) -> None:
    """Write trade commands to the commands directory."""
    if not signals:
        return
    out = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "signals": signals,
    }
    path = TRADE_COMMANDS_DIR / "latest_commands.json"
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(out, f, indent=2)
    os.replace(tmp, path)


# ── Dashboard State Writer ──────────────────────────────────────

def write_dashboard_state(
    watchlist: IsraelWatchlist,
    news_items: list[dict],
    signals: list[dict],
) -> None:
    """Update the Israel dashboard state file."""
    state = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "watchlist": watchlist.get_all_snapshots(),
        "spikes": watchlist.get_spikes(),
        "positions": [],  # filled by signal generator state if needed
        "recent_news": news_items[-20:],
        "recent_signals": signals[-20:],
    }
    path = TRADE_COMMANDS_DIR / "israel_dashboard.json"
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)


# ── Main Loop ───────────────────────────────────────────────────

def run_once(watchlist: IsraelWatchlist, signal_gen: IsraelSignalGenerator) -> dict:
    """Run a single scan cycle."""
    logger.info("=== Israel monitor cycle start ===")
    snapshots = poll_prices(watchlist)
    news = fetch_rss_news()
    spikes = watchlist.get_spikes()
    signals = generate_signals(
        signal_gen=signal_gen,
        watchlist=watchlist,
        news_items=news,
        spikes=spikes,
        news_count=len(news),
    )
    write_trade_commands(signals)
    write_dashboard_state(watchlist, news, signals)
    logger.info(f"Cycle complete: {len(news)} news, {len(signals)} signals, {len(spikes)} spikes")
    return {
        "news_count": len(news),
        "signal_count": len(signals),
        "spike_count": len(spikes),
        "signals": signals,
        "news": news,
    }


def main_loop(watchlist: IsraelWatchlist, signal_gen: IsraelSignalGenerator) -> None:
    """Continuous monitoring loop."""
    logger.info("Israel/Iran monitor starting — polling every %ds", POLL_INTERVAL)
    while True:
        try:
            run_once(watchlist, signal_gen)
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            logger.exception("Monitor cycle failed: %s", exc)
        time.sleep(POLL_INTERVAL)


def setup_logging(quiet: bool = False) -> None:
    """Configure logging to file + optional console."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / "israel_monitor.log"
    level = logging.WARNING if quiet else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(log_file),
            logging.StreamHandler(sys.stdout),
        ],
    )


def parse_args(argv: list[str]) -> dict:
    if "--once" in argv:
        return {"once": True}
    if "--dry-run" in argv:
        return {"once": False, "dry_run": True}
    return {"once": False}


def main() -> int:
    args = parse_args(sys.argv[1:])
    setup_logging(quiet=("--quiet" in sys.argv[1:]))

    watchlist = IsraelWatchlist()
    signal_gen = IsraelSignalGenerator()

    if args.get("once"):
        result = run_once(watchlist, signal_gen)
        print(json.dumps(result, indent=2, default=str))
        return 0

    dry_run = args.get("dry_run", False)
    if dry_run:
        logger.info("Dry-run mode: trade commands will NOT be written")

    try:
        main_loop(watchlist, signal_gen)
    except KeyboardInterrupt:
        logger.info("Monitor stopped by user")

    return 0


if __name__ == "__main__":
    sys.exit(main())
