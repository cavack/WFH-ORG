import asyncio
import json
import sqlite3

import pytest

from schema_test_support import migrate_test_database
from signal_metadata_test_support import strict_signal_metadata
from waterfallhunter.core.db import DBAdapter
from waterfallhunter.core.lbank_signal_ledger import LBankSignalLedger
from waterfallhunter.core.lbank_signal_outcome import (
    LBankSignalOutcomeEvaluator,
    LBankSignalOutcomeStore,
    LBankSignalSettlementWorker,
    MINUTE_MS,
)


SYMBOL = "OUTCOME/USDT:USDT"


def _signal(triggered_at=1_700_000_010):
    return {
        "id": 1,
        "symbol": SYMBOL,
        "triggered_at": triggered_at,
        "entry_price": 100.0,
        "stop_loss": 102.0,
        "take_profit_1": 98.0,
        "take_profit_2": 96.0,
        "trigger_metrics_json": json.dumps(
            {
                "exchange": "binance",
                "mapped_symbol": SYMBOL,
            }
        ),
    }


def _candles(signal, horizon_seconds=86_400):
    trigger_ms = signal["triggered_at"] * 1000
    first = trigger_ms // MINUTE_MS * MINUTE_MS
    start = (
        trigger_ms
        if trigger_ms % MINUTE_MS == 0
        else first + MINUTE_MS
    )
    end = start + horizon_seconds * 1000
    return [
        [timestamp, 100.0, 100.5, 99.5, 100.0, 1.0]
        for timestamp in range(first, end, MINUTE_MS)
    ]


def _replace(candles, timestamp, *, high, low):
    index = next(
        index
        for index, row in enumerate(candles)
        if row[0] == timestamp
    )
    candles[index] = [timestamp, 100.0, high, low, 100.0, 1.0]


def _observation_start(signal):
    trigger_ms = signal["triggered_at"] * 1000
    return (
        trigger_ms
        if trigger_ms % MINUTE_MS == 0
        else (trigger_ms // MINUTE_MS + 1) * MINUTE_MS
    )


def test_no_level_hit_uses_exact_full_observation_window():
    signal = _signal()
    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal,
        _candles(signal),
    )

    assert outcome["status"] == "NO_LEVEL_HIT_24H"
    assert outcome["observed_candles"] == 1440
    assert outcome["expected_candles"] == 1440
    assert outcome["observation_ended_at"] - outcome[
        "observation_started_at"
    ] == 86_400


def test_trigger_minute_touch_is_not_guessed():
    signal = _signal()
    candles = _candles(signal)
    _replace(
        candles,
        candles[0][0],
        high=100.5,
        low=97.0,
    )

    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal,
        candles,
    )

    assert outcome["status"] == "UNRESOLVABLE_TRIGGER_MINUTE"


def test_same_candle_stop_and_target_is_ambiguous():
    signal = _signal()
    candles = _candles(signal)
    timestamp = _observation_start(signal) + 5 * MINUTE_MS
    _replace(
        candles,
        timestamp,
        high=103.0,
        low=95.0,
    )

    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal,
        candles,
    )

    assert outcome["status"] == "AMBIGUOUS_INTRACANDLE_PATH"
    assert outcome["first_stop_at"] == timestamp // 1000
    assert outcome["first_tp2_at"] == timestamp // 1000


def test_tp1_then_later_stop_preserves_order():
    signal = _signal()
    candles = _candles(signal)
    start = _observation_start(signal)
    _replace(
        candles,
        start + 5 * MINUTE_MS,
        high=100.5,
        low=97.0,
    )
    _replace(
        candles,
        start + 8 * MINUTE_MS,
        high=103.0,
        low=99.0,
    )

    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal,
        candles,
    )

    assert outcome["status"] == "TP1_THEN_STOP"
    assert outcome["first_tp1_at"] < outcome["first_stop_at"]


def test_missing_candle_is_recorded_as_incomplete_data():
    signal = _signal()
    candles = _candles(signal)
    del candles[100]

    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal,
        candles,
    )

    assert outcome["status"] == "DATA_INCOMPLETE"
    assert outcome["details"]["missing_candles"] == 1


