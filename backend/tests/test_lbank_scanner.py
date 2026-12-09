import asyncio
import sqlite3
import time

from schema_test_support import migrate_test_database
from waterfallhunter.core.db import (
    DBAdapter,
)
from waterfallhunter.discovery.lbank_scanner import (
    FORCED_SCAN_SYMBOLS,
    LBankCatalogScanner,
    is_meme_symbol,
)


def _db(db_path):
    migrate_test_database(db_path)
    return DBAdapter(str(db_path))


def test_meme_classifier_covers_the_explicit_high_beta_basket_without_cati_false_positive():
    assert (
        is_meme_symbol(
            "1000BONK/USDT:USDT"
        )
        is True
    )

    assert (
        is_meme_symbol(
            "FARTCOIN/USDT:USDT"
        )
        is True
    )

    assert (
        is_meme_symbol(
            "PENGU/USDT:USDT"
        )
        is True
    )

    assert (
        is_meme_symbol(
            "1000CAT/USDT:USDT"
        )
        is True
    )

    assert (
        is_meme_symbol(
            "KOMA/USDT:USDT"
        )
        is True
    )

    assert (
        is_meme_symbol(
            "BANANAS31/USDT:USDT"
        )
        is True
    )

    assert (
        is_meme_symbol(
            "1000WOJAK/USDT:USDT"
        )
        is True
    )

    assert (
        is_meme_symbol(
            "CATI/USDT:USDT"
        )
        is False
    )


def test_scanner_keeps_volume_floor_as_transitional_scan_filter_only():
    scanner = LBankCatalogScanner(
        db_adapter=None,
        min_volume_usdt=2_000_000,
    )

    assert (
        scanner.min_volume_usdt
        == 2_000_000
    )

    assert (
        scanner._temporary_scan_eligibility(
            "MEME/USDT:USDT",
            0.1,
            1_999_999,
        )
        is False
    )

    assert (
        scanner._temporary_scan_eligibility(
            "MEME/USDT:USDT",
            0.1,
            2_000_000,
        )
        is True
    )


def test_btc_and_eth_are_forced_into_scan_universe():
    scanner = LBankCatalogScanner(
        db_adapter=None,
    )

    for symbol in FORCED_SCAN_SYMBOLS:
        assert (
            scanner._temporary_scan_eligibility(
                symbol,
                50_000.0,
                0.0,
            )
            is True
        )


def test_reference_price_requires_a_fresh_observation():
    scanner = LBankCatalogScanner(
        db_adapter=None
    )

    scanner.active_candidates[
        "TEST/USDT:USDT"
    ] = {
        "last_price": 0.1,
        "reference_observed_at": (
            time.time()
        ),
    }

    assert (
        scanner.get_live_reference(
            "TEST/USDT:USDT"
        )[0]
        == 0.1
    )

    scanner.active_candidates[
        "TEST/USDT:USDT"
    ][
        "reference_observed_at"
    ] = (
        time.time()
        - 91
    )

    assert (
        scanner.get_live_reference(
            "TEST/USDT:USDT"
        )
        == (
            None,
            None,
        )
    )


def test_db_keeps_catalogue_membership_separate_from_scan_eligibility(
    tmp_path,
):
    db_path = (
        tmp_path
        / "catalog.db"
    )

    db = _db(db_path)

    db.update_candidates(
        {
            "LOWVOL/USDT:USDT": {
                "last_price": 0.1,
                "quote_volume": 100_000,
                "is_meme": True,
                "scan_eligible": False,
            },
            "ACTIVE/USDT:USDT": {
                "last_price": 0.1,
                "quote_volume": 5_000_000,
                "is_meme": True,
                "scan_eligible": True,
            },
        }
    )

    assert db.get_catalog_symbols() == {
        "LOWVOL/USDT:USDT",
        "ACTIVE/USDT:USDT",
    }

    assert db.get_tracked_symbols() == {
        "ACTIVE/USDT:USDT",
    }

    assert set(
        db.get_all_active_candidates()
    ) == {
        "ACTIVE/USDT:USDT",
    }


