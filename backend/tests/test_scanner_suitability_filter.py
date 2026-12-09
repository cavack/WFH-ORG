"""Scanner suitability filter (2026-12-09).

The LBank execution-suitability classification replaces the temporary volume
floor as the scanner filter: SUITABLE / MARGINAL pass, POOR is blocked, and
UNKNOWN (insufficient evidence) keeps the volume-floor behaviour until the
symbol has evidence. Observational only — universe selection, never an entry
gate; trade_eligible stays null.
"""

import asyncio

from waterfallhunter.discovery.lbank_scanner import (
    FORCED_SCAN_SYMBOLS,
    LBankCatalogScanner,
)


def _scanner(provider=None):
    return LBankCatalogScanner(db_adapter=None, suitability_provider=provider)


def test_suitable_passes_below_volume_floor():
    scanner = _scanner()
    assert (
        scanner._temporary_scan_eligibility(
            "MEME/USDT:USDT", 0.1, 0.0, suitability_status="SUITABLE"
        )
        is True
    )


def test_marginal_passes_below_volume_floor():
    scanner = _scanner()
    assert (
        scanner._temporary_scan_eligibility(
            "MEME/USDT:USDT", 0.1, 0.0, suitability_status="MARGINAL"
        )
        is True
    )


def test_poor_blocked_even_above_volume_floor():
    scanner = _scanner()
    assert (
        scanner._temporary_scan_eligibility(
            "MEME/USDT:USDT", 0.1, 5_000_000.0, suitability_status="POOR"
        )
        is False
    )


def test_unknown_falls_back_to_volume_floor():
    scanner = _scanner()
    assert (
        scanner._temporary_scan_eligibility(
            "MEME/USDT:USDT", 0.1, 2_000_000.0, suitability_status="UNKNOWN"
        )
        is True
    )
    assert (
        scanner._temporary_scan_eligibility(
            "MEME/USDT:USDT", 0.1, 1_999_999.0, suitability_status="UNKNOWN"
        )
        is False
    )
    # Hysteresis still applies for already-eligible symbols.
    assert (
        scanner._temporary_scan_eligibility(
            "MEME/USDT:USDT",
            0.1,
            1_700_000.0,
            currently_eligible=True,
            suitability_status="UNKNOWN",
        )
        is True
    )
    assert (
        scanner._temporary_scan_eligibility(
            "MEME/USDT:USDT",
            0.1,
            1_500_000.0,
            currently_eligible=True,
            suitability_status="UNKNOWN",
        )
        is False
    )


def test_no_provider_keeps_exact_volume_behaviour():
    scanner = _scanner()
    assert (
        scanner._temporary_scan_eligibility("MEME/USDT:USDT", 0.1, 1_999_999.0)
        is False
    )
    assert (
        scanner._temporary_scan_eligibility("MEME/USDT:USDT", 0.1, 2_000_000.0)
        is True
    )


def test_unrecognized_status_falls_back_to_volume_floor():
    scanner = _scanner()
    assert (
        scanner._temporary_scan_eligibility(
            "MEME/USDT:USDT", 0.1, 0.0, suitability_status="BOGUS"
        )
        is False
    )
    assert (
        scanner._temporary_scan_eligibility(
            "MEME/USDT:USDT", 0.1, 5_000_000.0, suitability_status="BOGUS"
        )
        is True
    )


def test_forced_benchmark_passes_even_when_poor():
    scanner = _scanner()
    for symbol in FORCED_SCAN_SYMBOLS:
        assert (
            scanner._temporary_scan_eligibility(
                symbol, 50_000.0, 0.0, suitability_status="POOR"
            )
            is True
        )


def test_suitable_blocked_above_price_cap():
    scanner = _scanner()
    assert (
        scanner._temporary_scan_eligibility(
            "MEME/USDT:USDT", 1.5, 0.0, suitability_status="SUITABLE"
        )
        is False
    )


