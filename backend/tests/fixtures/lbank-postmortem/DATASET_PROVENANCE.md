# LBank post-mortem fixture — provenance

## What this is

The first validation dataset for the post-mortem rule changes
(2–3% stop, 5x leverage cap, per-symbol cool-down, ~2h time stop):
the executed LBank USDT-perp short positions from Sep 14–Oct 14 2026
plus the MEXC USDT-perp M5 klines needed to replay them.

## Files

- `lbank-perps-postmortem-2026-12-08.csv` — the LBank futures export,
  209 rows (120 Open Short, 83 Close Short, 6 Forced Short), 48 symbols.
  Copy of `~/workspace/lbank-perps-postmortem-2026-12-08.csv`.
- `lbank_venue_2026-12-09.json` — measured LBank USDT-perp venue
  parameters, snapshot 2026-12-08T23:41:19Z (ccxt, no key): per-symbol
  spread, 20-level ask/bid books, price tick, min order cost/volume,
  max leverage, funding rate per 4h, for the 48 historical symbols
  plus EDEN/RIVER/DOGE cross-checks. 46 of 48 historical symbols
  listed (1MBABYDOGE, PTB delisted); PUMP listed. Fetch script:
  `~/workspace/fetch_lbank_venue.py` (outside this repo). Thin-coin
  spreads move between snapshots (EDEN 2.44 → 9.66 bps in two
  minutes); the median (3.93 bps) is the least volatile single
  number, but it still moved +25% (3.93 → 4.90 bps) between two
  snapshots 18 minutes apart (audit 2026-12-09) — re-measure before
  any live use.
- `lbank_venue_calibration_2026-12-09.json` — the calibration report
  (runner `scripts/run_lbank_venue_calibration.py`): locked vs
  LBank-calibrated vs generic-worst-cell tables for the five headline
  variants in both sizings, the gross-delta decomposition (reconciles
  to the cent), the funding sensitivity, and per-symbol venue notes
  (spread, tick, depth, walk at $37.50 and at max executed notional,
  funding). Calibrated all-rules 2%: executed +89.51/+73.73, sized
  +28.09/+22.99 (equity $172.99).

## File integrity (SHA-256, sizes as committed)

| file | size (B) | SHA-256 |
|---|---|---|
| `lbank-perps-postmortem-2026-12-08.csv` | 26,521 | `29633cd25dedcd86a3444cd5f91e68d2e81fded30a3b704d61e766e4a043780f` |
| `lbank_venue_2026-12-09.json` | 156,873 | `66f9fce689a2159287586b46dfce6f78d92e53962adacd62cb13d5245c411507` |
| `lbank_venue_calibration_2026-12-09.json` | 35,159 | `7d4016aeb302beb319641f07d690b7852eea189202bb1ed61363d4c8089800a5` |
| `placebo_2026-12-09.json` | 72,867 | `32dce291156f3e2330a562848ff6d8bb0315c7555db38e505c922df73fd3dbb2` |
| `klines/` (45 files, 1,784 bars total) | 101,713 | per-file hashes verified against the full capture (`~/workspace/lbank_hist/`): all 45 match — see `core.lbank_bundle.trim_klines_for_positions` and the audit record |

The placebo hash above is the fixed-code 500-run report (seed
20261209), re-run 2026-12-09 after the audit fixes (no `forced`
leakage into the entry-time arm; rejection sampling so shifted
windows land on covered bars). All four percentiles are unchanged
vs the pre-fix report (98.2 / 88.6 / 98.6 / 98.4); the only moved
summary is the entry-time all-rules median (−0.37 → −0.29). The
pre-fix report is backed up at `~/workspace/placebo_before_fix.json`
(outside the repo). If the report is replaced again, this table
must be re-computed in the same commit — a stale hash here is a
silent dataset change.

## Price-source note: why MEXC, and the geo-blocks

LBank publishes no public futures klines, so MEXC is a price proxy.
The reconciliation check: MEXC-computed actual P&L is −156.69 USDT, exactly
the export's realized P&L sum, so the proxy is unbiased in aggregate
for this sample.

Has's designed fallback chain for perp USDT futures klines is
LBank → Binance → Bybit → MEXC → KuCoin → OKX → Gate.io. The
backtest does NOT run that chain: it reads hardcoded MEXC files
(`~/workspace/lbank_hist/`), because at capture time LBank had no
klines, Binance and Bybit were geo-blocked from this VM, and MEXC
was the first reachable venue that listed 45 of the 48 symbols.
MEXC is therefore the chain's 4th venue used as the primary source
by availability, not by design — a deviation from the chain order,
recorded here, not hidden. The chain order and the dead
`ProviderRegistry` failover code are open decisions for Has (see
docs/backtest-two-mode-design.md §7).

Geo-block status, verified from this VM 2026-12-09 (audit Area 8):
Binance futures returns HTTP 451 (geo-blocked); Bybit returns HTTP
403 (CloudFront geo-block). Gate.io futures returned HTTP 400 in an
earlier test but HTTP 200 on re-check — the earlier 400 was likely a
malformed request, so Gate was an available fallback never tried.

## Why the trim is safe

`core.lbank_bundle.trim_klines_for_positions` keeps, per symbol, every
bar from the earliest open bar to the latest close bar of that symbol's
positions. The replay scans only bars inside a position's window, so no
bar the replay can read was removed. Three symbols have no MEXC perp
(1MBABYDOGE, PTB, PUMP — 6 positions, +4.53 USDT) and are counted at
their actual export P&L; they have no klines file.

## Sensitivity note

The CSV is Has's real LBank export (timestamps, symbols, quantities,
realized P&L). It is committed on this branch for the acceptance test
only. Confirm before any push to a shared remote.

## Acceptance numbers (gross of the 20.04 USDT export fees)

| variant | scan total |
|---|---|
| baseline (no rules) | −156.69 |
| 1% stop | +17.09 |
| 2% stop | +45.41 |
| 3% stop | +33.27 |
| 5% stop | −39.45 |
| 8% stop | −98.77 |
| 2% stop + cool-down | +100.26 |
| 2% stop + time stop | +49.78 |
| all rules, 2% stop | +95.18 |
| all rules, 3% stop | +85.28 |

Zero liquidations at leverage 5x or below in every variant (worst
adverse excursion in the sample is +16.06%; the shared 5x liquidation
threshold is +20.0% — `risk_manager.liquidation_threshold_pct` — and the
Lab replay's exact tiered liquidation price sits 19.17% above entry,
pinned by `test_tiered_liquidation_price_is_pinned`).
At 11x the baseline liquidates 7 positions,
at 8x/10x it liquidates 4.