def _persist_signal(tmp_path, *, triggered_at=1_000):
    db_path = tmp_path / "outcomes.db"
    migrate_test_database(db_path)
    db = DBAdapter(str(db_path))
    db.update_candidates(
        {
            SYMBOL: {
                "last_price": 100.0,
                "quote_volume": 3_000_000.0,
                "is_meme": False,
                "scan_eligible": True,
            }
        }
    )
    assert db.update_candidate_state(SYMBOL, "ARMED")
    ledger = LBankSignalLedger(db.db_path)
    signal_id = ledger.persist_trigger(
        SYMBOL,
        "ARMED",
        score=90.0,
        trigger_metrics={
            "exchange": "binance",
            "mapped_symbol": SYMBOL,
            "position_setup": {
                "entry_price": 100.0,
                "stop_loss": 102.0,
                "take_profit_1": 98.0,
                "take_profit_2": 96.0,
            },
        },
        execution_suitability={
            "status": "MARGINAL",
            "observational_only": True,
            "trade_eligible": None,
        },
        metadata=strict_signal_metadata(analysis_observed_at=triggered_at),
        triggered_at=triggered_at,
    )
    assert signal_id == 1
    return db


def test_outcome_rows_are_unique_observational_and_immutable(tmp_path):
    db = _persist_signal(tmp_path)
    store = LBankSignalOutcomeStore(db.db_path)
    signal = store.pending_signals(
        mature_before=1_000,
    )[0]
    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal,
        _candles(signal, horizon_seconds=120),
        horizon_seconds=120,
    )

    assert store.append_outcome(
        signal,
        outcome,
        source_exchange="binance",
        source_mapped_symbol=SYMBOL,
        resolved_at=2_000,
    )
    assert not store.append_outcome(
        signal,
        outcome,
        source_exchange="binance",
        source_mapped_symbol=SYMBOL,
        resolved_at=2_001,
    )

    with sqlite3.connect(db.db_path) as conn:
        row = conn.execute(
            """
            SELECT
                price_source,
                observational_only,
                trade_eligible
            FROM lbank_signal_outcomes
            """
        ).fetchone()
        assert row == (
            "closed_1m_trade_ohlcv_proxy",
            1,
            None,
        )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE lbank_signal_outcomes SET outcome_status='X'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "DELETE FROM lbank_signal_outcomes"
            )


def test_worker_only_fetches_mature_signal_and_appends_once(tmp_path):
    db = _persist_signal(tmp_path)
    store = LBankSignalOutcomeStore(db.db_path)
    fetched = []

    async def fetcher(signal, start_ms, end_ms):
        fetched.append((signal["id"], start_ms, end_ms))
        return _candles(signal, horizon_seconds=120)

    worker = LBankSignalSettlementWorker(
        store,
        fetcher,
        horizon_seconds=120,
        close_delay_seconds=60,
    )

    assert asyncio.run(worker.settle_once(now=1_200)) == 0
    assert fetched == []
    assert asyncio.run(worker.settle_once(now=1_241)) == 1
    assert len(fetched) == 1
    assert asyncio.run(worker.settle_once(now=1_300)) == 0
    assert len(fetched) == 1


def test_worker_health_snapshot_tracks_successful_cycle(monkeypatch, tmp_path):
    db_path = tmp_path / "health.db"
    migrate_test_database(db_path)
    store = LBankSignalOutcomeStore(str(db_path))

    async def fetcher(signal, start_ms, end_ms):
        return []

    worker = LBankSignalSettlementWorker(store, fetcher)

    async def stop_after_cycle(_seconds):
        worker.stop()

    monkeypatch.setattr(asyncio, "sleep", stop_after_cycle)

    asyncio.run(worker.run_forever(interval_seconds=60))
    health = worker.health_snapshot()

    assert health["running"] is False
    assert health["total_cycles"] == 1
    assert health["total_failures"] == 0
    assert health["last_started_at"] is not None
    assert health["last_progress_at"] is not None
    assert health["last_completed_at"] is not None
    assert health["last_error_at"] is None