def test_suitability_scan_decision_mapping():
    scanner = _scanner()
    assert scanner._suitability_scan_decision("SUITABLE") == (
        True,
        "suitability:SUITABLE",
    )
    assert scanner._suitability_scan_decision("MARGINAL") == (
        True,
        "suitability:MARGINAL",
    )
    assert scanner._suitability_scan_decision("POOR") == (
        False,
        "suitability:POOR",
    )
    assert scanner._suitability_scan_decision("UNKNOWN") == (
        None,
        "suitability:UNKNOWN:volume-fallback",
    )
    assert scanner._suitability_scan_decision(None) == (
        None,
        "suitability:UNKNOWN:volume-fallback",
    )
    assert scanner._suitability_scan_decision("BOGUS") == (
        None,
        "suitability:UNKNOWN:volume-fallback",
    )


def test_mature_dataset_distribution_simulation():
    """Fixture-based simulation of the mature-dataset reference mix.

    471 symbols: SUITABLE 292, MARGINAL 113, POOR 59, UNKNOWN 7. UNKNOWN
    keeps the volume floor: 4 above the floor pass, 3 below it are blocked.
    This is a simulation for the PR report, not a live production number.
    """
    scanner = _scanner()
    passed = blocked = 0
    cases = (
        ("SUITABLE", 0.0, 292),
        ("MARGINAL", 0.0, 113),
        ("POOR", 5_000_000.0, 59),
        ("UNKNOWN", 5_000_000.0, 4),
        ("UNKNOWN", 100_000.0, 3),
    )
    for status, volume, count in cases:
        for i in range(count):
            eligible = scanner._temporary_scan_eligibility(
                f"SIM{i}/USDT:USDT", 0.1, volume, suitability_status=status
            )
            if eligible:
                passed += 1
            else:
                blocked += 1
    assert passed == 292 + 113 + 4
    assert blocked == 59 + 3


# --- Integration: fetch wiring with a fake ccxt LBank exchange ---


def _fake_markets():
    def market():
        return {
            "active": True,
            "linear": True,
            "swap": True,
            "settle": "USDT",
            "contractSize": 1.0,
        }

    return {
        "AAA/USDT:USDT": market(),
        "BBB/USDT:USDT": market(),
        "CCC/USDT:USDT": market(),
        "DDD/USDT:USDT": market(),
        "SPOT/USDT": {
            "active": True,
            "linear": False,
            "swap": False,
            "settle": "USDT",
        },
    }


def _fake_tickers():
    return {
        "AAA/USDT:USDT": {"last": 0.1, "quoteVolume": 100_000.0},
        "BBB/USDT:USDT": {"last": 0.1, "quoteVolume": 100_000.0},
        "CCC/USDT:USDT": {"last": 0.1, "quoteVolume": 5_000_000.0},
        "DDD/USDT:USDT": {"last": 0.1, "quoteVolume": 100_000.0},
    }


class _FakeLbank:
    def __init__(self, markets, tickers):
        self.markets = markets
        self._tickers = tickers

    async def load_markets(self):
        return self.markets

    async def fetch_tickers(self):
        return self._tickers

    async def close(self):
        return None


def _install_fake_lbank(monkeypatch):
    fake = _FakeLbank(_fake_markets(), _fake_tickers())
    monkeypatch.setattr(
        "waterfallhunter.discovery.lbank_scanner.ccxt.lbank",
        lambda *args, **kwargs: fake,
    )
    return fake


def _stub_provider(statuses):
    calls = []

    def provider(symbols):
        calls.append(list(symbols))
        return {symbol: {"status": status} for symbol, status in statuses.items()}

    provider.calls = calls
    return provider