def test_missing_contract_is_removed_only_after_two_successful_missing_snapshots(
    tmp_path,
):
    db_path = (
        tmp_path
        / "catalog.db"
    )

    db = _db(db_path)

    symbol = (
        "TEST/USDT:USDT"
    )

    db.update_candidates(
        {
            symbol: {
                "last_price": 0.1,
                "quote_volume": 5_000_000,
                "is_meme": False,
                "scan_eligible": True,
            }
        }
    )

    first_removed = (
        db.record_missing_symbols(
            {symbol},
            removal_after=2,
        )
    )

    assert (
        first_removed
        == set()
    )

    assert (
        symbol
        in db.get_catalog_symbols()
    )

    second_removed = (
        db.record_missing_symbols(
            {symbol},
            removal_after=2,
        )
    )

    assert (
        second_removed
        == {symbol}
    )

    assert (
        symbol
        not in db.get_catalog_symbols()
    )


def test_seen_contract_resets_missing_snapshot_counter(
    tmp_path,
):
    db_path = (
        tmp_path
        / "catalog.db"
    )

    db = _db(db_path)

    symbol = (
        "TEST/USDT:USDT"
    )

    packet = {
        symbol: {
            "last_price": 0.1,
            "quote_volume": 5_000_000,
            "is_meme": False,
            "scan_eligible": True,
        }
    }

    db.update_candidates(
        packet
    )

    assert (
        db.record_missing_symbols(
            {symbol},
            removal_after=2,
        )
        == set()
    )

    db.update_candidates(
        packet
    )

    assert (
        db.record_missing_symbols(
            {symbol},
            removal_after=2,
        )
        == set()
    )

    assert (
        symbol
        in db.get_catalog_symbols()
    )


def test_scan_eligibility_change_resets_stale_candidate_state(
    tmp_path,
):
    db_path = (
        tmp_path
        / "catalog.db"
    )

    db = _db(db_path)

    symbol = (
        "TEST/USDT:USDT"
    )

    db.update_candidates(
        {
            symbol: {
                "last_price": 0.1,
                "quote_volume": 5_000_000,
                "is_meme": False,
                "scan_eligible": True,
            }
        }
    )

    assert (
        db.update_candidate_state(
            symbol,
            "PRE-TRIGGER",
        )
        is True
    )

    db.update_candidates(
        {
            symbol: {
                "last_price": 0.1,
                "quote_volume": 100_000,
                "is_meme": False,
                "scan_eligible": False,
            }
        }
    )

    with sqlite3.connect(
        str(db_path)
    ) as conn:
        row = conn.execute(
            """
            SELECT
                status,
                scan_eligible
            FROM lbank_catalog
            WHERE symbol = ?
            """,
            (symbol,),
        ).fetchone()

    assert row == (
        "WATCH",
        0,
    )


def test_background_catalogue_default_interval_is_six_hours():
    scanner = LBankCatalogScanner(
        db_adapter=None
    )

    defaults = (
        scanner
        .start_background_scanner
        .__defaults__
    )

    assert defaults == (
        21_600,
    )


def test_catalog_refresh_reports_candidates_removed_from_active_universe(monkeypatch):
    scanner = LBankCatalogScanner(db_adapter=None)
    symbol = "DROP/USDT:USDT"
    scanner.active_candidates = {symbol: {"symbol": symbol, "scan_eligible": True, "metrics": {"exchange": "binance", "mapped_symbol": symbol}}}
    removed = []
    scanner.on_candidates_removed = lambda packet: removed.append(packet)

    async def fetch():
        return [{"symbol": symbol, "last_price": 0.1, "quote_volume": 100_000.0, "is_meme": False, "scan_eligible": False}]

    monkeypatch.setattr(scanner, "fetch_lbank_futures_symbols", fetch)
    monkeypatch.setattr(scanner, "_enrich_dex_context", lambda _symbols: asyncio.sleep(0))
    asyncio.run(scanner.update_catalog())

    assert symbol not in scanner.active_candidates
    assert len(removed) == 1
    assert removed[0][symbol]["metrics"]["exchange"] == "binance"


