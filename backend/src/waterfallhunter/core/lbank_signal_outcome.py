import asyncio
import json
import logging
import math
import sqlite3
import time
from collections.abc import Awaitable, Callable
from typing import Any

from waterfallhunter.core.managed_sqlite import connect_managed_sqlite
from waterfallhunter.core.position_calculator import MAX_STOP_DISTANCE_PCT
from waterfallhunter.core.position_settlement import (
    AMBIGUOUS,
    NO_HIT,
    STOP_FIRST,
    TIME_STOP,
    TP1_ONLY,
    TP1_ONLY_TIME_STOP,
    TP1_THEN_STOP,
    TP2_AFTER_TP1,
    TP2_FIRST,
    scan_short_position,
)
from waterfallhunter.core.risk_manager import (
    liquidation_threshold_pct,
    would_liquidate,
)
from waterfallhunter.core.schema_contract import require_managed_schema


logger = logging.getLogger(
    "WaterfallHunter.LBankSignalOutcome"
)

MINUTE_MS = 60_000
DEFAULT_HORIZON_SECONDS = 86_400
# Post-mortem time stop (LBank USDT-perp short positions, 2026-09-14..2026-10-14):
# winners were held 1.5h on average (median 0.7h) while liquidated positions
# were held 5.2h on average - the disposition effect, measured in hours.
# A position that has not resolved within ~2h is closed at the time stop
# instead of being held until liquidation. Two hours leaves the average
# winner's hold intact and cuts the losing tail.
DEFAULT_MAX_HOLD_SECONDS = 7_200
PRICE_SOURCE = "closed_1m_trade_ohlcv_proxy"

# Early settlement (decision 2026-12-09, Option A): terminal events settle
# at their event time instead of waiting the 24h horizon. The settlement
# worker picks a signal up once its effective window (min(horizon, max
# hold)) has closed; a status in this set is appended immediately with
# settlement basis "early", while runners (TP1 banked, still open toward
# TP2) and AMBIGUOUS outcomes stay pending until the full horizon matures
# (basis "matured"). The set is the three decided statuses plus
# LIQUIDATION (F4b, Codex review on PR #58 — see below): other decisive
# statuses (TP1_THEN_STOP, TP2_FIRST, TP2_AFTER_TP1) also close the
# position, but they were not in the decision, so they settle at
# maturity — extending this frozenset is the one-line change if that is
# ever decided. Early settlement is what makes the live per-day cool-down
# and loss caps fire same-day (audit 2026-12-09, F4a/F6a): the cool-down
# counts losses by trigger day, so a loss recorded ~24h late could never
# be "today's loss".
EARLY_SETTLEMENT_STATUSES = frozenset(
    {"STOP_FIRST", "TIME_STOP", "TP1_ONLY_TIME_STOP", "LIQUIDATION"}
)
# LIQUIDATION joins the set (Codex review on PR #58): the F4b override
# (TIME_STOP -> LIQUIDATION when would_liquidate) can only be observed
# at the window end, so without it a liquidation waited for the 24h
# maturity gate and its cool-down / loss-cap effects were a day late,
# defeating the same-day intent of the change. The other decisive
# statuses (TP1_THEN_STOP, TP2_FIRST, TP2_AFTER_TP1) still settle at
# maturity on the window-elapsed path (Option A decision); they are
# early only on the young path (YOUNG_TERMINAL_STATUSES below).
# Price-terminal statuses decidable from completed bars before the
# effective window closes: a stop/TP2 hit or a liquidation-threshold
# breach is final the moment its bar closes. TIME_STOP and
# TP1_ONLY_TIME_STOP are NOT here: they need the window to elapse.
YOUNG_TERMINAL_STATUSES = frozenset(
    {"STOP_FIRST", "TP1_THEN_STOP", "TP2_FIRST", "TP2_AFTER_TP1", "LIQUIDATION"}
)
SETTLEMENT_BASIS_EARLY = "early"
SETTLEMENT_BASIS_MATURED = "matured"

# Shared settlement-scan events (core/position_settlement.py) mapped to
# this recorder's outcome statuses.
_SCAN_EVENT_TO_OUTCOME_STATUS = {
    STOP_FIRST: "STOP_FIRST",
    TP1_THEN_STOP: "TP1_THEN_STOP",
    TP2_FIRST: "TP2_FIRST",
    TP2_AFTER_TP1: "TP2_AFTER_TP1",
    AMBIGUOUS: "AMBIGUOUS_INTRACANDLE_PATH",
    TP1_ONLY: "TP1_ONLY_24H",
    NO_HIT: "NO_LEVEL_HIT_24H",
    TIME_STOP: "TIME_STOP",
    TP1_ONLY_TIME_STOP: "TP1_ONLY_TIME_STOP",
}


