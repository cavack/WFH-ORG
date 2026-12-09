#!/usr/bin/env python3
"""Run the formal placebo for the LBank post-mortem rule variants.

Replays the executed LBank USDT-perp short positions (LBank futures
export CSV) against MEXC USDT-perp M5 klines under the post-mortem
rules, then replays the same machinery on randomized inputs to ask
whether the real totals could have arisen by chance:

- entry_time arm: random entry times (same symbol, quantity, fees,
  hold duration; entry at the then-current price), identical rules.
- random_stop arm: same entries, but each position's stop distance
  drawn i.i.d. uniform from the tested stop levels {1, 2, 3, 5, 8}%.

Writes a JSON report (default
backend/tests/fixtures/lbank-postmortem/placebo_2026-12-09.json) with
the per-arm distributions and the percentile of the real totals, and
prints a summary. Deterministic for a fixed --seed (default 20261209).

Usage:
  PYTHONPATH=backend/src:. python scripts/run_lbank_placebo.py \
      --csv ~/workspace/lbank-perps-postmortem-2026-12-08.csv \
      --klines ~/workspace/lbank_hist/ \
      --runs 500 --seed 20261209
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend" / "src"))

from waterfallhunter.core.lbank_placebo import DEFAULT_RUNS, DEFAULT_SEED, run_placebo
from waterfallhunter.core.lbank_replay import fifo_positions, load_export, load_klines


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
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--arms", choices=["entry_time", "random_stop", "both"],
                        default="both")
    parser.add_argument("--variants", choices=["all_rules_2pct", "stop_2pct", "both"],
                        default="both")
    parser.add_argument("--out", type=Path, default=Path(
        "backend/tests/fixtures/lbank-postmortem/placebo_2026-12-09.json"
    ))
    args = parser.parse_args()

    rows = load_export(args.csv)
    positions = fifo_positions(rows)
    klines = {
        symbol: load_klines(args.klines, symbol)
        for symbol in {position["symbol"] for position in positions}
        if (args.klines / f"perp_klines_{symbol}.json").exists()
    }
    arms = ["entry_time", "random_stop"] if args.arms == "both" else [args.arms]
    variants = (["all_rules_2pct", "stop_2pct"] if args.variants == "both"
                else [args.variants])
    report: dict = {
        "generated": "2026-12-09",
        "seed": args.seed,
        "runs": args.runs,
        "dataset": {
            "csv": str(args.csv),
            "rows": len(rows),
            "positions": len(positions),
            "symbols": len({position["symbol"] for position in positions}),
            "klines_dir": str(args.klines),
            "klines_symbols": len(klines),
        },
        "arms": {},
    }
    for arm in arms:
        report["arms"][arm] = {}
        for variant in variants:
            result = run_placebo(
                positions, klines,
                variant=variant, runs=args.runs, seed=args.seed, arm=arm,
            )
            report["arms"][arm][variant] = result
            verdict = (
                "BEATS p95" if result["real_percentile_gross"] > 95.0
                else "inside placebo"
            )
            print(
                f"{arm:12s} {variant:14s} real gross {result['real_gross']:>8.2f} "
                f"(net {result['real_net']:>8.2f}) | placebo median "
                f"{result['gross']['median']:>8.2f} p95 {result['gross']['p95']:>8.2f} "
                f"| percentile {result['real_percentile_gross']:>5.1f} -> {verdict}"
            )
    _write_json(args.out, report)
    print(f"report written: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