def test_catalog_fetch_retries_then_recovers(tmp_path, monkeypatch):
    scanner = LBankCatalogScanner(db_adapter=None)
    scanner.catalog_fetch_retry_delays_seconds = (0.0, 0.0)
    symbol = "RETRY/USDT:USDT"
    calls = []

    async def fetch():
        calls.append(1)
        if len(calls) < 3:
            return []
        return [{
            "symbol": symbol,
            "last_price": 0.1,
            "quote_volume": 3_000_000.0,
            "is_meme": False,
            "contract_size": 1.0,
            "scan_eligible": True,
        }]

    monkeypatch.setattr(scanner, "fetch_lbank_futures_symbols", fetch)
    asyncio.run(scanner.update_catalog())

    assert len(calls) == 3
    assert symbol in scanner.active_candidates
    assert scanner.last_successful_refresh_at is not None
    assert scanner.catalog_from_cache is False


def test_catalog_fetch_failure_falls_back_to_db_catalog(tmp_path, monkeypatch):
    db = _db(tmp_path / "catalog-fallback.db")
    scanner = LBankCatalogScanner(db_adapter=db)
    scanner.catalog_fetch_retry_delays_seconds = (0.0, 0.0)

    db.update_candidates(
        {
            "CACHED/USDT:USDT": {
                "last_price": 0.2,
                "quote_volume": 4_000_000,
                "is_meme": True,
                "scan_eligible": True,
            },
            "LOWVOL/USDT:USDT": {
                "last_price": 0.2,
                "quote_volume": 100_000,
                "is_meme": False,
                "scan_eligible": False,
            },
        }
    )

    calls = []

    async def fetch():
        calls.append(1)
        return []

    monkeypatch.setattr(scanner, "fetch_lbank_futures_symbols", fetch)
    asyncio.run(scanner.update_catalog())

    # Every attempt ran, then the DB cache was used.
    assert len(calls) == scanner.catalog_fetch_max_attempts
    assert set(scanner.active_candidates) == {"CACHED/USDT:USDT"}

    active = scanner.active_candidates["CACHED/USDT:USDT"]
    assert active["lifecycle_id"] == 1
    assert active["status"] == "WATCH"
    assert active["scan_eligible"] is True
    assert scanner.catalog_from_cache is True

    # The health contract: catalog_age_seconds is a number, not null.
    assert scanner.last_successful_refresh_at is not None
    catalog_age = time.time() - scanner.last_successful_refresh_at
    assert isinstance(catalog_age, float)
    assert catalog_age <= 25_200

    # Fallback is read-only: the DB rows are untouched.
    assert db.get_catalog_symbols() == {
        "CACHED/USDT:USDT",
        "LOWVOL/USDT:USDT",
    }


def test_catalog_fallback_with_untimestamped_db_rows_stays_degraded(tmp_path, monkeypatch):
    """Codex P2 (PR #69, second round): when no DB row carries a usable
    last_seen_at (the schema permits NULL), the fallback must not
    substitute the current time — that would make an untimestamped cache
    read as fresh for the whole health window. Candidates still load so
    the backend keeps evaluating, but freshness stays unknown
    (last_successful_refresh_at None) so health reports degraded."""
    db_path = tmp_path / "catalog-fallback-untimestamped.db"
    db = _db(db_path)
    scanner = LBankCatalogScanner(db_adapter=db)
    scanner.catalog_fetch_retry_delays_seconds = (0.0, 0.0)

    db.update_candidates(
        {
            "CACHED/USDT:USDT": {
                "last_price": 0.2,
                "quote_volume": 4_000_000,
                "is_meme": True,
                "scan_eligible": True,
            },
        }
    )

    # The schema permits NULL last_seen_at: strip the timestamps the
    # writer just stored, so the fallback faces an untimestamped cache.
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("UPDATE lbank_catalog SET last_seen_at = NULL")
        conn.commit()

    async def fetch():
        return []

    monkeypatch.setattr(scanner, "fetch_lbank_futures_symbols", fetch)
    asyncio.run(scanner.update_catalog())

    # Candidates still load, but freshness stays unknown.
    assert set(scanner.active_candidates) == {"CACHED/USDT:USDT"}
    assert scanner.catalog_from_cache is True
    assert scanner.last_successful_refresh_at is None


