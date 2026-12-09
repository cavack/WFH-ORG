#!/usr/bin/env python3
"""Build a Backtest Lab bundle from the LBank post-mortem dataset.

Turns the executed LBank USDT-perp short positions (LBank futures export
CSV) plus MEXC USDT-perp M5 klines into an unsigned, hash-bound Backtest
Lab bundle for one rule variant, and — unless --no-replay — runs the
canonical Lab replay in-process and prints the reconciliation against
the shared-engine scan totals.

Outputs (under --out-dir, default backend/tests/fixtures/lbank-postmortem/bundles/<variant>/):
  bundle_<variant>.json   unsigned BacktestLabRequest payload (HMAC "0"*64;
                          attest with scripts/sign_backtest_bundle.py)
  manifest_<variant>.json dataset manifest / provenance sidecar
  build_report_<variant>.json builder counts + scan totals + Lab replay totals

Usage:
  PYTHONPATH=backend/src:. python scripts/build_lbank_backtest_bundle.py \
      --csv backend/tests/fixtures/lbank-postmortem/lbank-perps-postmortem-2026-12-08.csv \
      --klines backend/tests/fixtures/lbank-postmortem/klines \
      --variant stop_2pct --out-dir /tmp/lbank-bundles

The dataset files default to the in-repo fixture. Point --csv/--klines at
the full capture (~/workspace/lbank-perps-postmortem-2026-12-08.csv and
~/workspace/lbank_hist/) to reproduce the full-dataset run; the fixture
is trimmed to the bars inside a position window and reproduces the same
totals exactly.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend" / "src"))

from waterfallhunter.core.lbank_bundle import VARIANTS, build_lbank_bundle
from waterfallhunter.routes_backtest_lab import BacktestLabRequest, _run_replay


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=Path(
        "backend/tests/fixtures/lbank-postmortem/lbank-perps-postmortem-2026-12-08.csv"
    ))
    parser.add_argument("--klines", type=Path, default=Path(
        "backend/tests/fixtures/lbank-postmortem/klines"
    ))
    parser.add_argument("--variant", choices=sorted(VARIANTS), default="stop_2pct")
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--no-replay", action="store_true")
    args = parser.parse_args()

    out_dir = args.out_dir or Path(
        "backend/tests/fixtures/lbank-postmortem/bundles", args.variant
    )
    bundle = build_lbank_bundle(
        csv_path=args.csv, klines_dir=args.klines, variant=args.variant
    )
    _write_json(out_dir / f"bundle_{args.variant}.json", bundle["request"])
    _write_json(out_dir / f"manifest_{args.variant}.json", bundle["manifest"])
    report = dict(bundle["build_report"])
    if not args.no_replay:
        request = BacktestLabRequest.model_validate(bundle["request"])
        response = _run_replay(request)
        portfolio = response.portfolio_report
        lab_gross = sum(
            item["realized_pnl"] + item["exit_cost"]
            for item in portfolio["closed_positions"]
        )
        lab_net = portfolio["final_cash_equity"] - portfolio["initial_equity"]
        report["lab_replay"] = {
            "gross_pnl": round(lab_gross, 2),
            "net_pnl": round(lab_net, 2),
            "capacity_reject_count": portfolio["capacity_reject_count"],
            "closed_positions": len(portfolio["closed_positions"]),
            "liquidations": sum(
                1
                for item in portfolio["closed_positions"]
                if item["exit_reason"] == "ISOLATED_LIQUIDATION"
            ),
            "maximum_drawdown_rate": portfolio["maximum_drawdown_rate"],
            "replay_sha256": portfolio["replay_sha256"],
            "strategy_equivalent": response.strategy_equivalent,
        }
    _write_json(out_dir / f"build_report_{args.variant}.json", report)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
