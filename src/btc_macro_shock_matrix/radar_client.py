"""Read-only client for BTC News Radar's four published JSON endpoints (for Hermes/OpenBot)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import requests

DEFAULT_RADAR_BASE_URL = "https://aikeluargalee-tech.github.io/btc-news-radar/data/"
EXPECTED_SCHEMA_VERSION = "1.0"


@dataclass
class RadarSnapshot:
    ok: bool
    base_url: str
    latest_news: list[dict]
    news_archive: list[dict]
    collector_status: dict | None
    source_health: dict | None
    errors: list[str]

    def summary_for_event(self) -> dict:
        st = self.collector_status or {}
        sh = self.source_health or {}
        sources = sh.get("sources") if isinstance(sh.get("sources"), list) else []
        failed_ids = [s["source_id"] for s in sources if isinstance(s, dict) and s.get("enabled") and s.get("status") not in ("HEALTHY", "UNCHANGED_304")]
        return {
            "ok": self.ok,
            "base_url": self.base_url,
            "overall_status": st.get("overall_status"),
            "last_successful_cycle_at_utc": st.get("last_successful_cycle_at_utc"),
            "stale_warning": st.get("stale_warning"),
            "healthy_sources_count": st.get("healthy_sources_count"),
            "enabled_sources_count": st.get("enabled_sources_count"),
            "failed_source_ids": failed_ids,
            "errors": self.errors,
        }


def _default_get(url: str, timeout: float = 15.0):
    return requests.get(
        url,
        timeout=timeout,
        headers={"User-Agent": "BTCMacroShockMatrix/1.0 (read-only radar consumer)"},
    )


def fetch_radar_snapshot(
    base_url: str = DEFAULT_RADAR_BASE_URL,
    include_archive: bool = False,
    http_get: Callable = _default_get,
) -> RadarSnapshot:
    base = base_url if base_url.endswith("/") else base_url + "/"
    files = ["collector_status.json", "source_health.json", "latest_news.json"]
    if include_archive:
        files.append("news_archive.json")

    docs: dict[str, dict] = {}
    errors: list[str] = []
    for fname in files:
        try:
            resp = http_get(base + fname, timeout=15.0)
            if resp.status_code != 200:
                errors.append(f"{fname}: HTTP {resp.status_code}")
                continue
            data = resp.json()
            if not isinstance(data, dict) or data.get("schema_version") != EXPECTED_SCHEMA_VERSION:
                errors.append(f"{fname}: unsupported or missing schema_version")
                continue
            docs[fname] = data
        except Exception as exc:
            errors.append(f"{fname}: {type(exc).__name__}: {exc}")

    latest = docs.get("latest_news.json", {}).get("items")
    archive = docs.get("news_archive.json", {}).get("items")
    return RadarSnapshot(
        ok=len(errors) == 0 and "latest_news.json" in docs,
        base_url=base,
        latest_news=latest if isinstance(latest, list) else [],
        news_archive=archive if isinstance(archive, list) else [],
        collector_status=docs.get("collector_status.json"),
        source_health=docs.get("source_health.json"),
        errors=errors,
    )


def build_hermes_handoff_bundle(snapshot: RadarSnapshot, event_packet: dict) -> dict:
    """Assemble a single read-only JSON bundle for Hermes / OpenBot consumption.

    Preserves full source provenance and separates commentary-like items without deleting them.
    """
    non_commentary = [i for i in snapshot.latest_news if not i.get("is_commentary_like")]
    commentary_count = len(snapshot.latest_news) - len(non_commentary)
    return {
        "schema_version": "1.0.0",
        "bundle_type": "hermes_openbot_macro_news_handoff",
        "generated_at_utc": event_packet["timestamp_utc"],
        "generated_at_sgt": event_packet["timestamp_sgt"],
        "radar_status": snapshot.summary_for_event(),
        "macro_shock_event": event_packet,
        "news_summary": {
            "latest_items_total": len(snapshot.latest_news),
            "commentary_like_count": commentary_count,
            "non_commentary_sample": [
                {
                    "item_id": it.get("item_id"),
                    "title": it.get("title"),
                    "publisher": it.get("publisher"),
                    "source_tier": (it.get("source") or {}).get("tier"),
                    "source_id": (it.get("source") or {}).get("source_id"),
                    "published_at_utc": it.get("published_at_utc"),
                    "first_seen_at_utc": it.get("first_seen_at_utc"),
                    "url": it.get("original_url") or it.get("canonical_url"),
                    "category_candidates": it.get("category_candidates", []),
                    "verification_status": it.get("verification_status"),
                }
                for it in non_commentary[:25]
            ],
        },
        "notes": [
            "Read-only intelligence handoff; no automated trading execution.",
            "Category candidates and commentary flags are rule-based heuristics, not verified truth.",
            "Syndicated copies are not independent confirmation; verify against T1 official sources.",
        ],
    }