def test_worker_health_snapshot_tracks_failed_cycle(monkeypatch, tmp_path):
    db_path = tmp_path / "failure.db"
    migrate_test_database(db_path)
    store = LBankSignalOutcomeStore(str(db_path))

    async def fetcher(signal, start_ms, end_ms):
        return []

    worker = LBankSignalSettlementWorker(store, fetcher)

    async def fail_cycle():
        raise RuntimeError("cycle failed")

    async def stop_after_cycle(_seconds):
        worker.stop()

    monkeypatch.setattr(worker, "settle_once", fail_cycle)
    monkeypatch.setattr(asyncio, "sleep", stop_after_cycle)

    asyncio.run(worker.run_forever(interval_seconds=60))
    health = worker.health_snapshot()

    assert health["running"] is False
    assert health["total_cycles"] == 1
    assert health["total_failures"] == 1
    assert health["last_completed_at"] is None
    assert health["last_error_at"] is not None


# Post-mortem time stop (LBank USDT-perp short positions, 2026-09-14..2026-10-14):
# winners were held 1.5h on average while liquidated positions were held
# 5.2h on average. A position that has not resolved within ~2h is closed
# at the time stop instead of being held until liquidation.


def test_time_stop_closes_unresolved_position_at_two_hours():
    signal = _signal()
    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal,
        _candles(signal),
        max_hold_seconds=7_200,
    )

    assert outcome["status"] == "TIME_STOP"
    assert outcome["observed_candles"] == 120
    assert outcome["expected_candles"] == 120
    assert outcome["horizon_seconds"] == 7_200
    assert outcome["time_stop_at"] == outcome["observation_started_at"] + 7_200
    assert outcome["observation_ended_at"] - outcome["observation_started_at"] == 7_200


def test_time_stop_after_tp1_reports_runner_closed():
    signal = _signal()
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 10 * MINUTE_MS,
        high=100.5,
        low=97.0,
    )
    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal,
        candles,
        max_hold_seconds=7_200,
    )

    assert outcome["status"] == "TP1_ONLY_TIME_STOP"
    assert outcome["first_tp1_at"] is not None
    assert outcome["time_stop_at"] == outcome["observation_started_at"] + 7_200


def test_stop_inside_the_hold_window_is_not_a_time_stop():
    signal = _signal()
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 30 * MINUTE_MS,
        high=102.5,
        low=99.5,
    )
    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal,
        candles,
        max_hold_seconds=7_200,
    )

    assert outcome["status"] == "STOP_FIRST"
    assert outcome["time_stop_at"] is None


def test_worker_settles_unresolved_signal_as_time_stop(tmp_path):
    db = _persist_signal(tmp_path)
    store = LBankSignalOutcomeStore(db.db_path)
    signal = store.pending_signals(mature_before=1_000_000)[0]

    async def fetcher(_signal, _start_ms, _end_ms):
        return _candles(signal)

    worker = LBankSignalSettlementWorker(store, fetcher)
    assert worker.max_hold_seconds == 7_200
    settled = asyncio.run(
        worker.settle_once(now=signal["triggered_at"] + 86_400 + 60 + 120 + 1)
    )

    assert settled == 1
    with sqlite3.connect(db.db_path) as conn:
        row = conn.execute(
            "SELECT outcome_status, horizon_seconds FROM lbank_signal_outcomes"
        ).fetchone()
    assert row == ("TIME_STOP", 7_200)


def test_recent_outcomes_returns_only_rows_since_bound(tmp_path):
    db = _persist_signal(tmp_path)
    store = LBankSignalOutcomeStore(db.db_path)
    signal = store.pending_signals(mature_before=1_000)[0]
    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal,
        _candles(signal, horizon_seconds=120),
        horizon_seconds=120,
    )
    assert store.append_outcome(
        signal,
        outcome,
        source_exchange="binance",
        source_mapped_symbol=SYMBOL,
        resolved_at=2_000,
    )

    rows = store.recent_outcomes(since=1_500)
    assert len(rows) == 1
    assert rows[0]["symbol"] == SYMBOL
    assert rows[0]["outcome_status"] == "NO_LEVEL_HIT_24H"
    assert rows[0]["signal_triggered_at"] == signal["triggered_at"]
    assert rows[0]["resolved_at"] == 2_000
    assert store.recent_outcomes(since=2_001) == []


def _signal_with_leverage(*, stop_loss=102.0, applied_leverage=None):
    signal = _signal()
    signal["stop_loss"] = stop_loss
    metrics = {
        "exchange": "binance",
        "mapped_symbol": SYMBOL,
    }
    if applied_leverage is not None:
        metrics["applied_leverage"] = applied_leverage
    signal["trigger_metrics_json"] = json.dumps(metrics)
    return signal


