"""Shared short-position settlement scan tests.

This scan is the one rule engine both the live outcome evaluator (1m
bars) and the historical replay (M5 bars) call; the tests below pin its
event semantics so a change here is visible in both modes at once.
"""

from waterfallhunter.core.position_settlement import scan_short_position

# Bars are (timestamp_ms, high, low, close). Entry 100, stop 102,
# TP1 98, TP2 96. One-minute bars starting at t=0.
BASE_KWARGS = {
    "entry_price": 100.0,
    "stop_loss": 102.0,
    "take_profit_1": 98.0,
    "take_profit_2": 96.0,
    "start_ms": 0,
    "end_ms": 10 * 60_000,
}


def _bar(index: int, *, high: float = 100.5, low: float = 99.5, close: float = 100.0):
    return (index * 60_000, high, low, close)


def test_stop_first_when_stop_hit_before_any_target() -> None:
    result = scan_short_position(
        **BASE_KWARGS, bars=[_bar(0), _bar(1, high=102.5), _bar(2)]
    )

    assert result["event"] == "STOP_FIRST"
    assert result["first_stop_at"] == 60
    assert result["exit_at"] == 60
    assert result["exit_price"] == 102.0


def test_tp1_then_stop_when_tp1_hit_on_an_earlier_bar() -> None:
    result = scan_short_position(
        **BASE_KWARGS,
        bars=[_bar(0, low=97.0), _bar(1, high=102.5)],
    )

    assert result["event"] == "TP1_THEN_STOP"
    assert result["first_tp1_at"] == 0
    assert result["first_stop_at"] == 60


def test_same_bar_stop_and_tp1_is_ambiguous() -> None:
    result = scan_short_position(
        **BASE_KWARGS, bars=[_bar(0, high=102.5, low=97.0)]
    )

    assert result["event"] == "AMBIGUOUS"
    assert result["first_tp1_at"] == 0
    assert result["first_stop_at"] == 0


def test_tp2_first_when_tp2_hit_without_an_earlier_tp1() -> None:
    result = scan_short_position(
        **BASE_KWARGS, bars=[_bar(0, low=95.0)]
    )

    assert result["event"] == "TP2_FIRST"
    assert result["first_tp2_at"] == 0
    assert result["exit_price"] == 96.0


def test_tp2_after_tp1_when_tp1_hit_on_an_earlier_bar() -> None:
    result = scan_short_position(
        **BASE_KWARGS, bars=[_bar(0, low=97.0), _bar(1, low=95.0)]
    )

    assert result["event"] == "TP2_AFTER_TP1"
    assert result["first_tp1_at"] == 0
    assert result["first_tp2_at"] == 60


def test_no_hit_when_nothing_is_touched() -> None:
    result = scan_short_position(**BASE_KWARGS, bars=[_bar(i) for i in range(10)])

    assert result["event"] == "NO_HIT"
    assert result["exit_at"] == 10 * 60
    assert result["exit_price"] == 100.0


def test_tp1_only_when_tp1_banked_and_window_ends() -> None:
    result = scan_short_position(
        **BASE_KWARGS, bars=[_bar(0, low=97.0)] + [_bar(i) for i in range(1, 10)]
    )

    assert result["event"] == "TP1_ONLY"
    assert result["first_tp1_at"] == 0
    assert result["time_stop_at"] is None


def test_time_stop_closes_unresolved_position() -> None:
    result = scan_short_position(
        **BASE_KWARGS,
        bars=[_bar(i) for i in range(10)],
        time_stop_ms=5 * 60_000,
    )

    assert result["event"] == "TIME_STOP"
    assert result["time_stop_at"] == 5 * 60
    assert result["exit_at"] == 5 * 60
    assert result["exit_price"] == 100.0


def test_time_stop_after_tp1_reports_runner_closed() -> None:
    result = scan_short_position(
        **BASE_KWARGS,
        bars=[_bar(0, low=97.0)] + [_bar(i) for i in range(1, 10)],
        time_stop_ms=5 * 60_000,
    )

    assert result["event"] == "TP1_ONLY_TIME_STOP"
    assert result["time_stop_at"] == 5 * 60


def test_stop_before_the_time_stop_still_wins() -> None:
    result = scan_short_position(
        **BASE_KWARGS,
        bars=[_bar(0), _bar(1, high=102.5), _bar(2)],
        time_stop_ms=5 * 60_000,
    )

    assert result["event"] == "STOP_FIRST"
    assert result["time_stop_at"] is None


def test_time_stop_beyond_the_window_is_ignored() -> None:
    result = scan_short_position(
        **BASE_KWARGS,
        bars=[_bar(i) for i in range(10)],
        time_stop_ms=60 * 60_000,
    )

    assert result["event"] == "NO_HIT"
    assert result["time_stop_at"] is None


def test_bars_outside_the_window_are_ignored() -> None:
    result = scan_short_position(
        **{**BASE_KWARGS, "start_ms": 60_000, "end_ms": 10 * 60_000},
        bars=[_bar(0, high=102.5)],
    )

    assert result["event"] == "NO_HIT"
    assert result["first_stop_at"] is None


def test_straddling_bar_is_not_scanned_with_full_bar_coverage() -> None:
    # Codex review on PR #58 (P1): the time stop (open + 2h, with a
    # second-precision open) falls inside a 5-minute bar. The straddling
    # bar's post-cutoff high must not create a stop, and its close must
    # not set the time-stop exit price.
    bars = [
        (0, 100.5, 99.5, 100.0),
        (300_000, 100.5, 99.5, 100.0),
        (600_000, 103.0, 99.5, 101.0),
    ]
    result = scan_short_position(
        entry_price=100.0,
        stop_loss=102.0,
        take_profit_1=98.0,
        take_profit_2=96.0,
        bars=bars,
        start_ms=0,
        end_ms=10 * 300_000,
        time_stop_ms=660_000,
        bar_ms=300_000,
    )

    assert result["event"] == "TIME_STOP"
    assert result["exit_at"] == 660
    assert result["exit_price"] == 100.0


def test_straddling_bar_without_bar_width_keeps_legacy_behaviour() -> None:
    # Same bars, no bar_ms: the straddling bar is admitted by its start
    # and its high fires the stop. Legacy behaviour, kept for direct
    # callers that do not pass a bar width.
    bars = [
        (0, 100.5, 99.5, 100.0),
        (300_000, 100.5, 99.5, 100.0),
        (600_000, 103.0, 99.5, 101.0),
    ]
    result = scan_short_position(
        entry_price=100.0,
        stop_loss=102.0,
        take_profit_1=98.0,
        take_profit_2=96.0,
        bars=bars,
        start_ms=0,
        end_ms=10 * 300_000,
        time_stop_ms=660_000,
    )

    assert result["event"] == "STOP_FIRST"
    assert result["exit_price"] == 102.0


def test_bar_ending_exactly_at_the_cutoff_is_scanned() -> None:
    # Boundary: a bar whose end equals the cutoff is fully covered, so
    # its high may fire the stop.
    bars = [
        (0, 100.5, 99.5, 100.0),
        (300_000, 103.0, 99.5, 101.0),
    ]
    result = scan_short_position(
        entry_price=100.0,
        stop_loss=102.0,
        take_profit_1=98.0,
        take_profit_2=96.0,
        bars=bars,
        start_ms=0,
        end_ms=10 * 300_000,
        time_stop_ms=600_000,
        bar_ms=300_000,
    )

    assert result["event"] == "STOP_FIRST"
    assert result["exit_price"] == 102.0
