import json
import sqlite3
import time
from collections import Counter
from enum import Enum
from typing import Any

from waterfallhunter.core.position_calculator import MAX_STOP_DISTANCE_PCT


EXECUTION_STATUSES = (
    "SUITABLE",
    "MARGINAL",
    "POOR",
    "UNKNOWN",
)

DECISIVE_EXCLUSIONS = {
    "AMBIGUOUS_INTRACANDLE_PATH",
    "DATA_INCOMPLETE",
    "UNRESOLVABLE_SIGNAL_LEVELS",
    "UNRESOLVABLE_SIGNAL_SOURCE",
    "UNRESOLVABLE_TRIGGER_MINUTE",
}

PROXY_EXECUTION_COMPARISONS = (
    "AGREE_ACCEPT",
    "AGREE_REJECT",
    "VOLUME_PASS_EXECUTION_REJECT",
    "VOLUME_REJECT_EXECUTION_ACCEPT",
    "UNKNOWN",
)


class ReportCohort(str, Enum):
    STRICT = "STRICT"
    EXPERIMENTAL = "EXPERIMENTAL"
    MIXED_RESEARCH = "MIXED_RESEARCH"


class LBankExecutionOutcomeReport:
    """Read-only evidence report linking suitability snapshots to outcomes."""

    def __init__(
        self,
        db_path: str = "/app/data/waterfall_registry.db",
        *,
        cohort: ReportCohort = ReportCohort.STRICT,
        minimum_decisive_outcomes: int = 100,
        minimum_outcomes_per_status: int = 30,
        minimum_span_days: float = 14.0,
        horizon_seconds: int = 86_400,
        close_delay_seconds: int = 180,
    ):
        self.db_path = db_path
        self.cohort = ReportCohort(cohort)
        self.minimum_decisive_outcomes = max(
            1,
            int(minimum_decisive_outcomes),
        )
        self.minimum_outcomes_per_status = max(
            1,
            int(minimum_outcomes_per_status),
        )
        self.minimum_span_days = max(
            0.0,
            float(minimum_span_days),
        )
        self.horizon_seconds = max(
            60,
            int(horizon_seconds),
        )
        self.close_delay_seconds = max(
            60,
            int(close_delay_seconds),
        )

    @property
    def signal_class_scope(self) -> list[str]:
        if self.cohort is ReportCohort.STRICT:
            return ["STRICT"]
        if self.cohort is ReportCohort.EXPERIMENTAL:
            return ["EXPERIMENTAL"]
        return ["STRICT", "EXPERIMENTAL"]

    @property
    def research_only(self) -> bool:
        return self.cohort is not ReportCohort.STRICT

    @staticmethod
    def _rate(
        numerator: int,
        denominator: int,
    ) -> float | None:
        if denominator <= 0:
            return None
        return round(
            numerator / denominator,
            6,
        )

    @staticmethod
    def _quantile(
        values: list[float],
        quantile: float,
    ) -> float | None:
        finite = sorted(
            float(value)
            for value in values
            if isinstance(value, (int, float))
            and not isinstance(value, bool)
            and float("-inf") < float(value) < float("inf")
        )
        if not finite:
            return None
        position = (len(finite) - 1) * quantile
        lower = int(position)
        upper = min(lower + 1, len(finite) - 1)
        weight = position - lower
        return round(
            finite[lower] * (1.0 - weight)
            + finite[upper] * weight,
            6,
        )

    @staticmethod
    def _postmortem_rules(rows: list[dict]) -> dict:
        """Post-mortem rule attribution over settled live outcomes.

        The live forward-test counterpart of the historical replay's
        per-variant table (see core/lbank_replay.py): the same 3% stop
        cap, the same would-liquidate assessment at the signal's applied
        leverage, and the same stop-first / time-stop event counts. A
        row is stop-cap assessed only when its entry/stop levels are
        present; a liquidation is assessed only when the outcome packet
        carries a postmortem_rules assessment. The returned
        `settlement_basis` splits rows into early-settled (terminal
        event recorded at its event time), matured (full 24h horizon),
        and unlabeled (settled before the label existed).
        """
        settled = [
            row
            for row in rows
            if row.get("outcome_status") is not None
        ]
        stop_assessed = 0
        stop_compliant = 0
        stop_distances: list[float] = []
        assessed_liquidation = 0
        would_liquidate = 0
        leverages: list[float] = []
        settlement_basis: dict[str, int] = {
            "early": 0,
            "matured": 0,
            "unlabeled": 0,
        }
        for row in settled:
            entry = row.get("entry_price")
            stop = row.get("stop_loss")
            if (
                isinstance(entry, (int, float))
                and not isinstance(entry, bool)
                and isinstance(stop, (int, float))
                and not isinstance(stop, bool)
                and entry > 0
                and stop > entry
            ):
                distance = (stop - entry) / entry * 100.0
                stop_assessed += 1
                stop_distances.append(distance)
                if distance <= MAX_STOP_DISTANCE_PCT + 1e-9:
                    stop_compliant += 1
            details = row.get("details_json")
            if isinstance(details, str):
                try:
                    parsed = json.loads(details)
                except (TypeError, ValueError, json.JSONDecodeError):
                    parsed = None
            elif isinstance(details, dict):
                parsed = details
            else:
                parsed = None
            assessment = (
                parsed.get("postmortem_rules")
                if isinstance(parsed, dict)
                else None
            )
            # Two-track settlement accounting (decision 2026-12-09,
            # Option A): early-settled rows are terminal events recorded
            # at their event time, matured rows waited out the 24h
            # horizon. The split is reported here so the 24h coverage
            # numbers stay comparable — the mature-settlement coverage
            # rate above counts settled rows among mature signals only,
            # so early rows never inflate it. Rows settled before the
            # settlement label existed are "unlabeled".
            settlement = (
                parsed.get("settlement")
                if isinstance(parsed, dict)
                else None
            )
            basis = (
                settlement.get("basis")
                if isinstance(settlement, dict)
                else None
            )
            settlement_basis[
                basis
                if basis in {"early", "matured"}
                else "unlabeled"
            ] += 1
            if isinstance(assessment, dict):
                flag = assessment.get("would_liquidate")
                if isinstance(flag, bool):
                    assessed_liquidation += 1
                    if flag:
                        would_liquidate += 1
                # Applied leverage comes from the evaluator's own
                # assessment in the outcome packet, not from the
                # signal's trigger JSON: the report must not classify
                # from historical trigger JSON (only the legacy
                # classifier may). Signals settled before the
                # assessment existed are unassessed here.
                applied = assessment.get("applied_leverage")
                if (
                    isinstance(applied, (int, float))
                    and not isinstance(applied, bool)
                    and applied > 0
                ):
                    leverages.append(float(applied))
        statuses = Counter(
            row["outcome_status"] for row in settled
        )
        return {
            "stop_cap_pct": MAX_STOP_DISTANCE_PCT,
            "settled_count": len(settled),
            "settlement_basis": settlement_basis,
            "stop_cap_assessed_count": stop_assessed,
            "stop_cap_compliant_count": stop_compliant,
            "stop_cap_violation_count": stop_assessed - stop_compliant,
            "stop_distance_pct": {
                "median": LBankExecutionOutcomeReport._quantile(
                    stop_distances, 0.50
                ),
                "max": max(stop_distances) if stop_distances else None,
            },
            "liquidation_assessed_count": assessed_liquidation,
            "would_liquidate_count": would_liquidate,
            "time_stop_count": (
                statuses.get("TIME_STOP", 0)
                + statuses.get("TP1_ONLY_TIME_STOP", 0)
            ),
            "stop_first_count": (
                statuses.get("STOP_FIRST", 0)
                + statuses.get("TP1_THEN_STOP", 0)
            ),
            "applied_leverage": {
                "assessed_count": len(leverages),
                "median": LBankExecutionOutcomeReport._quantile(
                    leverages, 0.50
                ),
                "max": max(leverages) if leverages else None,
            },
        }

    def _suppressed_decision_counts(self, *, since: int) -> dict[str, int] | None:
        """Entry decisions suppressed since `since`, per block reason.

        Suppressed signals never reach the ledger, so the forward test
        reads them from the entry-decision store: decisions whose packet
        carries a suppression block reason (see
        core/entry_decision.py). Both suppression kinds are counted —
        SYMBOL_COOLDOWN_ACTIVE and LOSS_CAP_ACTIVE — because the
        loss-cap hook (main.py) records its own reason; counting only
        the cool-down reason under-reported suppressions (audit
        2026-12-09, F8a). A packet carrying both reasons counts in
        both. A missing table returns None instead of counts, so an
        older database does not break the report.
        """
        try:
            with sqlite3.connect(self.db_path, timeout=10.0) as conn:
                present = conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM sqlite_master
                    WHERE type = 'table'
                      AND name = 'entry_decision_events'
                    """
                ).fetchone()
                if not present or not present[0]:
                    return None
                packets = conn.execute(
                    """
                    SELECT packet_json
                    FROM entry_decision_events
                    WHERE event_at >= ?
                    """,
                    (int(since),),
                ).fetchall()
        except sqlite3.Error:
            return None
        counts = {"SYMBOL_COOLDOWN_ACTIVE": 0, "LOSS_CAP_ACTIVE": 0}
        for (packet_json,) in packets:
            try:
                packet = json.loads(packet_json)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            reasons = packet.get("block_reasons") if isinstance(packet, dict) else None
            if isinstance(reasons, list):
                for reason in counts:
                    if reason in reasons:
                        counts[reason] += 1
        return counts

    @staticmethod
    def _is_decisive(row: dict) -> bool:
        return row.get("outcome_status") not in DECISIVE_EXCLUSIONS

    def _group(self, rows: list[dict]) -> dict:
        settled = [
            row
            for row in rows
            if row.get("outcome_status") is not None
        ]
        decisive = [
            row
            for row in settled
            if self._is_decisive(row)
        ]
        statuses = Counter(
            row["outcome_status"]
            for row in settled
        )
        tp1 = sum(
            row.get("first_tp1_at") is not None
            for row in decisive
        )
        tp2 = sum(
            row.get("first_tp2_at") is not None
            for row in decisive
        )
        stop = sum(
            row.get("first_stop_at") is not None
            for row in decisive
        )
        return {
            "signal_count": len(rows),
            "settled_outcome_count": len(settled),
            "decisive_outcome_count": len(decisive),
            "outcome_status_counts": dict(
                sorted(statuses.items())
            ),
            "tp1_observed_rate": self._rate(
                tp1,
                len(decisive),
            ),
            "tp2_observed_rate": self._rate(
                tp2,
                len(decisive),
            ),
            "stop_observed_rate": self._rate(
                stop,
                len(decisive),
            ),
            "mfe_pct": {
                "p50": self._quantile(
                    [row.get("mfe_pct") for row in decisive],
                    0.50,
                ),
                "p90": self._quantile(
                    [row.get("mfe_pct") for row in decisive],
                    0.90,
                ),
            },
            "mae_pct": {
                "p50": self._quantile(
                    [row.get("mae_pct") for row in decisive],
                    0.50,
                ),
                "p90": self._quantile(
                    [row.get("mae_pct") for row in decisive],
                    0.90,
                ),
            },
            "postmortem_rules": self._postmortem_rules(settled),
        }

    def _rows(self) -> list[dict]:
        try:
            with sqlite3.connect(
                self.db_path,
                timeout=10.0,
            ) as conn:
                objects = {
                    (row[0], row[1])
                    for row in conn.execute(
                        """
                        SELECT type, name
                        FROM sqlite_master
                        WHERE name IN ('canonical_signal_view', 'lbank_signal_outcomes')
                        """
                    )
                }
                if not {
                    ("view", "canonical_signal_view"),
                    ("table", "lbank_signal_outcomes"),
                }.issubset(objects):
                    return []
                conn.row_factory = sqlite3.Row
                scope = self.signal_class_scope
                if len(scope) == 1:
                    cohort_clause = "s.signal_class = ?"
                    cohort_params: tuple[str, ...] = scope
                else:
                    cohort_clause = "s.signal_class IN (?, ?)"
                    cohort_params = scope
                sql = f"""
                    SELECT
                        s.signal_id,
                        s.symbol,
                        s.triggered_at,
                        s.entry_price,
                        s.stop_loss,
                        s.execution_status,
                        s.volume_gate_passed,
                        s.proxy_execution_disagreement,
                        s.signal_class,
                        s.strategy_profile,
                        o.outcome_status,
                        o.first_tp1_at,
                        o.first_tp2_at,
                        o.first_stop_at,
                        o.mfe_pct,
                        o.mae_pct,
                        o.details_json,
                        o.resolved_at
                    FROM canonical_signal_view AS s
                    LEFT JOIN lbank_signal_outcomes AS o
                        ON o.signal_id = s.signal_id
                    WHERE {cohort_clause}
                    ORDER BY s.triggered_at, s.signal_id
                """
                return [
                    dict(row)
                    for row in conn.execute(sql, cohort_params).fetchall()
                ]
        except sqlite3.Error:
            return []

    def build_report(
        self,
        *,
        now: int | None = None,
    ) -> dict:
        current_time = int(
            time.time()
            if now is None
            else now
        )
        rows = self._rows()
        settled = [
            row
            for row in rows
            if row.get("outcome_status") is not None
        ]
        mature_cutoff = (
            current_time
            - self.horizon_seconds
            - self.close_delay_seconds
        )
        mature = [
            row
            for row in rows
            if int(row["triggered_at"]) <= mature_cutoff
        ]
        mature_pending = [
            row
            for row in mature
            if row.get("outcome_status") is None
        ]
        oldest_mature_pending_age = (
            max(
                current_time
                - int(row["triggered_at"])
                - self.horizon_seconds
                - self.close_delay_seconds
                for row in mature_pending
            )
            if mature_pending
            else None
        )
        decisive = [
            row
            for row in settled
            if self._is_decisive(row)
        ]
        groups = {
            status: self._group(
                [
                    row
                    for row in rows
                    if (
                        row.get("execution_status")
                        or "UNKNOWN"
                    ) == status
                ]
            )
            for status in EXECUTION_STATUSES
        }
        proxy_execution_groups = {
            comparison: self._group(
                [
                    row
                    for row in rows
                    if (
                        row.get("proxy_execution_disagreement")
                        or "UNKNOWN"
                    ) == comparison
                ]
            )
            for comparison in PROXY_EXECUTION_COMPARISONS
        }

        triggered_times = [
            int(row["triggered_at"])
            for row in decisive
        ]
        suppressed_since = (
            min(int(row["triggered_at"]) for row in rows)
            if rows
            else None
        )
        suppressed_counts = (
            self._suppressed_decision_counts(since=suppressed_since)
            if suppressed_since is not None
            else None
        )
        span_days = (
            (
                max(triggered_times)
                - min(triggered_times)
            ) / 86_400.0
            if len(triggered_times) >= 2
            else 0.0
        )

        failed_checks = []
        if len(decisive) < self.minimum_decisive_outcomes:
            failed_checks.append(
                "minimum_decisive_outcomes"
            )
        if span_days < self.minimum_span_days:
            failed_checks.append(
                "minimum_observation_span_days"
            )
        for status in (
            "SUITABLE",
            "MARGINAL",
            "POOR",
        ):
            if (
                groups[status]["decisive_outcome_count"]
                < self.minimum_outcomes_per_status
            ):
                failed_checks.append(
                    f"minimum_{status.lower()}_outcomes"
                )

        evidence_ready = not failed_checks
        coverage = self._rate(
            len(
                [
                    row
                    for row in mature
                    if row.get("outcome_status") is not None
                ]
            ),
            len(mature),
        )

        return {
            "generated_at": current_time,
            "observational_only": True,
            "trade_eligible": None,
            "signal_class_scope": self.signal_class_scope,
            "research_only": self.research_only,
            "threshold_calibration_allowed": False,
            "hard_gating_allowed": False,
            "outcome_price_source": (
                "closed_1m_trade_ohlcv_proxy"
            ),
            "settlement": {
                "signal_count": len(rows),
                "mature_signal_count": len(mature),
                "settled_outcome_count": len(settled),
                "mature_settlement_coverage_rate": coverage,
                "unsettled_mature_signal_count": len(mature_pending),
                "oldest_unsettled_mature_age_seconds": (
                    oldest_mature_pending_age
                ),
            },
            "evidence": {
                "status": (
                    "SUFFICIENT_FOR_OBSERVATIONAL_COMPARISON"
                    if evidence_ready
                    else "INSUFFICIENT_EVIDENCE"
                ),
                "ready": evidence_ready,
                "decisive_outcome_count": len(decisive),
                "observation_span_days": round(
                    span_days,
                    6,
                ),
                "failed_checks": failed_checks,
                "requirements": {
                    "minimum_decisive_outcomes": (
                        self.minimum_decisive_outcomes
                    ),
                    "minimum_outcomes_per_status": (
                        self.minimum_outcomes_per_status
                    ),
                    "required_statuses": [
                        "SUITABLE",
                        "MARGINAL",
                        "POOR",
                    ],
                    "minimum_observation_span_days": (
                        self.minimum_span_days
                    ),
                },
            },
            "by_execution_status": groups,
            "by_proxy_execution_comparison": proxy_execution_groups,
            "postmortem_rules": self._postmortem_rules(settled),
            "suppressed_decisions": {
                "count": (
                    sum(suppressed_counts.values())
                    if suppressed_counts is not None
                    else None
                ),
                "by_reason": suppressed_counts,
                "since": suppressed_since,
            },
            "comparative_metrics": (
                groups
                if evidence_ready
                else None
            ),
            "proxy_execution_comparative_metrics": (
                proxy_execution_groups
                if evidence_ready
                else None
            ),
        }
