"""Measured LBank USDT-perp venue parameters for the post-mortem replay.

The locked replay fills stops at the stop price with zero slippage and
no spread, on MEXC proxy klines, and charges the export's actual fees.
That model is the validation baseline and is unchanged. This module is
the LBank calibration layer on top of it: per-symbol spreads, top-of-
book depth and 20-level ask books, price ticks, min order cost/volume,
max leverage, and funding rates — all MEASURED live from LBank on
2026-12-09 (fixture
``backend/tests/fixtures/lbank-postmortem/lbank_venue_2026-12-09.json``),
not a generic range.

Source of each number (fixture `source` field + provenance):
- instrument: LBank perpetual instrument endpoint via ccxt
  `load_markets` (priceTick, minOrderCost, minOrderVolume,
  maxLeverage, volumeTick).
- spread / depth / book: ccxt `fetch_order_book(limit=20)` per
  symbol, same snapshot as the instrument read.
- funding: LBank ticker `fundingRate` (per 4h interval).
- fees: NOT from this fixture — from Has's own export (209 rows):
  taker 6.0 bps, maker 2.0 bps, median, range 2.0–6.0 (verified in
  the repo: 182 taker rows at exactly 6.00 bps, 21 maker rows at
  exactly 2.00 bps, 6 liquidation rows at 6.00 bps). The export's
  per-trade fees are already in the replay; this module only prices
  MODELED fills (a stop-market or time-stop exit is a taker fill at
  6 bps).

Conventions, stated so the calibration is auditable:
- Spread is the full top-of-book spread in basis points. The entry
  leg charges the full spread (a short sells at the bid); the stop
  leg charges the full spread plus the depth walk. That is
  conservative by about half a spread per leg versus a trade-price
  (mid) trigger, and it matches the previous generic model's entry
  convention, so the LBank numbers are comparable to the old grid.
- Depth walk: covering a short buys at the ask. The walk is the
  volume-weighted average ask minus the best ask, in bps, for the
  position's own notional, over the measured 20-level book. A
  position that fits inside the top ask level walks 0 bps.
- Tick rounding: the stop level is rounded to the NEAREST tick
  multiple (the exchange requires prices on tick). The entry is a
  real LBank fill and is already on tick; TPs are not exit events
  in the replay scan, so only the stop is rounded. The rounding
  delta is reported per position.
- Funding: the central case models funding as 0 (see
  `funding_cost_usdt` and the calibration runner: the median rate
  is 0.5 bps per 4h and a 2h hold crosses at most one funding
  timestamp, so the expected cost is ~0.25 bps of notional). The
  only material outlier is ZETA at -48 bps per 4h, reported as a
  sensitivity, not folded into the central totals, because today's
  rate is a snapshot applied to Sep-Oct holds.
- Unknown symbol (not in the fixture): the measured MEDIAN spread
  (3.93 bps) with no tick rounding and no walk. The three untested
  symbols (1MBABYDOGE, PTB delisted; PUMP has no MEXC klines) are
  counted at actual P&L anyway, so the fallback never fires on the
  fixture — it exists for the live path.
- Leverage: the 5x cap is inside every symbol's max leverage (min
  10x, TAKEUSDT), so no symbol is leverage-constrained at 5x.

Terminology: in crypto the unit is a POSITION, never a lot.
"""

from __future__ import annotations

import json
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

# Taker fee from Has's export: 182 taker rows at exactly 6.00 bps.
TAKER_FEE_BPS = 6.0
TAKER_FEE_RATE = TAKER_FEE_BPS / 10_000.0

# Funding timestamps on LBank are every 4h at 00:00/04:00/08:00/12:00/
# 16:00/20:00 UTC (confirmed: the WAL ticker's nextFeeTime was
# 2026-12-09T00:00:00Z).
FUNDING_INTERVAL_SECONDS = 4 * 3_600

