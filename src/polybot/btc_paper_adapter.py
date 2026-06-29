#!/usr/bin/env python3
"""
BTC 15-Min Bot — Paper Trader Adapter
=======================================
Replaces the live CLOB execution layer with Paper Trader MCP.

The original BTC bot at ~/polymarket-btc-bot/ used live Polygon
transactions via py_clob_client. Since live CLOB order placement
is BLOCKED (Magic Auth P-256 key non-exportable), this adapter
routes all trading through the Paper Trader MCP.

How it works:
  1. Scanner finds BTC/crypto markets via Gamma API
  2. BTC strategy generates signals (momentum, sentiment, divergence)
  3. This adapter converts signals → paper trader trade commands
  4. Agent executes via mcp_polymarket_paper_buy / _sell

Usage:
  python btc_paper_adapter.py           # Single scan + trade
  python btc_paper_adapter.py --watch   # Continuous 15-min loop
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import (
    BANKROLL,
    BTC_LONGSHOT_MIN,
    BTC_LONGSHOT_MAX,
    ENTRY_SIZE,
    MAX_POSITIONS,
    BTC_SCAN_INTERVAL,
    BTC_MARKET_SEARCH_TERMS,
    SIGNALS_DIR,
    TRADE_LOG,
    GAMMA_MARKETS_URL,
)


def fetch_btc_markets() -> list[dict]:
    """Fetch all markets and filter for BTC/crypto related ones."""
    from urllib.request import urlopen, Request

    req = Request(
        GAMMA_MARKETS_URL,
        headers={"User-Agent": "BTCBot/2.0"},
    )
    with urlopen(req, timeout=20) as resp:
        all_markets = json.load(resp)

    btc_markets = []
    terms_lower = [t.lower() for t in BTC_MARKET_SEARCH_TERMS]

    for m in all_markets:
        question = m.get("question", "").lower()
        slug = m.get("slug", "").lower()
        combined = question + " " + slug

        if any(term in combined for term in terms_lower):
            # Parse outcomes/prices
            outcomes_raw = m.get("outcomes", "[]")
            prices_raw = m.get("outcome_prices", "[]")
            try:
                outcomes = json.loads(outcomes_raw) if isinstance(outcomes_raw, str) else outcomes_raw
            except (json.JSONDecodeError, TypeError):
                outcomes = []
            try:
                prices = json.loads(prices_raw) if isinstance(prices_raw, str) else prices_raw
                prices = [float(p) for p in prices]
            except (json.JSONDecodeError, TypeError):
                prices = []

            btc_markets.append({
                "slug": m.get("slug"),
                "question": m.get("question", "")[:160],
                "condition_id": m.get("condition_id"),
                "outcomes": outcomes,
                "prices": prices,
                "volume": float(m.get("volume", 0)),
                "liquidity": float(m.get("liquidity", 0)),
                "end_date": m.get("end_date", ""),
                "active": m.get("active", True),
                "closed": m.get("closed", False),
            })

    return btc_markets


def find_btc_longshots(markets: list[dict]) -> list[dict]:
    """
    Find BTC/crypto markets with longshot prices.

    Longshot strategy: buy cheap YES shares on high-volume crypto
    price target markets. These have asymmetric upside.
    """
    signals = []

    for m in markets:
        if m["closed"] or not m["active"]:
            continue
        if m["volume"] < 50 or m["liquidity"] < 50:
            continue

        for i, price in enumerate(m["prices"]):
            if BTC_LONGSHOT_MIN <= price <= BTC_LONGSHOT_MAX:
                outcome = m["outcomes"][i] if i < len(m["outcomes"]) else f"outcome_{i}"
                if outcome.lower() == "yes":
                    signals.append({
                        "slug": m["slug"],
                        "question": m["question"],
                        "condition_id": m["condition_id"],
                        "outcome": outcome,
                        "price": round(price, 4),
                        "volume": m["volume"],
                        "liquidity": m["liquidity"],
                        "end_date": m["end_date"],
                    })

    signals.sort(key=lambda x: x["volume"], reverse=True)
    return signals[:10]


def generate_btc_trades(balance: dict, signals: list[dict]) -> list[dict]:
    """
    Generate BTC-specific paper trades from signals.

    Args:
        balance: Paper account balance from MCP
        signals: BTC longshot signals from scanner

    Returns:
        List of trade command dicts
    """
    trades = []
    cash = Decimal(str(balance.get("cash", float(BANKROLL))))
    open_count = len(balance.get("data", []))

    for sig in signals:
        if open_count + len(trades) >= MAX_POSITIONS:
            break
        if cash < ENTRY_SIZE:
            break

        price = Decimal(str(sig["price"]))
        shares = float(ENTRY_SIZE / price) if price > 0 else 0
        if shares < 1:
            continue

        trades.append({
            "action": "buy",
            "market_slug": sig["slug"],
            "condition_id": sig["condition_id"],
            "outcome": sig["outcome"],
            "price": float(price),
            "shares": round(shares, 2),
            "amount_usd": float(ENTRY_SIZE),
            "signal_type": "btc_longshot",
            "reason": f"BTC longshot @ {float(price):.4f}, vol={sig['volume']:.0f}, liq={sig['liquidity']:.0f}",
            "question": sig["question"],
        })
        cash -= ENTRY_SIZE

    return trades


def get_balance() -> dict:
    """Load paper balance from latest snapshot."""
    balance_file = SIGNALS_DIR / "paper_balance.json"
    if balance_file.exists():
        with open(balance_file) as f:
            return json.load(f)
    bankroll = float(BANKROLL)
    return {"cash": bankroll, "starting_balance": bankroll, "positions_value": 0.0, "data": []}


def run_btc_cycle() -> dict:
    """Execute one BTC scan + trade generation cycle."""
    print(f"[{datetime.now(timezone.utc).isoformat()}] BTC Bot: scanning...", file=sys.stderr)
    markets = fetch_btc_markets()
    print(f"[BTC] Found {len(markets)} BTC/crypto markets", file=sys.stderr)

    signals = find_btc_longshots(markets)
    print(f"[BTC] {len(signals)} longshot signals", file=sys.stderr)

    if signals:
        for s in signals[:5]:
            print(f"  {s['slug']}: {s['outcome']} @ {s['price']:.4f} vol={s['volume']:.0f}", file=sys.stderr)

    balance = get_balance()
    trades = generate_btc_trades(balance, signals)

    # Build execution plan
    from paper_executor import build_execution_plan, save_execution_plan

    plan = build_execution_plan(trades)
    if trades:
        save_execution_plan(plan)
        print(f"[BTC] Generated {len(trades)} BTC trades", file=sys.stderr)

    return {
        "btc_markets_found": len(markets),
        "longshot_signals": len(signals),
        "trades_generated": len(trades),
        "signals": signals[:5],
        "trades": trades,
        "plan": plan,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def main():
    parser = argparse.ArgumentParser(description="BTC 15-Min Bot — Paper Trader Adapter")
    parser.add_argument("--watch", action="store_true", help="Continuous 15-min loop")
    parser.add_argument("--interval", type=int, default=BTC_SCAN_INTERVAL, help="Scan interval in seconds")
    args = parser.parse_args()

    if args.watch:
        print(f"[BTC Bot] Starting watch mode — {args.interval}s interval", file=sys.stderr)
        while True:
            try:
                result = run_btc_cycle()
                print(json.dumps(result, indent=2))
            except Exception as e:
                print(json.dumps({"error": str(e), "timestamp": datetime.now(timezone.utc).isoformat()}), file=sys.stderr)
            time.sleep(args.interval)
    else:
        result = run_btc_cycle()
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
