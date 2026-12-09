"""Pump-age measurement for the 72h pump lookback (Phase B trigger spec).

Operational definition (stated explicitly - the quantumshort scanner
has no pump-age parameter anywhere in its code; the trigger is a 1m
sweep of the 15m swing high + close back + CHOCH + volume spike, and
the 72h lookback is Has's rule, 2026-12-09):

- A "pump peak" is a bar whose high exceeds every bar after it up to
  the entry (a backward running maximum: the most recent top) AND
  whose high is at least `rise_pct` above the lowest low in the
  `rise_window_hours` before the peak (a sharp vertical rise into the
  top, not a slow drift).
- The most recent pump is the latest such peak before the entry.
- Pump age is the entry time minus the peak time.
- Returns None when no bar qualifies in the available history. The
  klines start 2026-09-12, so for the earliest entries the pump may
  predate the window; a None means "no qualifying pump in-window",
  not "no pump ever".

Caveat on what the check can and cannot show: executed entries are
conditioned on the scanner having signalled. If the scanner used a
72h lookback, no entry older than 72h could appear by construction,
so an all-inside-72h result is CONSISTENT with 72h but cannot prove
it (and cannot distinguish 72h from any shorter lookback above the
max observed age). Entries BEYOND 72h would falsify it: the lookback
was longer than 72h, or the pump definition is wrong.
"""

from __future__ import annotations

import statistics

MS_PER_HOUR = 3_600_000


def pump_age_at_entry(
    bars: list[tuple[int, float, float, float]],
    entry_time: int,
    *,
    rise_pct: float = 10.0,
    rise_window_hours: float = 24.0,
) -> dict | None:
    """Most recent pump peak before `entry_time` (epoch seconds).

    Bars are (timestamp_ms, high, low, close), ascending. Returns a
    dict with age_seconds, peak_time, peak_price, trough_price and
    the measured rise_pct, or None when no bar qualifies.
    """
    entry_ms = entry_time * 1000
    prior = [bar for bar in bars if bar[0] < entry_ms]
    if not prior:
        return None
    # Backward running maxima: candidate tops, most recent first.
    run_max = float("-inf")
    candidates: list[tuple[int, float]] = []
    for timestamp_ms, high, _low, _close in reversed(prior):
        if high > run_max:
            run_max = high
            candidates.append((timestamp_ms // 1000, high))
    rise_window_ms = int(rise_window_hours * MS_PER_HOUR)
    for peak_s, peak_high in candidates:
        window_start_ms = peak_s * 1000 - rise_window_ms
        trough = min(
            (low for ts_ms, _h, low, _c in prior
             if window_start_ms <= ts_ms <= peak_s * 1000),
            default=None,
        )
        if trough is None or trough <= 0:
            continue
        rise = (peak_high - trough) / trough * 100.0
        if rise >= rise_pct:
            return {
                "age_seconds": entry_time - peak_s,
                "peak_time": peak_s,
                "peak_price": peak_high,
                "trough_price": trough,
                "rise_pct": round(rise, 4),
            }
    return None


def pump_age_distribution(
    positions: list[dict],
    klines: dict[str, list[tuple[int, float, float, float]]],
    *,
    rise_pct: float = 10.0,
    rise_window_hours: float = 24.0,
) -> dict:
    """Pump-age summary over positions with klines.

    Returns the measured ages (hours), the count with no qualifying
    pump, and the counts beyond 24h / 48h / 72h.
    """
    ages_hours: list[float] = []
    no_pump = 0
    tested = 0
    for position in positions:
        bars = klines.get(position["symbol"])
        if bars is None:
            continue
        tested += 1
        found = pump_age_at_entry(
            bars,
            position["open_time"],
            rise_pct=rise_pct,
            rise_window_hours=rise_window_hours,
        )
        if found is None:
            no_pump += 1
        else:
            ages_hours.append(found["age_seconds"] / 3600.0)
    ages_hours.sort()
    return {
        "rise_pct": rise_pct,
        "rise_window_hours": rise_window_hours,
        "tested": tested,
        "measured": len(ages_hours),
        "no_pump_in_window": no_pump,
        "median_hours": (
            round(statistics.median(ages_hours), 2) if ages_hours else None
        ),
        "max_hours": round(max(ages_hours), 2) if ages_hours else None,
        "min_hours": round(min(ages_hours), 2) if ages_hours else None,
        "beyond_24h": sum(1 for age in ages_hours if age > 24.0),
        "beyond_48h": sum(1 for age in ages_hours if age > 48.0),
        "beyond_72h": sum(1 for age in ages_hours if age > 72.0),
        "ages_hours": [round(age, 2) for age in ages_hours],
    }