# Fallback spread for a symbol with no measured book: the measured
# median across the 46 listed historical symbols (see the fixture),
# 3.935 bps rounded to 2dp. (Audit 2026-12-09: an earlier 4.13 had no
# derivation anywhere in the repo; the fixture median is 3.93.)
FALLBACK_SPREAD_BPS = 3.93


_NUMERIC_FIELDS = (
    "price_tick",
    "volume_tick",
    "min_order_cost_usdt",
    "min_order_volume_coins",
    "max_leverage",
    "contract_size",
    "best_bid",
    "best_ask",
    "spread_bps",
    "top_bid_depth_usd",
    "top_ask_depth_usd",
    "last",
    "funding_rate_per_4h",
    "quote_volume_24h_usdt",
)


def _coerce(entry: dict) -> dict:
    """ccxt returns some fields as strings; coerce the numeric ones."""
    out = dict(entry)
    for field in _NUMERIC_FIELDS:
        value = out.get(field)
        if isinstance(value, str):
            try:
                out[field] = float(value)
            except ValueError:
                pass
    levels = out.get("ask_levels")
    if isinstance(levels, list):
        out["ask_levels"] = [[float(p), float(v)] for p, v in levels]
    levels = out.get("bid_levels")
    if isinstance(levels, list):
        out["bid_levels"] = [[float(p), float(v)] for p, v in levels]
    return out


