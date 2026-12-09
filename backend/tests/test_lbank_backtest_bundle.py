"""Acceptance tests for the LBank post-mortem backtest bundles.

The fixture replays the executed LBank USDT-perp short positions
(Sep 14-Oct 14 2026, 209 export rows, 143 FIFO positions) against MEXC
USDT-perp M5 klines trimmed to the bars inside a position window
(1,784 bars, copied verbatim from the full capture).

Acceptance numbers come from the post-mortem counterfactual test
(docs: lbank-perps-postmortem-2026-12-08.md): a 2% stop makes the period
+45.41 USDT and a 3% stop +33.27, gross of the 20.04 USDT export fees,
with zero liquidations at leverage 5x or below. If this test disagrees,
the rule implementation is wrong, not the test.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from waterfallhunter.core.lbank_bundle import (
    VARIANTS,
    build_lbank_bundle,
    build_plan,
    per_symbol_tick,
)
from waterfallhunter.core.lbank_replay import (
    fifo_positions,
    load_export,
    load_klines,
    replay_all_variants,
    replay_variant,
)
from waterfallhunter.routes_backtest_lab import (
    BacktestLabRequest,
    _run_replay,
    backtest_attestation_sha256,
)
from waterfallhunter.core.canonical_json import canonical_json_bytes
import hashlib

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "lbank-postmortem"
CSV_PATH = FIXTURE_DIR / "lbank-perps-postmortem-2026-12-08.csv"
KLINES_DIR = FIXTURE_DIR / "klines"
TEST_HMAC_KEY = "test-only-hmac-key-at-least-32-bytes-long"


def _load():
    rows = load_export(CSV_PATH)
    positions = fifo_positions(rows)
    klines = {
        symbol: load_klines(KLINES_DIR, symbol)
        for symbol in {position["symbol"] for position in positions}
        if (KLINES_DIR / f"perp_klines_{symbol}.json").exists()
    }
    return rows, positions, klines


def test_fifo_reconstruction_matches_export() -> None:
    rows, positions, _klines = _load()
    assert len(rows) == 209
    assert len(positions) == 143
    assert len({position["symbol"] for position in positions}) == 48
    assert sum(position["actual_pnl"] for position in positions) == pytest.approx(
        -156.69, abs=0.01
    )
    assert sum(position["fee"] for position in positions) == pytest.approx(
        20.04, abs=0.01
    )
    assert sum(position["actual_pnl"] for position in positions) == pytest.approx(
        sum(row["realized_pnl"] for row in rows), abs=0.01
    )


def test_stop_counterfactuals_reproduce_postmortem() -> None:
    _rows, positions, klines = _load()
    variants = replay_all_variants(positions, klines)
    assert variants["baseline_no_rules"]["total_pnl"] == pytest.approx(
        -156.69, abs=0.01
    )
    assert variants["stop_1pct"]["total_pnl"] == pytest.approx(17.09, abs=0.01)
    assert variants["stop_2pct"]["total_pnl"] == pytest.approx(45.41, abs=0.01)
    assert variants["stop_3pct"]["total_pnl"] == pytest.approx(33.27, abs=0.01)
    assert variants["stop_5pct"]["total_pnl"] == pytest.approx(-39.45, abs=0.01)
    assert variants["stop_8pct"]["total_pnl"] == pytest.approx(-98.77, abs=0.01)
    assert variants["stop_2pct"]["net_pnl"] == pytest.approx(25.36, abs=0.005)
    assert variants["stop_3pct"]["net_pnl"] == pytest.approx(13.23, abs=0.01)


def test_perturbation_table_is_recomputed_not_hardcoded() -> None:
    """±25% perturbation of the all-rules bundle (base 2% stop / 2h hold,
    +56.14): the table in docs/backtest-two-mode-design.md §2.6 used to
    exist only in the doc — it was reproduced by monkeypatching the
    module global (audit 2026-12-09). replay_variant now takes a
    max_hold_seconds parameter so the hold rows are a real call.

    Values re-verified 2026-12-09 after the second Codex round
    (PR #58): the full-bar-coverage fix (P1) stops the scan using a
    straddling bar's post-cutoff values, so the time-stop exits move
    to the last fully-covered bar's close and the base fell from
    +75.35 to +56.14; every perturbation row moved with it.
    """
    _rows, positions, klines = _load()

    def _all_rules(**overrides):
        kwargs = {
            "stop_pct": 2.0,
            "leverage": 5.0,
            "cooldown": True,
            "time_stop": True,
        }
        kwargs.update(overrides)
        return replay_variant(positions, klines, **kwargs)

    assert _all_rules()["total_pnl"] == pytest.approx(56.14, abs=0.01)
    assert _all_rules(stop_pct=1.5)["total_pnl"] == pytest.approx(
        53.47, abs=0.01
    )
    assert _all_rules(stop_pct=2.5)["total_pnl"] == pytest.approx(
        64.20, abs=0.01
    )
    assert _all_rules(max_hold_seconds=90 * 60)["total_pnl"] == pytest.approx(
        43.03, abs=0.01
    )
    assert _all_rules(max_hold_seconds=150 * 60)["total_pnl"] == pytest.approx(
        79.36, abs=0.01
    )


def test_stop_cap_and_leverage_cap_are_shared_constants() -> None:
    """Audit 2026-12-09 (F2): the 3% stop cap / 2% preferred stop /
    5x leverage cap used to be literal copies in the decision gate and
    the bundle. A cap change would have silently left the copies
    behind. The policy and bundle now import the shared constants;
    this test pins the equality."""
    from waterfallhunter.core.entry_decision import EntryDecisionPolicy
    from waterfallhunter.core.lbank_bundle import (
        BASELINE_PLAN_STOP_PCT,
        LEVERAGE_CAP,
    )
    from waterfallhunter.core.position_calculator import (
        MAX_STOP_DISTANCE_PCT,
        PREFERRED_STOP_DISTANCE_PCT,
    )
    from waterfallhunter.core.risk_manager import MAX_LEVERAGE

    policy = EntryDecisionPolicy()
    assert policy.maximum_stop_distance_pct == MAX_STOP_DISTANCE_PCT
    assert policy.preferred_stop_distance_pct == PREFERRED_STOP_DISTANCE_PCT
    assert BASELINE_PLAN_STOP_PCT == MAX_STOP_DISTANCE_PCT
    assert LEVERAGE_CAP == MAX_LEVERAGE
    assert VARIANTS["stop_3pct"]["stop_pct"] == MAX_STOP_DISTANCE_PCT
    assert VARIANTS["stop_2pct"]["stop_pct"] == PREFERRED_STOP_DISTANCE_PCT
    assert VARIANTS["all_rules_2pct"]["stop_pct"] == PREFERRED_STOP_DISTANCE_PCT


def test_tiered_liquidation_price_is_pinned() -> None:
    """Audit 2026-12-09 (Area 7): the design doc's "~19.2%" tiered
    liquidation price at 5x was doc-only. The canonical planner's
    tiered formula (maintenance 0.5% + liquidation fee 0.2% on the
    5x isolated margin) puts liquidation 19.17% above entry — inside
    the 20% simple 100/leverage threshold, as expected."""
    _rows, positions, _klines = _load()
    position = positions[0]
    plan = build_plan(
        position,
        signal_id="test-tiered-liq",
        plan_stop_pct=3.0,
        tick=per_symbol_tick([position])[position["symbol"]],
        initial_equity=10_000.0,
    )
    adverse_pct = (
        plan["liquidation_price"] / position["entry_price"] - 1
    ) * 100
    assert adverse_pct == pytest.approx(19.17, abs=0.01)


def test_leverage_cap_avoids_all_liquidations() -> None:
    _rows, positions, klines = _load()
    for leverage, expected in ((5.0, 0), (8.0, 4), (10.0, 4), (11.0, 7)):
        result = replay_variant(
            positions,
            klines,
            stop_pct=None,
            leverage=leverage,
            cooldown=False,
            time_stop=False,
        )
        assert result["liquidations"] == expected, leverage
    stopped = replay_variant(
        positions,
        klines,
        stop_pct=2.0,
        leverage=5.0,
        cooldown=False,
        time_stop=False,
    )
    assert stopped["liquidations"] == 0
    unprotected = replay_variant(
        positions,
        klines,
        stop_pct=None,
        leverage=5.0,
        cooldown=False,
        time_stop=False,
    )
    assert unprotected["liquidations"] == 0
    assert max(
        outcome["max_adverse_pct"] or 0.0
        for outcome in unprotected["outcomes"]
    ) == pytest.approx(16.06, abs=0.01)


def test_cooldown_and_time_stop_add_attribution() -> None:
    _rows, positions, klines = _load()
    variants = replay_all_variants(positions, klines)
    assert variants["stop_2pct_cooldown"]["total_pnl"] == pytest.approx(
        77.06, abs=0.01
    )
    assert variants["stop_2pct_time_stop"]["total_pnl"] == pytest.approx(
        31.10, abs=0.01
    )
    assert variants["all_rules_2pct"]["total_pnl"] == pytest.approx(
        56.14, abs=0.01
    )
    assert variants["all_rules_3pct"]["total_pnl"] == pytest.approx(
        60.24, abs=0.01
    )
    assert variants["all_rules_2pct"]["suppressed"] == 15
    assert variants["all_rules_2pct"]["liquidations"] == 0


def test_plans_reproduce_executed_size_at_5x() -> None:
    _rows, positions, klines = _load()
    ticks = per_symbol_tick(positions)
    for position in positions:
        plan = build_plan(
            position,
            signal_id="test-signal",
            plan_stop_pct=2.0,
            tick=ticks[position["symbol"]],
            initial_equity=10_000.0,
        )
        assert plan["status"] == "READY"
        assert plan["system_leverage"] == 5.0
        assert plan["quantity_contracts"] == pytest.approx(
            position["quantity"], abs=1e-9
        )
        assert plan["strategy_equivalent"] is False


def _replay_variant(variant: str) -> tuple[dict, dict]:
    bundle = build_lbank_bundle(
        csv_path=CSV_PATH, klines_dir=KLINES_DIR, variant=variant
    )
    request = BacktestLabRequest.model_validate(bundle["request"])
    response = _run_replay(request)
    return bundle, response.model_dump(mode="json")


def _admitted_scan(bundle: dict, skipped_position_ids: set[str]) -> tuple[float, float]:
    gross = 0.0
    fees = 0.0
    for row in bundle["request"]["signal_rows"]:
        position_id = "lbank-pos-" + row["signal_id"].rsplit("-", 1)[1]
        if position_id in skipped_position_ids or row["event"] == "SUPPRESSED":
            continue
        gross += row["pnl_gross"]
        fees += row["fee"]
    return gross, fees


@pytest.mark.parametrize("variant", ["baseline", "stop_2pct", "stop_3pct", "all_rules_2pct"])
def test_lab_replay_reconciles_with_scan(variant: str) -> None:
    bundle, response = _replay_variant(variant)
    report = response["portfolio_report"]
    assert response["strategy_equivalent"] is False
    assert response["claims_allowed"] is False
    assert response["promotion_allowed"] is False
    assert len(bundle["request"]["events"]) <= 5_000
    assert len(bundle["request"]["signal_rows"]) <= 5_000
    skipped_ids = {
        item["position_id"] for item in report["skipped_signals"]
    }
    assert all(
        item["reason"] == "PORTFOLIO_SLOT_CAP_REACHED"
        for item in report["skipped_signals"]
    )
    assert not any(
        item["exit_reason"] == "ISOLATED_LIQUIDATION"
        for item in report["closed_positions"]
    )
    admitted_gross, admitted_fees = _admitted_scan(bundle, skipped_ids)
    lab_gross = sum(
        item["realized_pnl"] + item["exit_cost"]
        for item in report["closed_positions"]
    )
    lab_net = report["final_cash_equity"] - report["initial_equity"]
    assert lab_gross == pytest.approx(admitted_gross, abs=0.01)
    assert lab_net == pytest.approx(admitted_gross - admitted_fees, abs=0.01)
    # The scan totals themselves are the post-mortem acceptance numbers.
    assert bundle["build_report"]["scan_total_pnl"] == pytest.approx(
        {"baseline": -156.69, "stop_2pct": 45.41, "stop_3pct": 33.27,
         "all_rules_2pct": 56.14}[variant],
        abs=0.01,
    )


def test_bundle_manifest_and_attestation() -> None:
    bundle = build_lbank_bundle(
        csv_path=CSV_PATH, klines_dir=KLINES_DIR, variant="stop_2pct"
    )
    material = bundle["manifest"]
    assert bundle["request"]["dataset_manifest_hash"] == hashlib.sha256(
        canonical_json_bytes(material)
    ).hexdigest()
    assert material["execution_cost_complete"] is False
    assert material["source_csv"]["rows"] == 209
    assert material["positions"] == 143
    request = BacktestLabRequest.model_validate(bundle["request"])
    digest = backtest_attestation_sha256(
        request, artifact_hmac_key=TEST_HMAC_KEY
    )
    assert digest != "0" * 64
    assert backtest_attestation_sha256(
        request, artifact_hmac_key=TEST_HMAC_KEY
    ) == digest


def test_unknown_variant_rejected() -> None:
    with pytest.raises(ValueError, match="unknown variant"):
        build_lbank_bundle(
            csv_path=CSV_PATH, klines_dir=KLINES_DIR, variant="nope"
        )


def test_variants_known() -> None:
    assert set(VARIANTS) == {
        "baseline",
        "stop_2pct",
        "stop_3pct",
        "all_rules_2pct",
        "all_rules_3pct",
    }