def test_catalog_fallback_with_future_db_timestamp_stays_degraded(tmp_path, monkeypatch):
    """Codex P2 (PR #69, third round): a DB row whose last_seen_at is
    later than the current wall clock (for example, after the host
    clock is corrected backwards) must not be trusted as the refresh
    time — that would make catalog_age negative and read as fresh for
    the whole health window. Candidates still load, but freshness
    stays unknown (last_successful_refresh_at None) so health reports
    degraded."""
    db_path = tmp_path / "catalog-fallback-future.db"
    db = _db(db_path)
    scanner = LBankCatalogScanner(db_adapter=db)
    scanner.catalog_fetch_retry_delays_seconds = (0.0, 0.0)

    db.update_candidates(
        {
            "CACHED/USDT:USDT": {
                "last_price": 0.2,
                "quote_volume": 4_000_000,
                "is_meme": True,
                "scan_eligible": True,
            },
        }
    )

    # Push the stored timestamp an hour into the future, as after a
    # host clock correction backwards.
    future_at = time.time() + 3600.0
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "UPDATE lbank_catalog SET last_seen_at = ?",
            (future_at,),
        )
        conn.commit()

    async def fetch():
        return []

    monkeypatch.setattr(scanner, "fetch_lbank_futures_symbols", fetch)
    asyncio.run(scanner.update_catalog())

    # Candidates still load, but the future timestamp is not trusted.
    assert set(scanner.active_candidates) == {"CACHED/USDT:USDT"}
    assert scanner.catalog_from_cache is True
    assert scanner.last_successful_refresh_at is None


def test_catalog_fallback_ignores_future_timestamp_and_uses_newest_usable(tmp_path, monkeypatch):
    """Codex P2 (PR #69, third round): when one DB row carries a future
    last_seen_at and another carries a usable past one, the snapshot
    must be the newest usable (past) timestamp — the future one must
    not dominate the max."""
    db_path = tmp_path / "catalog-fallback-future-mixed.db"
    db = _db(db_path)
    scanner = LBankCatalogScanner(db_adapter=db)
    scanner.catalog_fetch_retry_delays_seconds = (0.0, 0.0)

    db.update_candidates(
        {
            "PAST/USDT:USDT": {
                "last_price": 0.2,
                "quote_volume": 4_000_000,
                "is_meme": True,
                "scan_eligible": True,
            },
            "FUTURE/USDT:USDT": {
                "last_price": 0.3,
                "quote_volume": 5_000_000,
                "is_meme": True,
                "scan_eligible": True,
            },
        }
    )

    past_at = time.time() - 100.0
    future_at = time.time() + 3600.0
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "UPDATE lbank_catalog SET last_seen_at = ? "
            "WHERE symbol = ?",
            (past_at, "PAST/USDT:USDT"),
        )
        conn.execute(
            "UPDATE lbank_catalog SET last_seen_at = ? "
            "WHERE symbol = ?",
            (future_at, "FUTURE/USDT:USDT"),
        )
        conn.commit()

    async def fetch():
        return []

    monkeypatch.setattr(scanner, "fetch_lbank_futures_symbols", fetch)
    asyncio.run(scanner.update_catalog())

    assert set(scanner.active_candidates) == {
        "PAST/USDT:USDT",
        "FUTURE/USDT:USDT",
    }
    assert scanner.catalog_from_cache is True
    assert scanner.last_successful_refresh_at == past_at


def test_failed_periodic_refresh_keeps_live_candidates(tmp_path, monkeypatch):
    """Codex P2 (PR #69): a failed periodic refresh must not replace live
    candidates with DB-only projections, which drop live timestamps,
    metrics and enrichment and would publish as unavailable."""
    db = _db(tmp_path / "catalog-fallback-live.db")
    scanner = LBankCatalogScanner(db_adapter=db)
    scanner.catalog_fetch_retry_delays_seconds = (0.0, 0.0)
    symbol = "LIVE/USDT:USDT"

    async def live_fetch():
        return [{
            "symbol": symbol,
            "last_price": 0.3,
            "quote_volume": 6_000_000.0,
            "is_meme": True,
            "contract_size": 1.0,
            "scan_eligible": True,
        }]

    monkeypatch.setattr(scanner, "fetch_lbank_futures_symbols", live_fetch)
    asyncio.run(scanner.update_catalog())
    assert symbol in scanner.active_candidates
    live_entry = dict(scanner.active_candidates[symbol])
    live_refresh_at = scanner.last_successful_refresh_at
    assert scanner.catalog_from_cache is False

    async def failing_fetch():
        return []

    monkeypatch.setattr(scanner, "fetch_lbank_futures_symbols", failing_fetch)
    asyncio.run(scanner.update_catalog())

    # Live entries are preserved exactly; no DB fallback happened.
    assert scanner.active_candidates[symbol] == live_entry
    assert scanner.catalog_from_cache is False
    assert scanner.last_successful_refresh_at == live_refresh_at