def load_venue(path: str | Path) -> dict:
    """Load the venue fixture (measured LBank parameters).

    The cross-check symbols (EDEN/RIVER/DOGE, the live-signal
    universe) are merged into the same symbol table as the 48
    historical symbols — same shape, same snapshot.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    symbols = {}
    for symbol, entry in data.get("symbols", {}).items():
        symbols[symbol] = _coerce(entry)
    for symbol, entry in data.get("cross_check", {}).items():
        symbols.setdefault(symbol, _coerce(entry))
    return {
        "measured_at": data.get("generated_at_utc"),
        "source": data.get("source"),
        "symbols": symbols,
        "cross_check": dict(data.get("cross_check", {})),
    }


def venue_for(venue: dict | None, symbol: str) -> dict | None:
    """Measured parameters for a symbol, or None when unlisted/unknown."""
    if not venue:
        return None
    entry = venue.get("symbols", {}).get(symbol)
    if not entry or not entry.get("listed"):
        return None
    return entry


def spread_bps(venue: dict | None, symbol: str) -> float:
    """Per-symbol measured spread, else the measured median fallback."""
    entry = venue_for(venue, symbol)
    if entry is not None and entry.get("spread_bps") is not None:
        return float(entry["spread_bps"])
    return FALLBACK_SPREAD_BPS


def price_tick(venue: dict | None, symbol: str) -> float | None:
    """Price tick for a symbol, or None when unknown (no rounding)."""
    entry = venue_for(venue, symbol)
    if entry is None:
        return None
    tick = entry.get("price_tick")
    return float(tick) if tick else None


def round_to_tick(price: float, tick: float | None) -> float:
    """Round a price to the nearest tick multiple (nearest, ties up).

    Decimal arithmetic, not float: ``price / tick`` in binary float can
    sit a hair below an exact half (e.g. 0.00015 / 0.0001 is
    1.4999999999999998), which made exact ties round down. Decimal on
    the decimal repr keeps ties exact, so ties round up as documented.
    """
    if tick is None or tick <= 0:
        return price
    units = (Decimal(str(price)) / Decimal(str(tick))).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return float(units * Decimal(str(tick)))


def ask_walk_bps(ask_levels: list, notional_usd: float) -> float | None:
    """VWAP walk above the best ask, in bps, for covering notional_usd.

    Ask levels are [[price, volume], ...] best-first. Returns 0.0 when
    the notional fits inside the top level, None when the measured
    book cannot fill the notional (too thin — the caller flags it).
    """
    if notional_usd <= 0 or not ask_levels:
        return 0.0
    best_ask = float(ask_levels[0][0])
    remaining = float(notional_usd)
    filled_value = 0.0
    filled_qty = 0.0
    for price_raw, volume_raw in ask_levels:
        price = float(price_raw)
        volume = float(volume_raw)
        level_usd = price * volume
        take_usd = min(level_usd, remaining)
        take_qty = take_usd / price
        filled_value += take_qty * price
        filled_qty += take_qty
        remaining -= take_usd
        if remaining <= 1e-9:
            break
    if remaining > 1e-9 or filled_qty <= 0:
        return None
    vwap = filled_value / filled_qty
    return (vwap - best_ask) / best_ask * 10_000.0


def full_book_walk_bps(ask_levels: list) -> float:
    """VWAP walk above the best ask for the whole measured book.

    Used only when the book cannot fill a notional: it is the lower
    bound on the true walk (the fill would continue past the book).
    """
    if not ask_levels:
        return 0.0
    best_ask = float(ask_levels[0][0])
    filled_value = 0.0
    filled_qty = 0.0
    for price_raw, volume_raw in ask_levels:
        price = float(price_raw)
        volume = float(volume_raw)
        filled_value += price * volume
        filled_qty += volume
    if filled_qty <= 0:
        return 0.0
    return (filled_value / filled_qty - best_ask) / best_ask * 10_000.0


def stop_fill_cost_bps(venue: dict | None, symbol: str, notional_usd: float) -> dict:
    """Stop-fill cost above the trigger level, in bps: spread + walk.

    Returns the spread, the walk (0.0 when the notional fits the top
    level), and whether the measured book could fill the notional.
    """
    entry = venue_for(venue, symbol)
    spread = spread_bps(venue, symbol)
    if entry is None or not entry.get("ask_levels"):
        return {"spread_bps": spread, "walk_bps": 0.0, "filled": True}
    walk = ask_walk_bps(entry["ask_levels"], notional_usd)
    if walk is None:
        return {"spread_bps": spread, "walk_bps": None, "filled": False}
    return {"spread_bps": spread, "walk_bps": round(walk, 2), "filled": True}


def funding_crossings(open_time_s: int, exit_time_s: int) -> int:
    """Funding timestamps crossed by a hold window (4h UTC grid)."""
    if exit_time_s <= open_time_s:
        return 0
    first = (open_time_s // FUNDING_INTERVAL_SECONDS + 1) * FUNDING_INTERVAL_SECONDS
    if first > exit_time_s:
        return 0
    return 1 + (exit_time_s - first) // FUNDING_INTERVAL_SECONDS


def funding_cost_usdt(
    venue: dict | None,
    symbol: str,
    open_time_s: int,
    exit_time_s: int,
    notional_usd: float,
) -> float:
    """Funding P&L for a short hold at today's measured rate.

    Funding rate > 0 means longs pay shorts (a short RECEIVES);
    rate < 0 means shorts pay. Charged once per crossed 4h timestamp.
    The central case models funding as 0; this is the sensitivity.
    """
    entry = venue_for(venue, symbol)
    if entry is None or entry.get("funding_rate_per_4h") is None:
        return 0.0
    rate = float(entry["funding_rate_per_4h"])
    crossings = funding_crossings(open_time_s, exit_time_s)
    return rate * crossings * notional_usd


def min_order_cost_usdt(venue: dict | None, symbol: str) -> float | None:
    """Min order cost (notional) for a symbol, or None when unknown."""
    entry = venue_for(venue, symbol)
    if entry is None:
        return None
    value = entry.get("min_order_cost_usdt")
    return float(value) if value is not None else None


def min_order_volume_coins(venue: dict | None, symbol: str) -> float | None:
    """Min order volume (coins) for a symbol, or None when unknown."""
    entry = venue_for(venue, symbol)
    if entry is None:
        return None
    value = entry.get("min_order_volume_coins")
    return float(value) if value is not None else None


def max_leverage(venue: dict | None, symbol: str) -> float | None:
    """Max leverage for a symbol, or None when unknown."""
    entry = venue_for(venue, symbol)
    if entry is None:
        return None
    value = entry.get("max_leverage")
    return float(value) if value is not None else None