def test_rule_assessment_stop_first_never_liquidates():
    signal = _signal_with_leverage(applied_leverage=5.0)
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 5 * MINUTE_MS,
        high=102.0,
        low=100.0,
    )
    outcome = LBankSignalOutcomeEvaluator.evaluate(signal, candles)

    assert outcome["status"] == "STOP_FIRST"
    rules = outcome["details"]["postmortem_rules"]
    assert rules["stop_distance_pct"] == 2.0
    assert rules["stop_cap_pct"] == 3.0
    assert rules["stop_cap_compliant"] is True
    assert rules["applied_leverage"] == 5.0
    assert rules["liquidation_threshold_pct"] == pytest.approx(20.0, abs=0.01)
    assert rules["max_adverse_to_exit_pct"] == 2.0
    assert rules["would_liquidate"] is False


def test_rule_assessment_wide_stop_flags_liquidation():
    # A 25% stop at 5x: the price runs +21% (past the 20.14% liquidation
    # threshold) without touching the stop, so the position liquidates.
    signal = _signal_with_leverage(stop_loss=125.0, applied_leverage=5.0)
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 60 * MINUTE_MS,
        high=121.0,
        low=100.0,
    )
    outcome = LBankSignalOutcomeEvaluator.evaluate(signal, candles)

    # F4b (2026-12-09): the evaluator now writes LIQUIDATION when
    # would_liquidate is true at settlement, so the 4h liquidation
    # suppression has a writer.
    assert outcome["status"] == "LIQUIDATION"
    rules = outcome["details"]["postmortem_rules"]
    assert rules["stop_distance_pct"] == 25.0
    assert rules["stop_cap_compliant"] is False
    assert rules["max_adverse_to_exit_pct"] == 21.0
    assert rules["would_liquidate"] is True


def test_rule_assessment_time_stop_below_threshold_does_not_liquidate():
    signal = _signal_with_leverage(applied_leverage=5.0)
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 60 * MINUTE_MS,
        high=101.0,
        low=100.0,
    )
    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal, candles, max_hold_seconds=7_200
    )

    assert outcome["status"] == "TIME_STOP"
    rules = outcome["details"]["postmortem_rules"]
    assert rules["max_adverse_to_exit_pct"] == 1.0
    assert rules["would_liquidate"] is False


def test_rule_assessment_without_leverage_is_unknown():
    signal = _signal_with_leverage()
    outcome = LBankSignalOutcomeEvaluator.evaluate(signal, _candles(signal))

    rules = outcome["details"]["postmortem_rules"]
    assert rules["applied_leverage"] is None
    assert rules["liquidation_threshold_pct"] is None
    assert rules["would_liquidate"] is None


def test_rule_assessment_realized_return_stop_first():
    signal = _signal_with_leverage(applied_leverage=5.0)
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 5 * MINUTE_MS,
        high=102.0,
        low=100.0,
    )
    outcome = LBankSignalOutcomeEvaluator.evaluate(signal, candles)

    assert outcome["status"] == "STOP_FIRST"
    assert outcome["details"]["postmortem_rules"]["realized_return_pct"] == -2.0


def test_rule_assessment_realized_return_tp2():
    signal = _signal_with_leverage(applied_leverage=5.0)
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 5 * MINUTE_MS,
        high=100.0,
        low=96.0,
    )
    outcome = LBankSignalOutcomeEvaluator.evaluate(signal, candles)

    assert outcome["status"] == "TP2_FIRST"
    assert outcome["details"]["postmortem_rules"]["realized_return_pct"] == 4.0


def test_rule_assessment_realized_return_ambiguous_is_none():
    # Same candle hits stop and TP1: the order is unknowable from 1m
    # bars, so the return is None instead of guessed - the live
    # loss-cap walk skips such rows.
    signal = _signal()
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 5 * MINUTE_MS,
        high=103.0,
        low=95.0,
    )
    outcome = LBankSignalOutcomeEvaluator.evaluate(signal, candles)

    assert outcome["status"] == "AMBIGUOUS_INTRACANDLE_PATH"
    assert outcome["details"]["postmortem_rules"]["realized_return_pct"] is None


