#!/usr/bin/env python3
"""Run the sized LBank replay variants and the loss-cap sensitivity grid.

Replays the executed LBank USDT-perp short positions (LBank futures
export CSV) against MEXC USDT-perp M5 klines under Has's sizing rule:
capital $150, each entry's notional 25% of CURRENT equity, compounding
- P&L updates the equity and the next entry sizes off the new equity.
The executed-size replay (same rules, executed quantities) stays the
validation: it must reproduce +45.41 (stop 2%) / +33.27 (stop 3%) /
+95.18 (all-rules 2%) gross. The sized variant asks what the same
rules earn on Has's account size.

Loss caps (core/loss_caps.py) are percentages of current equity: the
grid tests per-day 2/5/10% x per-coin-per-day 1/2% on the all-rules 2%
sized variant, plus day-only and coin-only attribution runs on the
baseline and stop-2% sized variants.

Writes a JSON report (default
backend/tests/fixtures/lbank-postmortem/caps_2026-12-09.json) with the
sized variant table and the full grid, and prints both tables.
Deterministic: no randomness anywhere in the sized replay.

Usage:
  PYTHONPATH=backend/src:. python scripts/run_lbank_caps.py \
      --csv ~/workspace/lbank-perps-postmortem-2026-12-08.csv \
      --klines ~/workspace/lbank_hist/
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend" / "src"))

from waterfallhunter.core.lbank_replay import (
    fifo_positions,
    load_export,
    load_klines,
    replay_sized_all_variants,
    replay_sized_variant,
)
from waterfallhunter.core.loss_caps import (
    REFERENCE_EQUITY_USDT,
    DEFAULT_DEPLOY_FRACTION,
)

DAY_CAPS_PCT = (2.0, 5.0, 10.0)
COIN_CAPS_PCT = (1.0, 2.0)


def _row(result: dict) -> dict:
    return {
        "gross": round(float(result["total_pnl"]), 2),
        "net": round(float(result["net_pnl"]), 2),
        "fees": round(float(result["total_fees"]), 2),
        "stopped": int(result["stopped"]),
        "time_stopped": int(result["time_stopped"]),
        "suppressed": int(result["suppressed"]),
        "caps_suppressed": int(result["caps_suppressed"]),
        "caps_suppressed_by_reason": dict(result["caps_suppressed_by_reason"]),
        "liquidations": int(result["liquidations"]),
        "equity_end": round(float(result["equity_end"]), 2),
        "max_drawdown_usdt": round(float(result["max_drawdown_usdt"]), 2),
        "max_drawdown_pct": round(float(result["max_drawdown_pct"]), 2),
    }


def _print_table(title: str, rows: list[tuple[str, dict]]) -> None:
    print(f"\n{title}")
    print(
        f"{'variant':42s} {'gross':>8s} {'net':>8s} "
        f"{'stop':>4s} {'tstop':>5s} {'supp':>4s} {'caps':>4s} "
        f"{'eq_end':>7s} {'maxDD':>6s}"
    )
    for label, row in rows:
        print(
            f"{label:42s} {row['gross']:8.2f} {row['net']:8.2f} "
            f"{row['stopped']:4d} {row['time_stopped']:5d} "
            f"{row['suppressed']:4d} {row['caps_suppressed']:4d} "
            f"{row['equity_end']:7.2f} {row['max_drawdown_usdt']:6.2f}"
        )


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
        "backend/tests/fixtures/lbank-postmortem/caps_2026-12-09.json"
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
        "sizing": {
            "initial_equity_usdt": REFERENCE_EQUITY_USDT,
            "deploy_fraction": DEFAULT_DEPLOY_FRACTION,
            "note": "notional = 25% of current equity, compounding",
        },
        "dataset": {
            "csv": str(args.csv),
            "rows": len(rows),
            "positions": len(positions),
            "symbols": len(klines),
        },
        "sized_variants": {},
        "caps_grid_all_rules_2pct": {},
        "caps_attribution": {},
    }

    sized = replay_sized_all_variants(positions, klines)
    table_rows = []
    for name, result in sized.items():
        report["sized_variants"][name] = _row(result)
        table_rows.append((name, report["sized_variants"][name]))
    _print_table("Sized variants ($150, 25% of current equity, compounding)", table_rows)

    grid_rows = []
    for day_cap in DAY_CAPS_PCT:
        for coin_cap in COIN_CAPS_PCT:
            key = f"day_{day_cap:g}pct_coin_{coin_cap:g}pct"
            result = replay_sized_variant(
                positions, klines,
                stop_pct=2.0, leverage=5.0, cooldown=True, time_stop=True,
                loss_caps=True,
                day_loss_cap_pct=day_cap, coin_day_loss_cap_pct=coin_cap,
            )
            report["caps_grid_all_rules_2pct"][key] = _row(result)
            grid_rows.append((key, report["caps_grid_all_rules_2pct"][key]))
    _print_table("Caps grid on all-rules 2% (sized)", grid_rows)

    attribution_specs = [
        ("baseline_day_only_5pct", dict(stop_pct=None, leverage=None, cooldown=False, time_stop=False, day_loss_cap_pct=5.0, coin_day_loss_cap_pct=100.0)),
        ("baseline_coin_only_2pct", dict(stop_pct=None, leverage=None, cooldown=False, time_stop=False, day_loss_cap_pct=100.0, coin_day_loss_cap_pct=2.0)),
        ("baseline_caps_5pct_2pct", dict(stop_pct=None, leverage=None, cooldown=False, time_stop=False, day_loss_cap_pct=5.0, coin_day_loss_cap_pct=2.0)),
        ("stop_2pct_day_only_5pct", dict(stop_pct=2.0, leverage=5.0, cooldown=False, time_stop=False, day_loss_cap_pct=5.0, coin_day_loss_cap_pct=100.0)),
        ("stop_2pct_coin_only_2pct", dict(stop_pct=2.0, leverage=5.0, cooldown=False, time_stop=False, day_loss_cap_pct=100.0, coin_day_loss_cap_pct=2.0)),
        ("stop_2pct_caps_5pct_2pct", dict(stop_pct=2.0, leverage=5.0, cooldown=False, time_stop=False, day_loss_cap_pct=5.0, coin_day_loss_cap_pct=2.0)),
    ]
    attr_rows = []
    for name, spec in attribution_specs:
        result = replay_sized_variant(positions, klines, loss_caps=True, **spec)
        report["caps_attribution"][name] = _row(result)
        attr_rows.append((name, report["caps_attribution"][name]))
    _print_table("Caps attribution (sized)", attr_rows)

    _write_json(args.out, report)
    print(f"\nReport: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
