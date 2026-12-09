#!/usr/bin/env python3
"""Re-run the LBank acceptance tables with measured venue parameters.

Replaces the generic friction grid (5/10/20 bps spread, 0.25/0.5%
stop slippage) with the LBank calibration from
``backend/tests/fixtures/lbank-postmortem/lbank_venue_2026-12-09.json``
(measured live 2026-12-09: per-symbol spread, 20-level ask books,
price tick, min order cost/volume, max leverage, funding rates) plus
the export's measured fees (taker 6.0 bps, maker 2.0 bps).

Runs the five headline variants — baseline, stop 2%, stop 3%,
all-rules 2%, all-rules 3% — in both sizings (executed size and
Has's $150 / 25%-of-current-equity notional, compounding), each once
with the locked model (no friction) and once with the venue
calibration, plus the old generic worst cell (20 bps spread + 0.5%
stop slippage) as the stress case. Funding is a reported
sensitivity, not part of the central totals: the median rate is
0.5 bps per 4h and a 2h hold crosses at most one funding timestamp,
so the expected cost is ~0.25 bps of notional; only ZETA (-48 bps
per 4h, one $212 position) is material, and today's rate is a
snapshot applied to Sep-Oct holds.

Writes a JSON report (default
backend/tests/fixtures/lbank-postmortem/lbank_venue_calibration_2026-12-09.json)
and prints the tables. Deterministic: no randomness anywhere.

Usage:
  PYTHONPATH=backend/src:. python scripts/run_lbank_venue_calibration.py
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend" / "src"))

from waterfallhunter.core.lbank_replay import (
    MAX_LEVERAGE,
    fifo_positions,
    load_export,
    load_klines,
    replay_sized_variant,
    replay_variant,
)
from waterfallhunter.core.lbank_venue import (
    FALLBACK_SPREAD_BPS,
    TAKER_FEE_BPS,
    ask_walk_bps,
    funding_cost_usdt,
    load_venue,
)

FIXTURE_DIR = (
    Path(__file__).resolve().parent.parent
    / "backend"
    / "tests"
    / "fixtures"
    / "lbank-postmortem"
)
DEFAULT_CSV = FIXTURE_DIR / "lbank-perps-postmortem-2026-12-08.csv"
DEFAULT_KLINES = FIXTURE_DIR / "klines"
DEFAULT_VENUE = FIXTURE_DIR / "lbank_venue_2026-12-09.json"
DEFAULT_REPORT = FIXTURE_DIR / "lbank_venue_calibration_2026-12-09.json"

VARIANTS = (
    ("baseline", dict(stop_pct=None, leverage=None, cooldown=False, time_stop=False)),
    ("stop_2pct", dict(stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=False)),
    ("stop_3pct", dict(stop_pct=3.0, leverage=MAX_LEVERAGE, cooldown=False, time_stop=False)),
    ("all_rules_2pct", dict(stop_pct=2.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=True)),
    ("all_rules_3pct", dict(stop_pct=3.0, leverage=MAX_LEVERAGE, cooldown=True, time_stop=True)),
)


def _row(result: dict, *, sized: bool) -> dict:
    row = {
        "gross": round(float(result["total_pnl"]), 2),
        "net": round(float(result["net_pnl"]), 2),
        "fees": round(float(result["total_fees"]), 2),
        "stopped": int(result["stopped"]),
        "time_stopped": int(result["time_stopped"]),
        "suppressed": int(result["suppressed"]),
        "liquidations": int(result["liquidations"]),
        "min_cost_violations": list(result.get("min_cost_violations", [])),
        "min_volume_violations": list(result.get("min_volume_violations", [])),
        "tick_rounding_max_abs_bps": round(
            float(result.get("tick_rounding_max_abs_bps", 0.0)), 4
        ),
        "depth_unfilled": int(result.get("depth_unfilled", 0)),
    }
    if not sized:
        row["exit_fee_delta_usdt"] = round(
            float(result.get("exit_fee_delta_usdt", 0.0)), 2
        )
    if sized:
        row["equity_end"] = round(float(result["equity_end"]), 2)
        row["max_drawdown_usdt"] = round(float(result["max_drawdown_usdt"]), 2)
        row["max_drawdown_pct"] = round(float(result["max_drawdown_pct"]), 2)
    return row


def _funding_total(venue: dict, result: dict, *, sized: bool, positions: list) -> float:
    """Funding P&L at today's measured rates, exact timestamp crossing.

    Sensitivity only — not in the central totals. Notional is the
    executed notional (executed variant) or the sized notional.
    """
    total = 0.0
    for outcome in result["outcomes"]:
        if outcome["event"] == "SUPPRESSED":
            continue
        symbol = outcome["symbol"]
        position = positions[outcome["position_index"]]
        notional = (
            float(outcome["notional_usdt"])
            if sized
            else float(position["entry_price"]) * float(position["quantity"])
        )
        total += funding_cost_usdt(
            venue,
            symbol,
            int(outcome["open_time"]),
            int(outcome["exit_time"]),
            notional,
        )
    return total


def _decompose_gross_delta(venue: dict, calibrated: dict, positions: list) -> dict:
    """Split the locked-minus-calibrated gross delta (executed variant).

    Components, all in USDT, all costs (positive = cost to the trader):
    - entry_spread: the entry leg pays the symbol's measured spread
      (only modeled exits carry it — a NO_HIT position keeps its real
      fill, per the locked convention).
    - stop_fill_spread / stop_fill_walk: the STOP_FIRST fill pays the
      spread plus the ask-book walk above the stop level.
    - time_stop_fill: same fill cost on time-stop exits.
    - tick_rounding: the stop level moved to the nearest tick (signed:
      a stop rounded up costs a short, a stop rounded down pays it).
    - residual: the second-order cross term (rounding x fill) plus
      floating-point noise; should be ~0.
    """
    from waterfallhunter.core.lbank_venue import spread_bps as _spread_bps

    entry_spread = 0.0
    stop_fill_spread = 0.0
    stop_fill_walk = 0.0
    time_stop_fill = 0.0
    tick_rounding = 0.0
    for outcome in calibrated["outcomes"]:
        if outcome["event"] == "SUPPRESSED":
            continue
        position = positions[outcome["position_index"]]
        entry = float(position["entry_price"])
        qty = float(position["quantity"])
        if outcome["event"] in {"STOP_FIRST", "TIME_STOP", "TP1_ONLY_TIME_STOP"}:
            entry_spread += entry * _spread_bps(venue, outcome["symbol"]) / 10_000.0 * qty
            fill_bps = outcome["stop_fill_cost_bps"] or 0.0
            exit_price = float(outcome["exit_price"])
            scan_exit = exit_price / (1.0 + fill_bps / 10_000.0)
            fill_usd = (exit_price - scan_exit) * qty
            spread_share = (
                _spread_bps(venue, outcome["symbol"]) / fill_bps
                if fill_bps
                else 0.0
            )
            if outcome["event"] == "STOP_FIRST":
                stop_fill_spread += fill_usd * spread_share
                stop_fill_walk += fill_usd * (1.0 - spread_share)
            else:
                time_stop_fill += fill_usd
        if outcome["event"] == "STOP_FIRST" and outcome["stop_rounding_bps"] is not None:
            # A stop rounded UP costs the short; rounded DOWN pays it.
            tick_rounding += float(outcome["stop_rounding_bps"]) / 10_000.0 * entry * qty
    total = entry_spread + stop_fill_spread + stop_fill_walk + time_stop_fill + tick_rounding
    return {
        "entry_spread_usd": round(entry_spread, 2),
        "stop_fill_spread_usd": round(stop_fill_spread, 2),
        "stop_fill_walk_usd": round(stop_fill_walk, 2),
        "time_stop_fill_usd": round(time_stop_fill, 2),
        "tick_rounding_usd": round(tick_rounding, 2),
        "components_sum_usd": round(total, 2),
    }


def _print_table(title: str, rows: list[tuple[str, dict]], *, sized: bool) -> None:
    print(f"\n{title}")
    if sized:
        print(
            f"{'variant':16s} {'gross':>8s} {'net':>8s} {'fees':>6s} "
            f"{'stop':>4s} {'tstop':>5s} {'supp':>4s} {'liq':>3s} "
            f"{'eq_end':>7s} {'maxDD':>6s}"
        )
    else:
        print(
            f"{'variant':16s} {'gross':>8s} {'net':>8s} {'fees':>6s} "
            f"{'stop':>4s} {'tstop':>5s} {'supp':>4s} {'liq':>3s}"
        )
    for label, row in rows:
        if sized:
            print(
                f"{label:16s} {row['gross']:8.2f} {row['net']:8.2f} "
                f"{row['fees']:6.2f} {row['stopped']:4d} {row['time_stopped']:5d} "
                f"{row['suppressed']:4d} {row['liquidations']:3d} "
                f"{row['equity_end']:7.2f} {row['max_drawdown_usdt']:6.2f}"
            )
        else:
            print(
                f"{label:16s} {row['gross']:8.2f} {row['net']:8.2f} "
                f"{row['fees']:6.2f} {row['stopped']:4d} {row['time_stopped']:5d} "
                f"{row['suppressed']:4d} {row['liquidations']:3d}"
            )


def _venue_notes(venue: dict, positions: list, max_exec_notional: dict) -> dict:
    """Per-symbol venue notes for the 48 historical symbols."""
    notes = {}
    for symbol in sorted({p["symbol"] for p in positions}):
        entry = venue["symbols"].get(symbol)
        if entry is None or not entry.get("listed"):
            notes[symbol] = {"listed": False}
            continue
        levels = entry.get("ask_levels") or []
        walk_sized = ask_walk_bps(levels, 37.50)
        walk_max = ask_walk_bps(levels, max_exec_notional.get(symbol, 0.0))
        notes[symbol] = {
            "listed": True,
            "spread_bps": entry["spread_bps"],
            "price_tick": entry["price_tick"],
            "min_order_cost_usdt": entry["min_order_cost_usdt"],
            "min_order_volume_coins": entry["min_order_volume_coins"],
            "max_leverage": entry["max_leverage"],
            "top_ask_depth_usd": entry["top_ask_depth_usd"],
            "funding_rate_per_4h": entry["funding_rate_per_4h"],
            "walk_bps_at_37_50": walk_sized,
            "walk_bps_at_max_executed": walk_max,
            "max_executed_notional_usdt": round(
                max_exec_notional.get(symbol, 0.0), 2
            ),
        }
    return notes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--klines", type=Path, default=DEFAULT_KLINES)
    parser.add_argument("--venue", type=Path, default=DEFAULT_VENUE)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    args = parser.parse_args()

    positions = fifo_positions(load_export(args.csv))
    klines = {
        symbol: load_klines(args.klines, symbol)
        for symbol in {p["symbol"] for p in positions}
        if (args.klines / f"perp_klines_{symbol}.json").exists()
    }
    venue = load_venue(args.venue)
    max_exec_notional: dict[str, float] = {}
    for position in positions:
        notional = float(position["entry_price"]) * float(position["quantity"])
        symbol = position["symbol"]
        max_exec_notional[symbol] = max(
            max_exec_notional.get(symbol, 0.0), notional
        )

    report: dict = {
        "venue_measured_at": venue["measured_at"],
        "venue_source": venue["source"],
        "taker_fee_bps": TAKER_FEE_BPS,
        "fallback_spread_bps": FALLBACK_SPREAD_BPS,
        "funding": "sensitivity only, not in central totals (median 0.5 bps "
        "per 4h; a 2h hold crosses at most one funding timestamp)",
        "executed": {},
        "sized": {},
        "venue_notes": _venue_notes(venue, positions, max_exec_notional),
    }

    for label, spec in VARIANTS:
        locked = replay_variant(positions, klines, **spec)
        calibrated = replay_variant(positions, klines, venue=venue, **spec)
        stress = replay_variant(
            positions,
            klines,
            entry_spread_bps=20.0,
            stop_slippage_pct=0.5,
            **spec,
        )
        funding = _funding_total(
            venue, calibrated, sized=False, positions=positions
        )
        report["executed"][label] = {
            "locked": _row(locked, sized=False),
            "lbank_calibrated": _row(calibrated, sized=False),
            "generic_worst_cell_20bps_0_5pct": _row(stress, sized=False),
            "funding_sensitivity_usdt": round(funding, 2),
            "gross_delta_decomposition_usd": _decompose_gross_delta(
                venue, calibrated, positions
            ),
            "gross_delta_locked_minus_calibrated_usd": round(
                float(locked["total_pnl"]) - float(calibrated["total_pnl"]), 2
            ),
        }

        locked_s = replay_sized_variant(positions, klines, **spec)
        calibrated_s = replay_sized_variant(positions, klines, venue=venue, **spec)
        stress_s = replay_sized_variant(
            positions,
            klines,
            entry_spread_bps=20.0,
            stop_slippage_pct=0.5,
            **spec,
        )
        funding_s = _funding_total(
            venue, calibrated_s, sized=True, positions=positions
        )
        report["sized"][label] = {
            "locked": _row(locked_s, sized=True),
            "lbank_calibrated": _row(calibrated_s, sized=True),
            "generic_worst_cell_20bps_0_5pct": _row(stress_s, sized=True),
            "funding_sensitivity_usdt": round(funding_s, 2),
        }

    # Venue snapshot facts (from the fixture, not re-measured here).
    listed = [e for e in venue["symbols"].values() if e.get("listed")]
    spreads = sorted(e["spread_bps"] for e in listed)
    max_levs = sorted(e["max_leverage"] for e in listed)
    funds = sorted(e["funding_rate_per_4h"] for e in listed)
    report["venue_snapshot"] = {
        "symbols_listed": len(listed),
        "symbols_unlisted": sorted(
            s for s, e in venue["symbols"].items() if not e.get("listed")
        ),
        "spread_bps": {
            "min": spreads[0],
            "median": spreads[len(spreads) // 2],
            "mean": round(sum(spreads) / len(spreads), 2),
            "max": spreads[-1],
        },
        "min_order_cost_usdt": sorted(
            {e["min_order_cost_usdt"] for e in listed}
        ),
        "max_leverage": {"min": max_levs[0], "max": max_levs[-1]},
        "leverage_constrained_at_5x": [
            e["symbol"] for e in listed if e["max_leverage"] < 5
        ],
        "funding_rate_per_4h": {
            "min": funds[0],
            "median": funds[len(funds) // 2],
            "max": funds[-1],
        },
        "funding_outliers": [
            {"symbol": e["symbol"], "funding_rate_per_4h": e["funding_rate_per_4h"]}
            for e in listed
            if abs(e["funding_rate_per_4h"]) >= 0.0004
        ],
        "sized_37_50_exceeds_top_ask_depth": [
            {
                "symbol": s,
                "top_ask_depth_usd": n["top_ask_depth_usd"],
                "walk_bps_at_37_50": n["walk_bps_at_37_50"],
            }
            for s, n in report["venue_notes"].items()
            if n.get("listed") and n["top_ask_depth_usd"] < 37.50
        ],
    }

    args.report.write_text(
        json.dumps(report, indent=2, sort_keys=True), encoding="utf-8"
    )

    for sizing, key in (("executed", "executed"), ("sized", "sized")):
        _print_table(
            f"LBank-calibrated acceptance — {sizing} (locked vs venue)",
            [
                (label, report[key][label]["lbank_calibrated"])
                for label, _ in VARIANTS
            ],
            sized=(key == "sized"),
        )
        _print_table(
            f"Locked model — {sizing} (no friction, for the delta)",
            [(label, report[key][label]["locked"]) for label, _ in VARIANTS],
            sized=(key == "sized"),
        )
        _print_table(
            f"Generic worst cell (20 bps + 0.5%) — {sizing} (stress)",
            [
                (label, report[key][label]["generic_worst_cell_20bps_0_5pct"])
                for label, _ in VARIANTS
            ],
            sized=(key == "sized"),
        )
        print(f"\nFunding sensitivity ({sizing}, today's rates, exact crossing):")
        for label, _ in VARIANTS:
            print(
                f"  {label:16s} {report[key][label]['funding_sensitivity_usdt']:7.2f} USDT"
            )
    print(f"\nwrote {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