def test_settled_outcomes_with_details_returns_details_json(tmp_path):
    db = _persist_signal(tmp_path)
    store = LBankSignalOutcomeStore(db.db_path)
    signal = store.pending_signals(mature_before=1_000)[0]
    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal,
        _candles(signal, horizon_seconds=120),
        horizon_seconds=120,
    )
    assert store.append_outcome(
        signal,
        outcome,
        source_exchange="binance",
        source_mapped_symbol=SYMBOL,
        resolved_at=2_000,
    )

    rows = store.settled_outcomes_with_details()
    assert len(rows) == 1
    assert rows[0]["signal_id"] == 1
    assert rows[0]["resolved_at"] == 2_000
    details = json.loads(rows[0]["details_json"])
    # No level hit in 120s: settled at the horizon close of 100.0,
    # so the realized return is exactly 0%.
    assert details["postmortem_rules"]["realized_return_pct"] == 0.0


# Early settlement (decision 2026-12-09, Option A): terminal events settle
# at their event time; runners and ambiguous outcomes wait for the 24h
# horizon. The worker default is horizon 86_400 / max hold 7_200, so the
# effective window closes 7_200s after the trigger; the pick-up gates add
# 60s (maturity) + 120s (close delay). The persisted signal triggers at
# epoch 1_000 (see _persist_signal).


def _stored_status_and_details(db_path):
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT outcome_status, details_json FROM lbank_signal_outcomes"
        ).fetchone()
    assert row is not None
    return row[0], json.loads(row[1])


def _stored_row_count(db_path):
    with sqlite3.connect(db_path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM lbank_signal_outcomes"
        ).fetchone()[0]


def test_worker_settles_time_stop_early(tmp_path):
    db = _persist_signal(tmp_path)
    store = LBankSignalOutcomeStore(db.db_path)
    signal = store.pending_signals(mature_before=1_000_000)[0]

    async def fetcher(_signal, _start_ms, _end_ms):
        return _candles(signal)

    worker = LBankSignalSettlementWorker(store, fetcher)
    settled = asyncio.run(
        worker.settle_once(now=1_000 + 7_200 + 60 + 120 + 1)
    )

    assert settled == 1
    status, details = _stored_status_and_details(db.db_path)
    assert status == "TIME_STOP"
    assert details["settlement"] == {"basis": "early"}


def test_worker_settles_stop_first_early(tmp_path):
    db = _persist_signal(tmp_path)
    store = LBankSignalOutcomeStore(db.db_path)
    signal = store.pending_signals(mature_before=1_000_000)[0]
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 30 * MINUTE_MS,
        high=102.5,
        low=99.5,
    )

    async def fetcher(_signal, _start_ms, _end_ms):
        return candles

    worker = LBankSignalSettlementWorker(store, fetcher)
    settled = asyncio.run(
        worker.settle_once(now=1_000 + 7_200 + 60 + 120 + 1)
    )

    assert settled == 1
    status, details = _stored_status_and_details(db.db_path)
    assert status == "STOP_FIRST"
    assert details["settlement"] == {"basis": "early"}


def test_worker_settles_tp1_only_time_stop_early(tmp_path):
    db = _persist_signal(tmp_path)
    store = LBankSignalOutcomeStore(db.db_path)
    signal = store.pending_signals(mature_before=1_000_000)[0]
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 10 * MINUTE_MS,
        high=100.5,
        low=97.0,
    )

    async def fetcher(_signal, _start_ms, _end_ms):
        return candles

    worker = LBankSignalSettlementWorker(store, fetcher)
    settled = asyncio.run(
        worker.settle_once(now=1_000 + 7_200 + 60 + 120 + 1)
    )

    assert settled == 1
    status, details = _stored_status_and_details(db.db_path)
    assert status == "TP1_ONLY_TIME_STOP"
    assert details["settlement"] == {"basis": "early"}


def test_worker_labels_matured_settlement(tmp_path):
    db = _persist_signal(tmp_path)
    store = LBankSignalOutcomeStore(db.db_path)
    signal = store.pending_signals(mature_before=1_000_000)[0]

    async def fetcher(_signal, _start_ms, _end_ms):
        return _candles(signal)

    worker = LBankSignalSettlementWorker(store, fetcher)
    settled = asyncio.run(
        worker.settle_once(now=1_000 + 86_400 + 60 + 120 + 1)
    )

    assert settled == 1
    status, details = _stored_status_and_details(db.db_path)
    assert status == "TIME_STOP"
    assert details["settlement"] == {"basis": "matured"}


