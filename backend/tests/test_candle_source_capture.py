import asyncio
from unittest.mock import patch

from waterfallhunter.core.candle_analyzer import MultiTimeframeAnalyzer


NOW_SECONDS = 2_000_000_000.0


def _rows(gap: int):
    now_ms = int(NOW_SECONDS * 1000)
    return [
        [now_ms - (120 - index) * gap, 10.0, 10.5, 9.5, 9.8, 100.0]
        for index in range(120)
    ]


class PrimaryExchange:
    async def fetch_ohlcv(self, symbol, timeframe, limit):
        return _rows(MultiTimeframeAnalyzer.timeframe_ms[timeframe])


class ConfirmationExchange:
    async def fetch_ohlcv(self, symbol, timeframe, limit):
        assert timeframe == "15m"
        return _rows(MultiTimeframeAnalyzer.timeframe_ms["15m"])


def test_candle_analyzer_returns_exact_validated_closed_source_rows():
    analyzer = MultiTimeframeAnalyzer()
    with patch("waterfallhunter.core.candle_analyzer.time.time", return_value=NOW_SECONDS):
        result = asyncio.run(
            analyzer.analyze_candles(
                PrimaryExchange(),
                "TEST/USDT:USDT",
                ConfirmationExchange(),
                "TEST/USDT:USDT",
            )
        )

    capture = result["source_capture"]
    assert capture["raw_ohlcv_captured"] is True
    assert capture["confirmation_ohlcv_captured"] is True
    assert set(capture["primary_closed_ohlcv"]) == {"5m", "15m", "1h", "4h"}
    assert all(len(rows) == 120 for rows in capture["primary_closed_ohlcv"].values())
    assert len(capture["confirmation_closed_ohlcv_15m"]) == 120
    assert capture["primary_closed_ohlcv"]["5m"][-1][0] == int(NOW_SECONDS * 1000) - 300_000


