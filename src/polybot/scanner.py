#!/usr/bin/env python3
"""
Polymarket Scanner — v2 (International CLOB)
==============================================
Fetches markets from the free Gamma API, compares against a local
price cache, and outputs structured trading signals.

Signal Types:
  - pulse: measured short-horizon price displacement
  - velocity: 3%+ large move, retained only as a severity marker

Output: structured JSON with signals + metadata consumable by paper_executor.
"""

import json
import math
import sys
import time
import os
import gzip
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import urlopen, Request
from urllib.error import URLError
from typing import Any, Optional

from config import (
    CLOB_CHAIN_ID,
    CLOB_BOOK_DEPTH_LEVELS,
    CLOB_HOST,
    CLOB_MAX_WORKERS,
    CLOB_REQUEST_TIMEOUT,
    CLOB_SAMPLE_LIMIT,
    GAMMA_MARKET_PAGE_LIMIT,
    GAMMA_MARKET_SCAN_LIMIT,
    GAMMA_MARKETS_URL,
    CACHE_FILE,
    MARKET_TAPE_FILE,
    MARKET_TAPE_MAX_MARKETS,
    MARKET_TAPE_MAX_SAMPLES,
    VELOCITY_THRESHOLD,
    PULSE_BOOK_PRESSURE_THRESHOLD,
    PULSE_MOVE_THRESHOLD,
    PULSE_MIN_ABS_DELTA,
    MIN_VOLUME,
    MIN_LIQUIDITY,
    SCAN_ARCHIVE_DIR,
    SCAN_ARCHIVE_ENABLED,
    SKIP_KEYWORDS,
    SIGNALS_DIR,
)

try:
    from py_clob_client.client import ClobClient
    from py_clob_client.clob_types import BookParams
except Exception:  # pragma: no cover - raw REST fallback handles missing SDKs.
    ClobClient = None
    BookParams = None

_CLOB_CLIENT = None
PULSE_OUTPUT_LIMIT = 120
PULSE_MEASURED_OUTPUT_LIMIT = 80
PULSE_BOOK_PRESSURE_OUTPUT_LIMIT = 40


def _get(market: dict, *keys: str, default=None):
    """Try multiple key names (camelCase + snake_case) for a field."""
    for k in keys:
        val = market.get(k)
        if val is not None:
            return val
    return default


def _should_skip(question: str, slug: str) -> bool:
    """Filter out meme / low-signal markets by keyword."""
    combined = (question + " " + slug).lower()
    for kw in SKIP_KEYWORDS:
        if kw in combined:
            return True
    return False


def _parse_json_field(value: Any, default):
    """Gamma often returns JSON arrays as strings."""
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return default
    return value


def _as_float(value: Any) -> Optional[float]:
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price):
        return None
    return price


def _equilibrium_score(old_price: float, new_price: float, volume: float, liquidity: float) -> float:
    """Score displacement where liquid two-sided markets moved away from recent local equilibrium."""
    delta = abs(new_price - old_price)
    if old_price <= 0:
        return 0.0
    rel_move_pct = delta / old_price * 100
    price_room = max(min(new_price, 1.0 - new_price), 0.01)
    depth_score = math.log10(max(volume, 1.0)) + math.log10(max(liquidity, 1.0))
    return round(rel_move_pct * price_room * depth_score, 4)


def _pulse_rank_key(signal: dict) -> tuple:
    return (
        float(signal.get("equilibrium_score", 0) or 0),
        abs(float(signal.get("trend_delta_pct", 0) or 0)),
        abs(float(signal.get("change_pct", 0) or 0)),
        float(signal.get("volume", 0) or 0),
        float(signal.get("liquidity", 0) or 0),
    )


