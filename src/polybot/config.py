"""
Polymarket Trading Bot — Unified Configuration
================================================
International CLOB v2 architecture via Mullvad VPN (Dublin IE).

Data Source:     Gamma API (free, no key required)
Execution Layer: Paper Trader MCP (simulated CLOB v2 order books)
Live Trading:    BLOCKED — see README for details.
"""

import os
from pathlib import Path
from decimal import Decimal

# ── Paths ───────────────────────────────────────────────────────
ROOT = Path(__file__).resolve().parents[2]
LOG_DIR = ROOT / "logs"
SIGNALS_DIR = ROOT / "signals_out"
DATA_DIR = ROOT / "data"
SCAN_ARCHIVE_DIR = DATA_DIR / "scan_archive"
TRADE_LOG = ROOT / "trade_history.jsonl"
SCALP_LOG = ROOT / "scalp_history.jsonl"
CACHE_FILE = Path(os.path.expanduser("~/.hermes/polymarket_cache.json"))
MARKET_TAPE_FILE = DATA_DIR / "market_tape.json"

# Ensure directories exist
LOG_DIR.mkdir(parents=True, exist_ok=True)
SIGNALS_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR.mkdir(parents=True, exist_ok=True)
SCAN_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)

# ── Gamma API (free, no auth) ───────────────────────────────────
GAMMA_MARKET_PAGE_LIMIT = int(os.environ.get("GAMMA_MARKET_PAGE_LIMIT", "100"))
GAMMA_MARKET_SCAN_LIMIT = int(os.environ.get("GAMMA_MARKET_SCAN_LIMIT", "1500"))
GAMMA_MARKETS_URL = (
    "https://gamma-api.polymarket.com/markets"
    f"?closed=false&limit={GAMMA_MARKET_PAGE_LIMIT}&sort_by=volume"
)
GAMMA_EVENTS_URL = "https://gamma-api.polymarket.com/events?closed=false&limit=50"

# ── CLOB v2 — International API ─────────────────────────────────
# Accessible via Mullvad VPN (Dublin IE). US API blocked.
CLOB_HOST = "https://clob.polymarket.com"
CLOB_CHAIN_ID = 137  # Polygon mainnet
CLOB_SAMPLE_LIMIT = int(os.environ.get("CLOB_SAMPLE_LIMIT", "1000"))  # Top Gamma markets to enrich with executable CLOB books
CLOB_REQUEST_TIMEOUT = 4
CLOB_MAX_WORKERS = 16
CLOB_BOOK_DEPTH_LEVELS = 3          # Top book levels used for pressure imbalance

# ── Market Data Retention ────────────────────────────────────────
MARKET_TAPE_MAX_SAMPLES = int(os.environ.get("MARKET_TAPE_MAX_SAMPLES", "240"))
MARKET_TAPE_MAX_MARKETS = int(os.environ.get("MARKET_TAPE_MAX_MARKETS", "2500"))
SCAN_ARCHIVE_ENABLED = os.environ.get("SCAN_ARCHIVE_ENABLED", "1").strip().lower() not in {"0", "false", "no"}

# ── Paper Trading Parameters ───────────────────────────────────
BANKROLL = Decimal("60.0")          # Current bankroll target for this setup
ENTRY_SIZE = Decimal("18.0")        # Hot dry-run base; sizing can push one trade near bankroll
MAX_POSITIONS = 4                   # Cap concurrent experiments; bankroll cap is enforced separately
MIN_VOLUME = 50.0                   # Min market volume to consider
MIN_LIQUIDITY = 50.0                # Min market liquidity to consider
MAX_PRICE = Decimal("0.95")         # Don't buy above this