def test_worker_defers_ambiguous_until_full_horizon(tmp_path):
    db = _persist_signal(tmp_path)
    store = LBankSignalOutcomeStore(db.db_path)
    signal = store.pending_signals(mature_before=1_000_000)[0]
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 5 * MINUTE_MS,
        high=103.0,
        low=95.0,
    )

    async def fetcher(_signal, _start_ms, _end_ms):
        return candles

    worker = LBankSignalSettlementWorker(store, fetcher)
    assert asyncio.run(
        worker.settle_once(now=1_000 + 7_200 + 60 + 120 + 1)
    ) == 0
    assert _stored_row_count(db.db_path) == 0
    assert asyncio.run(
        worker.settle_once(now=1_000 + 86_400 + 60 + 120 + 1)
    ) == 1
    status, details = _stored_status_and_details(db.db_path)
    assert status == "AMBIGUOUS_INTRACANDLE_PATH"
    assert details["settlement"] == {"basis": "matured"}


def test_worker_defers_decisive_tp2_until_full_horizon(tmp_path):
    # The decided early set is exactly STOP_FIRST / TIME_STOP /
    # TP1_ONLY_TIME_STOP. A TP2 hit also closes the position, but it was
    # not in the decision, so it settles at maturity — extending
    # EARLY_SETTLEMENT_STATUSES is the one-line change if that is ever
    # decided. This test pins the scope.
    db = _persist_signal(tmp_path)
    store = LBankSignalOutcomeStore(db.db_path)
    signal = store.pending_signals(mature_before=1_000_000)[0]
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 30 * MINUTE_MS,
        high=100.5,
        low=95.0,
    )

    async def fetcher(_signal, _start_ms, _end_ms):
        return candles

    worker = LBankSignalSettlementWorker(store, fetcher)
    assert asyncio.run(
        worker.settle_once(now=1_000 + 7_200 + 60 + 120 + 1)
    ) == 0
    assert _stored_row_count(db.db_path) == 0
    assert asyncio.run(
        worker.settle_once(now=1_000 + 86_400 + 60 + 120 + 1)
    ) == 1
    status, details = _stored_status_and_details(db.db_path)
    assert status == "TP2_FIRST"
    assert details["settlement"] == {"basis": "matured"}


def _liquidation_signal(*, stop_loss, leverage):
    signal = _signal()
    signal["stop_loss"] = stop_loss
    signal["trigger_metrics_json"] = json.dumps(
        {
            "exchange": "binance",
            "mapped_symbol": SYMBOL,
            "applied_leverage": leverage,
        }
    )
    return signal


def test_evaluator_writes_liquidation_when_threshold_breached():
    # 50x -> 2% liquidation threshold; 3% stop, so a 2.9% adverse move
    # never touches the stop but crosses the threshold. The time stop
    # closes the position; the evaluator reports LIQUIDATION.
    signal = _liquidation_signal(stop_loss=103.0, leverage=50.0)
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 30 * MINUTE_MS,
        high=102.9,
        low=99.5,
    )
    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal,
        candles,
        max_hold_seconds=7_200,
    )

    assert outcome["status"] == "LIQUIDATION"
    assert outcome["time_stop_at"] is not None
    rules = outcome["details"]["postmortem_rules"]
    assert rules["would_liquidate"] is True
    assert rules["liquidation_threshold_pct"] == 2.0
    assert rules["max_adverse_to_exit_pct"] == 2.9


def test_liquidation_writer_does_not_fire_within_the_leverage_cap():
    # Same bars at 5x (20% threshold): the 2.9% adverse move is far
    # inside the threshold, so the outcome stays TIME_STOP.
    signal = _liquidation_signal(stop_loss=103.0, leverage=5.0)
    candles = _candles(signal)
    _replace(
        candles,
        _observation_start(signal) + 30 * MINUTE_MS,
        high=102.9,
        low=99.5,
    )
    outcome = LBankSignalOutcomeEvaluator.evaluate(
        signal,
        candles,
        max_hold_seconds=7_200,
    )

    assert outcome["status"] == "TIME_STOP"
    assert outcome["details"]["postmortem_rules"]["would_liquidate"] is False