def _select_visible_pulse_signals(pulse_signals: list[dict]) -> tuple[list[dict], dict]:
    """Keep pressure probes from crowding measured price/trend candidates out of the public tape."""
    measured = [
        signal for signal in pulse_signals
        if str(signal.get("signal_subtype") or "").strip().lower() in {"price_move", "trend_move"}
    ]
    pressure = [
        signal for signal in pulse_signals
        if str(signal.get("signal_subtype") or "").strip().lower() == "book_pressure"
    ]
    other = [
        signal for signal in pulse_signals
        if str(signal.get("signal_subtype") or "").strip().lower() not in {"price_move", "trend_move", "book_pressure"}
    ]

    measured.sort(key=_pulse_rank_key, reverse=True)
    pressure.sort(key=_pulse_rank_key, reverse=True)
    other.sort(key=_pulse_rank_key, reverse=True)

    selected = measured[:PULSE_MEASURED_OUTPUT_LIMIT] + pressure[:PULSE_BOOK_PRESSURE_OUTPUT_LIMIT]
    if len(selected) < PULSE_OUTPUT_LIMIT:
        selected_ids = {id(signal) for signal in selected}
        remainder = [
            signal for signal in (measured[PULSE_MEASURED_OUTPUT_LIMIT:] + pressure[PULSE_BOOK_PRESSURE_OUTPUT_LIMIT:] + other)
            if id(signal) not in selected_ids
        ]
        remainder.sort(key=_pulse_rank_key, reverse=True)
        selected.extend(remainder[:PULSE_OUTPUT_LIMIT - len(selected)])

    selected.sort(
        key=lambda signal: (
            1 if str(signal.get("signal_subtype") or "").strip().lower() in {"price_move", "trend_move"} else 0,
            *_pulse_rank_key(signal),
        ),
        reverse=True,
    )
    counts: dict[str, int] = {}
    visible_counts: dict[str, int] = {}
    for signal in pulse_signals:
        subtype = str(signal.get("signal_subtype") or "unknown")
        counts[subtype] = counts.get(subtype, 0) + 1
    for signal in selected:
        subtype = str(signal.get("signal_subtype") or "unknown")
        visible_counts[subtype] = visible_counts.get(subtype, 0) + 1

    return selected, {
        "total": len(pulse_signals),
        "visible": len(selected),
        "all_by_subtype": counts,
        "visible_by_subtype": visible_counts,
        "measured_limit": PULSE_MEASURED_OUTPUT_LIMIT,
        "book_pressure_limit": PULSE_BOOK_PRESSURE_OUTPUT_LIMIT,
    }


def _clob_client():
    """Lazily create the unauthenticated CLOB v2 SDK client."""
    global _CLOB_CLIENT
    if ClobClient is None:
        return None
    if _CLOB_CLIENT is None:
        _CLOB_CLIENT = ClobClient(CLOB_HOST, chain_id=CLOB_CHAIN_ID)
    return _CLOB_CLIENT


def _midpoint_from_payload(payload: Any) -> Optional[float]:
    if isinstance(payload, dict):
        for key in ("mid", "midpoint", "price"):
            price = _as_float(payload.get(key))
            if price is not None:
                return price
        return None
    return _as_float(payload)


def _fetch_clob_midpoint(token_id: str) -> Optional[float]:
    """Fetch one CLOB v2 midpoint, preferring the official SDK with REST fallback."""
    token_id = str(token_id or "").strip()
    if not token_id:
        return None

    client = _clob_client()
    if client is not None:
        try:
            midpoint = _midpoint_from_payload(client.get_midpoint(token_id))
            if midpoint is not None:
                return midpoint
        except Exception:
            pass

    params = urlencode({"token_id": token_id})
    req = Request(
        f"{CLOB_HOST}/midpoint?{params}",
        headers={"User-Agent": "PolymarketBot/2.0 (International CLOB)"},
    )
    try:
        with urlopen(req, timeout=CLOB_REQUEST_TIMEOUT) as resp:
            return _midpoint_from_payload(json.load(resp))
    except Exception:
        return None


def _collect_clob_midpoints(markets: list[dict]) -> dict[str, float]:
    """
    Pull live CLOB midpoint prices for the token IDs attached to top Gamma markets.

    Gamma is used for market discovery; CLOB is used for the live price tape.
    """
    token_ids: list[str] = []
    for market in markets[:CLOB_SAMPLE_LIMIT]:
        raw_tokens = _get(market, "clobTokenIds", "clob_token_ids", default=[])
        parsed_tokens = _parse_json_field(raw_tokens, [])
        if not isinstance(parsed_tokens, list):
            continue
        for token_id in parsed_tokens:
            token_id = str(token_id or "").strip()
            if token_id:
                token_ids.append(token_id)

    unique_tokens = list(dict.fromkeys(token_ids))
    if not unique_tokens:
        return {}

    results: dict[str, float] = {}
    max_workers = max(1, min(CLOB_MAX_WORKERS, len(unique_tokens)))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {pool.submit(_fetch_clob_midpoint, token_id): token_id for token_id in unique_tokens}
        for future in as_completed(future_map):
            token_id = future_map[future]
            try:
                midpoint = future.result()
            except Exception:
                midpoint = None
            if midpoint is not None:
                results[token_id] = midpoint
    return results


def _level_tuple(level: Any) -> Optional[tuple[float, float]]:
    if isinstance(level, dict):
        price = _as_float(level.get("price"))
        size = _as_float(level.get("size"))
    else:
        price = _as_float(getattr(level, "price", None))
        size = _as_float(getattr(level, "size", None))
    if price is None or size is None:
        return None
    return price, size


def _order_book_field(book: Any, field: str, default=None):
    if isinstance(book, dict):
        return book.get(field, default)
    return getattr(book, field, default)


