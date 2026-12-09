"""Tests for the direct-exchange derivatives fallback (no key, no signup).

All HTTP is mocked with httpx.MockTransport; no live calls are made.
Timestamps are built relative to the real clock because the analyzer
enforces freshness against ``time.time()``.
"""

import asyncio
import time

import httpx
import pytest

from waterfallhunter.core.derivatives import DerivativesAnalyzer
from waterfallhunter.core.direct_derivatives import DirectDerivativesClient


def _now_ms() -> int:
    return int(time.time() * 1000)


def _five_minute_rows(latest_ms: int, count: int = 13) -> list[int]:
    return [latest_ms - (count - 1 - i) * 5 * 60 * 1000 for i in range(count)]


def _binance_funding_rows(now_ms: int) -> list[dict]:
    # Funding settles every 8h; latest settlement 8h ago is inside the 9h cap.
    return [
        {"symbol": "BTCUSDT", "fundingTime": now_ms - 16 * 60 * 60 * 1000, "fundingRate": "0.0001"},
        {"symbol": "BTCUSDT", "fundingTime": now_ms - 8 * 60 * 60 * 1000, "fundingRate": "0.0002"},
    ]


def _binance_taker_rows(now_ms: int, ratio: float = 1.25) -> list[dict]:
    latest = now_ms - 5 * 60 * 1000
    return [
        {"buySellRatio": str(ratio), "sellVol": "100.0", "buyVol": str(100.0 * ratio), "timestamp": ts}
        for ts in _five_minute_rows(latest)
    ]


def _binance_top_rows(now_ms: int) -> list[dict]:
    return [
        {
            "symbol": "BTCUSDT",
            "longAccount": "0.6",
            "longShortRatio": "1.5",
            "shortAccount": "0.4",
            "timestamp": now_ms - 5 * 60 * 1000,
        }
    ]


def _binance_oi_rows(now_ms: int) -> list[dict]:
    latest = now_ms - 5 * 60 * 1000
    return [
        {
            "symbol": "BTCUSDT",
            "sumOpenInterest": str(100_000 + i * 100),
            "sumOpenInterestValue": str(4_800_000_000 + i * 5_000_000),
            "timestamp": ts,
        }
        for i, ts in enumerate(_five_minute_rows(latest))
    ]


def _binance_handler(request: httpx.Request) -> httpx.Response:
    now_ms = _now_ms()
    path = request.url.path
    if path == "/fapi/v1/fundingRate":
        return httpx.Response(200, json=_binance_funding_rows(now_ms))
    if path == "/futures/data/takerlongshortRatio":
        return httpx.Response(200, json=_binance_taker_rows(now_ms))
    if path == "/futures/data/topLongShortAccountRatio":
        return httpx.Response(200, json=_binance_top_rows(now_ms))
    if path == "/futures/data/openInterestHist":
        return httpx.Response(200, json=_binance_oi_rows(now_ms))
    return httpx.Response(404, json={})


def _okx_rubik(rows: list[list]) -> dict:
    return {"code": "0", "data": rows, "msg": ""}


def _okx_handler(request: httpx.Request) -> httpx.Response:
    now_ms = _now_ms()
    latest = now_ms - 5 * 60 * 1000
    params = dict(request.url.params)
    path = request.url.path
    # Per-contract rubik endpoints take instId, never ccy.
    if "rubik" in path:
        assert params.get("instId") in {"BTC-USDT-SWAP", "ALGO-USDT-SWAP", "INIT-USDT-SWAP"}, params
        assert "ccy" not in params, params
    if path == "/api/v5/rubik/stat/contracts/open-interest-history":
        # Rows are [ts, oi contracts, oiCcy, oiUsd]. The client must slice
        # the 25 returned rows to 13.
        rows = [
            [
                str(ts),
                str(100_000 + i * 100),
                str(100 + i),
                str(4_800_000_000 + i * 5_000_000),
            ]
            for i, ts in enumerate(_five_minute_rows(latest, count=25))
        ]
        return httpx.Response(200, json=_okx_rubik(rows))
    if path == "/api/v5/rubik/stat/taker-volume-contract":
        # Rows are [ts, sellVol, buyVol] — sell first.
        rows = [
            [str(ts), "100.0", "125.0"] for ts in _five_minute_rows(latest, count=25)
        ]
        return httpx.Response(200, json=_okx_rubik(rows))
    if path == "/api/v5/rubik/stat/contracts/long-short-account-ratio-contract-top-trader":
        rows = [[str(ts), "1.5"] for ts in _five_minute_rows(latest, count=25)]
        return httpx.Response(200, json=_okx_rubik(rows))
    if path == "/api/v5/public/funding-rate-history":
        return httpx.Response(
            200,
            json={
                "code": "0",
                "data": [
                    {"fundingRate": "0.0001", "fundingTime": str(now_ms - 16 * 60 * 60 * 1000)},
                    {"fundingRate": "0.0002", "fundingTime": str(now_ms - 8 * 60 * 60 * 1000)},
                ],
                "msg": "",
            },
        )
    return httpx.Response(404, json={"code": "1", "msg": "not found"})


