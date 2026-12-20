"""Layer 2: cross-asset proxy evaluation (30d rolling z-score + static fallback),
VIX circuit-breaker, 4 regime signatures (handling bond yield trap), and BTC ATR14 ratio."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class Bar:
    ts_utc: datetime
    open: float
    high: float
    low: float
    close: float


@dataclass
class ProxySeries:
    proxy_id: str
    symbol: str
    bars_1h: list[Bar] = field(default_factory=list)
    last_bar_ts_utc: datetime | None = None
    error: str | None = None


def _pct_change(prev: float, curr: float) -> float | None:
    if prev == 0:
        return None
    return (curr - prev) / prev * 100.0


def _us10y_bps_change(prev: float, curr: float) -> float:
    # Yahoo ^TNX is quoted in percent points * 10 (e.g. 42.5 = 4.25%),
    # OR already in percent points (4.25 = 4.25%). Handle ^TNX cleanly:
    # values > 15 are Yahoo's 10x yield convention; otherwise standard percent yield.
    if prev > 15.0 or curr > 15.0:
        return (curr - prev) * 10.0
    return (curr - prev) * 100.0


def _move_value(proxy_id: str, unit: str, prev: float, curr: float) -> float | None:
    if unit == "bps" or proxy_id == "US10Y":
        return _us10y_bps_change(prev, curr)
    return _pct_change(prev, curr)


def _window_moves(bars: list[Bar], step: int, proxy_id: str, unit: str) -> list[float]:
    moves: list[float] = []
    if len(bars) <= step:
        return moves
    for i in range(step, len(bars)):
        mv = _move_value(proxy_id, unit, bars[i - step].close, bars[i].close)
        if mv is not None and math.isfinite(mv):
            moves.append(mv)
    return moves


def _zscore(values: list[float]) -> tuple[float | None, float | None]:
    """Return (latest_value, zscore) using all prior values as the baseline distribution."""
    if not values:
        return None, None
    latest = values[-1]
    baseline = values[:-1]
    if len(baseline) < 24:  # cold-start: need >=24 historical samples for a meaningful z-score
        return latest, None
    mean = sum(baseline) / len(baseline)
    var = sum((x - mean) ** 2 for x in baseline) / len(baseline)
    std = math.sqrt(var)
    if std <= 1e-6:
        return latest, None
    return latest, (latest - mean) / std


def evaluate_proxy(series: ProxySeries, spec: dict, cfg: dict, now_utc: datetime, max_stale_min: int) -> dict:
    """Evaluate a single proxy across 1h and 4h windows. Never fabricates missing/stale data."""
    if series.error or not series.bars_1h or series.last_bar_ts_utc is None:
        return {"id": spec["id"], "live": False, "reason": series.error or "no_bars", "breached": False}
    age_min = (now_utc - series.last_bar_ts_utc.astimezone(timezone.utc)).total_seconds() / 60.0
    if age_min > max_stale_min:
        return {"id": spec["id"], "live": False, "reason": f"stale_{int(age_min)}m", "breached": False}

    bars = sorted(series.bars_1h, key=lambda b: b.ts_utc)
    z_min = float(cfg["zscore_trigger_min"])
    unit = spec["static_move_unit"]
    static_th = float(spec["static_threshold"])

    best_breach: dict | None = None
    for win_name, step in (("1h", 1), ("4h", 4)):
        if win_name not in cfg["evaluation_windows"]:
            continue
        moves = _window_moves(bars, step, spec["id"], unit)
        latest, z = _zscore(moves)
        if latest is None:
            continue
        direction = "UP" if latest > 0 else "DOWN" if latest < 0 else "FLAT"
        breached = False
        trigger_mode = None
        if z is not None:
            if abs(z) >= z_min:
                breached = True
                trigger_mode = "ZSCORE"
        else:
            if abs(latest) >= static_th:
                breached = True
                trigger_mode = "STATIC_FALLBACK"

        if breached:
            strength = abs(z) if z is not None else abs(latest) / max(static_th, 1e-9)
            cand = {
                "id": spec["id"],
                "window": win_name,
                "direction": direction,
                "zscore": round(z, 2) if z is not None else None,
                "move_value": round(latest, 3),
                "unit": unit,
                "trigger_mode": trigger_mode,
                "_strength": strength,
            }
            if best_breach is None or cand["_strength"] > best_breach["_strength"]:
                best_breach = cand

    if best_breach:
        best_breach.pop("_strength", None)
        return {"id": spec["id"], "live": True, "breached": True, "level": bars[-1].close, "detail": best_breach}
    return {"id": spec["id"], "live": True, "breached": False, "level": bars[-1].close}


def compute_vix_regime(vix_level: float | None, vix_breach: dict | None, cb_cfg: dict) -> tuple[str, bool]:
    if vix_level is None:
        return "UNKNOWN", False
    if vix_level >= float(cb_cfg["stress_min"]):
        regime = "STRESS"
    elif vix_level >= float(cb_cfg["calm_max"]):
        regime = "CHOP"
    else:
        regime = "CALM"
    intraday_spike = (
        vix_breach is not None
        and vix_breach.get("direction") == "UP"
        and abs(float(vix_breach.get("move_value") or 0.0)) >= float(cb_cfg["intraday_spike_pct_min"])
    )
    active = (regime == "STRESS") or intraday_spike
    return regime, active


def match_regime_signature(breached_core: list[dict], signatures: list[dict]) -> dict | None:
    """Match breached core proxies against the 4 coherent Regime Signatures (handles bond yield trap)."""
    dirs = {b["id"]: b["direction"] for b in breached_core}
    best: tuple[int, dict] | None = None
    for sig in signatures:
        expected = sig["expected_directions"]
        matches = sum(1 for pid, exp_dir in expected.items() if dirs.get(pid) == exp_dir)
        if matches >= int(sig["required_min_matches"]):
            if best is None or matches > best[0]:
                best = (matches, {**sig, "match_count": matches})
    return best[1] if best else None


def compute_btc_atr14_ratio(bars: list[Bar]) -> float | None:
    """Return latest candle range / rolling 14-period ATR (prior 14 bars). None if insufficient data."""
    if not bars or len(bars) < 15:
        return None
    s = sorted(bars, key=lambda b: b.ts_utc)
    trs: list[float] = []
    for i in range(1, len(s)):
        prev_c = s[i - 1].close
        b = s[i]
        tr = max(b.high - b.low, abs(b.high - prev_c), abs(b.low - prev_c))
        trs.append(tr)
    if len(trs) < 15:
        return None
    atr14 = sum(trs[-15:-1]) / 14.0
    if atr14 <= 1e-12:
        return None
    latest_range = s[-1].high - s[-1].low
    return round(latest_range / atr14, 2)


def evaluate_layer2(
    proxies: dict[str, ProxySeries],
    btc_bars_1h: list[Bar] | None,
    btc_bars_4h: list[Bar] | None,
    cfg: dict,
    data_policy: dict,
    now_utc: datetime,
) -> dict:
    max_stale = int(data_policy["max_feed_staleness_minutes"])
    breached_core: list[dict] = []
    breached_tiebreakers: list[dict] = []
    missing_core: list[str] = []
    live_core = 0
    vix_level: float | None = None
    vix_breach: dict | None = None
    core_points = 0
    tie_points = 0

    for spec in cfg["core_proxies"]:
        pid = spec["id"]
        series = proxies.get(pid) or ProxySeries(pid, spec["symbol_yahoo"], error="missing")
        res = evaluate_proxy(series, spec, cfg, now_utc, max_stale)
        if not res["live"]:
            missing_core.append(pid)
            continue
        live_core += 1
        if pid == "VIX":
            vix_level = round(float(res["level"]), 2)
        if res["breached"]:
            breached_core.append(res["detail"])
            core_points += int(spec["points_on_breach"])
            if pid == "VIX":
                vix_breach = res["detail"]

    for spec in cfg["tiebreaker_proxies"]:
        pid = spec["id"]
        series = proxies.get(pid) or ProxySeries(pid, spec["symbol_yahoo"], error="missing")
        res = evaluate_proxy(series, spec, cfg, now_utc, max_stale)
        if res["live"] and res["breached"]:
            breached_tiebreakers.append(res["detail"])
            tie_points += int(spec["points_on_breach"])

    vix_regime, vix_cb_active = compute_vix_regime(vix_level, vix_breach, cfg["vix_circuit_breaker"])
    sig = match_regime_signature(breached_core, cfg["regime_signatures"])

    # BTC 1H/4H candle range / ATR14 (use whichever timeframe shows the larger expansion).
    r1 = compute_btc_atr14_ratio(btc_bars_1h or [])
    r4 = compute_btc_atr14_ratio(btc_bars_4h or [])
    ratios = [r for r in (r1, r4) if r is not None]
    btc_ratio = max(ratios) if ratios else None

    return {
        "live_core_count": live_core,
        "missing_core": missing_core,
        "breached_core": breached_core,
        "breached_tiebreakers": breached_tiebreakers,
        "vix_level": vix_level,
        "vix_regime": vix_regime,
        "vix_cb_active": vix_cb_active,
        "signature": sig,
        "core_points_raw": core_points,
        "tiebreaker_points_raw": tie_points,
        "btc_candle_range_atr14_ratio": btc_ratio,
    }
