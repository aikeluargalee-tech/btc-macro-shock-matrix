# BTC Macro Shock Matrix V1.0

A **standalone** project implementing the 3-layer BTC macro shock confirmation matrix (`config/btc_macro_shock_matrix_v1.json`) and a read-only consumer adapter for **BTC News Radar** (`https://aikeluargalee-tech.github.io/btc-news-radar/data/`).

This is intentionally kept separate from `btc-news-radar` so the news collector stays collection-only, small, and compliant with V1.0. Nothing in this project modifies `btc-news-radar`, `hermes-btc-rotation`, or `openbot-btc-disruption-specialist`, and nothing is published or deployed automatically.

## What it does

1. **Layer 1 (`layer1.py`):** Tiered keyword taxonomy (Tier 1 actor + shock verb pairs, window-gated Tier 2 scheduled catalysts, Tier 3 slow-liquidity digest) with mandatory negative exclusions, decision-maker override whitelist, and primary-wire corroboration counting.
2. **Layer 2 (`layer2.py` + `market_data.py`):** Cross-asset confirmation using free public Yahoo Finance chart data (`DX-Y.NYB`, `NQ=F`, `^VIX`, `JPY=X`, `^TNX`, plus tiebreakers `CL=F`, `GC=F`) and `BTC-USD` 1H/4H candles. Uses 30-day rolling z-scores with static pct/bps cold-start fallbacks, VIX circuit-breaker, and 4 regime signatures (handling the bond-yield trap).
3. **Layer 3 (`evaluator.py` + `session_calendar.py`):** DST-safe CME Globex session calendar in `America/New_York`, deterministic 0–100 scoring rubric with exact caps, fail-closed `DEGRADED_DATA_UNAVAILABLE` when fewer than 3 core proxies are fresh (< 30 min), and weekend fallback requiring `>= 2` primary wires + BTC 1H/4H range `>= 2.0x ATR14`.
4. **Hermes / OpenBot Handoff (`radar_client.py`):** Reads the four published `btc-news-radar` JSON endpoints (read-only) and writes:
   - `out/macro_shock_event.json` (flat runtime event packet validated against `schemas/runtime_event_v1.schema.json`)
   - `out/hermes_handoff_bundle.json` (combined status + macro shock event + non-commentary headline summary with full provenance)

All timestamps are explicitly formatted in `UTC` and `SGT` (`Asia/Singapore`, `+08:00`).

## Running locally (Windows PowerShell)

```powershell
cd C:\Users\aikel\.gemini\antigravity\scratch\btc-macro-shock-matrix
.\.venv\Scripts\python -m pytest -q
$env:PYTHONPATH='src'
.\.venv\Scripts\python -m btc_macro_shock_matrix check-radar
.\.venv\Scripts\python -m btc_macro_shock_matrix evaluate --include-archive
```

## Public Pages endpoints (after deployment)

- Dashboard: `https://aikeluargalee-tech.github.io/btc-macro-shock-matrix/`
- Event packet: `https://aikeluargalee-tech.github.io/btc-macro-shock-matrix/data/macro_shock_event.json`
- Hermes/OpenBot bundle: `https://aikeluargalee-tech.github.io/btc-macro-shock-matrix/data/hermes_handoff_bundle.json`

This repository runs statelessly via GitHub Actions (`.github/workflows/evaluate-and-deploy.yml`) with **no repository writes** needed; outputs are built fresh and deployed directly to GitHub Pages. It is public because GitHub Pages on GitHub Free requires a public repository — never commit secrets or personal data.

## Boundaries & honest limitations

- Read-only monitoring and JSON handoff only. **No** exchange credentials, **no** trade execution, **no** Telegram bot tokens, **no** X scraping, **no** paid APIs.
- Yahoo Finance's public chart endpoint is unofficial/best-effort and may rate-limit or lag; if fewer than 3 core proxies are fresh during CME Globex hours, the evaluator **fails closed** to `DEGRADED_DATA_UNAVAILABLE` (never backfills or invents prices).
- `btc-news-radar` runs best-effort on GitHub Actions; always check `radar_status.stale_warning` before treating news as current.
- Nothing here is automated trading advice. Review `out/macro_shock_event.json` and `out/hermes_handoff_bundle.json` as structured context only.