def _bybit_handler(request: httpx.Request) -> httpx.Response:
    now_ms = _now_ms()
    latest = now_ms - 5 * 60 * 1000
    path = request.url.path
    if path == "/v5/market/tickers":
        return httpx.Response(
            200,
            json={"retCode": 0, "result": {"list": [{"markPrice": "48000", "fundingRate": "0.0002"}]}},
        )
    if path == "/v5/market/open-interest":
        rows = [
            {"openInterest": str(100_000 + i * 100), "timestamp": str(ts)}
            for i, ts in enumerate(_five_minute_rows(latest))
        ]
        return httpx.Response(200, json={"retCode": 0, "result": {"list": rows}})
    if path == "/v5/market/funding/history":
        return httpx.Response(
            200,
            json={
                "retCode": 0,
                "result": {
                    "list": [
                        {"fundingRate": "0.0001", "fundingRateTimestamp": str(now_ms - 16 * 60 * 60 * 1000)},
                        {"fundingRate": "0.0002", "fundingRateTimestamp": str(now_ms - 8 * 60 * 60 * 1000)},
                    ]
                },
            },
        )
    if path == "/v5/market/account-ratio":
        rows = [
            {"buyRatio": "0.6", "sellRatio": "0.4", "timestamp": str(ts)}
            for ts in _five_minute_rows(latest)
        ]
        return httpx.Response(200, json={"retCode": 0, "result": {"list": rows}})
    return httpx.Response(404, json={"retCode": 404, "retMsg": "not found"})


def _failing_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(500, json={})


def _combined_handler(*handlers):
    called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request.url.host + request.url.path)
        for route, route_handler in handlers:
            if request.url.host == route:
                return route_handler(request)
        return httpx.Response(404, json={})

    handler.called = called  # type: ignore[attr-defined]
    return handler


@pytest.mark.asyncio
async def test_binance_primary_returns_complete_packet_with_venue_provenance():
    client = DirectDerivativesClient(transport=httpx.MockTransport(_binance_handler))
    packet = await client.fetch_packet(market_id="BTCUSDT", analyzer=DerivativesAnalyzer())

    assert packet["available"] is True
    assert packet["source_exchange"] == "direct:binance"
    assert packet["funding_rate"] == 0.0002
    assert packet["taker_buy_sell_ratio"] == 1.25
    assert packet["top_trader_long_short_ratio"] == 1.5
    assert packet["open_interest_usdt"] == 4_800_000_000 + 12 * 5_000_000
    assert packet["oi_change_1h_pct"] > 0
    assert packet["taker_ratio_change_1h"] == 0.0
    assert packet["fallback_attempts"] == []
    assert packet["source_capture"]["provider"] == "direct:binance"


@pytest.mark.asyncio
async def test_fallback_order_binance_then_okx_then_bybit():
    handler = _combined_handler(
        ("fapi.binance.com", _failing_handler),
        ("www.okx.com", _okx_handler),
        ("api.bybit.com", _bybit_handler),
    )
    client = DirectDerivativesClient(transport=httpx.MockTransport(handler))
    packet = await client.fetch_packet(market_id="BTCUSDT", analyzer=DerivativesAnalyzer())

    assert packet["available"] is True
    assert packet["source_exchange"] == "direct:okx"
    assert packet["taker_buy_sell_ratio"] == 1.25
    assert packet["top_trader_long_short_ratio"] == 1.5
    # 13-row slice of 25 OI rows: latest row is i=24, OI in USD is row[3].
    assert packet["open_interest_usdt"] == 4_800_000_000 + 24 * 5_000_000
    assert packet["oi_change_1h_pct"] > 0
    # 13-row slice of 25 rubik rows: 60-minute span, so the 1h taker change exists.
    assert packet["taker_ratio_change_1h"] == 0.0
    assert [attempt["exchange"] for attempt in packet["fallback_attempts"]] == [
        "direct:binance"
    ]
    # Bybit was never tried once OKX produced a complete packet.
    assert not any("api.bybit.com" in url for url in handler.called)


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_fetch_packet_skips_recently_failed_venue():
    handler = _combined_handler(
        ("fapi.binance.com", _failing_handler),
        ("www.okx.com", _okx_handler),
        ("api.bybit.com", _bybit_handler),
    )
    client = DirectDerivativesClient(transport=httpx.MockTransport(handler))
    first = await client.fetch_packet(
        market_id="BTCUSDT", analyzer=DerivativesAnalyzer()
    )
    second = await client.fetch_packet(
        market_id="BTCUSDT", analyzer=DerivativesAnalyzer()
    )

    assert first["available"] is True
    assert first["source_exchange"] == "direct:okx"
    assert second["available"] is True
    assert second["source_exchange"] == "direct:okx"
    # Binance failed on the first sweep and is cached for 5 minutes, so the
    # second sweep never called it again (4 requests: one per endpoint).
    binance_calls = [
        url for url in handler.called if url.startswith("fapi.binance.com")
    ]
    assert len(binance_calls) == 4
    assert any(
        attempt["exchange"] == "direct:binance"
        and "cached" in attempt["reason"]
        for attempt in second["fallback_attempts"]
    )