def test_catalog_fetch_retry_count_is_bounded(monkeypatch):
    scanner = LBankCatalogScanner(db_adapter=None)
    scanner.catalog_fetch_retry_delays_seconds = (0.0, 0.0)
    calls = []

    async def fetch():
        calls.append(1)
        return []

    monkeypatch.setattr(scanner, "fetch_lbank_futures_symbols", fetch)
    asyncio.run(scanner.update_catalog())

    assert len(calls) == scanner.catalog_fetch_max_attempts == 3
    assert scanner.active_candidates == {}
    assert scanner.last_successful_refresh_at is None
    assert scanner.catalog_from_cache is False


def test_catalog_fallback_with_empty_db_leaves_no_catalog(tmp_path, monkeypatch):
    db = _db(tmp_path / "catalog-fallback-empty.db")
    scanner = LBankCatalogScanner(db_adapter=db)
    scanner.catalog_fetch_retry_delays_seconds = (0.0, 0.0)

    async def fetch():
        return []

    monkeypatch.setattr(scanner, "fetch_lbank_futures_symbols", fetch)
    asyncio.run(scanner.update_catalog())

    assert scanner.active_candidates == {}
    assert scanner.last_successful_refresh_at is None
    assert scanner.catalog_from_cache is False


def test_live_refresh_after_fallback_clears_cache_flag(tmp_path, monkeypatch):
    db = _db(tmp_path / "catalog-fallback-clear.db")
    scanner = LBankCatalogScanner(db_adapter=db)
    scanner.catalog_fetch_retry_delays_seconds = (0.0, 0.0)
    symbol = "CACHED/USDT:USDT"

    db.update_candidates(
        {
            symbol: {
                "last_price": 0.2,
                "quote_volume": 4_000_000,
                "is_meme": True,
                "scan_eligible": True,
            },
        }
    )

    async def failing_fetch():
        return []

    monkeypatch.setattr(scanner, "fetch_lbank_futures_symbols", failing_fetch)
    asyncio.run(scanner.update_catalog())
    assert scanner.catalog_from_cache is True
    assert symbol in scanner.active_candidates

    async def live_fetch():
        return [{
            "symbol": symbol,
            "last_price": 0.25,
            "quote_volume": 5_000_000.0,
            "is_meme": True,
            "contract_size": 1.0,
            "scan_eligible": True,
        }]

    monkeypatch.setattr(scanner, "fetch_lbank_futures_symbols", live_fetch)
    monkeypatch.setattr(scanner, "_enrich_dex_context", lambda _symbols: asyncio.sleep(0))
    asyncio.run(scanner.update_catalog())

    assert scanner.catalog_from_cache is False
    assert scanner.active_candidates[symbol]["last_price"] == 0.25


def test_catalog_refresh_projects_canonical_lifecycle_into_active_candidate(tmp_path, monkeypatch):
    db = _db(tmp_path / "catalog-lifecycle.db")
    scanner = LBankCatalogScanner(db_adapter=db)
    symbol = "LIFECYCLE/USDT:USDT"

    async def fetch():
        return [{
            "symbol": symbol,
            "last_price": 0.1,
            "quote_volume": 3_000_000.0,
            "is_meme": False,
            "contract_size": 1.0,
            "scan_eligible": True,
        }]

    monkeypatch.setattr(scanner, "fetch_lbank_futures_symbols", fetch)
    monkeypatch.setattr(scanner, "_enrich_dex_context", lambda _symbols: asyncio.sleep(0))
    asyncio.run(scanner.update_catalog())

    active = scanner.active_candidates[symbol]
    assert active["lifecycle_id"] == 1
    assert active["status"] == "WATCH"

    assert db.update_candidate_state(symbol, "PRE-TRIGGER") is True
    asyncio.run(scanner.update_catalog())
    active = scanner.active_candidates[symbol]
    assert active["lifecycle_id"] == 1
    assert active["status"] == "PRE-TRIGGER"
