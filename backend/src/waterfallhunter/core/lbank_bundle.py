"""Build Backtest Lab bundles from the LBank post-mortem dataset.

The builder turns the executed LBank USDT-perp short positions (209 export
rows, 143 FIFO positions, Sep 14-Oct 14 2026) plus MEXC USDT-perp M5 klines
into a Backtest Lab bundle: one OPEN/MARK/CLOSE event series per position,
each OPEN carrying a complete hash-bound plan from the canonical planner
(`core.execution_planning.build_short_paper_execution_plan`).

The exits are decided by the SHARED rule engine in core/ — the same code
the live outcome recorder uses (`core.lbank_replay`, which calls
`core.position_settlement`, `core.risk_manager`, `core.symbol_cooldown`,
`core.lbank_signal_outcome`). Nothing here re-implements a rule.

Honest reconstruction choices (see docs/backtest-lbank-postmortem-design.md):
- The bundle replays EXECUTED positions, so the plan's size is solved to
  reproduce the executed quantity (the risk-rate input is inverted per
  position); the question under test is the risk rules' effect on executed
  positions, not a sizing rule.
- The plan's TP1/TP2 are fixed 1R/2R levels (the export carries no TP
  levels); the replay never uses them — exits are explicit CLOSE events.
- The plan's modeled cost rates are zero because the export's actual fees
  are charged on the CLOSE event; charging both would double-count.
- Constraints are reconstructed per position (observed at the open time,
  valid one day), not live-observed; the provenance sidecar says so.
- The per-symbol tick is the smallest power of ten that reproduces the
  export's prices exactly (entry decimals + 2 for the stop/TP arithmetic).
- Funding is unknown (the export has no funding column), so no FUNDING
  events are emitted and `execution_cost_complete` is false.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from waterfallhunter.core.canonical_json import canonical_json_bytes
from waterfallhunter.core.execution_planning import (
    ExecutionCostPolicy,
    MaintenanceMarginTier,
    PortfolioCapacity,
    PriceBand,
    RawShortLevels,
    RiskPolicy,
    SafeLeverageBounds,
    ValidatedMarketConstraints,
    build_short_paper_execution_plan,
    conservative_short_levels,
)
from waterfallhunter.core.lbank_replay import (
    _bar_containing,
    fifo_positions,
    load_export,
    load_klines,
    replay_variant,
)
from waterfallhunter.core.position_calculator import MAX_STOP_DISTANCE_PCT
from waterfallhunter.core.risk_manager import MAX_LEVERAGE
from waterfallhunter.routes_backtest_lab import BacktestLabRequest

BUILDER_VERSION = "lbank_bundle_builder_v1"
CLUSTER_ID = "MEME_HIGH_BETA"
INITIAL_EQUITY = 10_000.0
LEVERAGE_CAP = float(MAX_LEVERAGE)
# The plan's stop when a variant applies no stop exit (baseline): the
# decision-contract cap. The replay never consults the plan's stop — exits
# are explicit CLOSE events — so the baseline differs from the 3% variant
# only in its exits, not its plans. (Audit 2026-12-09: this used to be a
# literal 3.0 copy of the cap; it now imports the shared constant. Note
# the plan stop is still fictional in the sense that the replay applies
# no stop to the baseline — see docs/backtest-two-mode-design.md §2.5.)
BASELINE_PLAN_STOP_PCT = MAX_STOP_DISTANCE_PCT

VARIANTS: dict[str, dict[str, Any]] = {
    "baseline": {
        "stop_pct": None,
        "leverage": LEVERAGE_CAP,
        "cooldown": False,
        "time_stop": False,
    },
    "stop_2pct": {
        "stop_pct": 2.0,
        "leverage": LEVERAGE_CAP,
        "cooldown": False,
        "time_stop": False,
    },
    "stop_3pct": {
        "stop_pct": 3.0,
        "leverage": LEVERAGE_CAP,
        "cooldown": False,
        "time_stop": False,
    },
    "all_rules_2pct": {
        "stop_pct": 2.0,
        "leverage": LEVERAGE_CAP,
        "cooldown": True,
        "time_stop": True,
    },
    "all_rules_3pct": {
        "stop_pct": 3.0,
        "leverage": LEVERAGE_CAP,
        "cooldown": True,
        "time_stop": True,
    },
}


def _significant_decimals(value: float) -> int:
    """Significant decimal places of a price (trailing zeros stripped)."""
    normalized = Decimal(str(value)).normalize()
    return max(0, -normalized.as_tuple().exponent)


def per_symbol_tick(positions: list[dict]) -> dict[str, float]:
    """Smallest tick reproducing each symbol's prices exactly.

    Entry decimals + 2: the stop/TP levels multiply the entry by
    (1 +/- stop_pct), which needs two more decimal places.
    """
    decimals: dict[str, int] = {}
    for position in positions:
        symbol = position["symbol"]
        decimals[symbol] = max(
            decimals.get(symbol, 0),
            _significant_decimals(position["entry_price"]),
        )
    return {
        symbol: float(Decimal(1).scaleb(-(places + 2)))
        for symbol, places in decimals.items()
    }


def _expected_levels(entry: float, stop_pct: float, tick: float) -> dict[str, float]:
    return conservative_short_levels(
        entry=entry,
        tp1=entry * (1 - stop_pct / 100.0),
        tp2=entry * (1 - 2 * stop_pct / 100.0),
        stop=entry * (1 + stop_pct / 100.0),
        tick_size=tick,
    )


def build_plan(
    position: dict,
    *,
    signal_id: str,
    plan_stop_pct: float,
    tick: float,
    initial_equity: float,
) -> dict[str, Any]:
    """Build the canonical plan for one executed position.

    The requested risk rate is inverted so the planner's quantity equals
    the executed quantity (a 1e-6 absolute guard defeats float flooring
    at the quantity step). The plan is asserted READY, 5x, and sized
    exactly to the executed quantity; any failure aborts the build.
    """
    entry = position["entry_price"]
    quantity = position["quantity"]
    open_time = position["open_time"]
    symbol = position["symbol"]
    base = symbol[: -len("USDT")]
    levels = _expected_levels(entry, plan_stop_pct, tick)
    risk_per_contract = levels["stop"] - levels["entry"]  # zero modeled costs
    # Invert the planner's sizing so its quantity equals the executed one.
    # The guard is an ABSOLUTE +1e-6 coins: a relative guard overshoots the
    # quantity step (0.01) on the largest positions (PEPE, ~11M coins).
    # 1e-6 is far above float round-trip noise (~1e-9 at 1e7 coins) and far
    # below the step, so the floor lands exactly on the executed quantity.
    requested_risk_rate = (
        (quantity + 1e-6) * risk_per_contract / initial_equity
    )
    constraints = ValidatedMarketConstraints.create(
        canonical_symbol=f"{symbol}-PERP",
        venue_symbol=f"{base}/USDT:USDT",
        tick_size=tick,
        quantity_step=0.01,
        contract_size=1.0,
        min_quantity=0.1,
        min_notional=5.0,
        maximum_leverage=LEVERAGE_CAP,
        price_band=PriceBand(minimum=entry * 0.5, maximum=entry * 2.0),
        maintenance_margin_tiers=(
            MaintenanceMarginTier(
                notional_floor=0.0,
                maintenance_margin_rate=0.005,
            ),
        ),
        liquidation_fee_rate=0.002,
        funding_semantics="timestamped_8h",
        constraints_observed_at=open_time,
        expires_at=open_time + 86_400,
    )
    costs = ExecutionCostPolicy.create(
        taker_fee_rate=0.0,
        maker_fee_rate=0.0,
        entry_slippage_p95_rate=0.0,
        exit_slippage_p95_rate=0.0,
        expected_funding_rate=0.0,
        liquidation_buffer_rate=0.0,
    )
    bounds = SafeLeverageBounds.create(
        exchange_max=LEVERAGE_CAP,
        maintenance_liquidation=LEVERAGE_CAP,
        volatility=LEVERAGE_CAP,
        liquidity_slippage=LEVERAGE_CAP,
        evidence_uncertainty=LEVERAGE_CAP,
        portfolio_open_risk=LEVERAGE_CAP,
        product_max=LEVERAGE_CAP,
    )
    plan = build_short_paper_execution_plan(
        signal_id=signal_id,
        cluster_id=CLUSTER_ID,
        evaluation_time=open_time,
        constraints=constraints,
        expected_constraints_hash=constraints.constraints_hash,
        cost_policy=costs,
        risk_policy=RiskPolicy.v1(),
        portfolio=PortfolioCapacity(
            cash_equity=initial_equity, unrealized_pnl=0.0
        ),
        leverage_bounds=bounds,
        requested_risk_rate=requested_risk_rate,
        raw_levels=RawShortLevels(
            entry=entry,
            tp1=entry * (1 - plan_stop_pct / 100.0),
            tp2=entry * (1 - 2 * plan_stop_pct / 100.0),
            stop=entry * (1 + plan_stop_pct / 100.0),
        ),
    )
    if plan.get("status") != "READY":
        raise ValueError(
            f"plan blocked for {symbol} @ {open_time}: {plan.get('reason_codes')}"
        )
    if plan.get("system_leverage") != LEVERAGE_CAP:
        raise ValueError(
            f"plan leverage {plan.get('system_leverage')} != cap {LEVERAGE_CAP}"
        )
    if abs(float(plan["quantity_contracts"]) - quantity) > 1e-9:
        raise ValueError(
            f"plan quantity {plan['quantity_contracts']} != executed {quantity}"
        )
    if plan["levels"] != levels:
        raise ValueError(
            f"plan levels {plan['levels']} != expected {levels}"
        )
    return plan


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_lbank_bundle(
    *,
    csv_path: str | Path,
    klines_dir: str | Path,
    variant: str,
    initial_equity: float = INITIAL_EQUITY,
) -> dict[str, Any]:
    """Build an unsigned Backtest Lab bundle for one rule variant."""
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant!r}; known: {sorted(VARIANTS)}")
    spec = VARIANTS[variant]
    stop_pct = spec["stop_pct"]
    csv_path = Path(csv_path)
    klines_dir = Path(klines_dir)
    rows = load_export(csv_path)
    positions = fifo_positions(rows)
    ticks = per_symbol_tick(positions)
    klines: dict[str, list] = {}
    for symbol in {position["symbol"] for position in positions}:
        path = klines_dir / f"perp_klines_{symbol}.json"
        if path.exists():
            klines[symbol] = load_klines(klines_dir, symbol)
    result = replay_variant(
        positions,
        klines,
        stop_pct=stop_pct,
        leverage=spec["leverage"],
        cooldown=spec["cooldown"],
        time_stop=spec["time_stop"],
    )
    plan_stop_pct = (
        stop_pct if stop_pct is not None else BASELINE_PLAN_STOP_PCT
    )
    events: list[dict[str, Any]] = []
    signal_rows: list[dict[str, Any]] = []
    mark_count = 0
    opened = 0
    for outcome in result["outcomes"]:
        position = positions[outcome["position_index"]]
        symbol = position["symbol"]
        open_time = position["open_time"]
        row: dict[str, Any] = {
            "signal_id": f"lbank-{symbol}-{open_time}-{outcome['position_index']:03d}",
            "signal_triggered_at": open_time,
            "symbol": symbol,
            "cluster_id": CLUSTER_ID,
            "variant": variant,
            "entry_price": position["entry_price"],
            "quantity": position["quantity"],
            "event": outcome["event"],
            "exit_price": outcome.get("exit_price"),
            "exit_time": outcome.get("exit_time"),
            "pnl_gross": outcome["pnl"],
            "fee": outcome["fee"],
            "liquidated": outcome["liquidated"],
            "max_adverse_pct": outcome.get("max_adverse_pct"),
        }
        if outcome["event"] == "SUPPRESSED":
            row["suppression"] = outcome["suppression"]
            signal_rows.append(row)
            continue
        opened += 1
        signal_rows.append(row)
        bars = klines.get(symbol)
        signal_id = row["signal_id"]
        plan = build_plan(
            position,
            signal_id=signal_id,
            plan_stop_pct=plan_stop_pct,
            tick=ticks[symbol],
            initial_equity=initial_equity,
        )
        position_id = f"lbank-pos-{outcome['position_index']:03d}"
        events.append(
            {
                "event_id": f"open-{outcome['position_index']:03d}",
                "occurred_at": open_time,
                "event_type": "OPEN",
                "position_id": position_id,
                "signal_id": signal_id,
                "cluster_id": CLUSTER_ID,
                "execution_plan": plan,
            }
        )
        exit_time = outcome["exit_time"]
        if bars is not None:
            open_idx = _bar_containing(bars, open_time)
            exit_idx = _bar_containing(bars, exit_time)
            if open_idx is not None and exit_idx is not None:
                for bar_idx in range(open_idx + 1, exit_idx):
                    bar_ts_ms, _high, _low, close = bars[bar_idx]
                    events.append(
                        {
                            "event_id": (
                                f"mark-{outcome['position_index']:03d}-"
                                f"{bar_idx - open_idx:04d}"
                            ),
                            "occurred_at": bar_ts_ms // 1000,
                            "event_type": "MARK",
                            "position_id": position_id,
                            "price": close,
                            "exit_cost": 0.0,
                        }
                    )
                    mark_count += 1
        events.append(
            {
                "event_id": f"close-{outcome['position_index']:03d}",
                "occurred_at": exit_time,
                "event_type": "CLOSE",
                "position_id": position_id,
                "price": outcome["exit_price"],
                "exit_cost": outcome["fee"],
            }
        )
    manifest_material = {
        "contract_version": "lbank_backtest_dataset_v1",
        "builder_version": BUILDER_VERSION,
        "variant": variant,
        "variant_spec": spec,
        "initial_equity": initial_equity,
        "source_csv": {
            "path": csv_path.name,
            "sha256": _sha256_file(csv_path),
            "rows": len(rows),
        },
        "source_klines": {
            "directory": klines_dir.name,
            "symbols": sorted(klines),
            "sha256": {
                symbol: _sha256_file(
                    klines_dir / f"perp_klines_{symbol}.json"
                )
                for symbol in sorted(klines)
            },
        },
        "positions": len(positions),
        "rules": {
            "stop_pct": stop_pct,
            "leverage_cap": LEVERAGE_CAP,
            "cooldown": spec["cooldown"],
            "time_stop": spec["time_stop"],
            "time_stop_seconds": 7200 if spec["time_stop"] else None,
        },
        "execution_cost_complete": False,
        "notes": (
            "MEXC USDT-perp M5 klines proxy LBank prices (LBank publishes no "
            "futures klines). Three symbols have no MEXC perp and are counted "
            "at actual P&L. Funding is unknown: no FUNDING events."
        ),
    }
    manifest_hash = hashlib.sha256(
        canonical_json_bytes(manifest_material)
    ).hexdigest()
    request = {
        "contract_version": "backtest_lab_request_v1",
        "artifact_key_id": "wfh-backtest-hmac-v1",
        "artifact_hmac_sha256": "0" * 64,
        "dataset_manifest_hash": manifest_hash,
        "initial_equity": initial_equity,
        "events": events,
        "signal_rows": signal_rows,
    }
    # The request must validate under the Lab contract before it is returned.
    BacktestLabRequest.model_validate(request)
    build_report = {
        "builder_version": BUILDER_VERSION,
        "variant": variant,
        "positions": len(positions),
        "opened": opened,
        "suppressed": result["suppressed"],
        "events": len(events),
        "marks": mark_count,
        "signal_rows": len(signal_rows),
        "scan_total_pnl": result["total_pnl"],
        "scan_total_fees": result["total_fees"],
        "scan_net_pnl": result["net_pnl"],
        "scan_liquidations": result["liquidations"],
        "scan_stopped": result["stopped"],
        "scan_time_stopped": result["time_stopped"],
        "dataset_manifest_hash": manifest_hash,
    }
    return {
        "request": request,
        "manifest": manifest_material,
        "build_report": build_report,
    }


def trim_klines_for_positions(
    positions: list[dict],
    klines_dir: str | Path,
    out_dir: str | Path,
) -> dict[str, int]:
    """Write trimmed klines (only bars inside a position window) per symbol.

    Bars are copied verbatim from the source capture; the trim keeps the
    open bar through the close bar of every position for that symbol.
    Returns the bar count written per symbol.
    """
    klines_dir = Path(klines_dir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    for symbol in sorted({position["symbol"] for position in positions}):
        source = klines_dir / f"perp_klines_{symbol}.json"
        if not source.exists():
            continue
        bars = load_klines(klines_dir, symbol)
        needed: set[int] = set()
        for position in positions:
            if position["symbol"] != symbol:
                continue
            open_idx = _bar_containing(bars, position["open_time"])
            close_idx = _bar_containing(bars, position["close_time"])
            if open_idx is not None and close_idx is not None:
                needed.update(range(open_idx, close_idx + 1))
        ordered = sorted(needed)
        # load_klines returns bars parallel to the raw arrays, so the bar
        # index IS the raw row index.
        raw = json.loads(source.read_text(encoding="utf-8"))
        trimmed = {
            key: [raw[key][idx] for idx in ordered]
            for key in ("time", "open", "high", "low", "close", "vol")
        }
        (out_dir / f"perp_klines_{symbol}.json").write_text(
            json.dumps(trimmed), encoding="utf-8"
        )
        counts[symbol] = len(ordered)
    return counts