@pytest.mark.asyncio
async def test_fetch_packet_total_deadline_returns_unavailable_fast():
    async def hanging_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30.0)
        return httpx.Response(500, json={})

    client = DirectDerivativesClient(transport=httpx.MockTransport(hanging_handler))
    client.TOTAL_DEADLINE_SECONDS = 0.2
    started = time.monotonic()
    packet = await client.fetch_packet(
        market_id="BTCUSDT", analyzer=DerivativesAnalyzer()
    )
    elapsed = time.monotonic() - started

    assert packet["available"] is False
    assert elapsed < 5.0
    assert any(
        "deadline" in attempt["reason"]
        for attempt in packet["fallback_attempts"]
    )


@pytest.mark.asyncio
async def test_bybit_alone_cannot_complete_packet_without_taker_volume():
    handler = _combined_handler(
        ("fapi.binance.com", _failing_handler),
        ("www.okx.com", _failing_handler),
        ("api.bybit.com", _bybit_handler),
    )
    client = DirectDerivativesClient(transport=httpx.MockTransport(handler))
    packet = await client.fetch_packet(market_id="BTCUSDT", analyzer=DerivativesAnalyzer())

    assert packet["available"] is False
    assert [attempt["exchange"] for attempt in packet["fallback_attempts"]] == [
        "direct:binance",
        "direct:okx",
        "direct:bybit",
    ]
    bybit_attempt = packet["fallback_attempts"][2]
    assert "taker" in bybit_attempt["reason"]


@pytest.mark.asyncio
async def test_bybit_oi_value_uses_mark_price():
    transport = httpx.MockTransport(_bybit_handler)
    client = DirectDerivativesClient(transport=transport)
    async with httpx.AsyncClient(transport=transport) as http_client:
        rows, reason = await client._fetch_bybit(http_client, "BTCUSDT")
    assert reason is None
    assert rows is not None
    # Latest row: 101200 contracts * $48,000 mark price.
    assert rows["open_interest_rows"][-1]["sumOpenInterestValue"] == 101200 * 48000
    assert rows["taker_rows"] == []
    assert rows["top_trader_rows"][-1]["longShortRatio"] == pytest.approx(1.5)


def test_okx_rubik_trap_codes_are_rejected():
    client = DirectDerivativesClient()
    # 51012 "Token does not exist": ccy=USDT with instId. 50014: missing ccy.
    assert client._okx_rubik_rows({"code": "51012", "data": [], "msg": ""}) is None
    assert client._okx_rubik_rows({"code": "50014", "data": [], "msg": ""}) is None
    assert client._okx_rubik_rows({"code": "0", "data": [["1", "2"]], "msg": ""}) == [
        ["1", "2"]
    ]


def test_okx_symbol_mapping():
    assert DirectDerivativesClient._okx_parts("BTCUSDT") == ("BTC", "BTC-USDT-SWAP")
    # Binance multiplier prefixes are not OKX instrument names.
    assert DirectDerivativesClient._okx_parts("1000PEPEUSDT") == ("PEPE", "PEPE-USDT-SWAP")
    assert DirectDerivativesClient._okx_parts("10000BONKUSDT") == ("BONK", "BONK-USDT-SWAP")
    assert DirectDerivativesClient._okx_parts("1MBABYDOGEUSDT") == (
        "BABYDOGE",
        "BABYDOGE-USDT-SWAP",
    )
    assert DirectDerivativesClient._okx_parts("1000SATSUSDT") == ("SATS", "SATS-USDT-SWAP")
    # ...but a leading digit that is part of the coin name is kept.
    assert DirectDerivativesClient._okx_parts("1INCHUSDT") == ("1INCH", "1INCH-USDT-SWAP")
    assert DirectDerivativesClient._okx_parts("BTC/USD") is None
    assert DirectDerivativesClient._unified_symbol("ALGOUSDT") == "ALGO/USDT:USDT"
    assert DirectDerivativesClient._unified_symbol("ALGO/USD") is None