def _quote_from_order_book(book: Any) -> Optional[dict]:
    bid_levels = [
        level
        for level in (_level_tuple(level) for level in (_order_book_field(book, "bids", []) or []))
        if level is not None
    ]
    ask_levels = [
        level
        for level in (_level_tuple(level) for level in (_order_book_field(book, "asks", []) or []))
        if level is not None
    ]
    if not bid_levels or not ask_levels:
        return None

    best_bid = max(price for price, _ in bid_levels)
    best_ask = min(price for price, _ in ask_levels)
    if best_ask < best_bid:
        return None

    midpoint = (best_bid + best_ask) / 2.0
    spread = best_ask - best_bid
    top_bids = sorted(bid_levels, key=lambda item: item[0], reverse=True)[:CLOB_BOOK_DEPTH_LEVELS]
    top_asks = sorted(ask_levels, key=lambda item: item[0])[:CLOB_BOOK_DEPTH_LEVELS]
    bid_depth = sum(size for _, size in top_bids)
    ask_depth = sum(size for _, size in top_asks)
    total_depth = bid_depth + ask_depth
    imbalance = ((bid_depth - ask_depth) / total_depth) if total_depth > 0 else 0.0
    price_room = max(min(midpoint, 1.0 - midpoint), 0.01)
    spread_penalty = max(0.10, 1.0 - (min(max(spread, 0.0), 0.10) / 0.10))
    pressure_score = abs(imbalance) * math.log10(total_depth + 1.0) * price_room * spread_penalty

    return {
        "token_id": str(_order_book_field(book, "asset_id", "")),
        "market": str(_order_book_field(book, "market", "")),
        "midpoint": round(midpoint, 6),
        "best_bid": round(best_bid, 6),
        "best_ask": round(best_ask, 6),
        "spread": round(spread, 6),
        "bid_depth": round(bid_depth, 4),
        "ask_depth": round(ask_depth, 4),
        "depth": round(total_depth, 4),
        "imbalance": round(imbalance, 6),
        "pressure_direction": "up" if imbalance >= 0 else "down",
        "pressure_score": round(pressure_score, 4),
        "last_trade_price": _as_float(_order_book_field(book, "last_trade_price", None)),
        "tick_size": _as_float(_order_book_field(book, "tick_size", None)),
        "hash": str(_order_book_field(book, "hash", "")),
        "book_timestamp": str(_order_book_field(book, "timestamp", "")),
    }


def _fetch_clob_book_quote(token_id: str) -> Optional[dict]:
    token_id = str(token_id or "").strip()
    if not token_id:
        return None
    params = urlencode({"token_id": token_id})
    req = Request(
        f"{CLOB_HOST}/book?{params}",
        headers={"User-Agent": "PolymarketBot/2.0 (International CLOB)"},
    )
    try:
        with urlopen(req, timeout=CLOB_REQUEST_TIMEOUT) as resp:
            quote = _quote_from_order_book(json.load(resp))
            if quote:
                quote["token_id"] = token_id
            return quote
    except Exception:
        return None


def _token_ids_from_markets(markets: list[dict]) -> list[str]:
    token_ids: list[str] = []
    for market in markets[:CLOB_SAMPLE_LIMIT]:
        raw_tokens = _get(market, "clobTokenIds", "clob_token_ids", default=[])
        parsed_tokens = _parse_json_field(raw_tokens, [])
        if not isinstance(parsed_tokens, list):
            continue
        for token_id in parsed_tokens:
            token_id = str(token_id or "").strip()
            if token_id:
                token_ids.append(token_id)
    return list(dict.fromkeys(token_ids))


