"""CLI: check-radar | evaluate"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from btc_macro_shock_matrix.evaluator import evaluate_matrix, load_matrix_config
from btc_macro_shock_matrix.market_data import fetch_all_proxies
from btc_macro_shock_matrix.radar_client import (
    DEFAULT_RADAR_BASE_URL,
    build_hermes_handoff_bundle,
    fetch_radar_snapshot,
)


def cmd_check_radar(args) -> int:
    snap = fetch_radar_snapshot(args.radar_url, include_archive=False)
    print(json.dumps(snap.summary_for_event(), indent=2))
    print(f"Latest items loaded: {len(snap.latest_news)}")
    return 0 if snap.ok else 1


def cmd_evaluate(args) -> int:
    cfg = load_matrix_config(args.config)
    snap = fetch_radar_snapshot(args.radar_url, include_archive=args.include_archive)
    items = snap.news_archive if (args.include_archive and snap.news_archive) else snap.latest_news
    proxies, btc_1h, btc_4h = fetch_all_proxies(cfg)

    now = datetime.now(timezone.utc)
    event = evaluate_matrix(
        cfg,
        news_items=items,
        proxies=proxies,
        now_utc=now,
        btc_bars_1h=btc_1h,
        btc_bars_4h=btc_4h,
        radar_status=snap.summary_for_event(),
    )
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    event_path = out_dir / "macro_shock_event.json"
    handoff_path = out_dir / "hermes_handoff_bundle.json"
    event_path.write_text(json.dumps(event, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    bundle = build_hermes_handoff_bundle(snap, event)
    handoff_path.write_text(json.dumps(bundle, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"Event ID:        {event['event_id']}")
    print(f"UTC / SGT:       {event['timestamp_utc']} / {event['timestamp_sgt']}")
    print(f"TradFi open:     {event['tradfi_session_open']}")
    print(f"Data status:     {event['data_status']} (live core: {event['proxy_eval']['live_core_count']}/5, missing: {event['missing_proxies']})")
    print(f"Headline eval:   tier={event['headline_eval']['tier_matched']} score={event['headline_eval']['score']} (excluded={event['headline_eval']['excluded_count']}, tier3={event['headline_eval']['tier3_digest_count']})")
    print(f"Proxy eval:      breached={len(event['proxy_eval']['breached_core'])} core, {len(event['proxy_eval']['breached_tiebreakers'])} tiebreaker | vix={event['proxy_eval']['vix_level']} ({event['regime_match']['vix_regime']}) | btc_atr_ratio={event['proxy_eval']['btc_candle_range_atr14_ratio']}")
    print(f"Composite score: {event['composite_score']} / 100")
    print(f"Alert state:     {event['alert_state']}")
    print(f"Posture:         {event['recommended_posture']}")
    print(f"Wrote:           {event_path}")
    print(f"Wrote:           {handoff_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="btc_macro_shock_matrix", description="3-layer BTC macro shock confirmation matrix")
    sub = p.add_subparsers(dest="cmd", required=True)

    cr = sub.add_parser("check-radar", help="verify connection to published BTC News Radar JSON")
    cr.add_argument("--radar-url", default=DEFAULT_RADAR_BASE_URL)
    cr.set_defaults(fn=cmd_check_radar)

    ev = sub.add_parser("evaluate", help="run one evaluation cycle and emit JSON event + Hermes handoff bundle")
    ev.add_argument("--config", default="config/btc_macro_shock_matrix_v1.json")
    ev.add_argument("--radar-url", default=DEFAULT_RADAR_BASE_URL)
    ev.add_argument("--out-dir", default="out")
    ev.add_argument("--include-archive", action="store_true")
    ev.set_defaults(fn=cmd_evaluate)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
