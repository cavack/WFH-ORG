#!/usr/bin/env python3
"""Run the execution-realism sensitivities for the LBank post-mortem rules.

Has (2026-12-09): the backtest numbers must include spread, slippage,
exchange games, stop hunts, and anything where a few small numbers
could ruin the result. This script measures all of it on the same 143
positions and MEXC klines. Nothing here changes a locked rule; the
tables are for Has's decision.

1. Friction: entry spread (5/10/20 bps, entries are real LBank fills
   so this leg is a conservative extra cost) x stop-fill slippage
   (0.1/0.25/0.5% adverse) on stop 2% and all-rules 2%, executed-size
   and sized ($150, 25% compounding).
2. Stop hunts: trigger-bar exceedance distribution for every stop
   (marginal touch = high ran past the stop by <0.1%), plus two
   confirmation rules - a 0.1% trigger buffer and close-beyond.
3. Price noise: all proxy bars shifted +/-0.1% and +/-0.25%
   (entry fixed: it is the real fill), same variants.
4. Late liquidation: the 6 forced events, theoretical 100/leverage
   threshold vs adverse at the close, and survivors past threshold.
5. Pump lookback: pump-age distribution at entry (operational
   definition in core/pump_age.py) at rise thresholds 5/10/15/20%.

Writes a JSON report (default
backend/tests/fixtures/lbank-postmortem/execution_realism_2026-12-09.json)
and prints the tables. Deterministic: no randomness.

Usage:
  PYTHONPATH=backend/src:. python scripts/run_lbank_execution_realism.py \
      --csv ~/workspace/lbank-perps-postmortem-2026-12-08.csv \
      --klines ~/workspace/lbank_hist/
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend" / "src"))

from waterfallhunter.core.execution_realism import (
    exceedance_summary,
    liquidation_threshold_gap,
    shift_klines,
    stop_exceedances,
)
from waterfallhunter.core.lbank_replay import (
    fifo_positions,
    load_export,
    load_klines,
    replay_sized_variant,
    replay_variant,
)
from waterfallhunter.core.pump_age import pump_age_distribution

SPREADS_BPS = (0.0, 5.0, 10.0, 20.0)
SLIPPAGES_PCT = (0.0, 0.1, 0.25, 0.5)
NOISE_PCT = (0.25, 0.1, -0.1, -0.25)
RISE_PCTS = (5.0, 10.0, 15.0, 20.0)

VARIANTS = {
    "stop_2pct": dict(stop_pct=2.0, leverage=5.0, cooldown=False, time_stop=False),
    "all_rules_2pct": dict(stop_pct=2.0, leverage=5.0, cooldown=True, time_stop=True),
}


def _row(result: dict) -> dict:
    return {
        "gross": round(float(result["total_pnl"]), 2),
        "net": round(float(result["net_pnl"]), 2),
        "fees": round(float(result["total_fees"]), 2),
        "stopped": int(result["stopped"]),
        "time_stopped": int(result["time_stopped"]),
        "suppressed": int(result["suppressed"]),
        "liquidations": int(result["liquidations"]),
    }


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=Path(
        "~/workspace/lbank-perps-postmortem-2026-12-08.csv"
    ).expanduser())
    parser.add_argument("--klines", type=Path, default=Path(
        "~/workspace/lbank_hist"
    ).expanduser())
    parser.add_argument("--out", type=Path, default=Path(
        "backend/tests/fixtures/lbank-postmortem/execution_realism_2026-12-09.json"
    ))
    args = parser.parse_args()

    rows = load_export(args.csv)
    positions = fifo_positions(rows)
    klines = {
        symbol: load_klines(args.klines, symbol)
        for symbol in {position["symbol"] for position in positions}
        if (args.klines / f"perp_klines_{symbol}.json").exists()
    }
    report: dict = {
        "generated": "2026-12-09",
        "dataset": {
            "csv": str(args.csv),
            "rows": len(rows),
            "positions": len(positions),
            "symbols": len(klines),
        },
        "friction_grid": {},
        "stop_hunts": {},
        "confirmation_rules": {},
        "price_noise": {},
        "late_liquidation": {},
        "pump_lookback": {},
    }

    # 1. Friction grid.
    print("\nFriction grid: gross (net) — entry spread bps x stop slippage %")
    for name, spec in VARIANTS.items():
        for sizing in ("executed", "sized"):
            key = f"{name}_{sizing}"
            grid: dict[str, dict] = {}
            print(f"\n{name} [{sizing}]")
            print(f"{'spread':>8s} " + " ".join(f"slip {s:<7g}%" for s in SLIPPAGES_PCT))
            for spread in SPREADS_BPS:
                cells = []
                for slip in SLIPPAGES_PCT:
                    kwargs = dict(
                        entry_spread_bps=spread, stop_slippage_pct=slip
                    )
                    if sizing == "executed":
                        result = replay_variant(positions, klines, **spec, **kwargs)
                    else:
                        result = replay_sized_variant(positions, klines, **spec, **kwargs)
                    grid[f"spread_{spread:g}bps_slip_{slip:g}pct"] = _row(result)
                    cells.append(
                        f"{result['total_pnl']:7.2f} ({result['net_pnl']:6.2f})"
                    )
                print(f"{spread:7.0f}  " + " ".join(cells))
            report["friction_grid"][key] = grid

    # 2. Stop hunts: exceedance distribution + confirmation rules.
    for name, spec in VARIANTS.items():
        base = replay_variant(positions, klines, **spec)
        rows_ex = stop_exceedances(positions, klines, base["outcomes"], 2.0)
        summary = exceedance_summary(rows_ex)
        report["stop_hunts"][name] = summary
        print(
            f"\nStop hunts [{name}]: {summary['stops']} stops, "
            f"marginal <0.05%: {summary['marginal_lt_0_05pct']}, "
            f"<0.1%: {summary['marginal_lt_0_1pct']}, "
            f"<0.25%: {summary['marginal_lt_0_25pct']}, "
            f"median exceedance {summary['median_exceedance_pct']}%, "
            f"max {summary['max_exceedance_pct']}%"
        )
        confirmations = {}
        for label, kwargs in (
            ("buffer_0_1pct", dict(stop_buffer_pct=0.1)),
            ("close_beyond", dict(stop_trigger="close")),
        ):
            for sizing in ("executed", "sized"):
                if sizing == "executed":
                    result = replay_variant(positions, klines, **spec, **kwargs)
                else:
                    result = replay_sized_variant(positions, klines, **spec, **kwargs)
                confirmations[f"{label}_{sizing}"] = _row(result)
                print(
                    f"  {label} [{sizing}]: gross {result['total_pnl']:7.2f} "
                    f"net {result['net_pnl']:7.2f} stopped {result['stopped']} "
                    f"time-stopped {result['time_stopped']} "
                    f"suppressed {result['suppressed']}"
                )
        report["confirmation_rules"][name] = confirmations

    # 3. Price noise.
    print("\nPrice noise: all proxy bars shifted, entry fixed")
    for name, spec in VARIANTS.items():
        for sizing in ("executed", "sized"):
            key = f"{name}_{sizing}"
            noise_rows: dict[str, dict] = {}
            line = []
            for delta in NOISE_PCT:
                shifted = shift_klines(klines, delta)
                if sizing == "executed":
                    result = replay_variant(positions, shifted, **spec)
                else:
                    result = replay_sized_variant(positions, shifted, **spec)
                noise_rows[f"{delta:+g}pct"] = _row(result)
                line.append(f"{delta:+g}%: {result['total_pnl']:7.2f} ({result['net_pnl']:6.2f})")
            print(f"  {key:24s} " + "  ".join(line))
            report["price_noise"][key] = noise_rows

    # 4. Late liquidation.
    baseline = replay_variant(
        positions, klines,
        stop_pct=None, leverage=None, cooldown=False, time_stop=False,
    )
    max_adverse = {
        outcome["position_index"]: outcome["max_adverse_pct"]
        for outcome in baseline["outcomes"]
    }
    gap = liquidation_threshold_gap(positions, max_adverse)
    report["late_liquidation"] = gap
    print("\nLate liquidation: forced events (theory vs practice)")
    for row in gap["forced_rows"]:
        print(
            f"  {row['symbol']:8s} lev {row['stated_leverage']:>4g}x "
            f"threshold {row['theoretical_threshold_pct']:>5}% "
            f"adverse at close {row['adverse_at_close_pct']:>6}% "
            f"loss/margin {row['loss_pct_of_margin']:>7}% "
            f"past threshold: {row['survived_past_threshold']}"
        )
    print(
        "  Non-forced survivors past threshold:",
        gap["non_forced_survivors_past_threshold"],
    )

    # 5. Pump lookback.
    print("\nPump lookback: age at entry (hours)")
    for rise in RISE_PCTS:
        dist = pump_age_distribution(positions, klines, rise_pct=rise)
        report["pump_lookback"][f"rise_{rise:g}pct"] = dist
        print(
            f"  rise >={rise:g}%: tested {dist['tested']}, measured {dist['measured']}, "
            f"no pump in window {dist['no_pump_in_window']}, "
            f"median {dist['median_hours']}h, max {dist['max_hours']}h, "
            f">24h: {dist['beyond_24h']}, >48h: {dist['beyond_48h']}, "
            f">72h: {dist['beyond_72h']}"
        )

    _write_json(args.out, report)
    print(f"\nReport: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