class LBankSignalOutcomeStore:
    """Append-only observational outcomes linked to immutable signals."""

    def __init__(
        self,
        db_path: str = "/app/data/waterfall_registry.db",
        *,
        verify_schema: bool = True,
    ):
        self.db_path = db_path
        if verify_schema:
            require_managed_schema(
                self.db_path,
                required_tables=frozenset(
                    {"lbank_signal_outcomes", "lbank_signal_ledger"}
                ),
            )

    def pending_signals(
        self,
        *,
        mature_before: int,
        limit: int = 5,
        exclude_signal_ids=None,
    ) -> list[dict]:
        try:
            with connect_managed_sqlite(
                self.db_path,
                timeout=10.0,
            ) as conn:
                conn.row_factory = sqlite3.Row
                excluded = sorted(
                    {
                        int(signal_id)
                        for signal_id in (exclude_signal_ids or [])
                    }
                )
                # Parameter order follows the SQL: triggered_at bound,
                # then the exclusion list, then the LIMIT.
                params: list = [int(mature_before)]
                exclusion = ""
                if excluded:
                    placeholders = ", ".join("?" for _ in excluded)
                    exclusion = (
                        f" AND s.signal_id NOT IN ({placeholders})"
                    )
                    params.extend(excluded)
                params.append(max(1, int(limit)))
                rows = conn.execute(
                    f"""
                    SELECT
                        s.signal_id AS id,
                        s.symbol,
                        s.triggered_at,
                        s.entry_price,
                        s.stop_loss,
                        s.take_profit_1,
                        s.take_profit_2,
                        s.trigger_metrics_json,
                        s.signal_class,
                        s.strategy_profile
                    FROM canonical_signal_view AS s
                    LEFT JOIN lbank_signal_outcomes AS o
                        ON o.signal_id = s.signal_id
                    WHERE
                        o.signal_id IS NULL
                        AND s.triggered_at <= ?{exclusion}
                    ORDER BY s.triggered_at, s.signal_id
                    LIMIT ?
                    """,
                    tuple(params),
                ).fetchall()
                return [dict(row) for row in rows]
        except Exception as exc:
            logger.error(
                "Pending signal outcome query failed: %s",
                exc,
            )
            return []

    def recent_outcomes(
        self,
        *,
        since: int,
        limit: int = 500,
    ) -> list[dict]:
        """Outcomes resolved at or after `since` (epoch seconds).

        Read path for the per-symbol cool-down (see
        core/symbol_cooldown.py). The query is bounded by resolved time so
        it can use the existing (outcome_status, resolved_at) index; the
        caller filters by symbol. Each row also carries
        `realized_return_pct` (from `details.postmortem_rules`, added by
        the evaluator) so the cool-down can count a losing time stop
        against the per-day loss budget (Codex review on PR #58); rows
        predating the field carry None. A store failure returns no rows
        (the caller logs and proceeds unsuppressed) instead of failing
        the evaluation that needs the answer.
        """
        try:
            with connect_managed_sqlite(
                self.db_path,
                timeout=10.0,
            ) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """
                    SELECT
                        signal_id,
                        symbol,
                        outcome_status,
                        signal_triggered_at,
                        resolved_at,
                        details_json
                    FROM lbank_signal_outcomes
                    WHERE resolved_at >= ?
                    ORDER BY resolved_at DESC
                    LIMIT ?
                    """,
                    (
                        int(since),
                        max(1, int(limit)),
                    ),
                ).fetchall()
                outcomes: list[dict] = []
                for row in rows:
                    outcome = dict(row)
                    realized = None
                    details_json = outcome.pop("details_json", None)
                    if isinstance(details_json, str):
                        try:
                            details = json.loads(details_json)
                        except (TypeError, ValueError, json.JSONDecodeError):
                            details = None
                        if isinstance(details, dict):
                            rules = details.get("postmortem_rules") or {}
                            if isinstance(rules, dict):
                                value = rules.get("realized_return_pct")
                                if isinstance(value, (int, float)) and not isinstance(
                                    value, bool
                                ):
                                    realized = float(value)
                    outcome["realized_return_pct"] = realized
                    outcomes.append(outcome)
                return outcomes
        except Exception as exc:
            logger.error(
                "Recent signal outcome query failed: %s",
                exc,
            )
            return []

    def settled_outcomes_with_details(self) -> list[dict]:
        """All settled outcomes with details, oldest first.

        Read path for the live loss-cap equity walk (see
        core/loss_caps.py::sized_ledger_from_settled): the walk needs
        every settled outcome since inception, with its
        `details.postmortem_rules.realized_return_pct`, to reconstruct
        the $150 / 25%-sizing equity ledger. There is deliberately no
        LIMIT here: the previous 5,000-row cap returned only the
        oldest rows once the table grew past it, so newer outcomes
        silently stopped affecting the live loss caps and equity
        (Codex review on PR #58). The table grows by a few rows per
        day at most, so an untruncated read stays cheap. A store
        failure returns no rows (the caller logs and proceeds
        unsuppressed) instead of failing the evaluation that needs
        the answer.
        """
        try:
            with connect_managed_sqlite(
                self.db_path,
                timeout=10.0,
            ) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """
                    SELECT
                        signal_id,
                        symbol,
                        outcome_status,
                        signal_triggered_at,
                        resolved_at,
                        details_json
                    FROM lbank_signal_outcomes
                    ORDER BY resolved_at ASC, signal_id ASC
                    """,
                ).fetchall()
                return [dict(row) for row in rows]
        except Exception as exc:
            logger.error(
                "Settled signal outcome query failed: %s",
                exc,
            )
            return []

    def append_outcome(
        self,
        signal: dict,
        outcome: dict,
        *,
        source_exchange: str | None,
        source_mapped_symbol: str | None,
        resolved_at: int | None = None,
    ) -> bool:
        try:
            details_json = json.dumps(
                outcome.get("details") or {},
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            with connect_managed_sqlite(
                self.db_path,
                timeout=10.0,
            ) as conn:
                conn.execute(
                    "PRAGMA foreign_keys=ON"
                )
                conn.execute(
                    """
                    INSERT INTO lbank_signal_outcomes (
                        signal_id,
                        symbol,
                        outcome_status,
                        signal_triggered_at,
                        observation_started_at,
                        observation_ended_at,
                        horizon_seconds,
                        price_source,
                        source_exchange,
                        source_mapped_symbol,
                        first_tp1_at,
                        first_tp2_at,
                        first_stop_at,
                        min_price,
                        max_price,
                        mfe_pct,
                        mae_pct,
                        observed_candles,
                        expected_candles,
                        details_json,
                        observational_only,
                        trade_eligible,
                        resolved_at
                    )
                    VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, 1, NULL, ?
                    )
                    """,
                    (
                        int(signal["id"]),
                        str(signal["symbol"]),
                        str(outcome["status"]),
                        int(signal["triggered_at"]),
                        outcome.get("observation_started_at"),
                        outcome.get("observation_ended_at"),
                        int(outcome["horizon_seconds"]),
                        PRICE_SOURCE,
                        source_exchange,
                        source_mapped_symbol,
                        outcome.get("first_tp1_at"),
                        outcome.get("first_tp2_at"),
                        outcome.get("first_stop_at"),
                        outcome.get("min_price"),
                        outcome.get("max_price"),
                        outcome.get("mfe_pct"),
                        outcome.get("mae_pct"),
                        int(outcome.get("observed_candles") or 0),
                        int(outcome.get("expected_candles") or 0),
                        details_json,
                        int(time.time() if resolved_at is None else resolved_at),
                    ),
                )
            return True
        except sqlite3.IntegrityError as exc:
            logger.warning(
                "Signal outcome append rejected for signal %s: %s",
                signal.get("id"),
                exc,
            )
            return False
        except Exception as exc:
            logger.error(
                "Signal outcome append failed for signal %s: %s",
                signal.get("id"),
                exc,
            )
            return False


class LBankSignalOutcomeEvaluator:
    """Deterministic short-side outcome classification from closed 1m bars."""

    @staticmethod
    def _finite(value: Any) -> float | None:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
        ):
            return None
        number = float(value)
        return number if math.isfinite(number) else None

    @staticmethod
    def _applied_leverage(signal: dict) -> float | None:
        """Leverage the signal was evaluated at, or None when unknown."""
        raw = signal.get("trigger_metrics_json")
        metrics: Any = None
        if isinstance(raw, dict):
            metrics = raw
        elif isinstance(raw, str):
            try:
                metrics = json.loads(raw)
            except (TypeError, ValueError, json.JSONDecodeError):
                metrics = None
        value = (
            metrics.get("applied_leverage")
            if isinstance(metrics, dict)
            else None
        )
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None

    @classmethod
    def _rule_assessment(
        cls,
        levels: dict[str, float],
        scan: dict,
        path_rows: list,
        end_ms: int,
        signal: dict,
    ) -> dict:
        """Post-mortem rule assessment for one settled signal.

        The same rules the historical replay applies (see
        core/lbank_replay.py): the 3% stop cap, the 5x leverage cap via
        the shared liquidation check, and the exit-aware adverse move.
        A stop-first or TP2 exit fills before any liquidation can happen,
        so those can never liquidate; an ambiguous intrabar path leaves
        the liquidation flag unknown instead of guessed.
        """
        entry = levels["entry"]
        stop_distance_pct = (levels["stop"] - entry) / entry * 100.0
        exit_at = scan.get("exit_at")
        exit_ms = (
            int(exit_at) * 1000
            if isinstance(exit_at, int) and not isinstance(exit_at, bool)
            else int(end_ms)
        )
        exit_highs = [row[1] for row in path_rows if row[0] <= exit_ms]
        max_adverse = (
            (max(exit_highs) - entry) / entry * 100.0
            if exit_highs
            else None
        )
        leverage = cls._applied_leverage(signal)
        threshold = (
            liquidation_threshold_pct(leverage)
            if leverage is not None
            else None
        )
        event = str(scan.get("event") or "")
        if event in {STOP_FIRST, TP1_THEN_STOP, TP2_FIRST, TP2_AFTER_TP1}:
            liquidated = False
        elif event == AMBIGUOUS:
            liquidated = None
        elif leverage is None or max_adverse is None:
            liquidated = None
        else:
            liquidated = would_liquidate(max_adverse, leverage)
        # Realized price return of the settled signal, in percent (short
        # side: (entry - exit) / entry). The scan's exit price is the
        # settlement price for every decisive event and for time stops /
        # horizon marks. AMBIGUOUS is genuinely unknown (stop and TP1 hit
        # in the same bar, order unknowable from 1m bars), so it is None
        # instead of guessed - the live loss-cap walk skips such rows.
        exit_price = scan.get("exit_price")
        if event == AMBIGUOUS:
            realized_return_pct = None
        elif isinstance(exit_price, (int, float)) and entry:
            realized_return_pct = round(
                (entry - float(exit_price)) / entry * 100.0, 6
            )
        else:
            realized_return_pct = None
        return {
            "stop_distance_pct": round(stop_distance_pct, 6),
            "stop_cap_pct": MAX_STOP_DISTANCE_PCT,
            "stop_cap_compliant": bool(
                stop_distance_pct <= MAX_STOP_DISTANCE_PCT + 1e-9
            ),
            "applied_leverage": leverage,
            "liquidation_threshold_pct": (
                round(threshold, 6) if threshold is not None else None
            ),
            "max_adverse_to_exit_pct": (
                round(max_adverse, 6) if max_adverse is not None else None
            ),
            "would_liquidate": liquidated,
            "realized_return_pct": realized_return_pct,
        }

    @classmethod
    def evaluate(
        cls,
        signal: dict,
        candles: list,
        *,
        horizon_seconds: int = DEFAULT_HORIZON_SECONDS,
        max_hold_seconds: int | None = None,
        allow_partial: bool = False,
    ) -> dict:
        """Classify a short signal over closed 1m bars.

        With `max_hold_seconds` set, the position is time-stopped at the
        earlier of the horizon and the max hold: no level hit by then yields
        TIME_STOP (or TP1_ONLY_TIME_STOP when TP1 was banked first). The
        completeness check covers only the effective window, so a time
        stop does not need a full horizon of candles to settle. With
        `max_hold_seconds=None` the historical 24h behaviour is preserved.

        With `allow_partial` set, bars missing after the last observed
        bar are tolerated as not-yet-elapsed (the window is still
        running) instead of DATA_INCOMPLETE, and the scan cannot emit a
        time stop from a truncated bar list. Only price-terminal events
        visible in the completed bars (STOP_FIRST, TP2 exits,
        TP1_THEN_STOP, LIQUIDATION) are decidable early; a gap inside
        the observed range is still DATA_INCOMPLETE. The settlement
        worker uses this to settle a terminal loss as soon as its bar
        closes instead of waiting for the full effective window
        (Codex review on PR #58).
        """
        trigger_ms = int(signal["triggered_at"]) * 1000
        start_ms = (
            trigger_ms
            if trigger_ms % MINUTE_MS == 0
            else (
                (trigger_ms // MINUTE_MS) + 1
            ) * MINUTE_MS
        )
        effective_seconds = int(horizon_seconds)
        time_stopped = False
        if max_hold_seconds is not None:
            max_hold = max(60, int(max_hold_seconds))
            if max_hold < effective_seconds:
                effective_seconds = max_hold
                time_stopped = True
        end_ms = start_ms + effective_seconds * 1000
        first_fetch_ms = (
            trigger_ms // MINUTE_MS
        ) * MINUTE_MS
        expected_timestamps = list(
            range(
                first_fetch_ms,
                end_ms,
                MINUTE_MS,
            )
        )

        levels = {
            "entry": cls._finite(signal.get("entry_price")),
            "stop": cls._finite(signal.get("stop_loss")),
            "tp1": cls._finite(signal.get("take_profit_1")),
            "tp2": cls._finite(signal.get("take_profit_2")),
        }
        if (
            any(value is None or value <= 0 for value in levels.values())
            or not (
                levels["tp2"] < levels["tp1"]
                < levels["entry"] < levels["stop"]
            )
        ):
            return cls._packet(
                "UNRESOLVABLE_SIGNAL_LEVELS",
                start_ms,
                end_ms,
                effective_seconds,
                [],
                len(expected_timestamps),
                details={"reason": "invalid short position levels"},
            )

        rows: dict[int, tuple[float, float, float]] = {}
        invalid_rows = 0
        for candle in candles or []:
            try:
                timestamp = int(candle[0])
                high = float(candle[2])
                low = float(candle[3])
                close = float(candle[4])
                if (
                    timestamp % MINUTE_MS != 0
                    or not math.isfinite(high)
                    or not math.isfinite(low)
                    or not math.isfinite(close)
                    or high <= 0
                    or low <= 0
                    or close <= 0
                    or high < low
                    or not low <= close <= high
                ):
                    raise ValueError
                rows[timestamp] = (high, low, close)
            except (IndexError, TypeError, ValueError):
                invalid_rows += 1

        missing = [
            timestamp
            for timestamp in expected_timestamps
            if timestamp not in rows
        ]
        observed = [
            (timestamp, *rows[timestamp])
            for timestamp in expected_timestamps
            if timestamp in rows
        ]
        path_rows = [
            row for row in observed
            if start_ms <= row[0] < end_ms
        ]
        expected_path_candles = int(
            effective_seconds
        ) // 60

        if allow_partial and observed:
            # Bars missing after the last observed bar have not elapsed
            # yet; only a gap inside the observed range is incomplete
            # data. No observed bar at all is still DATA_INCOMPLETE.
            last_observed_ms = observed[-1][0]
            genuine_missing = [
                timestamp
                for timestamp in missing
                if timestamp <= last_observed_ms
            ]
            if genuine_missing or invalid_rows:
                return cls._packet(
                    "DATA_INCOMPLETE",
                    start_ms,
                    end_ms,
                    effective_seconds,
                    path_rows,
                    expected_path_candles,
                    details={
                        "missing_candles": len(genuine_missing),
                        "invalid_candles": invalid_rows,
                    },
                    entry=levels["entry"],
                )
        elif missing or invalid_rows:
            return cls._packet(
                "DATA_INCOMPLETE",
                start_ms,
                end_ms,
                effective_seconds,
                path_rows,
                expected_path_candles,
                details={
                    "missing_candles": len(missing),
                    "invalid_candles": invalid_rows,
                },
                entry=levels["entry"],
            )

        if first_fetch_ms < start_ms:
            high, low, _close = rows[first_fetch_ms]
            if (
                high >= levels["stop"]
                or low <= levels["tp1"]
            ):
                return cls._packet(
                    "UNRESOLVABLE_TRIGGER_MINUTE",
                    start_ms,
                    end_ms,
                    effective_seconds,
                    path_rows,
                    expected_path_candles,
                    details={
                        "reason": (
                            "a monitored level was touched in the "
                            "partially pre-trigger candle"
                        )
                    },
                    entry=levels["entry"],
                )

        # The settlement scan is shared with the historical replay (see
        # core/position_settlement.py): stop-first ordering, TP tracking,
        # and the post-mortem time stop live in one place. In partial
        # mode the bar list is truncated before the time stop, so no
        # time stop is passed: a truncated list must yield NO_HIT or
        # TP1_ONLY (not yet terminal), never a premature TIME_STOP.
        scan = scan_short_position(
            entry_price=levels["entry"],
            stop_loss=levels["stop"],
            take_profit_1=levels["tp1"],
            take_profit_2=levels["tp2"],
            bars=path_rows,
            start_ms=start_ms,
            end_ms=end_ms,
            time_stop_ms=(end_ms if time_stopped and not allow_partial else None),
            # Full-bar coverage (Codex review on PR #58, P1): the
            # evaluator's cutoffs are minute-aligned, so this changes
            # nothing here — it is passed so the shared scan cannot
            # silently use a post-cutoff bar if a caller ever passes
            # an unaligned cutoff.
            bar_ms=MINUTE_MS,
        )
        assessment = cls._rule_assessment(
            levels, scan, path_rows, end_ms, signal
        )
        status = _SCAN_EVENT_TO_OUTCOME_STATUS[scan["event"]]
        if assessment.get("would_liquidate") is True:
            # F4b: the evaluator is the live LIQUIDATION writer. A
            # stop-first or TP2 exit fills before any liquidation can
            # happen, so the assessment reports would_liquidate=False
            # for those and this override never fires for them; it fires
            # for time-stop / runner / no-hit events whose exit-aware
            # adverse move crossed the 100/leverage threshold (only
            # reachable live with leverage above the 5x cap, e.g. a
            # misconfigured signal — the threshold is the evidence).
            # The 4h liquidation cool-down (core/symbol_cooldown.py)
            # now has a live writer, and a liquidation also consumes
            # the per-day loss budget there. The recorded
            # realized_return_pct stays the bar-close price return: a
            # lower bound on the liquidation loss, because the evaluator
            # observes price levels, not the exchange's liquidation
            # event.
            status = "LIQUIDATION"
        first_tp1_at = scan["first_tp1_at"]
        first_tp2_at = scan["first_tp2_at"]
        first_stop_at = scan["first_stop_at"]

        return cls._packet(
            status,
            start_ms,
            end_ms,
            effective_seconds,
            path_rows,
            expected_path_candles,
            first_tp1_at=first_tp1_at,
            first_tp2_at=first_tp2_at,
            first_stop_at=first_stop_at,
            time_stop_at=(
                end_ms // 1000
                if scan["event"] in {"TIME_STOP", "TP1_ONLY_TIME_STOP"}
                else None
            ),
            details={
                "direction": "short",
                "level_price_sources": {
                    "take_profit": "best_ask_at_signal_design",
                    "stop_loss": "mark_price_at_signal_design",
                },
                "outcome_price_source": PRICE_SOURCE,
                "postmortem_rules": assessment,
            },
            entry=levels["entry"],
        )

    @staticmethod
    def _packet(
        status: str,
        start_ms: int,
        end_ms: int,
        horizon_seconds: int,
        observed: list[tuple[int, float, float, float | None]],
        expected_candles: int,
        *,
        first_tp1_at: int | None = None,
        first_tp2_at: int | None = None,
        first_stop_at: int | None = None,
        time_stop_at: int | None = None,
        details: dict | None = None,
        entry: float | None = None,
    ) -> dict:
        highs = [row[1] for row in observed]
        lows = [row[2] for row in observed]
        min_price = min(lows) if lows else None
        max_price = max(highs) if highs else None
        mfe_pct = (
            (entry - min_price) / entry * 100
            if entry and min_price is not None
            else None
        )
        mae_pct = (
            (max_price - entry) / entry * 100
            if entry and max_price is not None
            else None
        )
        return {
            "status": status,
            "observation_started_at": start_ms // 1000,
            "observation_ended_at": end_ms // 1000,
            "horizon_seconds": int(horizon_seconds),
            "first_tp1_at": first_tp1_at,
            "first_tp2_at": first_tp2_at,
            "first_stop_at": first_stop_at,
            "time_stop_at": time_stop_at,
            "min_price": min_price,
            "max_price": max_price,
            "mfe_pct": mfe_pct,
            "mae_pct": mae_pct,
            "observed_candles": len(observed),
            "expected_candles": expected_candles,
            "details": details or {},
        }


class LBankSignalSettlementWorker:
    """Settle mature natural signals without affecting trading decisions."""

    # A cycle fetches at most this many batches of `batch_size` signals.
    # The loop only continues past a batch that settled nothing (every
    # row deferred): without it, the oldest deferred rows starve every
    # newer settleable signal behind them, because the ascending fetch
    # with LIMIT returns the same rows each cycle (Codex review on
    # PR #58). The bound keeps one cycle's work finite (at most
    # batch_size * MAX_SETTLEMENT_BATCHES_PER_CYCLE signals).
    MAX_SETTLEMENT_BATCHES_PER_CYCLE = 10

    def __init__(
        self,
        store: LBankSignalOutcomeStore,
        candle_fetcher: Callable[
            [dict, int, int],
            Awaitable[list],
        ],
        *,
        horizon_seconds: int = DEFAULT_HORIZON_SECONDS,
        max_hold_seconds: int = DEFAULT_MAX_HOLD_SECONDS,
        close_delay_seconds: int = 120,
        batch_size: int = 3,
    ):
        self.store = store
        self.candle_fetcher = candle_fetcher
        self.horizon_seconds = max(60, int(horizon_seconds))
        self.max_hold_seconds = max(60, int(max_hold_seconds))
        self.close_delay_seconds = max(60, int(close_delay_seconds))
        self.batch_size = max(1, int(batch_size))
        self._running = False
        self.last_started_at: float | None = None
        self.last_progress_at: float | None = None
        self.last_completed_at: float | None = None
        self.last_error_at: float | None = None
        self.total_cycles = 0
        self.total_failures = 0

    @staticmethod
    def _source(signal: dict) -> tuple[str | None, str | None]:
        try:
            metrics = json.loads(signal.get("trigger_metrics_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            metrics = {}
        exchange = metrics.get("exchange")
        mapped_symbol = metrics.get("mapped_symbol")
        return (
            str(exchange) if exchange else None,
            str(mapped_symbol) if mapped_symbol else None,
        )

    @staticmethod
    def _event_resolved_at(
        outcome: dict,
        candles: list,
        current_time: int,
    ) -> int:
        """Event timestamp for a settled outcome, or the poll time.

        The loss is recorded on the day it happened, not the day the
        worker noticed it: a stop hit at 23:50 UTC belongs to that
        day's loss budget even if the settlement cycle runs after
        midnight (Codex review on PR #58). The evaluator records the
        event bar for price-terminal outcomes and the time-stop bar
        for time stops; a liquidation falls back to the last observed
        bar (the threshold was breached by then).
        """
        status = str(outcome.get("status") or "")
        event_at = None
        if status in {"STOP_FIRST", "TP1_THEN_STOP"}:
            event_at = outcome.get("first_stop_at")
        elif status in {"TP2_FIRST", "TP2_AFTER_TP1"}:
            event_at = outcome.get("first_tp2_at")
        elif status in {"TIME_STOP", "TP1_ONLY_TIME_STOP"}:
            event_at = outcome.get("time_stop_at")
        elif status == "LIQUIDATION" and candles:
            try:
                event_at = int(candles[-1][0]) // 1000
            except (IndexError, TypeError, ValueError):
                event_at = None
        if event_at is None:
            event_at = outcome.get("observation_ended_at")
        if (
            isinstance(event_at, int)
            and not isinstance(event_at, bool)
            and event_at > 0
        ):
            return int(event_at)
        return int(current_time)

    async def settle_once(
        self,
        *,
        now: int | None = None,
    ) -> int:
        current_time = int(time.time() if now is None else now)
        # Two-track settlement (decision 2026-12-09, Option A). The
        # effective window is the shorter of the horizon and the max hold
        # (2h by default): the scan never looks past it, so a signal is
        # ready for an early-settlement attempt once it has closed. The
        # full-horizon gate below is unchanged for everything else.
        effective_seconds = min(
            self.horizon_seconds, self.max_hold_seconds
        )
        effective_mature_before = (
            current_time
            - effective_seconds
            - 60
            - self.close_delay_seconds
        )
        mature_before = (
            current_time
            - self.horizon_seconds
            - 60
            - self.close_delay_seconds
        )
        # The fetch also reaches young signals (triggered before
        # `young_before`: at least one closed bar plus the close
        # delay), so a price-terminal event is settled as soon as its
        # bar closes instead of waiting for the effective window
        # (Codex review on PR #58). The batch is oldest-first, so
        # mature signals are still processed before young ones.
        young_before = current_time - 60 - self.close_delay_seconds
        settled = 0
        seen_ids: set[int] = set()
        # Fetch past deferred batches (Codex review on PR #58): the
        # oldest rows can all be deferred (runners / AMBIGUOUS), and
        # without the loop the next cycle fetches the same rows again
        # while newer settleable signals wait behind them. A batch
        # that settles something ends the cycle; a batch that settles
        # nothing fetches the next oldest rows, excluding the ones
        # already seen this cycle. Bounded by
        # MAX_SETTLEMENT_BATCHES_PER_CYCLE.
        for _batch in range(self.MAX_SETTLEMENT_BATCHES_PER_CYCLE):
            signals = self.store.pending_signals(
                mature_before=young_before,
                limit=self.batch_size,
                exclude_signal_ids=seen_ids,
            )
            if not signals:
                break
            batch_settled = 0

            for signal in signals:
                seen_ids.add(int(signal["id"]))
                fully_matured = int(signal["triggered_at"]) <= mature_before
                window_elapsed = int(signal["triggered_at"]) <= effective_mature_before
                resolved_at = current_time
                exchange, mapped_symbol = self._source(signal)
                if not exchange or not mapped_symbol:
                    if not fully_matured:
                        # No evaluation is possible without a source; wait
                        # for the full horizon instead of recording a
                        # verdict from zero candles.
                        continue
                    outcome = LBankSignalOutcomeEvaluator.evaluate(
                        signal,
                        [],
                        horizon_seconds=self.horizon_seconds,
                        max_hold_seconds=self.max_hold_seconds,
                    )
                    outcome["status"] = "UNRESOLVABLE_SIGNAL_SOURCE"
                    outcome["details"] = {
                        "reason": "captured exchange or mapped symbol missing",
                        "settlement": {"basis": SETTLEMENT_BASIS_MATURED},
                    }
                else:
                    trigger_ms = int(signal["triggered_at"]) * 1000
                    fetch_start_ms = (
                        trigger_ms // MINUTE_MS
                    ) * MINUTE_MS
                    observation_start_ms = (
                        trigger_ms
                        if trigger_ms % MINUTE_MS == 0
                        else fetch_start_ms + MINUTE_MS
                    )
                    fetch_end_ms = (
                        observation_start_ms
                        + (
                            self.horizon_seconds
                            if fully_matured
                            else effective_seconds
                        )
                        * 1000
                    )
                    try:
                        candles = await self.candle_fetcher(
                            signal,
                            fetch_start_ms,
                            fetch_end_ms,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Signal outcome candle fetch failed for signal %s: %s",
                            signal.get("id"),
                            exc,
                        )
                        continue

                    if not candles:
                        continue

                    outcome = LBankSignalOutcomeEvaluator.evaluate(
                        signal,
                        candles,
                        horizon_seconds=self.horizon_seconds,
                        max_hold_seconds=self.max_hold_seconds,
                        allow_partial=not window_elapsed,
                    )
                    if fully_matured:
                        # The mature path is unchanged: every status settles
                        # at the full horizon with basis "matured".
                        outcome["details"]["settlement"] = {
                            "basis": SETTLEMENT_BASIS_MATURED
                        }
                    elif window_elapsed and outcome["status"] in EARLY_SETTLEMENT_STATUSES:
                        outcome["details"]["settlement"] = {
                            "basis": SETTLEMENT_BASIS_EARLY
                        }
                    elif not window_elapsed and outcome["status"] in YOUNG_TERMINAL_STATUSES:
                        # Young signal, window still running: only a
                        # price-terminal event visible in completed bars
                        # settles. Runners and ambiguous paths stay pending
                        # until the window matures.
                        outcome["details"]["settlement"] = {
                            "basis": SETTLEMENT_BASIS_EARLY
                        }
                    else:
                        # Runner (TP1 banked, still open toward TP2) or
                        # ambiguous intrabar path: the position is not
                        # closed, or its path is unknowable, so it stays
                        # pending until the full horizon matures. Nothing is
                        # recorded yet — the next cycle re-evaluates it from
                        # the same effective window.
                        continue
                    resolved_at = self._event_resolved_at(
                        outcome,
                        candles,
                        current_time,
                    )

                if self.store.append_outcome(
                    signal,
                    outcome,
                    source_exchange=exchange,
                    source_mapped_symbol=mapped_symbol,
                    resolved_at=resolved_at,
                ):
                    settled += 1
                    batch_settled += 1

            if batch_settled:
                break

        return settled

    async def run_forever(
        self,
        *,
        interval_seconds: float = 900.0,
    ) -> None:
        self._running = True
        self.last_started_at = time.time()
        interval = max(60.0, float(interval_seconds))
        try:
            while self._running:
                self.last_progress_at = time.time()
                self.total_cycles += 1
                try:
                    settled = await self.settle_once()
                    self.last_completed_at = time.time()
                    if settled:
                        logger.info(
                            "Settled %s observational signal outcomes",
                            settled,
                        )
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    self.total_failures += 1
                    self.last_error_at = time.time()
                    logger.error(
                        "Signal settlement cycle failed: %s",
                        exc,
                    )
                await asyncio.sleep(interval)
        finally:
            self._running = False

    def stop(self) -> None:
        self._running = False

    def health_snapshot(self) -> dict:
        return {
            "running": self._running,
            "last_started_at": self.last_started_at,
            "last_progress_at": self.last_progress_at,
            "last_completed_at": self.last_completed_at,
            "last_error_at": self.last_error_at,
            "total_cycles": self.total_cycles,
            "total_failures": self.total_failures,
        }
