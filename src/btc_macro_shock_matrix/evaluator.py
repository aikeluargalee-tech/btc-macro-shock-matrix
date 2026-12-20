"""Layer 3: deterministic 0–100 scoring rubric and top-to-bottom hard-gate evaluator."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from btc_macro_shock_matrix.layer1 import Layer1Filter
from btc_macro_shock_matrix.layer2 import Bar, ProxySeries, evaluate_layer2
from btc_macro_shock_matrix.session_calendar import (
    is_tradfi_session_open,
    iso_sgt,
    iso_utc,
    next_reopen_check_utc,
)


def load_matrix_config(path: str | Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("schema_version", "data_integrity_policy", "session_calendar",
                "layer1_keyword_filter", "layer2_cross_asset_matrix", "layer3_decision_gate"):
        if key not in data:
            raise ValueError(f"Matrix config missing required section: {key}")
    return data


def evaluate_matrix(
    config: dict,
    news_items: list[dict],
    proxies: dict[str, ProxySeries],
    now_utc: datetime | None = None,
    btc_bars_1h: list[Bar] | None = None,
    btc_bars_4h: list[Bar] | None = None,
    scheduled_events_utc: list[datetime] | None = None,
    radar_status: dict | None = None,
) -> dict:
    """Run the 3-layer funnel and emit the flat runtime JSON event packet."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    policy = config["data_integrity_policy"]
    cal = config["session_calendar"]
    caps = config["layer3_decision_gate"]["scoring_caps"]

    tradfi_open = is_tradfi_session_open(now, cal)
    l1 = Layer1Filter(config["layer1_keyword_filter"]).evaluate_batch(
        news_items, now, scheduled_events_utc=scheduled_events_utc,
    )
    l2 = evaluate_layer2(
        proxies, btc_bars_1h, btc_bars_4h,
        config["layer2_cross_asset_matrix"], policy, now,
    )

    h_score = min(int(caps["headline_max"]), l1.best_match.score if l1.best_match else 0)
    core_score = min(int(caps["core_proxy_max"]), l2["core_points_raw"])
    tie_score = min(int(caps["tiebreaker_max"]), l2["tiebreaker_points_raw"])
    c_score = core_score + tie_score
    coherence = int(caps["coherence_bonus"]) if l2["signature"] is not None else 0
    vix_bonus = int(caps["vix_stress_bonus"]) if l2["vix_cb_active"] else 0
    r_score = coherence + vix_bonus
    composite = min(100, h_score + c_score + r_score)

    sig = l2["signature"]
    sig_id = sig["id"] if sig else None
    sig_bias = sig["bias"] if sig else "NONE"
    core_breaches = len(l2["breached_core"])
    min_live = int(policy["min_live_core_proxies_weekday"])

    # Hard-gate evaluation order (run strictly top to bottom).
    reopen_req = False
    reopen_utc_s = None
    reopen_sgt_s = None

    if tradfi_open and l2["live_core_count"] < min_live:
        data_status = "DEGRADED_DATA_UNAVAILABLE"
        alert_state = "DEGRADED_DATA_UNAVAILABLE"
        posture = "FAIL_CLOSED_NO_ACTION_DATA_UNAVAILABLE"
    elif not tradfi_open:
        data_status = "WEEKEND_FALLBACK"
        wire_count = len(l1.primary_wire_sources_tier1)
        btc_ratio = l2["btc_candle_range_atr14_ratio"]
        if wire_count >= 2 and btc_ratio is not None and btc_ratio >= 2.0:
            alert_state = "PROVISIONAL_WEEKEND_SHOCK"
            posture = "FLAG_PROVISIONAL_UNTIL_SUNDAY_CME_OPEN"
            reopen_req = True
            rdt = next_reopen_check_utc(now, cal, delay_minutes=30)
            reopen_utc_s = iso_utc(rdt)
            reopen_sgt_s = iso_sgt(rdt)
        else:
            alert_state = "GREEN_NOISE"
            posture = config["default_posture"]
    else:
        data_status = "OK"
        if composite >= 60 and h_score >= 25 and core_breaches >= 2 and sig_bias == "RISK_OFF":
            alert_state = "RED_CONFIRMED_RISK_OFF"
            posture = sig["btc_posture"]
        elif composite >= 60 and h_score >= 25 and core_breaches >= 2 and sig_bias == "RISK_ON":
            alert_state = "TEAL_CONFIRMED_RISK_ON"
            posture = sig["btc_posture"]
        elif (
            (h_score > 0 and core_breaches == 1)
            or (h_score == 0 and core_breaches >= 2)
            or sig_id == "FISCAL_CREDIBILITY_STRESS"
        ):
            alert_state = "AMBER_WATCH"
            posture = sig["btc_posture"] if sig_id == "FISCAL_CREDIBILITY_STRESS" else "LOG_AND_MONITOR_NO_EXECUTION"
        else:
            alert_state = "GREEN_NOISE"
            posture = config["default_posture"]

    return {
        "event_id": f"evt_{now.strftime('%Y%m%d_%H%M%S')}_utc",
        "timestamp_utc": iso_utc(now),
        "timestamp_sgt": iso_sgt(now),
        "tradfi_session_open": tradfi_open,
        "data_status": data_status,
        "missing_proxies": l2["missing_core"],
        "headline_eval": l1.to_eval_dict(),
        "proxy_eval": {
            "breached_core": l2["breached_core"],
            "breached_tiebreakers": l2["breached_tiebreakers"],
            "vix_level": l2["vix_level"],
            "score": c_score,
            "live_core_count": l2["live_core_count"],
            "btc_candle_range_atr14_ratio": l2["btc_candle_range_atr14_ratio"],
            "proxy_status": l2["proxy_status"],
        },
        "regime_match": {
            "signature": sig_id,
            "bias": sig_bias,
            "coherence_bonus": r_score,
            "vix_regime": l2["vix_regime"],
        },
        "composite_score": composite,
        "alert_state": alert_state,
        "recommended_posture": posture,
        "reopen_verification_required": reopen_req,
        "reopen_check_utc": reopen_utc_s,
        "reopen_check_sgt": reopen_sgt_s,
        "radar_status": radar_status,
        "tier3_digest": l1.tier3_digest,
    }