def _collect_clob_quotes(markets: list[dict]) -> dict[str, dict]:
    """Collect CLOB v2 orderbook-derived quote features for top Gamma markets."""
    unique_tokens = _token_ids_from_markets(markets)
    if not unique_tokens:
        return {}

    results: dict[str, dict] = {}
    client = _clob_client()
    if client is not None and BookParams is not None:
        try:
            chunk_size = 40
            for i in range(0, len(unique_tokens), chunk_size):
                chunk = unique_tokens[i:i + chunk_size]
                books = client.get_order_books([BookParams(token_id=token_id) for token_id in chunk])
                for book in books:
                    quote = _quote_from_order_book(book)
                    if quote and quote.get("token_id"):
                        results[str(quote["token_id"])] = quote
        except Exception:
            results = {}

    missing = [token_id for token_id in unique_tokens if token_id not in results]
    if missing:
        max_workers = max(1, min(CLOB_MAX_WORKERS, len(missing)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_map = {pool.submit(_fetch_clob_book_quote, token_id): token_id for token_id in missing}
            for future in as_completed(future_map):
                token_id = future_map[future]
                try:
                    quote = future.result()
                except Exception:
                    quote = None
                if quote:
                    results[token_id] = quote
    return results


def _gamma_markets_url(offset: int, limit: int) -> str:
    parts = urlsplit(GAMMA_MARKETS_URL)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["limit"] = str(limit)
    query["offset"] = str(offset)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def fetch_markets() -> list[dict]:
    """Fetch active markets from Gamma with pagination."""
    markets: list[dict] = []
    page_limit = max(1, int(GAMMA_MARKET_PAGE_LIMIT))
    scan_limit = max(1, int(GAMMA_MARKET_SCAN_LIMIT))
    seen: set[str] = set()
    offset = 0

    while len(markets) < scan_limit:
        limit = min(page_limit, scan_limit - len(markets))
        req = Request(
            _gamma_markets_url(offset, limit),
            headers={"User-Agent": "PolymarketBot/2.0 (International CLOB)"},
        )
        with urlopen(req, timeout=20) as resp:
            batch = json.load(resp)
        if not isinstance(batch, list) or not batch:
            break

        added = 0
        for market in batch:
            if not isinstance(market, dict):
                continue
            key = str(
                _get(market, "conditionId", "condition_id", "slug", default="")
                or ""
            ).strip()
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            markets.append(market)
            added += 1
            if len(markets) >= scan_limit:
                break

        if added == 0:
            break
        offset += len(batch)

    return markets[:scan_limit]


def load_cache() -> dict:
    """Load the previous scan snapshot from disk."""
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE) as f:
            return json.load(f)
    return {}


def save_cache(snapshot: dict) -> None:
    """Save current price snapshot to disk for next comparison."""
    os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
    with open(CACHE_FILE, "w") as f:
        json.dump(snapshot, f, indent=2)


def load_market_tape() -> dict:
    """Load compact rolling quote history used for trend features."""
    if MARKET_TAPE_FILE.exists():
        try:
            with open(MARKET_TAPE_FILE) as f:
                tape = json.load(f)
            if isinstance(tape, dict):
                tape.setdefault("markets", {})
                return tape
        except (json.JSONDecodeError, OSError):
            pass
    return {"version": 1, "updated_at": None, "markets": {}}


def save_market_tape(tape: dict) -> None:
    MARKET_TAPE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = MARKET_TAPE_FILE.with_suffix(".json.tmp")
    with open(tmp, "w") as f:
        json.dump(tape, f)
    tmp.replace(MARKET_TAPE_FILE)


def _quote_sample(now: str, epoch: float, price_source: str, midpoint: float, quote: dict) -> dict:
    return {
        "ts": now,
        "epoch": round(epoch, 3),
        "source": price_source,
        "midpoint": round(float(midpoint), 6),
        "best_bid": _as_float(quote.get("best_bid")),
        "best_ask": _as_float(quote.get("best_ask")),
        "spread": _as_float(quote.get("spread")),
        "bid_depth": _as_float(quote.get("bid_depth")),
        "ask_depth": _as_float(quote.get("ask_depth")),
        "depth": _as_float(quote.get("depth")),
        "imbalance": _as_float(quote.get("imbalance")),
        "pressure_score": _as_float(quote.get("pressure_score")),
        "book_hash": str(quote.get("hash") or ""),
        "book_timestamp": str(quote.get("book_timestamp") or ""),
    }


def _samples_with_current(old_tape: dict, cid: str, outcome_key: str, current_sample: dict) -> list[dict]:
    market = (old_tape.get("markets") or {}).get(cid) or {}
    outcome = (market.get("outcomes") or {}).get(outcome_key) or {}
    samples = list(outcome.get("samples") or [])
    samples.append(current_sample)
    return samples[-MARKET_TAPE_MAX_SAMPLES:]


def _sample_midpoint(sample: dict) -> Optional[float]:
    return _as_float(sample.get("midpoint"))


def _window_stats(samples: list[dict], window: int) -> dict:
    window_samples = [s for s in samples[-window:] if _sample_midpoint(s) is not None]
    if len(window_samples) < 2:
        return {
            "samples": len(window_samples),
            "delta_pct": 0.0,
            "slope_pct_per_min": 0.0,
            "persistence": 0.0,
            "up_ticks": 0,
            "down_ticks": 0,
            "flat_ticks": 0,
            "accel_pct": 0.0,
        }

    first = _sample_midpoint(window_samples[0]) or 0.0
    last = _sample_midpoint(window_samples[-1]) or 0.0
    elapsed = max(float(window_samples[-1].get("epoch", 0) or 0) - float(window_samples[0].get("epoch", 0) or 0), 1.0)
    delta_pct = ((last - first) / first * 100.0) if first > 0 else 0.0

    up_ticks = down_ticks = flat_ticks = 0
    deltas: list[float] = []
    previous = _sample_midpoint(window_samples[0]) or 0.0
    for sample in window_samples[1:]:
        current = _sample_midpoint(sample) or previous
        delta = current - previous
        deltas.append(delta)
        if delta > 0:
            up_ticks += 1
        elif delta < 0:
            down_ticks += 1
        else:
            flat_ticks += 1
        previous = current

    comparisons = max(up_ticks + down_ticks + flat_ticks, 1)
    persistence = (up_ticks - down_ticks) / comparisons
    accel_pct = 0.0
    if len(deltas) >= 2 and first > 0:
        accel_pct = (deltas[-1] - deltas[-2]) / first * 100.0

    return {
        "samples": len(window_samples),
        "delta_abs": round(last - first, 6),
        "delta_pct": round(delta_pct, 4),
        "slope_pct_per_min": round(delta_pct / (elapsed / 60.0), 4),
        "persistence": round(persistence, 4),
        "up_ticks": up_ticks,
        "down_ticks": down_ticks,
        "flat_ticks": flat_ticks,
        "accel_pct": round(accel_pct, 4),
    }


def _trend_features(samples: list[dict]) -> dict:
    latest = samples[-1] if samples else {}
    return {
        "sample_count": len(samples),
        "latest_midpoint": _as_float(latest.get("midpoint")),
        "latest_best_bid": _as_float(latest.get("best_bid")),
        "latest_best_ask": _as_float(latest.get("best_ask")),
        "latest_spread": _as_float(latest.get("spread")),
        "latest_imbalance": _as_float(latest.get("imbalance")),
        "window_3": _window_stats(samples, 3),
        "window_6": _window_stats(samples, 6),
        "window_12": _window_stats(samples, 12),
        "window_24": _window_stats(samples, 24),
    }


def _update_market_tape(old_tape: dict, cache_snapshot: dict) -> dict:
    markets = dict((old_tape.get("markets") or {}))
    updated_at = None
    for cid, snapshot in cache_snapshot.items():
        if not cid:
            continue
        updated_at = snapshot.get("ts") or updated_at
        market_entry = markets.setdefault(cid, {
            "condition_id": cid,
            "slug": snapshot.get("slug", ""),
            "question": snapshot.get("question", ""),
            "outcomes": {},
        })
        market_entry.update({
            "slug": snapshot.get("slug", market_entry.get("slug", "")),
            "question": snapshot.get("question", market_entry.get("question", "")),
            "updated_at": snapshot.get("ts"),
            "price_source": snapshot.get("price_source", ""),
        })

        trend_map = snapshot.get("outcome_trend_map") or {}
        for outcome_key, features in trend_map.items():
            sample = features.get("latest_sample")
            if not sample:
                continue
            outcome_entry = market_entry.setdefault("outcomes", {}).setdefault(outcome_key, {
                "outcome": features.get("outcome", outcome_key),
                "token_id": features.get("token_id", ""),
                "samples": [],
            })
            outcome_entry["outcome"] = features.get("outcome", outcome_entry.get("outcome", outcome_key))
            outcome_entry["token_id"] = features.get("token_id", outcome_entry.get("token_id", ""))
            samples = list(outcome_entry.get("samples") or [])
            if not samples or samples[-1].get("epoch") != sample.get("epoch"):
                samples.append(sample)
            outcome_entry["samples"] = samples[-MARKET_TAPE_MAX_SAMPLES:]
            outcome_entry["features"] = _trend_features(outcome_entry["samples"])

    if len(markets) > MARKET_TAPE_MAX_MARKETS:
        sorted_items = sorted(
            markets.items(),
            key=lambda item: str(item[1].get("updated_at") or ""),
            reverse=True,
        )
        markets = dict(sorted_items[:MARKET_TAPE_MAX_MARKETS])

    return {
        "version": 1,
        "updated_at": updated_at or datetime.now(timezone.utc).isoformat(),
        "max_samples": MARKET_TAPE_MAX_SAMPLES,
        "market_count": len(markets),
        "markets": markets,
    }


def archive_raw_scan(ts: str, markets: list[dict], clob_quotes: dict[str, dict], output: dict, cache_snapshot: dict) -> Optional[str]:
    """Persist raw scan inputs for future analysis without bloating live state."""
    if not SCAN_ARCHIVE_ENABLED:
        return None
    SCAN_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    archive_path = SCAN_ARCHIVE_DIR / f"scan_{ts}.json.gz"
    payload = {
        "archived_at": datetime.now(timezone.utc).isoformat(),
        "scan_timestamp": output.get("timestamp"),
        "gamma_market_count": len(markets),
        "clob_quote_count": len(clob_quotes),
        "markets": markets,
        "clob_quotes": clob_quotes,
        "signals": output,
        "cache_snapshot": cache_snapshot,
    }
    with gzip.open(archive_path, "wt", encoding="utf-8") as f:
        json.dump(payload, f)
    return str(archive_path)


def scan_markets(
    markets: list[dict],
    old_cache: dict,
    clob_quotes: Optional[dict[str, dict]] = None,
    market_tape: Optional[dict] = None,
) -> dict:
    """
    Scan markets for signals.

    Returns a structured dict with:
      - scanned: number of markets processed
      - pulse_signals: short-horizon displacement candidates
      - velocity_signals: 3%+ large moves
      - timestamp: ISO 8601
    """
    now = datetime.now(timezone.utc).isoformat()
    now_epoch = time.time()
    new_cache: dict[str, dict] = {}

    velocity_signals: list[dict] = []
    pulse_signals: list[dict] = []
    clob_quotes = clob_quotes or {}
    market_tape = market_tape or {"markets": {}}
    clob_market_count = 0

    for m in markets:
        cid = _get(m, "conditionId", "condition_id", default="")
        slug = _get(m, "slug", default="")
        question = _get(m, "question", default="")[:160]
        outcomes_raw = _get(m, "outcomes", default="[]")
        prices_raw = _get(m, "outcomePrices", "outcome_prices", default="[]")

        # Parse outcomes & prices
        outcomes = _parse_json_field(outcomes_raw, [])
        prices = _parse_json_field(prices_raw, [])
        try:
            prices = [float(p) for p in prices]
        except (TypeError, ValueError):
            prices = []

        volume = float(_get(m, "volume", default=0))
        liquidity = float(_get(m, "liquidity", default=0))
        end_date = _get(m, "endDateIso", "endDate", "end_date", default="")
        active = _get(m, "active", default=True)
        closed = _get(m, "closed", default=False)
        clob_token_ids = _parse_json_field(_get(m, "clobTokenIds", "clob_token_ids", default=[]), [])
        if not isinstance(clob_token_ids, list):
            clob_token_ids = []

        price_source = "gamma_outcome_price"
        token_price_map: dict[str, float] = {}
        token_quote_map: dict[str, dict] = {}
        candidate_midpoints: list[float] = []
        if clob_quotes and len(clob_token_ids) >= len(prices) > 0:
            for token_id in clob_token_ids[:len(prices)]:
                token_id = str(token_id)
                quote = clob_quotes.get(token_id) or {}
                midpoint = quote.get("midpoint")
                if midpoint is None:
                    candidate_midpoints = []
                    token_quote_map = {}
                    token_price_map = {}
                    break
                candidate_midpoints.append(float(midpoint))
                token_price_map[token_id] = float(midpoint)
                token_quote_map[token_id] = quote
        if candidate_midpoints and len(candidate_midpoints) == len(prices):
            prices = candidate_midpoints
            price_source = "clob_orderbook"
            clob_market_count += 1

        # Save to cache for next run
        price_map = {
            str(outcomes[i]).strip().lower(): prices[i]
            for i in range(min(len(outcomes), len(prices)))
        }
        outcome_token_map = {
            str(outcomes[i]).strip().lower(): str(clob_token_ids[i])
            for i in range(min(len(outcomes), len(clob_token_ids)))
        }
        outcome_quote_map = {
            str(outcomes[i]).strip().lower(): token_quote_map.get(str(clob_token_ids[i]), {})
            for i in range(min(len(outcomes), len(clob_token_ids)))
        }
        outcome_trend_map: dict[str, dict] = {}
        for i in range(min(len(outcomes), len(prices))):
            outcome = str(outcomes[i])
            outcome_key = outcome.strip().lower()
            token_id = str(clob_token_ids[i]) if i < len(clob_token_ids) else ""
            quote = token_quote_map.get(token_id, {})
            sample = _quote_sample(now, now_epoch, price_source, float(prices[i]), quote)
            samples = _samples_with_current(market_tape, cid, outcome_key, sample)
            features = _trend_features(samples)
            features.update({
                "outcome": outcome,
                "token_id": token_id,
                "latest_sample": sample,
            })
            outcome_trend_map[outcome_key] = features
        new_cache[cid] = {
            "slug": slug,
            "question": question,
            "outcomes": outcomes,
            "prices": prices,
            "price_map": price_map,
            "price_source": price_source,
            "clob_token_ids": clob_token_ids,
            "outcome_token_map": outcome_token_map,
            "outcome_quote_map": outcome_quote_map,
            "outcome_trend_map": outcome_trend_map,
            "token_price_map": token_price_map,
            "token_quote_map": token_quote_map,
            "ts": now,
        }

        # Skip closed / inactive
        if closed or not active:
            continue

        # Skip low-signal markets
        if _should_skip(question, slug):
            continue

        # ── Movement Detection ──
        if cid in old_cache and volume >= MIN_VOLUME and price_source == "clob_orderbook":
            old_source = old_cache[cid].get("price_source", "gamma_outcome_price")
            if old_source != price_source:
                continue
            old_prices = old_cache[cid].get("prices", [])
            if old_prices and len(old_prices) == len(prices):
                for i, (op, np) in enumerate(zip(old_prices, prices)):
                    op = float(op)
                    np = float(np)
                    if op == 0:
                        continue
                    delta = np - op
                    change = abs(delta) / op
                    token_id = str(clob_token_ids[i]) if i < len(clob_token_ids) else ""
                    quote = token_quote_map.get(token_id, {})
                    pressure_score = float(quote.get("pressure_score", 0) or 0)
                    price_move = change >= PULSE_MOVE_THRESHOLD and abs(delta) >= PULSE_MIN_ABS_DELTA
                    pressure_move = (
                        price_source == "clob_orderbook"
                        and pressure_score >= PULSE_BOOK_PRESSURE_THRESHOLD
                    )
                    outcome = outcomes[i] if i < len(outcomes) else f"outcome_{i}"
                    outcome_key = str(outcome).strip().lower()
                    trend = outcome_trend_map.get(outcome_key, {})
                    trend_window = trend.get("window_6") or {}
                    trend_move = (
                        int(trend_window.get("samples", 0) or 0) >= 3
                        and abs(float(trend_window.get("delta_pct", 0) or 0)) / 100.0 >= PULSE_MOVE_THRESHOLD
                        and abs(float(trend_window.get("delta_abs", 0) or 0)) >= PULSE_MIN_ABS_DELTA
                        and abs(float(trend_window.get("persistence", 0) or 0)) >= 0.34
                    )
                    if not price_move and not pressure_move and not trend_move:
                        continue
                    if change >= VELOCITY_THRESHOLD:
                        direction = "up" if np > op else "down"
                        pressure_alignment = round(
                            (1 if direction == "up" else -1) * abs(pressure_score),
                            6,
                        )
                        velocity_signals.append({
                            "signal_type": "velocity",
                            "signal_family": "velocity",
                            "signal_subtype": "price_move",
                            "slug": slug,
                            "question": question,
                            "condition_id": cid,
                            "outcome": outcome,
                            "old_price": round(op, 4),
                            "new_price": round(np, 4),
                            "change_pct": round(change * 100, 2),
                            "direction": direction,
                            "volume": volume,
                            "liquidity": liquidity,
                            "end_date": end_date,
                            "clob_token_ids": clob_token_ids,
                            "price_source": price_source,
                            "token_id": token_id,
                            "book_pressure_score": round(pressure_score, 4),
                            "book_imbalance": quote.get("imbalance"),
                            "pressure_alignment": pressure_alignment,
                            "trend": trend,
                            "trend_delta_pct": trend_window.get("delta_pct", 0),
                            "trend_slope_pct_per_min": trend_window.get("slope_pct_per_min", 0),
                            "trend_persistence": trend_window.get("persistence", 0),
                            "spread": quote.get("spread"),
                            "scored_at": now,
                        })
                    opposite_idx = 1 - i if len(prices) == 2 else None
                    opposite_outcome = (
                        outcomes[opposite_idx]
                        if opposite_idx is not None and opposite_idx < len(outcomes)
                        else ""
                    )
                    opposite_price = (
                        prices[opposite_idx]
                        if opposite_idx is not None and opposite_idx < len(prices)
                        else None
                    )
                    opposite_token_id = (
                        str(clob_token_ids[opposite_idx])
                        if opposite_idx is not None and opposite_idx < len(clob_token_ids)
                        else ""
                    )
                    opposite_quote = token_quote_map.get(opposite_token_id, {})
                    direction = "up" if np > op else "down"
                    signal_subtype = "price_move"
                    pressure_alignment = 0.0
                    if not price_move and pressure_move:
                        direction = str(quote.get("pressure_direction") or direction)
                        signal_subtype = "book_pressure"
                    elif trend_move and not price_move:
                        signal_subtype = "trend_move"
                        if float(trend_window.get("delta_abs", 0) or 0) < 0:
                            direction = "down"
                        elif float(trend_window.get("delta_abs", 0) or 0) > 0:
                            direction = "up"
                        pressure_alignment = round(
                            (1 if direction == "up" else -1) * float(quote.get("imbalance", 0) or 0),
                            6,
                        )
                    elif price_move:
                        pressure_alignment = round(
                            (1 if direction == "up" else -1) * float(quote.get("imbalance", 0) or 0),
                            6,
                        )
                    regime_hint = "momentum" if pressure_alignment >= 0 else "reversion"
                    trend_score = abs(float(trend_window.get("slope_pct_per_min", 0) or 0)) * max(
                        0.0,
                        abs(float(trend_window.get("persistence", 0) or 0)),
                    )
                    score = _equilibrium_score(op, np, volume, liquidity) + pressure_score + trend_score
                    pulse_signals.append({
                        "signal_type": "pulse",
                        "signal_subtype": signal_subtype,
                        "regime_hint": regime_hint,
                        "slug": slug,
                        "question": question,
                        "condition_id": cid,
                        "outcome": outcome,
                        "old_price": round(op, 4),
                        "new_price": round(np, 4),
                        "price_delta": round(delta, 4),
                        "change_pct": round(change * 100, 4),
                        "trend_delta_pct": trend_window.get("delta_pct", 0),
                        "trend_delta_abs": trend_window.get("delta_abs", 0),
                        "trend_slope_pct_per_min": trend_window.get("slope_pct_per_min", 0),
                        "trend_persistence": trend_window.get("persistence", 0),
                        "trend_sample_count": trend_window.get("samples", 0),
                        "trend": trend,
                        "equilibrium_score": round(score, 4),
                        "direction": direction,
                        "opposite_outcome": opposite_outcome,
                        "opposite_price": round(opposite_price, 4) if opposite_price is not None else None,
                        "volume": volume,
                        "liquidity": liquidity,
                        "end_date": end_date,
                        "clob_token_ids": clob_token_ids,
                        "outcome_token_map": outcome_token_map,
                        "outcome_quote_map": outcome_quote_map,
                        "outcome_price_map": price_map,
                        "outcome_trend_map": outcome_trend_map,
                        "price_source": price_source,
                        "token_id": token_id,
                        "opposite_token_id": opposite_token_id,
                        "book_pressure_score": round(pressure_score, 4),
                        "book_imbalance": quote.get("imbalance"),
                        "pressure_alignment": pressure_alignment,
                        "spread": quote.get("spread"),
                        "best_bid": quote.get("best_bid"),
                        "best_ask": quote.get("best_ask"),
                        "bid_depth": quote.get("bid_depth"),
                        "ask_depth": quote.get("ask_depth"),
                        "opposite_best_bid": opposite_quote.get("best_bid"),
                        "opposite_best_ask": opposite_quote.get("best_ask"),
                        "opposite_spread": opposite_quote.get("spread"),
                        "opposite_bid_depth": opposite_quote.get("bid_depth"),
                        "opposite_ask_depth": opposite_quote.get("ask_depth"),
                        "book_hash": quote.get("hash"),
                        "scored_at": now,
                    })

    velocity_signals.sort(key=lambda x: x["volume"], reverse=True)
    pulse_signals.sort(key=_pulse_rank_key, reverse=True)
    visible_pulse_signals, pulse_signal_counts = _select_visible_pulse_signals(pulse_signals)

    return {
        "scanned": len(markets),
        "velocity_signals": velocity_signals[:20],
        "pulse_signals": visible_pulse_signals,
        "pulse_signal_counts": pulse_signal_counts,
        "all_signals_count": len(velocity_signals) + len(pulse_signals),
        "data_source": "clob_orderbook",
        "clob_quotes": len(clob_quotes),
        "clob_markets": clob_market_count,
        "timestamp": now,
        "cache_snapshot": new_cache,
    }


def run_scan(save_output: bool = True) -> dict:
    """
    Execute a full scan cycle.

    Args:
        save_output: If True, writes signals JSON to SIGNALS_DIR and updates cache.

    Returns:
        Scan result dict.
    """
    markets = fetch_markets()
    old_cache = load_cache()
    market_tape = load_market_tape()
    clob_quotes = _collect_clob_quotes(markets)
    result = scan_markets(markets, old_cache, clob_quotes=clob_quotes, market_tape=market_tape)

    # Update cache with this scan's snapshot
    cache_snapshot = result["cache_snapshot"]
    save_cache(cache_snapshot)
    updated_tape = _update_market_tape(market_tape, cache_snapshot)
    save_market_tape(updated_tape)

    # Remove cache_snapshot from output (internal detail)
    output = {k: v for k, v in result.items() if k != "cache_snapshot"}
    output["market_tape"] = {
        "file": str(MARKET_TAPE_FILE),
        "updated_at": updated_tape.get("updated_at"),
        "market_count": updated_tape.get("market_count", 0),
        "max_samples": updated_tape.get("max_samples", MARKET_TAPE_MAX_SAMPLES),
    }

    if save_output:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = SIGNALS_DIR / f"signals_{ts}.json"
        archive_path = archive_raw_scan(ts, markets, clob_quotes, output, cache_snapshot)
        if archive_path:
            output["raw_scan_archive"] = archive_path
        with open(out_path, "w") as f:
            json.dump(output, f, indent=2)
        # Also write latest symlink-style pointer
        latest_path = SIGNALS_DIR / "latest_signals.json"
        with open(latest_path, "w") as f:
            json.dump(output, f, indent=2)

    return output


def main():
    """CLI entry point — prints signals to stdout."""
    try:
        result = run_scan()
    except URLError as e:
        print(json.dumps({"error": f"Gamma API unreachable: {e}", "timestamp": datetime.now(timezone.utc).isoformat()}))
        sys.exit(1)
    except Exception as e:
        print(json.dumps({"error": str(e), "timestamp": datetime.now(timezone.utc).isoformat()}))
        sys.exit(1)

    # Print summary
    print(json.dumps({
        "status": "ok",
        "scanned": result["scanned"],
        "pulse": len(result["pulse_signals"]),
        "velocity": len(result["velocity_signals"]),
        "signals_file": str(SIGNALS_DIR / "latest_signals.json"),
        "timestamp": result["timestamp"],
    }, indent=2))


if __name__ == "__main__":
    main()
