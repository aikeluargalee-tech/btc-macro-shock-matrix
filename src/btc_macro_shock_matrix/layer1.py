"""Layer 1: tiered keyword taxonomy with actor+shock pairing, window-gated Tier 2,
negative exclusions with decision-maker override, and primary-wire corroboration."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

_MAY_MONTH_GUARD = (
    r"(?<!\bin\s)(?<!\bof\s)(?<!\bfor\s)(?<!\bsince\s)(?<!\buntil\s)"
    r"(?<!\bfrom\s)(?<!\bby\s)(?<!\bduring\s)(?<![\w])may(?![\w])(?!\s+\d)"
)


def _rx(phrases: list[str]) -> re.Pattern | None:
    if not phrases:
        return None
    parts = []
    for raw in phrases:
        p = raw.strip()
        if not p:
            continue
        if p.lower() == "may":
            parts.append(_MAY_MONTH_GUARD)
        else:
            parts.append(r"(?<![\w])" + re.escape(p) + r"(?![\w])")
    if not parts:
        return None
    return re.compile("(?:" + "|".join(parts) + ")", re.IGNORECASE)


def _find_all(pat: re.Pattern | None, text: str) -> list[str]:
    if not pat or not text:
        return []
    seen: list[str] = []
    for m in pat.finditer(text):
        tok = m.group(0).lower()
        if tok not in seen:
            seen.append(tok)
    return seen


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


@dataclass
class HeadlineMatch:
    item_id: str | None
    title: str
    url: str | None
    source_label: str | None
    is_primary_wire: bool
    tier: str  # TIER_1 | TIER_2 | TIER_3_DIGEST | EXCLUDED | NONE
    bucket: str | None = None
    score: int = 0
    matched_actors: list[str] = field(default_factory=list)
    matched_terms: list[str] = field(default_factory=list)
    excluded_reason: str | None = None
    override_applied: bool = False


@dataclass
class Layer1Summary:
    best_match: HeadlineMatch | None
    tier1_matches: list[HeadlineMatch]
    tier2_matches: list[HeadlineMatch]
    tier3_digest: list[dict]
    excluded_count: int
    primary_wire_sources_tier1: list[str]

    def to_eval_dict(self) -> dict:
        if self.best_match is None:
            tier = "TIER_3_DIGEST" if self.tier3_digest else "NONE"
            return {
                "tier_matched": tier,
                "bucket": None,
                "source": None,
                "score": 0,
                "title": None,
                "url": None,
                "primary_wire_count": len(self.primary_wire_sources_tier1),
                "excluded_count": self.excluded_count,
                "tier3_digest_count": len(self.tier3_digest),
            }
        b = self.best_match
        return {
            "tier_matched": b.tier,
            "bucket": b.bucket,
            "source": b.source_label,
            "score": b.score,
            "title": b.title,
            "url": b.url,
            "primary_wire_count": len(self.primary_wire_sources_tier1),
            "excluded_count": self.excluded_count,
            "tier3_digest_count": len(self.tier3_digest),
        }


class Layer1Filter:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        ne = cfg["negative_exclusions"]
        self.drop_rx = _rx(ne["drop_terms"])
        self.override_rx = _rx(ne["decision_maker_override_whitelist"])
        self.primary_wires = [w.lower() for w in cfg["primary_wire_sources"]]

        t1 = cfg["tier1_circuit_breakers"]
        self.t1_points = int(t1["score_points"])
        self.t1_require_pair = bool(t1.get("require_actor_plus_shock_pair", True))
        self.t1_buckets = {
            name: (_rx(b["actors"]), _rx(b["shock_terms"]))
            for name, b in t1["buckets"].items()
        }

        t2 = cfg["tier2_scheduled_catalysts"]
        self.t2_points = int(t2["score_points"])
        self.t2_pre = int(t2["active_window_minutes"]["pre_event"])
        self.t2_post = int(t2["active_window_minutes"]["post_event"])
        self.t2_entity_rx = _rx(t2["calendar_entities"])
        self.t2_mod_rx = _rx(t2["required_surprise_modifiers"])

        t3 = cfg["tier3_slow_regime_drift"]
        self.t3_rx = _rx(t3["terms"])

    def _source_label(self, item: dict) -> str | None:
        pub = (item.get("publisher") or "").strip()
        src_obj = item.get("source")
        src_name = src_obj.get("name", "") if isinstance(src_obj, dict) else (src_obj or "")
        return (pub or src_name or "").strip() or None

    def _identify_primary_wire(self, item: dict) -> str | None:
        src_obj = item.get("source") if isinstance(item.get("source"), dict) else {}
        hay = " ".join([
            str(item.get("publisher") or ""),
            str(src_obj.get("name") or ""),
            str(src_obj.get("source_id") or ""),
        ]).lower()
        for wire in self.primary_wires:
            if wire in hay:
                return wire
        # Official T1 central bank / government feeds count as primary wires when matching their name.
        if src_obj.get("tier") == "T1" and src_obj.get("source_id"):
            return str(src_obj["source_id"]).lower()
        return None

    def _is_in_tier2_window(self, now_utc: datetime, scheduled_events_utc: list[datetime] | None) -> bool:
        if not scheduled_events_utc:
            return False
        for evt_dt in scheduled_events_utc:
            evt = evt_dt.astimezone(timezone.utc)
            if (evt - timedelta(minutes=self.t2_pre)) <= now_utc <= (evt + timedelta(minutes=self.t2_post)):
                return True
        return False

    def classify_item(
        self,
        item: dict,
        now_utc: datetime,
        scheduled_events_utc: list[datetime] | None = None,
    ) -> HeadlineMatch:
        title = (item.get("title") or "").strip()
        url = item.get("original_url") or item.get("canonical_url")
        source_label = self._source_label(item)
        primary_wire = self._identify_primary_wire(item)
        base = dict(
            item_id=item.get("item_id"),
            title=title,
            url=url,
            source_label=primary_wire or source_label,
            is_primary_wire=primary_wire is not None,
        )
        if not title:
            return HeadlineMatch(**base, tier="NONE")

        # Check negative exclusions first, with decision-maker override whitelist.
        dropped = _find_all(self.drop_rx, title)
        override = bool(self.override_rx and self.override_rx.search(title))
        excluded = bool(dropped) and not override

        # Tier 1: actor + shock verb pair.
        for bucket_name, (actor_rx, shock_rx) in self.t1_buckets.items():
            actors = _find_all(actor_rx, title)
            shocks = _find_all(shock_rx, title)
            if shocks and (actors or not self.t1_require_pair):
                if excluded:
                    return HeadlineMatch(
                        **base, tier="EXCLUDED", bucket=bucket_name,
                        matched_actors=actors, matched_terms=shocks,
                        excluded_reason=f"commentary_drop:{','.join(dropped)}",
                    )
                return HeadlineMatch(
                    **base, tier="TIER_1", bucket=bucket_name, score=self.t1_points,
                    matched_actors=actors, matched_terms=shocks, override_applied=bool(dropped and override),
                )

        # Tier 2: calendar entity + surprise modifier, strictly window-gated.
        entities = _find_all(self.t2_entity_rx, title)
        mods = _find_all(self.t2_mod_rx, title)
        if entities and mods:
            if excluded:
                return HeadlineMatch(
                    **base, tier="EXCLUDED", bucket="scheduled_catalyst",
                    matched_actors=entities, matched_terms=mods,
                    excluded_reason=f"commentary_drop:{','.join(dropped)}",
                )
            if self._is_in_tier2_window(now_utc, scheduled_events_utc):
                return HeadlineMatch(
                    **base, tier="TIER_2", bucket="scheduled_catalyst", score=self.t2_points,
                    matched_actors=entities, matched_terms=mods, override_applied=bool(dropped and override),
                )
            return HeadlineMatch(
                **base, tier="EXCLUDED", bucket="scheduled_catalyst",
                matched_actors=entities, matched_terms=mods, excluded_reason="outside_tier2_window",
            )

        # Tier 3: slow liquidity & regime drift (digest only, 0 real-time points).
        t3_hits = _find_all(self.t3_rx, title)
        if t3_hits:
            return HeadlineMatch(
                **base, tier="TIER_3_DIGEST", bucket="slow_regime_drift", score=0,
                matched_terms=t3_hits,
            )

        if excluded:
            return HeadlineMatch(**base, tier="EXCLUDED", excluded_reason=f"commentary_drop:{','.join(dropped)}")
        return HeadlineMatch(**base, tier="NONE")

    def evaluate_batch(
        self,
        items: list[dict],
        now_utc: datetime,
        lookback_minutes: int = 240,
        scheduled_events_utc: list[datetime] | None = None,
    ) -> Layer1Summary:
        cutoff = now_utc - timedelta(minutes=lookback_minutes)
        t1_matches: list[HeadlineMatch] = []
        t2_matches: list[HeadlineMatch] = []
        t3_digest: list[dict] = []
        excluded = 0
        t1_wires: set[str] = set()

        for it in items:
            # Respect item freshness for real-time Tier 1/2 triggers; keep Tier 3 for digest.
            pub = _parse_utc(it.get("published_at_utc") or it.get("first_seen_at_utc"))
            recent = (pub is None) or (pub >= cutoff)
            m = self.classify_item(it, now_utc, scheduled_events_utc)
            if m.tier == "TIER_3_DIGEST":
                t3_digest.append({
                    "title": m.title,
                    "url": m.url,
                    "source": m.source_label,
                    "matched_terms": m.matched_terms,
                    "published_at_utc": it.get("published_at_utc"),
                })
                continue
            if not recent:
                continue
            if m.tier == "TIER_1":
                t1_matches.append(m)
                if m.is_primary_wire and m.source_label:
                    t1_wires.add(m.source_label)
            elif m.tier == "TIER_2":
                t2_matches.append(m)
            elif m.tier == "EXCLUDED":
                excluded += 1

        # Prefer primary-wire Tier 1, then any Tier 1, then Tier 2.
        ranked = sorted(
            t1_matches + t2_matches,
            key=lambda x: (x.score, 1 if x.is_primary_wire else 0),
            reverse=True,
        )
        return Layer1Summary(
            best_match=ranked[0] if ranked else None,
            tier1_matches=t1_matches,
            tier2_matches=t2_matches,
            tier3_digest=t3_digest[:50],
            excluded_count=excluded,
            primary_wire_sources_tier1=sorted(t1_wires),
        )