def test_fetch_applies_suitability_statuses_and_counts(monkeypatch):
    _install_fake_lbank(monkeypatch)
    provider = _stub_provider(
        {
            "AAA/USDT:USDT": "SUITABLE",
            "BBB/USDT:USDT": "POOR",
            "CCC/USDT:USDT": "MARGINAL",
            # DDD has no packet -> UNKNOWN fallback.
        }
    )
    scanner = LBankCatalogScanner(db_adapter=None, suitability_provider=provider)
    catalogue = asyncio.run(scanner.fetch_lbank_futures_symbols())
    by_symbol = {item["symbol"]: item for item in catalogue}

    # The spot contract is not a linear perp and never enters the catalogue.
    assert set(by_symbol) == {
        "AAA/USDT:USDT",
        "BBB/USDT:USDT",
        "CCC/USDT:USDT",
        "DDD/USDT:USDT",
    }
    assert by_symbol["AAA/USDT:USDT"]["scan_eligible"] is True
    assert (
        by_symbol["AAA/USDT:USDT"]["scan_eligibility_reason"]
        == "suitability:SUITABLE"
    )
    assert by_symbol["BBB/USDT:USDT"]["scan_eligible"] is False
    assert (
        by_symbol["BBB/USDT:USDT"]["scan_eligibility_reason"] == "suitability:POOR"
    )
    assert by_symbol["CCC/USDT:USDT"]["scan_eligible"] is True
    assert (
        by_symbol["CCC/USDT:USDT"]["scan_eligibility_reason"]
        == "suitability:MARGINAL"
    )
    assert by_symbol["DDD/USDT:USDT"]["scan_eligible"] is False
    assert (
        by_symbol["DDD/USDT:USDT"]["scan_eligibility_reason"]
        == "suitability:UNKNOWN:volume-fallback"
    )
    # The provider was called exactly once, with the perpetual symbols only.
    assert provider.calls == [
        ["AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT", "DDD/USDT:USDT"]
    ]
    counts = scanner.last_scan_filter_counts
    assert counts["suitability:SUITABLE"] == 1
    assert counts["suitability:POOR"] == 1
    assert counts["suitability:MARGINAL"] == 1
    assert counts["suitability:UNKNOWN:volume-fallback"] == 1
    assert counts["total"] == 4
    assert counts["scan_eligible"] == 2


def test_fetch_missing_packets_fall_back_to_volume_floor(monkeypatch):
    _install_fake_lbank(monkeypatch)
    provider = _stub_provider({})
    scanner = LBankCatalogScanner(db_adapter=None, suitability_provider=provider)
    catalogue = asyncio.run(scanner.fetch_lbank_futures_symbols())
    by_symbol = {item["symbol"]: item for item in catalogue}

    # AAA is below the floor -> blocked; CCC is above it -> passes on the floor.
    assert by_symbol["AAA/USDT:USDT"]["scan_eligible"] is False
    assert (
        by_symbol["AAA/USDT:USDT"]["scan_eligibility_reason"]
        == "suitability:UNKNOWN:volume-fallback"
    )
    assert by_symbol["CCC/USDT:USDT"]["scan_eligible"] is True
    assert (
        by_symbol["CCC/USDT:USDT"]["scan_eligibility_reason"]
        == "suitability:UNKNOWN:volume-fallback"
    )


def test_fetch_provider_failure_falls_back_to_volume_filter(monkeypatch, caplog):
    _install_fake_lbank(monkeypatch)

    def failing_provider(symbols):
        raise RuntimeError("suitability store unavailable")

    scanner = LBankCatalogScanner(db_adapter=None, suitability_provider=failing_provider)
    catalogue = asyncio.run(scanner.fetch_lbank_futures_symbols())
    by_symbol = {item["symbol"]: item for item in catalogue}

    # No exception escapes; the volume floor governs.
    assert by_symbol["AAA/USDT:USDT"]["scan_eligible"] is False
    assert by_symbol["CCC/USDT:USDT"]["scan_eligible"] is True
    assert "Suitability provider failed" in caplog.text


def test_update_catalog_carries_suitability_reason_into_active_candidates(monkeypatch):
    _install_fake_lbank(monkeypatch)
    provider = _stub_provider(
        {
            "AAA/USDT:USDT": "SUITABLE",
            "BBB/USDT:USDT": "POOR",
            "CCC/USDT:USDT": "MARGINAL",
        }
    )
    scanner = LBankCatalogScanner(db_adapter=None, suitability_provider=provider)
    asyncio.run(scanner.update_catalog())

    assert set(scanner.active_candidates) == {"AAA/USDT:USDT", "CCC/USDT:USDT"}
    assert (
        scanner.active_candidates["AAA/USDT:USDT"]["scan_eligibility_reason"]
        == "suitability:SUITABLE"
    )
    assert (
        scanner.active_candidates["CCC/USDT:USDT"]["scan_eligibility_reason"]
        == "suitability:MARGINAL"
    )