# Small-account operating target: roughly $1/hour from a $60 bankroll.
TARGET_HOURLY_PROFIT_USD = Decimal("1.0")
PULSE_PACE_MULTIPLIER = Decimal("8.0")
PULSE_CASH_USAGE_FRACTION = Decimal("1.00")
PULSE_LEVERAGE_MULTIPLIER = Decimal("1.0")
PULSE_RESET_BANKROLL_FLOOR_USD = Decimal("5.0")

# ── Signal Thresholds ───────────────────────────────────────────
VELOCITY_THRESHOLD = 0.03           # 3%+ price move
PULSE_MOVE_THRESHOLD = 0.0005       # 0.05%+ relative move for pulse candidates
PULSE_MIN_ABS_DELTA = 0.0005        # Ignore smaller-than-half-tick flicker
PULSE_BOOK_PRESSURE_THRESHOLD = 0.55
LONGSHOT_MIN = Decimal("0.02")      # Longshot bottom
LONGSHOT_MAX = Decimal("0.20")      # Longshot top
FAVORITE_MIN = Decimal("0.80")      # Favorite lay bottom
FAVORITE_MAX = Decimal("0.95")      # Favorite lay top

# ── Market Filters ──────────────────────────────────────────────
# Topic filters are intentionally disabled. The pulse harness should learn
# from measured orderbook movement, not hand-authored market categories.
SKIP_KEYWORDS = []

# ── News / Scalp Pipeline ───────────────────────────────────────
NEWS_POLL_INTERVAL = 30              # Seconds between news feed polls
NEWS_MAX_AGE_SECONDS = 300           # Max age of news item to consider (5 min)
MARKET_REFRESH_INTERVAL = 300        # Seconds between market cache refreshes

# RSS feeds for news pipeline
RSS_FEEDS = [
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ("BBC", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    ("CNBC", "https://www.cnbc.com/id/100727362/device/rss/rss.html"),
    ("Bloomberg", "https://feeds.bloomberg.com/markets/news.rss"),
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("The Block", "https://www.theblock.co/rss.xml"),
]

# Urgency keywords — used to score news items
HIGH_URGENCY_KEYWORDS = [
    "strike", "attack", "war", "invasion", "ceasefire", "nuclear",
    "crash", "collapse", "default", "bankrupt", "ban", "sanction",
    "earthquake", "tsunami", "hurricane", "emergency", "coup",
]
MEDIUM_URGENCY_KEYWORDS = [
    "warn", "threat", "tension", "missile", "drone", "troop",
    "sanctions", "tariff", "inflation", "recession", "rally",
    "plunge", "surge", "hack", "breach", "leak",
]

# Gamma search endpoint
GAMMA_SEARCH_URL = "https://gamma-api.polymarket.com/markets?search="

# Aliases for market matcher
MIN_MARKET_VOLUME = MIN_VOLUME
MIN_MARKET_LIQUIDITY = MIN_LIQUIDITY

# Scalp signal thresholds
URGENCY_THRESHOLD = 0.3              # Minimum urgency score to generate signal
MAX_ENTRY_PRICE = Decimal("0.95")    # Max price to enter a scalp
MIN_ENTRY_PRICE = Decimal("0.02")    # Min price to enter a scalp

# Scalp timing
SCALP_HOLD_SECONDS = 300             # Default hold: 5 minutes
SCALP_HOLD_MAX_SECONDS = 600         # Max hold: 10 minutes

# ── Risk Management ─────────────────────────────────────────────
MAX_DRAWDOWN_PCT = 0.40             # Stop trading at 40% drawdown
DAILY_MAX_TRADES = 10               # Max trades per day
COOLDOWN_MINUTES = 15               # Cooldown between trades on same market

# ── BTC Bot Specific ────────────────────────────────────────────
BTC_SCAN_INTERVAL = 900             # 15 minutes
BTC_MARKET_SEARCH_TERMS = [
    "bitcoin", "btc", "BTC", "Bitcoin"
]
BTC_LONGSHOT_MIN = Decimal("0.02")
BTC_LONGSHOT_MAX = Decimal("0.25")