class CountingExchange:
    def __init__(self, exchange_id: str, *, lag_intervals: int = 0):
        self.id = exchange_id
        self.lag_intervals = lag_intervals
        self.fetch_count = {}

    async def fetch_ohlcv(self, symbol, timeframe, limit):
        self.fetch_count[timeframe] = self.fetch_count.get(timeframe, 0) + 1
        gap = MultiTimeframeAnalyzer.timeframe_ms[timeframe]
        now_ms = int(NOW_SECONDS * 1000)
        expected = (now_ms // gap) * gap - gap
        latest = expected - self.lag_intervals * gap
        start = latest - (limit - 1) * gap
        return [
            [start + index * gap, 10.0, 10.5, 9.5, 9.8, 100.0]
            for index in range(limit)
        ]


def test_closed_ohlcv_cache_reuses_primary_and_confirmation_inside_same_bucket():
    analyzer = MultiTimeframeAnalyzer()
    primary = CountingExchange("primary")
    confirmation = CountingExchange("confirmation")
    with patch("waterfallhunter.core.candle_analyzer.time.time", return_value=NOW_SECONDS):
        asyncio.run(analyzer.analyze_candles(primary, "TEST/USDT:USDT", confirmation, "TEST/USDT:USDT"))
        asyncio.run(analyzer.analyze_candles(primary, "TEST/USDT:USDT", confirmation, "TEST/USDT:USDT"))
    assert primary.fetch_count == {tf: 1 for tf in analyzer.timeframes}
    assert confirmation.fetch_count == {"15m": 1}


def test_closed_ohlcv_cache_refetches_after_timeframe_boundary():
    analyzer = MultiTimeframeAnalyzer()
    primary = CountingExchange("primary")
    with patch("waterfallhunter.core.candle_analyzer.time.time", return_value=NOW_SECONDS):
        asyncio.run(analyzer.analyze_candles(primary, "TEST/USDT:USDT"))
    with patch(
        "waterfallhunter.core.candle_analyzer.time.time",
        return_value=NOW_SECONDS + 3600.0,
    ):
        asyncio.run(analyzer.analyze_candles(primary, "TEST/USDT:USDT"))

    assert primary.fetch_count["1h"] == 2


def test_lagged_closed_ohlcv_response_is_used_but_not_cached():
    analyzer = MultiTimeframeAnalyzer()
    exchange = CountingExchange("lagged", lag_intervals=1)
    with patch("waterfallhunter.core.candle_analyzer.time.time", return_value=NOW_SECONDS):
        first = asyncio.run(
            analyzer._load_closed_series(exchange, "TEST/USDT:USDT", "15m")
        )
        second = asyncio.run(
            analyzer._load_closed_series(exchange, "TEST/USDT:USDT", "15m")
        )

    assert first is not None
    assert second is not None
    assert exchange.fetch_count["15m"] == 2


def test_closed_ohlcv_cache_is_bounded_and_evicts_oldest_series():
    analyzer = MultiTimeframeAnalyzer()
    analyzer.cache_max_entries = 2
    exchange = CountingExchange("primary")

    with patch("waterfallhunter.core.candle_analyzer.time.time", return_value=NOW_SECONDS):
        for symbol in ("A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT"):
            asyncio.run(analyzer._load_closed_series(exchange, symbol, "15m"))

    assert len(analyzer._closed_series_cache) == 2
    assert analyzer.cache_diagnostics()["evictions"] == 1


def test_hype_context_probe_fetches_only_closed_4h_series():
    analyzer = MultiTimeframeAnalyzer()
    exchange = CountingExchange("hype-only")
    with patch("waterfallhunter.core.candle_analyzer.time.time", return_value=NOW_SECONDS):
        result = asyncio.run(analyzer.analyze_hype_context(exchange, "TEST/USDT:USDT"))

    assert result["valid"] is True
    assert result["hype_context"] is False
    assert result["details"]["valid"] is True
    assert exchange.fetch_count == {"4h": 1}
    assert set(result["source_capture"]["primary_closed_ohlcv"]) == {"4h"}
    assert result["source_capture"]["raw_ohlcv_captured"] is False


def test_confirmation_ohlcv_failure_is_logged_not_silent(caplog):
    import logging

    class FailingConfirmationExchange:
        id = "lbank"

        async def fetch_ohlcv(self, symbol, timeframe, limit):
            raise Exception("BadSymbol: Invalid Trading Pair")

    analyzer = MultiTimeframeAnalyzer()
    with (
        patch("waterfallhunter.core.candle_analyzer.time.time", return_value=NOW_SECONDS),
        caplog.at_level(logging.WARNING, logger="WaterfallHunter.CandleAnalyzer"),
    ):
        result = asyncio.run(
            analyzer.analyze_candles(
                PrimaryExchange(),
                "TEST/USDT:USDT",
                FailingConfirmationExchange(),
                "TEST/USDT:USDT",
            )
        )

    capture = result["source_capture"]
    assert capture["raw_ohlcv_captured"] is True
    assert capture["confirmation_ohlcv_captured"] is False
    assert capture["confirmation_closed_ohlcv_15m"] is None
    assert "Confirmation 15m OHLCV unavailable from lbank" in caplog.text
    assert "BadSymbol" in caplog.text


def test_hype_context_source_capture_does_not_assert_failed_confirmation():
    analyzer = MultiTimeframeAnalyzer()
    exchange = CountingExchange("hype-only")
    with patch("waterfallhunter.core.candle_analyzer.time.time", return_value=NOW_SECONDS):
        result = asyncio.run(analyzer.analyze_hype_context(exchange, "TEST/USDT:USDT"))

    assert result["valid"] is True
    # The prefilter path never attempts a confirmation fetch, so it must
    # not assert a failed capture: the key is absent, not False.
    assert "confirmation_ohlcv_captured" not in result["source_capture"]
    assert result["source_capture"]["raw_ohlcv_captured"] is False


def test_failing_lbank_confirmation_falls_through_to_working_venue():
    from waterfallhunter.core.multi_exchange import MultiExchangeGateway

    class LbankLikeExchange:
        id = "lbank"
        markets = {
            "TEST/USDT:USDT": {
                "active": True,
                "linear": True,
                "settle": "USDT",
                "swap": True,
            },
        }

        async def fetch_ticker(self, symbol):
            return {"last": 10.0}

        async def fetch_ohlcv(self, symbol, timeframe, limit):
            raise Exception("BadSymbol: Invalid Trading Pair")

    class KlineCapableExchange:
        id = "binance"
        markets = {
            "TEST/USDT:USDT": {
                "active": True,
                "linear": True,
                "settle": "USDT",
                "swap": True,
            },
        }

        async def fetch_ticker(self, symbol):
            return {"last": 10.0}

        async def fetch_ohlcv(self, symbol, timeframe, limit):
            if limit == 1:
                return [[int(NOW_SECONDS * 1000) - 900_000, 10.0, 10.5, 9.5, 9.8, 100.0]]
            gap = MultiTimeframeAnalyzer.timeframe_ms[timeframe]
            now_ms = int(NOW_SECONDS * 1000)
            rows = [
                [now_ms - (120 - index) * gap, 10.0, 10.5, 9.5, 9.9 - index * 0.001, 100.0]
                for index in range(120)
            ]
            rows[-2][2] = 10.4
            rows[-1][2] = 10.3
            return rows

    exchanges = {"lbank": LbankLikeExchange(), "binance": KlineCapableExchange()}
    gateway = MultiExchangeGateway()
    gateway.priority_chain = ["lbank", "binance"]
    gateway._markets_loaded = {"lbank": True, "binance": True}

    async def get_exchange(name):
        return exchanges[name]

    gateway._get_exchange = get_exchange

    exchange, mapped = asyncio.run(
        gateway.get_confirmation_exchange(
            "TEST/USDT:USDT", "bybit", reference_price=10.0
        )
    )
    assert getattr(exchange, "id", None) == "binance"
    assert mapped == "TEST/USDT:USDT"

    analyzer = MultiTimeframeAnalyzer()
    with patch("waterfallhunter.core.candle_analyzer.time.time", return_value=NOW_SECONDS):
        result = asyncio.run(
            analyzer.analyze_candles(
                PrimaryExchange(), "TEST/USDT:USDT", exchange, mapped
            )
        )

    capture = result["source_capture"]
    assert capture["confirmation_ohlcv_captured"] is True
    assert len(capture["confirmation_closed_ohlcv_15m"]) == 120
    assert result["cross_exchange_confirmed"] is True
