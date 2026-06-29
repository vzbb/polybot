#!/usr/bin/env python3
"""
Polymarket Market Index — bypasses broken MCP/Gamma search.
Pulls all markets from Gamma API, indexes by question text, 
enables real keyword search that actually works.
"""
import json, sys, time
from urllib.request import urlopen, Request
from urllib.error import URLError

GAMMA_URL = "https://gamma-api.polymarket.com/markets?closed=false&limit=500&sort_by=volume"
HEADERS = {"Accept-Encoding": "gzip, deflate"}

def fetch_all():
    """Pull all active markets from Gamma."""
    markets = []
    offset = 0
    while True:
        url = f"{GAMMA_URL}&offset={offset}"
        req = Request(url, headers=HEADERS)
        try:
            with urlopen(req, timeout=15) as resp:
                batch = json.loads(resp.read().decode())
            if not batch:
                break
            markets.extend(batch)
            print(f"  offset={offset}: +{len(batch)} markets (total {len(markets)})", file=sys.stderr)
            if len(batch) < 500:
                break
            offset += 500
            time.sleep(0.3)
        except URLError as e:
            print(f"  Error at offset {offset}: {e}", file=sys.stderr)
            break
    return markets

def search(markets, query, limit=10):
    """Search markets by question text (not event description)."""
    q = query.lower()
    results = []
    for m in markets:
        question = m.get("question", "").lower()
        slug = m.get("slug", "").lower()
        if q in question or q in slug:
            results.append(m)
    # Sort by volume
    results.sort(key=lambda m: float(m.get("volume", 0)), reverse=True)
    return results[:limit]

if __name__ == "__main__":
    query = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else None
    
    if query:
        print(f"Searching for: {query}", file=sys.stderr)
    
    markets = fetch_all()
    print(f"\nTotal markets indexed: {len(markets)}", file=sys.stderr)
    
    if not query:
        # Just index — show top 10 by volume
        results = sorted(markets, key=lambda m: float(m.get("volume",0)), reverse=True)[:10]
    else:
        results = search(markets, query)
    
    print(f"\nResults:", file=sys.stderr)
    for m in results:
        print(json.dumps({
            "question": m["question"],
            "slug": m["slug"],
            "outcomes": m.get("outcomePrices", []),
            "volume": float(m.get("volume", 0)),
            "liquidity": float(m.get("liquidity", 0)),
            "end_date": m.get("endDateIso", m.get("endDate", "")),
        }))
