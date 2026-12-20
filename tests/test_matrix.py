"""Comprehensive offline tests for btc-macro-shock-matrix."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from btc_macro_shock_matrix.evaluator import evaluate_matrix, load_matrix_config
from btc_macro_shock_matrix.layer1 import Layer1Filter
from btc_macro_shock_matrix.layer2 import Bar, ProxySeries, compute_btc_atr14_ratio, match_regime_signature
from btc_macro_shock_matrix.market_data import aggregate_1h_to_4h, parse_yahoo_chart
from btc_macro_shock_matrix.radar_client import build_hermes_handoff_bundle, fetch_radar_snapshot
from btc_macro_shock_matrix.session_calendar import is_tradfi_session_open, next_reopen_check_utc

ROOT = Path(__file__).resolve().parents[1]
CFG = load_matrix_config(ROOT / "config" / "btc_macro_shock_matrix_v1.json")
SCHEMA = json.loads((ROOT / "schemas" / "runtime_event_v1.schema.json").read_text(encoding="utf-8"))
VALIDATOR = Draft202012Validator(SCHEMA)

# A known weekday when CME Globex is open (Wed 16 Dec 2026 14:00 UTC = 09:00 EST / 22:00 SGT)
WED_OPEN = datetime(2026, 12, 16, 14, 0, tzinfo=timezone.utc)
# A known weekend in EST winter (Sat 19 Dec 2026 12:00 UTC = 07:00 EST / 20:00 SGT)
SAT_CLOSED = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def _bars(now: datetime, count: int, base: float, last_move_pct: float = 0.0, step_noise: float = 0.0005,
          last_range_mult: float = 1.0) -> list[Bar]:
    """Generate deterministic 1h bars with tiny alternating noise so z-scores are clean."""
    bars = []
    p = base
    for i in range(count):
        ts = now - timedelta(hours=(count - 1 - i))
        if i == count - 1:
            p_end = p * (1 + last_move_pct / 100.0)
            span = max(abs(p_end - p), base * 0.002 * last_range_mult)
            bars.append(Bar(ts, p, max(p, p_end) + span * 0.5, min(p, p_end) - span * 0.5, p_end))
        else:
            # Multi-period pattern so both 1h and 4h rolling windows have realistic variance.
            pattern = (1.0, 0.4, -0.8, 0.3, -1.1, 0.7, -0.2, 0.9, -0.6)
            delta = step_noise * pattern[i % len(pattern)]
            p_end = p * (1 + delta)
            span = base * 0.002
            bars.append(Bar(ts, p, max(p, p_end) + span * 0.5, min(p, p_end) - span * 0.5, p_end))
            p = p_end
    return bars


def _proxy_set(now: datetime, moves: dict[str, float] | None = None, vix_base: float = 14.0,
               include: tuple[str, ...] = ("DXY", "NQ", "VIX", "USDJPY", "US10Y")) -> dict[str, ProxySeries]:
    moves = moves or {}
    bases = {"DXY": 104.0, "NQ": 20000.0, "VIX": vix_base, "USDJPY": 150.0, "US10Y": 42.5, "WTI": 70.0, "GOLD": 2650.0}
    out = {}
    for pid in include:
        mv = moves.get(pid, 0.0)
        # ^TNX uses 10x percent points; convert bps move to pct of 42.5 roughly when crafting test bars
        if pid == "US10Y":
            bars = _bars(now, 40, bases[pid], last_move_pct=0.0, step_noise=0.0002)
            # Adjust last close exactly by bps / 10 (10 bps = +1.0 on 42.5 ^TNX scale -> wait: 0.10% * 10 = 1.0)
            # Check _us10y_bps_change: (curr - prev) * 10.0 => for +15 bps, delta = +1.5
            last = bars[-1]
            prev_c = bars[-2].close
            new_c = prev_c + (mv / 10.0)
            bars[-1] = Bar(last.ts_utc, prev_c, max(prev_c, new_c), min(prev_c, new_c), new_c)
        else:
            bars = _bars(now, 40, bases[pid], last_move_pct=mv, step_noise=0.0005)
        out[pid] = ProxySeries(pid, pid, bars_1h=bars, last_bar_ts_utc=bars[-1].ts_utc)
    return out


def _news(title: str, source_name: str = "Reuters", pub_dt: datetime = WED_OPEN, tier: str = "T2") -> dict:
    return {
        "item_id": "sha256:" + "a" * 64,
        "title": title,
        "publisher": source_name,
        "source": {"source_id": source_name.lower().replace(" ", "_"), "name": source_name, "tier": tier},
        "original_url": "https://example.test/news",
        "published_at_utc": pub_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "first_seen_at_utc": pub_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def test_session_calendar_est_and_edt_boundaries():
    cal = CFG["session_calendar"]
    # EST winter (Dec): Fri 21:59 UTC = 16:59 EST (open), Fri 22:00 UTC = 17:00 EST (closed)
    assert is_tradfi_session_open(datetime(2026, 12, 18, 21, 59, tzinfo=timezone.utc), cal) is True
    assert is_tradfi_session_open(datetime(2026, 12, 18, 22, 0, tzinfo=timezone.utc), cal) is False
    # Sunday reopen in EST: 22:59 UTC closed, 23:00 UTC open
    assert is_tradfi_session_open(datetime(2026, 12, 20, 22, 59, tzinfo=timezone.utc), cal) is False
    assert is_tradfi_session_open(datetime(2026, 12, 20, 23, 0, tzinfo=timezone.utc), cal) is True
    # Daily maintenance break Mon-Thu in EST: 22:00–23:00 UTC closed
    assert is_tradfi_session_open(datetime(2026, 12, 16, 22, 30, tzinfo=timezone.utc), cal) is False
    # EDT summer (Jul): Fri 20:59 UTC open, Fri 21:00 UTC closed; Sun 21:59 UTC closed, Sun 22:00 UTC open
    assert is_tradfi_session_open(datetime(2026, 7, 17, 20, 59, tzinfo=timezone.utc), cal) is True
    assert is_tradfi_session_open(datetime(2026, 7, 17, 21, 0, tzinfo=timezone.utc), cal) is False
    assert is_tradfi_session_open(datetime(2026, 7, 19, 21, 59, tzinfo=timezone.utc), cal) is False
    assert is_tradfi_session_open(datetime(2026, 7, 19, 22, 0, tzinfo=timezone.utc), cal) is True
    # Reopen check is +30m after Sunday 18:00 ET
    rc = next_reopen_check_utc(SAT_CLOSED, cal, delay_minutes=30)
    assert rc == datetime(2026, 12, 20, 23, 30, tzinfo=timezone.utc)


def test_layer1_actor_verb_pairing_exclusions_and_override():
    l1 = Layer1Filter(CFG["layer1_keyword_filter"])
    # Bare noun gets 0 points
    assert l1.classify_item(_news("Fed policy outlook for next year"), WED_OPEN).tier == "NONE"
    # Actor + shock verb matches Tier 1 (+35)
    m = l1.classify_item(_news("BOJ launches emergency yen intervention as carry trade unwind accelerates"), WED_OPEN)
    assert m.tier == "TIER_1" and m.bucket == "fx_central_bank" and m.score == 35
    # Commentary word drops even a Tier 1 headline
    assert l1.classify_item(_news("Analyst says Iran retaliation could trigger missile strike"), WED_OPEN).tier == "EXCLUDED"
    # Decision-maker override rescues it
    ov = l1.classify_item(_news("Fed Chair Powell warns emergency lending may be deployed"), WED_OPEN)
    assert ov.tier == "TIER_1" and ov.override_applied is True
    # Tier 2 is strictly window-gated (-15m to +90m)
    cat = _news("CPI comes in hotter than expected", pub_dt=WED_OPEN)
    assert l1.classify_item(cat, WED_OPEN, scheduled_events_utc=[WED_OPEN - timedelta(minutes=30)]).tier == "TIER_2"
    assert l1.classify_item(cat, WED_OPEN, scheduled_events_utc=[WED_OPEN - timedelta(minutes=120)]).tier == "EXCLUDED"
    assert l1.classify_item(cat, WED_OPEN, scheduled_events_utc=None).tier == "EXCLUDED"
    # Tier 3 is digest-only (0 points)
    assert l1.classify_item(_news("Global M2 and reverse repo liquidity drift higher"), WED_OPEN).tier == "TIER_3_DIGEST"


def test_fail_closed_when_fewer_than_3_core_proxies_live():
    proxies = _proxy_set(WED_OPEN, include=("DXY", "NQ"))
    ev = evaluate_matrix(CFG, [_news("BOJ launches emergency yen intervention")], proxies, now_utc=WED_OPEN)
    VALIDATOR.validate(ev)
    assert ev["alert_state"] == "DEGRADED_DATA_UNAVAILABLE"
    assert ev["data_status"] == "DEGRADED_DATA_UNAVAILABLE"
    assert set(ev["missing_proxies"]) == {"VIX", "USDJPY", "US10Y"}
    # Freshness table covers all 5 core + 2 tiebreakers + BTC-USD = 8 rows.
    ps = {r["id"]: r for r in ev["proxy_eval"]["proxy_status"]}
    assert len(ps) == 8
    assert ps["DXY"]["status"] == "FRESH" and ps["DXY"]["age_minutes"] == 0.0
    assert ps["DXY"]["last_bar_sgt"].endswith("+08:00")
    assert ps["VIX"]["status"] == "MISSING" and ps["VIX"]["reason"] == "missing"
    assert ps["BTC-USD"]["status"] == "MISSING" and ps["BTC-USD"]["reason"] == "no_bars"


def test_green_noise_auto_drop_on_loud_headline_without_tape_move():
    proxies = _proxy_set(WED_OPEN)  # all calm
    ev = evaluate_matrix(CFG, [_news("US announces emergency tariff and sanctions imposed")], proxies, now_utc=WED_OPEN)
    VALIDATOR.validate(ev)
    assert ev["headline_eval"]["score"] == 35
    assert ev["proxy_eval"]["breached_core"] == []
    assert ev["alert_state"] == "GREEN_NOISE"


def test_confirmed_red_systemic_panic_and_bond_yield_trap():
    proxies = _proxy_set(
        WED_OPEN,
        moves={"DXY": 0.9, "US10Y": -15.0, "NQ": -2.0, "VIX": 18.0, "USDJPY": -1.4},
        vix_base=24.0,
    )
    ev = evaluate_matrix(
        CFG,
        [_news("BOJ launches yen intervention amid carry trade unwind", "Reuters")],
        proxies,
        now_utc=WED_OPEN,
    )
    VALIDATOR.validate(ev)
    assert ev["regime_match"]["signature"] == "SYSTEMIC_PANIC_WAR_SHOCK"
    assert ev["regime_match"]["bias"] == "RISK_OFF"
    assert ev["proxy_eval"]["score"] <= 40  # core proxy cap enforced
    assert ev["composite_score"] == 35 + 40 + 15  # 90
    assert ev["alert_state"] == "RED_CONFIRMED_RISK_OFF"


def test_confirmed_teal_dovish_pivot():
    proxies = _proxy_set(
        WED_OPEN,
        moves={"DXY": -0.8, "US10Y": -12.0, "NQ": 1.9, "VIX": -14.0},
        vix_base=14.0,
    )
    ev = evaluate_matrix(
        CFG,
        [_news("Core PCE cools sharply below consensus", "Bloomberg")],
        proxies,
        now_utc=WED_OPEN,
        scheduled_events_utc=[WED_OPEN - timedelta(minutes=20)],
    )
    VALIDATOR.validate(ev)
    assert ev["headline_eval"]["score"] == 25
    assert ev["regime_match"]["signature"] == "DOVISH_LIQUIDITY_PIVOT"
    assert ev["alert_state"] == "TEAL_CONFIRMED_RISK_ON"


def test_amber_watch_silent_tape_and_fiscal_hybrid():
    # Silent tape: 0 headline score, 2 proxies moving
    proxies = _proxy_set(WED_OPEN, moves={"DXY": 0.9, "NQ": -1.8})
    ev = evaluate_matrix(CFG, [], proxies, now_utc=WED_OPEN)
    VALIDATOR.validate(ev)
    assert ev["alert_state"] == "AMBER_WATCH"
    # Fiscal credibility stress hybrid signature -> AMBER_WATCH even with Tier 1 headline
    proxies2 = _proxy_set(WED_OPEN, moves={"DXY": -0.8, "US10Y": 15.0, "NQ": -1.8, "VIX": 14.0, "USDJPY": -1.2})
    ev2 = evaluate_matrix(CFG, [_news("Fitch announces sovereign downgrade of US credit")], proxies2, now_utc=WED_OPEN)
    VALIDATOR.validate(ev2)
    assert ev2["regime_match"]["signature"] == "FISCAL_CREDIBILITY_STRESS"
    assert ev2["alert_state"] == "AMBER_WATCH"


def test_weekend_fallback_provisional_shock():
    news = [
        _news("US confirms missile strike and retaliation", "Reuters", pub_dt=SAT_CLOSED),
        _news("Iran announces strait closed after missile strike", "Associated Press", pub_dt=SAT_CLOSED),
    ]
    # Build BTC 1h bars where last candle range is >2x ATR14
    btc_1h = _bars(SAT_CLOSED, 30, 80000.0, last_move_pct=3.5, last_range_mult=5.0)
    assert compute_btc_atr14_ratio(btc_1h) >= 2.0
    ev = evaluate_matrix(CFG, news, {}, now_utc=SAT_CLOSED, btc_bars_1h=btc_1h)
    VALIDATOR.validate(ev)
    assert ev["tradfi_session_open"] is False
    assert ev["alert_state"] == "PROVISIONAL_WEEKEND_SHOCK"
    assert ev["reopen_verification_required"] is True
    assert ev["reopen_check_utc"] == "2026-12-20T23:30:00Z"
    assert ev["reopen_check_sgt"] == "2026-12-21T07:30:00+08:00"


def test_radar_client_and_yahoo_helpers():
    class Resp:
        def __init__(self, status, data):
            self.status_code = status
            self._data = data
        def json(self):
            return self._data

    def fake_get(url, timeout=15.0):
        if url.endswith("collector_status.json"):
            return Resp(200, {"schema_version": "1.0", "overall_status": "HEALTHY", "stale_warning": False, "healthy_sources_count": 20, "enabled_sources_count": 21})
        if url.endswith("source_health.json"):
            return Resp(200, {"schema_version": "1.0", "sources": []})
        if url.endswith("latest_news.json"):
            return Resp(200, {"schema_version": "1.0", "items": [_news("Bitcoin updates", "CoinDesk")]})
        return Resp(404, {})

    snap = fetch_radar_snapshot("https://example.test/data/", http_get=fake_get)
    assert snap.ok and len(snap.latest_news) == 1
    ev = evaluate_matrix(CFG, snap.latest_news, _proxy_set(WED_OPEN), now_utc=WED_OPEN, radar_status=snap.summary_for_event())
    bundle = build_hermes_handoff_bundle(snap, ev)
    assert bundle["bundle_type"] == "hermes_openbot_macro_news_handoff"
    assert bundle["news_summary"]["latest_items_total"] == 1

    # Yahoo chart parser skips nulls cleanly + 1h->4h aggregation
    bars = parse_yahoo_chart({"chart": {"result": [{"timestamp": [0, 3600, 7200, 10800, 14400], "indicators": {"quote": [{"open": [1, None, 2, 3, 4], "high": [2, None, 5, 4, 6], "low": [1, None, 2, 2, 3], "close": [2, None, 3, 4, 5]}]}}]}})
    assert len(bars) == 4
    assert len(aggregate_1h_to_4h(bars)) == 2
