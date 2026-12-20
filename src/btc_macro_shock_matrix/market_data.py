"""Free public market-data fetcher (Yahoo Finance chart API, no API key required).

Strict data integrity: never fills missing prices, never carries forward stale closes.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable
from urllib.parse import quote

import requests

from btc_macro_shock_matrix.layer2 import Bar, ProxySeries

YAHOO_CHART_BASE = "https://query1.finance.yahoo.com/v8/finance/chart"


def _default_get(url: str, timeout: float = 15.0):
    return requests.get(
        url,
        timeout=timeout,
        headers={
            "User-Agent": "BTCMacroShockMatrix/1.0 (personal read-only macro monitor)",
            "Accept": "application/json",
        },
    )


def parse_yahoo_chart(payload: dict) -> list[Bar]:
    """Parse Yahoo v8 chart JSON into sorted UTC Bar objects, skipping null OHLC entries."""
    chart = payload.get("chart") or {}
    results = chart.get("result") or []
    if not results:
        return []
    r0 = results[0]
    timestamps = r0.get("timestamp") or []
    quote_list = ((r0.get("indicators") or {}).get("quote") or [{}])
    q = quote_list[0] if quote_list else {}
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []

    bars: list[Bar] = []
    for i, ts in enumerate(timestamps):
        try:
            o, h, l, c = opens[i], highs[i], lows[i], closes[i]
        except IndexError:
            break
        if None in (ts, o, h, l, c):
            continue
        bars.append(Bar(
            ts_utc=datetime.fromtimestamp(int(ts), tz=timezone.utc),
            open=float(o), high=float(h), low=float(l), close=float(c),
        ))
    return sorted(bars, key=lambda b: b.ts_utc)


def fetch_yahoo_1h(symbol: str, proxy_id: str, http_get: Callable = _default_get, range_str: str = "1mo") -> ProxySeries:
    url = f"{YAHOO_CHART_BASE}/{quote(symbol, safe='')}?interval=1h&range={range_str}"
    try:
        resp = http_get(url, timeout=15.0)
        if resp.status_code != 200:
            return ProxySeries(proxy_id, symbol, error=f"HTTP_{resp.status_code}")
        bars = parse_yahoo_chart(resp.json())
        if not bars:
            return ProxySeries(proxy_id, symbol, error="empty_chart")
        return ProxySeries(proxy_id, symbol, bars_1h=bars, last_bar_ts_utc=bars[-1].ts_utc)
    except Exception as exc:
        return ProxySeries(proxy_id, symbol, error=f"{type(exc).__name__}")


def aggregate_1h_to_4h(bars_1h: list[Bar]) -> list[Bar]:
    """Group sorted 1h bars into aligned 4h UTC buckets (00, 04, 08, 12, 16, 20 UTC)."""
    if not bars_1h:
        return []
    buckets: dict[datetime, list[Bar]] = {}
    for b in sorted(bars_1h, key=lambda x: x.ts_utc):
        hour = (b.ts_utc.hour // 4) * 4
        key = b.ts_utc.replace(hour=hour, minute=0, second=0, microsecond=0)
        buckets.setdefault(key, []).append(b)
    out: list[Bar] = []
    for key in sorted(buckets):
        grp = buckets[key]
        out.append(Bar(
            ts_utc=key,
            open=grp[0].open,
            high=max(x.high for x in grp),
            low=min(x.low for x in grp),
            close=grp[-1].close,
        ))
    return out


def fetch_all_proxies(matrix_cfg: dict, http_get: Callable = _default_get) -> tuple[dict[str, ProxySeries], list[Bar], list[Bar]]:
    l2 = matrix_cfg["layer2_cross_asset_matrix"]
    proxies: dict[str, ProxySeries] = {}
    for spec in list(l2["core_proxies"]) + list(l2["tiebreaker_proxies"]):
        proxies[spec["id"]] = fetch_yahoo_1h(spec["symbol_yahoo"], spec["id"], http_get=http_get)
    btc = fetch_yahoo_1h("BTC-USD", "BTC", http_get=http_get)
    btc_1h = btc.bars_1h
    btc_4h = aggregate_1h_to_4h(btc_1h)
    return proxies, btc_1h, btc_4h