@pytest.mark.asyncio
async def test_okx_requests_to_one_endpoint_are_paced(monkeypatch):
    monkeypatch.setattr(
        "waterfallhunter.core.direct_derivatives._OKX_MIN_INTERVAL_SECONDS",
        0.1,
    )
    client = DirectDerivativesClient()
    started = time.monotonic()
    await asyncio.gather(
        *(client._pace_okx("/api/v5/rubik/stat/taker-volume-contract") for _ in range(4))
    )
    # 4 pacings of one endpoint reserve slots 0.1s apart: ~0.3s total.
    assert time.monotonic() - started >= 0.25


@pytest.mark.asyncio
async def test_okx_liquidations_use_aliased_inst_id():
    now_ms = _now_ms()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v5/public/instruments":
            params = dict(request.url.params)
            assert params["instId"] == "PEPE-USDT-SWAP"
            return httpx.Response(
                200,
                json={"code": "0", "data": [{"instId": "PEPE-USDT-SWAP", "ctVal": "1000"}], "msg": ""},
            )
        if request.url.path == "/api/v5/public/liquidation-orders":
            params = dict(request.url.params)
            assert params["uly"] == "PEPE-USDT"
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": [
                        {
                            "details": [
                                {
                                    "ts": str(now_ms - 30_000),
                                    "side": "sell",
                                    "sz": "40",
                                    "bkPx": "0.00001",
                                    "posSide": "long",
                                }
                            ]
                        }
                    ],
                    "msg": "",
                },
            )
        return httpx.Response(404, json={"code": "1", "msg": "not found"})

    client = DirectDerivativesClient(transport=httpx.MockTransport(handler))
    result = await client.fetch_okx_liquidations(market_id="1000PEPEUSDT")

    assert result["available"] is True
    # The liquidation store keys on the Binance-style unified symbol.
    assert result["unified_symbol"] == "1000PEPE/USDT:USDT"
    assert len(result["events"]) == 1
    assert result["events"][0]["notional_usd"] == pytest.approx(0.4)


@pytest.mark.asyncio
async def test_okx_liquidations_use_contract_value_for_notional():
    now_ms = _now_ms()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v5/public/instruments":
            return httpx.Response(
                200,
                json={"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "ctVal": "0.01"}], "msg": ""},
            )
        if request.url.path == "/api/v5/public/liquidation-orders":
            params = dict(request.url.params)
            assert params["instType"] == "SWAP"
            assert params["state"] == "filled"
            assert params["uly"] == "BTC-USDT"
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": [
                        {
                            "details": [
                                {
                                    "ts": str(now_ms - 30_000),
                                    "side": "sell",
                                    "sz": "40",
                                    "bkPx": "48000",
                                    "posSide": "long",
                                }
                            ]
                        }
                    ],
                    "msg": "",
                },
            )
        return httpx.Response(404, json={"code": "1", "msg": "not found"})

    client = DirectDerivativesClient(transport=httpx.MockTransport(handler))
    result = await client.fetch_okx_liquidations(market_id="BTCUSDT")

    assert result["available"] is True
    assert result["unified_symbol"] == "BTC/USDT:USDT"
    assert len(result["events"]) == 1
    event = result["events"][0]
    assert event["side"] == "sell"
    # sz 40 contracts * ctVal 0.01 BTC * $48,000 = $19,200.
    assert event["notional_usd"] == pytest.approx(19_200.0)


@pytest.mark.asyncio
async def test_okx_liquidations_fail_closed_without_contract_value():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v5/public/instruments":
            return httpx.Response(
                200, json={"code": "0", "data": [{"instId": "BTC-USDT-SWAP"}], "msg": ""}
            )
        return httpx.Response(
            200, json={"code": "0", "data": [{"details": []}], "msg": ""}
        )

    client = DirectDerivativesClient(transport=httpx.MockTransport(handler))
    result = await client.fetch_okx_liquidations(market_id="BTCUSDT")
    assert result["available"] is False
    assert "ctVal" in result["reason"]


@pytest.mark.asyncio
async def test_okx_liquidations_reject_non_usdt_market_id():
    client = DirectDerivativesClient(transport=httpx.MockTransport(_failing_handler))
    result = await client.fetch_okx_liquidations(market_id="BTC/USD")
    assert result["available"] is False
