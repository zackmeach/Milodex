# tests/milodex/data/test_alpaca_provider.py
"""Tests for AlpacaDataProvider.

All tests mock the Alpaca SDK -- no real API calls.
"""

import logging
from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
import requests
from alpaca.common.exceptions import APIError
from alpaca.data.enums import DataFeed
from alpaca.data.requests import Adjustment

from milodex.data.alpaca_provider import AlpacaDataProvider
from milodex.data.models import Bar, BarSet, Timeframe
from milodex.data.provider import DataConnectivityError


def _make_tls_eof_error() -> requests.exceptions.SSLError:
    """The exact class/shape that killed four daily runners on 2026-07-23.

    urllib3 surfaces a mid-read TLS teardown as ``MaxRetryError`` caused by
    ``SSLEOFError``; requests re-wraps it in ``requests.exceptions.SSLError``
    (a ``ConnectionError`` subclass).
    """
    return requests.exceptions.SSLError(
        "HTTPSConnectionPool(host='data.alpaca.markets', port=443): Max retries "
        "exceeded with url: /v2/stocks/bars (Caused by SSLError(SSLEOFError(8, "
        "'[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol')))"
    )


def _make_429_api_error() -> APIError:
    """Construct an APIError that reports status_code == 429."""
    http_error = MagicMock(spec=requests.exceptions.HTTPError)
    http_error.response = MagicMock()
    http_error.response.status_code = 429
    return APIError('{"code": 429, "message": "too many requests"}', http_error)


def _make_api_error_with_none_response() -> APIError:
    """Construct an APIError whose status_code property raises AttributeError.

    This happens when http_error.response is None -- the SDK property body does
    ``http_error.response.status_code`` without a None-check, so ``None.status_code``
    raises AttributeError.
    """
    http_error = MagicMock(spec=requests.exceptions.HTTPError)
    http_error.response = None  # triggers AttributeError in APIError.status_code
    return APIError('{"code": 0, "message": "unknown"}', http_error)


def _make_bar(timestamp: datetime, close: float = 151.0) -> MagicMock:
    """Create a mock Alpaca bar object."""
    bar = MagicMock()
    bar.timestamp = timestamp
    bar.open = close - 1.0
    bar.high = close + 1.0
    bar.low = close - 1.5
    bar.close = close
    bar.volume = 1_000_000
    bar.vwap = close
    return bar


@pytest.fixture()
def mock_alpaca_bar():
    """Create a mock Alpaca bar object."""
    return _make_bar(datetime(2025, 1, 15, 5, 0, tzinfo=UTC), close=151.0)


@pytest.fixture()
def provider(tmp_path):
    """Create an AlpacaDataProvider with mocked credentials and cache."""
    with patch("milodex.data.alpaca_provider.get_alpaca_credentials") as mock_creds:
        mock_creds.return_value = ("test-key", "test-secret")
        with patch("milodex.data.alpaca_provider.get_cache_dir") as mock_cache:
            mock_cache.return_value = tmp_path / "market_cache"
            with patch("milodex.data.alpaca_provider.StockHistoricalDataClient"):
                yield AlpacaDataProvider()


class TestGetBars:
    def test_returns_dict_of_barsets(self, provider, mock_alpaca_bar):
        """R-DAT-002: AlpacaDataProvider.get_bars returns a non-empty BarSet per symbol."""
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": [mock_alpaca_bar]})
        result = provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )
        assert "AAPL" in result
        assert isinstance(result["AAPL"], BarSet)
        assert len(result["AAPL"]) == 1

    def test_returns_empty_barset_for_unknown_symbol(self, provider):
        provider._client.get_stock_bars.return_value = MagicMock(data={})
        result = provider.get_bars(
            symbols=["ZZZZZ"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )
        assert "ZZZZZ" in result
        assert len(result["ZZZZZ"]) == 0

    def test_requests_iex_feed_for_stock_bars(self, provider, mock_alpaca_bar):
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": [mock_alpaca_bar]})

        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )

        request = provider._client.get_stock_bars.call_args.args[0]
        assert request.feed == DataFeed.IEX

    def test_stock_bars_request_uses_all_adjustment(self, provider, mock_alpaca_bar):
        """StockBarsRequest must carry Adjustment.ALL (split AND dividend adjusted).

        Two failure modes this guards against:
        1. Splits: raw bars contain ~75% one-day drops on split dates
           (AAPL 2020-08-31, NVDA 2021-07-20, TSLA 2020/2022, AMZN 2022-06-06,
           GOOGL 2022-07-18) which are interpreted as real crashes by strategies.
        2. Dividends: raw or split-only bars omit dividend reinvestment, dropping
           1.5-3% of total return per year for long-only equity strategies and
           making backtests systematically pessimistic vs. real-world buy-and-hold.

        Adjustment.ALL is the most-inclusive setting and the only one that produces
        bars matching published total-return benchmarks (e.g., Yahoo Finance SPY).
        """
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": [mock_alpaca_bar]})

        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )

        request = provider._client.get_stock_bars.call_args.args[0]
        assert request.adjustment == Adjustment.ALL


class TestGetBarsTransientConnectivity:
    """The bars fetch survives TLS/connection teardown (live defect 2026-07-23).

    Four daily runners crashed at the identical second when their post-close
    close-eval bars fetch hit ``SSLEOFError``: ``get_bars`` wrapped its fetch
    in the 429-only retry helper, so the raw ``requests.exceptions.SSLError``
    bubbled out of the data layer unclassified. Bars reads are idempotent —
    they now ride ``call_with_retry_on_transient``, and transient exhaustion
    is translated to ``DataConnectivityError`` (the data-plane analogue of
    ``BrokerConnectionError``) so the runner's poll loop can classify it.
    """

    def test_get_bars_retries_tls_eof_then_succeeds(self, provider, mock_alpaca_bar):
        err = _make_tls_eof_error()
        ok = MagicMock(data={"AAPL": [mock_alpaca_bar]})
        provider._client.get_stock_bars.side_effect = [err, ok]

        with patch("time.sleep"):
            result = provider.get_bars(
                symbols=["AAPL"],
                timeframe=Timeframe.DAY_1,
                start=date(2025, 1, 15),
                end=date(2025, 1, 15),
            )

        assert len(result["AAPL"]) == 1
        assert provider._client.get_stock_bars.call_count == 2

    def test_get_bars_transient_exhaustion_raises_data_connectivity_error(self, provider):
        err = _make_tls_eof_error()
        provider._client.get_stock_bars.side_effect = err

        with patch("time.sleep"):
            with pytest.raises(DataConnectivityError) as exc_info:
                provider.get_bars(
                    symbols=["AAPL"],
                    timeframe=Timeframe.DAY_1,
                    start=date(2025, 1, 15),
                    end=date(2025, 1, 15),
                )

        assert exc_info.value.__cause__ is err

    def test_get_bars_non_transient_error_propagates_unchanged(self, provider):
        """A non-transient, non-429 error is neither retried nor translated."""
        http_error = MagicMock(spec=requests.exceptions.HTTPError)
        http_error.response = MagicMock()
        http_error.response.status_code = 422
        err = APIError('{"code": 422, "message": "unprocessable"}', http_error)
        provider._client.get_stock_bars.side_effect = err

        with patch("time.sleep"):
            with pytest.raises(APIError) as exc_info:
                provider.get_bars(
                    symbols=["AAPL"],
                    timeframe=Timeframe.DAY_1,
                    start=date(2025, 1, 15),
                    end=date(2025, 1, 15),
                )

        assert exc_info.value is err
        assert provider._client.get_stock_bars.call_count == 1

    def test_get_latest_bar_transient_exhaustion_raises_data_connectivity_error(self, provider):
        err = _make_tls_eof_error()
        provider._client.get_stock_latest_bar.side_effect = err

        with patch("time.sleep"):
            with pytest.raises(DataConnectivityError) as exc_info:
                provider.get_latest_bar("AAPL")

        assert exc_info.value.__cause__ is err


class TestBackfillRange:
    """backfill_range force-fetches the full range and heals an interior cache
    gap that get_bars' recent-window scan (today - 60d) assumes is complete."""

    def test_heals_interior_gap(self, provider):
        d0102 = datetime(2025, 1, 2, 5, 0, tzinfo=UTC)
        d0103 = datetime(2025, 1, 3, 5, 0, tzinfo=UTC)  # weekday — the gap
        d0106 = datetime(2025, 1, 6, 5, 0, tzinfo=UTC)

        # Seed the cache with a gap at 2025-01-03 (fetch only 01-02 and 01-06).
        provider._client.get_stock_bars.return_value = MagicMock(
            data={"SPY": [_make_bar(d0102), _make_bar(d0106)]}
        )
        provider.get_bars(["SPY"], Timeframe.DAY_1, date(2025, 1, 2), date(2025, 1, 6))
        seeded = provider._cache.read("SPY", Timeframe.DAY_1)
        seeded_dates = set(pd.to_datetime(seeded["timestamp"]).dt.date)
        assert date(2025, 1, 3) not in seeded_dates  # gap confirmed present

        # Force a full-range backfill; the source now returns the missing 01-03.
        provider._client.get_stock_bars.return_value = MagicMock(
            data={"SPY": [_make_bar(d0102), _make_bar(d0103), _make_bar(d0106)]}
        )
        counts = provider.backfill_range(
            ["SPY"], Timeframe.DAY_1, date(2025, 1, 1), date(2025, 1, 7)
        )

        healed = provider._cache.read("SPY", Timeframe.DAY_1)
        healed_dates = set(pd.to_datetime(healed["timestamp"]).dt.date)
        assert date(2025, 1, 3) in healed_dates  # gap healed
        assert counts["SPY"] == 3

    def test_fetches_full_range_with_iex_all_adjustment(self, provider):
        provider._client.get_stock_bars.return_value = MagicMock(
            data={"SPY": [_make_bar(datetime(2025, 2, 3, 5, 0, tzinfo=UTC))]}
        )
        provider.backfill_range(["SPY"], Timeframe.DAY_1, date(2025, 1, 1), date(2025, 3, 1))
        request = provider._client.get_stock_bars.call_args.args[0]
        assert request.feed == DataFeed.IEX
        assert request.adjustment == Adjustment.ALL
        # Full requested range — no cache-coverage short-circuit.
        assert request.start.date() == date(2025, 1, 1)
        assert request.end.date() == date(2025, 3, 1)

    def test_empty_symbols_makes_no_call(self, provider):
        result = provider.backfill_range([], Timeframe.DAY_1, date(2025, 1, 1), date(2025, 2, 1))
        assert result == {}
        provider._client.get_stock_bars.assert_not_called()


class TestGetBarsBatching:
    """Verify that get_bars collapses N symbols into ONE API call when they share
    the same missing date range (the common case for a cold cache or daily
    incremental update)."""

    def test_single_api_call_for_multiple_symbols_cold_cache(self, provider):
        """N symbols with no cache -> 1 batched request, not N individual requests."""
        symbols = ["AAPL", "MSFT", "GOOG", "AMZN", "META", "NVDA", "TSLA", "JPM", "V", "WMT"]
        ts = datetime(2025, 1, 15, 5, 0, tzinfo=UTC)
        response_data = {sym: [_make_bar(ts)] for sym in symbols}
        provider._client.get_stock_bars.return_value = MagicMock(data=response_data)

        result = provider.get_bars(
            symbols=symbols,
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )

        # All 10 symbols share the same missing range -> exactly 1 API call
        assert provider._client.get_stock_bars.call_count == 1
        for sym in symbols:
            assert sym in result

    def test_batched_request_symbol_or_symbols_is_list(self, provider):
        """When multiple symbols are batched, symbol_or_symbols must be a list."""
        symbols = ["AAPL", "MSFT"]
        ts = datetime(2025, 1, 15, 5, 0, tzinfo=UTC)
        response_data = {sym: [_make_bar(ts)] for sym in symbols}
        provider._client.get_stock_bars.return_value = MagicMock(data=response_data)

        provider.get_bars(
            symbols=symbols,
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )

        request = provider._client.get_stock_bars.call_args.args[0]
        assert isinstance(request.symbol_or_symbols, list)
        assert set(request.symbol_or_symbols) == set(symbols)

    def test_single_symbol_uses_string_not_list(self, provider, mock_alpaca_bar):
        """Single-symbol requests use a plain string, not a 1-element list."""
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": [mock_alpaca_bar]})

        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )

        request = provider._client.get_stock_bars.call_args.args[0]
        assert request.symbol_or_symbols == "AAPL"

    def test_per_symbol_cache_written_correctly_after_batch(self, provider):
        """After a batched fetch, each symbol has correct data and caches independently."""
        symbols = ["AAPL", "MSFT"]
        ts = datetime(2025, 1, 15, 5, 0, tzinfo=UTC)
        response_data = {
            "AAPL": [_make_bar(ts, close=150.0)],
            "MSFT": [_make_bar(ts, close=300.0)],
        }
        provider._client.get_stock_bars.return_value = MagicMock(data=response_data)

        result = provider.get_bars(
            symbols=symbols,
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )

        # Both symbols have correct data in their BarSets
        assert len(result["AAPL"]) == 1
        assert len(result["MSFT"]) == 1
        assert float(result["AAPL"].to_dataframe()["close"].iloc[0]) == pytest.approx(150.0)
        assert float(result["MSFT"].to_dataframe()["close"].iloc[0]) == pytest.approx(300.0)

        # Cache is readable per-symbol on a second call. Each symbol's warm read
        # fires exactly one adjustment-epoch probe (the fixed mock returns the
        # same closes, so both probes match and no full refetch happens), then one
        # batched call refreshes the last cached day for both.
        provider._client.get_stock_bars.reset_mock()
        result2 = provider.get_bars(
            symbols=symbols,
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )
        assert provider._client.get_stock_bars.call_count == 3  # 2 probes + 1 batched refresh
        assert float(result2["AAPL"].to_dataframe()["close"].iloc[0]) == pytest.approx(150.0)
        assert float(result2["MSFT"].to_dataframe()["close"].iloc[0]) == pytest.approx(300.0)

    def test_symbol_absent_from_response_gets_empty_barset(self, provider):
        """A symbol with no data in the Alpaca response gets an empty BarSet; others are ok."""
        ts = datetime(2025, 1, 15, 5, 0, tzinfo=UTC)
        # AAPL returns data; UNKNOWN returns nothing (absent from response.data)
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": [_make_bar(ts)]})

        result = provider.get_bars(
            symbols=["AAPL", "UNKNOWN"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )

        assert provider._client.get_stock_bars.call_count == 1  # still one batched call
        assert len(result["AAPL"]) == 1
        assert "UNKNOWN" in result
        assert len(result["UNKNOWN"]) == 0

    def test_no_sleep_between_batched_calls(self, provider, mock_alpaca_bar):
        """No time.sleep calls occur on a successful single-batch fetch (0.35s sleep removed)."""
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": [mock_alpaca_bar]})

        sleep_calls: list[float] = []
        with patch("time.sleep", side_effect=sleep_calls.append):
            provider.get_bars(
                symbols=["AAPL"],
                timeframe=Timeframe.DAY_1,
                start=date(2025, 1, 15),
                end=date(2025, 1, 15),
            )

        # No sleeps at all on a successful single-call fetch
        assert sleep_calls == []

    def test_two_distinct_missing_ranges_produce_two_api_calls(self, provider):
        """Symbols needing different date ranges each get their own batched call.

        Setup: AAPL has cache covering 2024-06-01 to 2025-01-14; MSFT has no cache.
        Request range: 2024-06-01 to 2025-01-15.
        - AAPL only needs the tail from its last cached day: (2025-01-14, 2025-01-15)
        - MSFT needs the full range: (2024-06-01, 2025-01-15)
        These are different date ranges -> 2 batched API calls.
        """
        # Populate AAPL cache with data from 2024-06-01 to 2025-01-14
        aapl_bars = [
            _make_bar(datetime(2024, 6, 3, 5, 0, tzinfo=UTC)),  # Mon
            _make_bar(datetime(2025, 1, 14, 5, 0, tzinfo=UTC)),  # Tue
        ]
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": aapl_bars})
        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2024, 6, 1),
            end=date(2025, 1, 14),
        )
        provider._client.get_stock_bars.reset_mock()

        # Now request AAPL + MSFT from 2024-06-01 to 2025-01-15.
        # AAPL cache covers 2024-06-01..2025-01-14; it only needs the tail from 01-14.
        # MSFT has no cache; it needs the full range.
        # These are two different ranges -> 2 API calls.
        provider._client.get_stock_bars.return_value = MagicMock(
            data={
                "AAPL": [_make_bar(datetime(2025, 1, 15, 5, 0, tzinfo=UTC))],
                "MSFT": [
                    _make_bar(datetime(2024, 6, 3, 5, 0, tzinfo=UTC)),
                    _make_bar(datetime(2025, 1, 15, 5, 0, tzinfo=UTC)),
                ],
            }
        )
        provider.get_bars(
            symbols=["AAPL", "MSFT"],
            timeframe=Timeframe.DAY_1,
            start=date(2024, 6, 1),
            end=date(2025, 1, 15),
        )

        # AAPL needs (2025-01-14, 2025-01-15); MSFT needs (2024-06-01, 2025-01-15) -> 2 calls
        assert provider._client.get_stock_bars.call_count >= 2


class TestGetLatestBar:
    def test_returns_bar(self, provider, mock_alpaca_bar):
        provider._client.get_stock_latest_bar.return_value = {"AAPL": mock_alpaca_bar}
        result = provider.get_latest_bar("AAPL")
        assert isinstance(result, Bar)
        assert result.close == 151.0
        assert result.vwap == 151.0

    def test_requests_iex_feed_for_latest_bar(self, provider, mock_alpaca_bar):
        provider._client.get_stock_latest_bar.return_value = {"AAPL": mock_alpaca_bar}

        provider.get_latest_bar("AAPL")

        request = provider._client.get_stock_latest_bar.call_args.args[0]
        assert request.feed == DataFeed.IEX


class TestGetBarsCaching:
    def test_cache_hit_probes_adjustment_then_serves_cache(self, provider, mock_alpaca_bar):
        """When cache fully covers the request and end < today, the warm read
        probes the earliest cached bar for a stale adjustment epoch (one tiny
        call) and, on a match, serves from cache WITHOUT refetching the full range.

        R-DAT-003 + bug-sweep #1 (corporate-action staleness guard): the old
        contract (zero API calls on a hit) is replaced by 'one probe call, plus
        one refresh of the last cached day when the window ends on it, and no
        full refetch on a match'.
        """
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": [mock_alpaca_bar]})
        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )
        call_count_after_first = provider._client.get_stock_bars.call_count

        # Second call: probe matches (same close) -> serve cache, no full refetch.
        result = provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )
        assert provider._client.get_stock_bars.call_count == call_count_after_first + 2
        assert "AAPL" in result
        assert len(result["AAPL"]) == 1

    def test_adjustment_probe_match_serves_cache_without_full_refetch(self, provider):
        """On a match, the probe is a SINGLE-DAY request for the EARLIEST cached
        bar (not the recent tail). The only other request is the last-cached-day
        refresh, and bars it does not return keep their cached values."""
        ts13 = datetime(2025, 1, 13, 5, 0, tzinfo=UTC)
        ts14 = datetime(2025, 1, 14, 5, 0, tzinfo=UTC)
        ts15 = datetime(2025, 1, 15, 5, 0, tzinfo=UTC)
        provider._client.get_stock_bars.return_value = MagicMock(
            data={"AAPL": [_make_bar(ts13, 100.0), _make_bar(ts14, 101.0), _make_bar(ts15, 102.0)]}
        )
        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 13),
            end=date(2025, 1, 15),
        )

        provider._client.get_stock_bars.reset_mock()
        # Probe returns the same earliest close (100) -> match.
        provider._client.get_stock_bars.return_value = MagicMock(
            data={"AAPL": [_make_bar(ts13, 100.0)]}
        )
        result = provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 13),
            end=date(2025, 1, 15),
        )

        ranges = [
            (call.args[0].start.date(), call.args[0].end.date())
            for call in provider._client.get_stock_bars.call_args_list
        ]
        assert ranges == [
            (date(2025, 1, 13), date(2025, 1, 13)),  # probe: earliest cached bar, single day
            # refresh of the last cached day, with the completed days before it as evidence
            # that the price adjustment has not changed
            (date(2025, 1, 13), date(2025, 1, 15)),
        ]
        assert result["AAPL"].to_dataframe()["close"].tolist() == pytest.approx(
            [100.0, 101.0, 102.0]
        )

    def test_stale_adjustment_epoch_heals_on_divergence(self, provider):
        """A corporate action after caching re-scales the whole adjusted series.
        The warm-read probe detects the earliest bar's close has drifted and heals
        by REPLACING the whole cached range with freshly-adjusted bars."""
        ts13 = datetime(2025, 1, 13, 5, 0, tzinfo=UTC)
        ts14 = datetime(2025, 1, 14, 5, 0, tzinfo=UTC)
        ts15 = datetime(2025, 1, 15, 5, 0, tzinfo=UTC)
        # Cold fetch caches three bars at close=100 (the old adjustment epoch).
        provider._client.get_stock_bars.return_value = MagicMock(
            data={"AAPL": [_make_bar(ts13, 100.0), _make_bar(ts14, 100.0), _make_bar(ts15, 100.0)]}
        )
        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 13),
            end=date(2025, 1, 15),
        )

        # Warm read: a 2:1 split re-scales the series to close=50. Probe (earliest,
        # single day) returns 50; the heal refetch (Jan 13-15) returns 50 for all.
        provider._client.get_stock_bars.reset_mock()
        provider._client.get_stock_bars.side_effect = [
            MagicMock(data={"AAPL": [_make_bar(ts13, 50.0)]}),  # probe
            MagicMock(
                data={"AAPL": [_make_bar(ts13, 50.0), _make_bar(ts14, 50.0), _make_bar(ts15, 50.0)]}
            ),  # heal refetch of the full range
        ]
        result = provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 13),
            end=date(2025, 1, 15),
        )
        assert provider._client.get_stock_bars.call_count == 2  # probe + full refetch
        assert result["AAPL"].to_dataframe()["close"].tolist() == pytest.approx([50.0, 50.0, 50.0])

        # The on-disk cache was REPLACED: a subsequent (now-matching) read sees 50.
        provider._client.get_stock_bars.side_effect = None
        provider._client.get_stock_bars.reset_mock()
        provider._client.get_stock_bars.return_value = MagicMock(
            data={"AAPL": [_make_bar(ts13, 50.0)]}
        )
        result2 = provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 13),
            end=date(2025, 1, 15),
        )
        assert result2["AAPL"].to_dataframe()["close"].tolist() == pytest.approx([50.0, 50.0, 50.0])
        # The matching probe + the last-cached-day refresh; no second heal.
        assert provider._client.get_stock_bars.call_count == 2

    def test_adjustment_probe_error_serves_cache_fail_safe(self, provider):
        """If the probe call errors, serve the cache unchanged (status quo before
        the guard) — the probe must never become a new failure mode."""
        ts15 = datetime(2025, 1, 15, 5, 0, tzinfo=UTC)
        provider._client.get_stock_bars.return_value = MagicMock(
            data={"AAPL": [_make_bar(ts15, 100.0)]}
        )
        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )

        # Warm read: probe raises a non-429 error -> caught -> serve stale cache.
        provider._client.get_stock_bars.reset_mock()
        provider._client.get_stock_bars.side_effect = RuntimeError("probe boom")
        result = provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )
        assert "AAPL" in result
        assert result["AAPL"].to_dataframe()["close"].tolist() == pytest.approx([100.0])

    def test_adjustment_probe_malformed_response_serves_cache_fail_safe(self, provider):
        """A malformed probe RESPONSE (not a network error) — e.g. a bar whose
        close can't be parsed — must also fail safe and serve the cache. Guards
        the whole-probe fail-safe (parse errors are wrapped too, not just the
        network call)."""
        ts15 = datetime(2025, 1, 15, 5, 0, tzinfo=UTC)
        provider._client.get_stock_bars.return_value = MagicMock(
            data={"AAPL": [_make_bar(ts15, 100.0)]}
        )
        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )

        # Warm read: probe returns a bar with the right timestamp but an
        # unparseable close -> float() raises inside the probe -> serve cache.
        bad_bar = MagicMock()
        bad_bar.timestamp = ts15
        bad_bar.close = "not-a-number"
        provider._client.get_stock_bars.reset_mock()
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": [bad_bar]})
        result = provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 15),
            end=date(2025, 1, 15),
        )
        assert result["AAPL"].to_dataframe()["close"].tolist() == pytest.approx([100.0])

    def test_heal_cache_write_error_serves_stale_cache_fail_safe(self, provider, caplog):
        """SWP-01: if the divergence heal's cache.write raises (e.g. a Windows
        parquet file-lock IOError), the heal must fail safe — serve the stale
        cached frame, log a WARN, and never raise out of the warm read. The
        widened fail-safe now spans parse + write, not just the refetch call."""
        ts13 = datetime(2025, 1, 13, 5, 0, tzinfo=UTC)
        ts14 = datetime(2025, 1, 14, 5, 0, tzinfo=UTC)
        ts15 = datetime(2025, 1, 15, 5, 0, tzinfo=UTC)
        # Seed three cached bars at close=100 (the old adjustment epoch).
        provider._client.get_stock_bars.return_value = MagicMock(
            data={"AAPL": [_make_bar(ts13, 100.0), _make_bar(ts14, 100.0), _make_bar(ts15, 100.0)]}
        )
        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 13),
            end=date(2025, 1, 15),
        )

        # Warm read: probe diverges (50 vs 100) -> heal; but cache.write raises.
        provider._client.get_stock_bars.reset_mock()
        provider._client.get_stock_bars.side_effect = [
            MagicMock(data={"AAPL": [_make_bar(ts13, 50.0)]}),  # probe -> diverge
            MagicMock(
                data={"AAPL": [_make_bar(ts13, 50.0), _make_bar(ts14, 50.0), _make_bar(ts15, 50.0)]}
            ),  # heal refetch of the full range
        ]
        with patch.object(provider._cache, "write", side_effect=OSError("parquet locked")):
            with caplog.at_level(logging.WARNING):
                result = provider.get_bars(
                    symbols=["AAPL"],
                    timeframe=Timeframe.DAY_1,
                    start=date(2025, 1, 13),
                    end=date(2025, 1, 15),
                )

        # No exception; the stale cached frame (100s) is served unchanged.
        assert result["AAPL"].to_dataframe()["close"].tolist() == pytest.approx(
            [100.0, 100.0, 100.0]
        )
        assert "adjustment_heal_error" in caplog.text

    def test_heal_empty_refetch_warns_and_serves_stale_cache(self, provider, caplog):
        """SWP-05: a divergence heal whose refetch comes back EMPTY (a non-
        converging heal) must log a WARN (adjustment_heal_empty) and serve the
        stale cache — not silently return None after the probe's 'healing' INFO."""
        ts13 = datetime(2025, 1, 13, 5, 0, tzinfo=UTC)
        ts14 = datetime(2025, 1, 14, 5, 0, tzinfo=UTC)
        ts15 = datetime(2025, 1, 15, 5, 0, tzinfo=UTC)
        provider._client.get_stock_bars.return_value = MagicMock(
            data={"AAPL": [_make_bar(ts13, 100.0), _make_bar(ts14, 100.0), _make_bar(ts15, 100.0)]}
        )
        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 13),
            end=date(2025, 1, 15),
        )

        # Warm read: probe diverges (50) -> heal; the heal refetch returns nothing.
        provider._client.get_stock_bars.reset_mock()
        provider._client.get_stock_bars.side_effect = [
            MagicMock(data={"AAPL": [_make_bar(ts13, 50.0)]}),  # probe -> diverge
            MagicMock(data={"AAPL": []}),  # heal refetch empty
        ]
        with caplog.at_level(logging.WARNING):
            result = provider.get_bars(
                symbols=["AAPL"],
                timeframe=Timeframe.DAY_1,
                start=date(2025, 1, 13),
                end=date(2025, 1, 15),
            )

        assert provider._client.get_stock_bars.call_count == 2  # probe + empty heal refetch
        assert result["AAPL"].to_dataframe()["close"].tolist() == pytest.approx(
            [100.0, 100.0, 100.0]
        )
        assert "adjustment_heal_empty" in caplog.text

    def test_backfill_range_readjusts_within_window_only(self, provider):
        """backfill_range overwrites cached bars IN its window with freshly-
        adjusted values (merge keep=last), but leaves bars OUTSIDE the window on
        their old adjustment epoch — the documented re-adjustment scope."""
        ts13 = datetime(2025, 1, 13, 5, 0, tzinfo=UTC)
        ts14 = datetime(2025, 1, 14, 5, 0, tzinfo=UTC)
        ts15 = datetime(2025, 1, 15, 5, 0, tzinfo=UTC)
        # Seed three cached bars at close=100.
        provider._client.get_stock_bars.return_value = MagicMock(
            data={"AAPL": [_make_bar(ts13, 100.0), _make_bar(ts14, 100.0), _make_bar(ts15, 100.0)]}
        )
        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 13),
            end=date(2025, 1, 15),
        )

        # Backfill only [Jan 14, Jan 15] with re-adjusted close=90.
        provider._client.get_stock_bars.reset_mock()
        provider._client.get_stock_bars.return_value = MagicMock(
            data={"AAPL": [_make_bar(ts14, 90.0), _make_bar(ts15, 90.0)]}
        )
        provider.backfill_range(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 14),
            end=date(2025, 1, 15),
        )

        cached = provider._cache.read("AAPL", Timeframe.DAY_1).sort_values("timestamp")
        closes = cached["close"].tolist()
        # Jan 13 (outside window) keeps old epoch; Jan 14-15 (in window) re-adjusted.
        assert closes == pytest.approx([100.0, 90.0, 90.0])

    def test_today_always_refetched(self, provider, mock_alpaca_bar):
        """Bars for today should always hit the API even if cached."""
        today = datetime.now(tz=UTC).date()
        mock_alpaca_bar.timestamp = datetime(today.year, today.month, today.day, 14, 30, tzinfo=UTC)
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": [mock_alpaca_bar]})
        # First call
        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=today,
            end=today,
        )
        first_count = provider._client.get_stock_bars.call_count

        # Second call -- today should still hit API
        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=today,
            end=today,
        )
        assert provider._client.get_stock_bars.call_count > first_count

    def test_today_refetch_never_requests_start_after_end(self, provider, mock_alpaca_bar):
        """When today is already cached, refetch logic must not generate an invalid range."""
        today = datetime.now(tz=UTC).date()
        mock_alpaca_bar.timestamp = datetime(today.year, today.month, today.day, 14, 30, tzinfo=UTC)
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": [mock_alpaca_bar]})

        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=today,
            end=today,
        )
        first_count = provider._client.get_stock_bars.call_count

        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=today,
            end=today,
        )

        request = provider._client.get_stock_bars.call_args.args[0]
        assert request.start.date() <= request.end.date()
        assert provider._client.get_stock_bars.call_count == first_count + 1

    def test_stale_cache_behind_today_fetches_full_tail(self, provider):
        """A daily cache that has fallen days behind today must re-fetch the
        whole tail (cache_end .. today), not just (today, today).

        The today-only range returns empty from the live feed, so the cache
        would otherwise stay pinned at its last-warmed bar -- the 2026-05-28
        silent per-universe staleness bug (largecap stuck at 05-18 while ETFs
        were current). The discriminating assertion is the requested START:
        buggy code requests start == today. The last cached day itself is
        included because it may have been cached before its session finished.
        """
        today = datetime.now(tz=UTC).date()
        cache_end = today - timedelta(days=10)

        # 1) Seed the cache so its last bar is `cache_end` (end < today -> cached).
        provider._client.get_stock_bars.return_value = MagicMock(
            data={
                "AAPL": [
                    _make_bar(
                        datetime(cache_end.year, cache_end.month, cache_end.day, 5, 0, tzinfo=UTC)
                    )
                ]
            }
        )
        provider.get_bars(
            symbols=["AAPL"], timeframe=Timeframe.DAY_1, start=cache_end, end=cache_end
        )

        # 2) Request through today. Mock a fresh tail (a today-dated bar).
        provider._client.get_stock_bars.return_value = MagicMock(
            data={
                "AAPL": [
                    _make_bar(
                        datetime(today.year, today.month, today.day, 5, 0, tzinfo=UTC), close=160.0
                    )
                ]
            }
        )
        result = provider.get_bars(
            symbols=["AAPL"], timeframe=Timeframe.DAY_1, start=cache_end, end=today
        )

        request = provider._client.get_stock_bars.call_args.args[0]
        # Discriminator: the fetch must START at cache_end to fill the gap,
        # not at `today` (which returns empty live and never heals the cache).
        assert request.start.date() == cache_end, (
            f"expected tail fetch starting {cache_end}, got {request.start.date()}"
        )
        assert request.end.date() == today
        # Corroborating: the cache heals -- latest bar is now today.
        assert result["AAPL"].latest().timestamp.date() == today


class TestRetryOn429:
    """Tests for _call_with_retry_on_429 via the public get_bars / get_latest_bar surface."""

    def test_get_bars_retries_on_429_then_succeeds(self, provider, mock_alpaca_bar):
        """429 errors trigger retry; eventual success returns data normally."""
        err429 = _make_429_api_error()
        provider._client.get_stock_bars.side_effect = [
            err429,
            err429,
            MagicMock(data={"AAPL": [mock_alpaca_bar]}),
        ]

        with patch("time.sleep"):
            result = provider.get_bars(
                symbols=["AAPL"],
                timeframe=Timeframe.DAY_1,
                start=date(2025, 1, 15),
                end=date(2025, 1, 15),
            )

        assert "AAPL" in result
        assert len(result["AAPL"]) == 1
        assert provider._client.get_stock_bars.call_count == 3

    def test_get_bars_does_not_retry_on_non_429_errors(self, provider):
        """Non-429 HTTP errors bubble up immediately without retry."""
        err500 = requests.exceptions.HTTPError(response=MagicMock(status_code=500))
        provider._client.get_stock_bars.side_effect = err500

        with patch("time.sleep"):
            with pytest.raises(requests.exceptions.HTTPError):
                provider.get_bars(
                    symbols=["AAPL"],
                    timeframe=Timeframe.DAY_1,
                    start=date(2025, 1, 15),
                    end=date(2025, 1, 15),
                )

        assert provider._client.get_stock_bars.call_count == 1

    def test_get_bars_gives_up_after_max_attempts(self, provider):
        """After max_attempts (default 5), the last 429 is re-raised."""
        err429 = _make_429_api_error()
        # Always fail with 429
        provider._client.get_stock_bars.side_effect = err429

        with patch("time.sleep"):
            with pytest.raises(APIError) as exc_info:
                provider.get_bars(
                    symbols=["AAPL"],
                    timeframe=Timeframe.DAY_1,
                    start=date(2025, 1, 15),
                    end=date(2025, 1, 15),
                )

        assert exc_info.value is err429
        assert provider._client.get_stock_bars.call_count == 5

    def test_retry_uses_exponential_backoff_with_jitter(self, provider, mock_alpaca_bar):
        """Backoff sleeps follow base_delay * 2^attempt + jitter, capped at max_delay."""
        err429 = _make_429_api_error()
        provider._client.get_stock_bars.side_effect = [
            err429,
            err429,
            err429,
            err429,
            MagicMock(data={"AAPL": [mock_alpaca_bar]}),
        ]

        sleep_calls: list[float] = []

        def record_sleep(secs: float) -> None:
            sleep_calls.append(secs)

        fixed_jitter = 0.5

        with patch("time.sleep", side_effect=record_sleep):
            with patch("random.uniform", return_value=fixed_jitter):
                provider.get_bars(
                    symbols=["AAPL"],
                    timeframe=Timeframe.DAY_1,
                    start=date(2025, 1, 15),
                    end=date(2025, 1, 15),
                )

        # The per-symbol 0.35s sleep has been removed; all recorded sleeps are backoff.
        # Expected: base_delay=1.0, jitter=0.5
        # attempt 0: min(1.0 * 2^0 + 0.5, 60) = 1.5
        # attempt 1: min(1.0 * 2^1 + 0.5, 60) = 2.5
        # attempt 2: min(1.0 * 2^2 + 0.5, 60) = 4.5
        # attempt 3: min(1.0 * 2^3 + 0.5, 60) = 8.5
        assert sleep_calls == pytest.approx([1.5, 2.5, 4.5, 8.5], rel=1e-6)
        assert all(s <= 60.0 for s in sleep_calls)

    def test_handles_apierror_with_response_none(self, provider):
        """APIError whose status_code raises AttributeError (response=None) is re-raised.

        The guard uses getattr(exc, "status_code", None) which catches AttributeError
        raised by the SDK property when http_error.response is None. The error is NOT
        retried (we cannot determine it was 429), so it propagates on the first attempt.
        """
        err = _make_api_error_with_none_response()
        provider._client.get_stock_bars.side_effect = err

        with patch("time.sleep"):
            with pytest.raises(APIError) as exc_info:
                provider.get_bars(
                    symbols=["AAPL"],
                    timeframe=Timeframe.DAY_1,
                    start=date(2025, 1, 15),
                    end=date(2025, 1, 15),
                )

        # No retry -- should propagate immediately on attempt 0.
        assert exc_info.value is err
        assert provider._client.get_stock_bars.call_count == 1


class TestGetLatestBarTransientRetry:
    """get_latest_bar is on the live trade path (drain fresh-price / cap pricing)
    and is an idempotent read, so a transient connection failure must be retried
    rather than killing the runner's poll loop (call_with_retry_on_transient)."""

    def test_retries_on_connection_error_then_succeeds(self, provider, mock_alpaca_bar):
        """First call raises ConnectionError; the retry succeeds and returns the bar."""
        provider._client.get_stock_latest_bar.side_effect = [
            requests.exceptions.ConnectionError("connection reset by peer"),
            {"AAPL": mock_alpaca_bar},
        ]

        with patch("time.sleep"):
            result = provider.get_latest_bar("AAPL")

        assert isinstance(result, Bar)
        assert result.close == 151.0
        assert provider._client.get_stock_latest_bar.call_count == 2

    def test_retries_on_read_timeout_then_succeeds(self, provider, mock_alpaca_bar):
        """A transient ReadTimeout is retried, not propagated."""
        provider._client.get_stock_latest_bar.side_effect = [
            requests.exceptions.ReadTimeout("read timed out"),
            {"AAPL": mock_alpaca_bar},
        ]

        with patch("time.sleep"):
            result = provider.get_latest_bar("AAPL")

        assert result.close == 151.0
        assert provider._client.get_stock_latest_bar.call_count == 2


class TestCacheWritePersistenceFailSoft:
    """The poll path's cache PERSISTENCE step is fail-soft; everything else stays loud.

    2026-07-23 live defect: five co-running SPY intraday runners held
    SPY.parquet open (pd.read_parquet handles) so long that the writer's
    rename-retry budget exhausted and the PermissionError crashed two runner
    sessions. The fetched bars were already in memory and re-fetchable next
    poll, so losing the session over a failed cache WRITE is strictly worse
    than serving the in-memory merge and retrying persistence next poll.

    Boundary contract pinned here:
    - CacheWriteContentionError from merge  -> fail soft (serve in-memory merge,
      one warning, cache untouched)
    - upstream fetch errors                 -> propagate unchanged
    - merge data-integrity errors           -> propagate unchanged
    """

    @staticmethod
    def _daily_bars(days: list[int], closes: list[float]) -> list[MagicMock]:
        return [
            _make_bar(datetime(2025, 1, day, 5, 0, tzinfo=UTC), close=close)
            for day, close in zip(days, closes, strict=True)
        ]

    def test_serves_fetched_bars_when_cache_write_contended_cold_cache(self, provider, caplog):
        """Cold cache + unpersistable write: get_bars still returns the fetched
        bars and logs exactly one contention warning for the symbol."""
        bars = self._daily_bars([13, 14, 15], [150.0, 151.0, 152.0])
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": bars})

        with patch(
            "milodex.data.cache.os.replace",
            side_effect=PermissionError("[WinError 5] Access is denied (simulated)"),
        ):
            with patch("milodex.data.cache.time.sleep"):
                with caplog.at_level(logging.WARNING, logger="milodex.data.alpaca_provider"):
                    result = provider.get_bars(
                        symbols=["AAPL"],
                        timeframe=Timeframe.DAY_1,
                        start=date(2025, 1, 13),
                        end=date(2025, 1, 15),
                    )

        barset = result["AAPL"]
        assert len(barset) == 3, "fetched bars must be served despite the failed persistence"

        warnings = [r for r in caplog.records if "cache_write_contention" in r.getMessage()]
        assert len(warnings) == 1, f"expected exactly one contention warning, got {len(warnings)}"

        # Persistence genuinely failed — nothing on disk.
        assert provider._cache.read("AAPL", Timeframe.DAY_1) is None

    def test_serves_in_memory_merge_of_cache_and_fetch_on_contention(self, provider, caplog):
        """Warm cache + new tail + unpersistable write: get_bars serves the
        in-memory merge (cached history + fresh tail) while the on-disk cache
        stays on its previous state for the next poll to heal."""
        seed = self._daily_bars([13, 14], [150.0, 151.0])
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": seed})
        provider.get_bars(
            symbols=["AAPL"],
            timeframe=Timeframe.DAY_1,
            start=date(2025, 1, 13),
            end=date(2025, 1, 14),
        )
        assert len(provider._cache.read("AAPL", Timeframe.DAY_1)) == 2

        tail = self._daily_bars([15], [152.0])
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": tail})

        with patch(
            "milodex.data.cache.os.replace",
            side_effect=PermissionError("[WinError 5] Access is denied (simulated)"),
        ):
            with patch("milodex.data.cache.time.sleep"):
                with caplog.at_level(logging.WARNING, logger="milodex.data.alpaca_provider"):
                    result = provider.get_bars(
                        symbols=["AAPL"],
                        timeframe=Timeframe.DAY_1,
                        start=date(2025, 1, 13),
                        end=date(2025, 1, 15),
                    )

        barset = result["AAPL"]
        assert len(barset) == 3, "must serve cached history merged with the fresh tail"
        assert float(barset.to_dataframe()["close"].iloc[-1]) == 152.0

        # On-disk cache unchanged — the next poll re-fetches the tail and
        # re-persists.
        assert len(provider._cache.read("AAPL", Timeframe.DAY_1)) == 2

    def test_fetch_errors_still_propagate(self, provider):
        """The fail-soft boundary covers ONLY cache persistence: an upstream
        fetch failure propagates out of get_bars exactly as before."""
        err500 = requests.exceptions.HTTPError(response=MagicMock(status_code=500))
        provider._client.get_stock_bars.side_effect = err500

        with pytest.raises(requests.exceptions.HTTPError):
            provider.get_bars(
                symbols=["AAPL"],
                timeframe=Timeframe.DAY_1,
                start=date(2025, 1, 13),
                end=date(2025, 1, 15),
            )

    def test_merge_data_integrity_errors_still_propagate(self, provider):
        """A schema/dtype ValueError from merge is a data-integrity failure,
        not a persistence hiccup — it must stay loud (silent NaN/dtype
        corruption feeding the promotion gate is worse than a dead runner)."""
        bars = self._daily_bars([13], [150.0])
        provider._client.get_stock_bars.return_value = MagicMock(data={"AAPL": bars})

        with patch.object(
            provider._cache, "merge", side_effect=ValueError("schema drift (simulated)")
        ):
            with pytest.raises(ValueError, match="schema drift"):
                provider.get_bars(
                    symbols=["AAPL"],
                    timeframe=Timeframe.DAY_1,
                    start=date(2025, 1, 13),
                    end=date(2025, 1, 15),
                )


class TestSustainedContentionEscalation:
    """Sustained cache-write contention escalates to ONE durable operator alert.

    The #383 fail-soft serves in-memory bars and logs a warning per poll, but a
    persistently-unwritable destination (e.g. a readonly-attribute parquet)
    would stay quiet forever. The provider keeps a per-symbol consecutive-
    contention counter; on the Nth consecutive contention it emits exactly one
    ``cache_write_contention_sustained`` operator alert through the optional
    alert sink, stays silent while the streak continues, and re-arms when a
    persist for that symbol succeeds. With no sink configured the counter
    still works and nothing crashes (backtests / CLI construct the provider
    bare).
    """

    @staticmethod
    def _threshold() -> int:
        import milodex.data.alpaca_provider as provider_module

        return provider_module._SUSTAINED_CONTENTION_ALERT_STREAK

    @staticmethod
    def _weekdays(n: int, start: date = date(2025, 1, 2)) -> list[date]:
        out: list[date] = []
        d = start
        while len(out) < n:
            if d.weekday() < 5:
                out.append(d)
            d += timedelta(days=1)
        return out

    @staticmethod
    def _bars_for(days: list[date]) -> list[MagicMock]:
        return [
            _make_bar(datetime(d.year, d.month, d.day, 5, 0, tzinfo=UTC), close=150.0 + i)
            for i, d in enumerate(days)
        ]

    def _poll(self, provider, days: list[date], *, contended: bool, symbol: str = "AAPL"):
        """One get_bars poll over [days[0], days[-1]], optionally unwritable."""
        provider._client.get_stock_bars.return_value = MagicMock(
            data={symbol: self._bars_for(days)}
        )
        if not contended:
            return provider.get_bars(
                symbols=[symbol], timeframe=Timeframe.DAY_1, start=days[0], end=days[-1]
            )
        with patch(
            "milodex.data.cache.os.replace",
            side_effect=PermissionError("[WinError 5] Access is denied (simulated)"),
        ):
            with patch("milodex.data.cache.time.sleep"):
                return provider.get_bars(
                    symbols=[symbol], timeframe=Timeframe.DAY_1, start=days[0], end=days[-1]
                )

    def test_below_threshold_no_alert(self, provider):
        """(a) N-1 consecutive contentions -> no alert."""
        alerts = []
        provider.set_alert_sink(alerts.append)
        days = self._weekdays(3)

        for _ in range(self._threshold() - 1):
            self._poll(provider, days, contended=True)

        assert alerts == []

    def test_nth_consecutive_contention_emits_exactly_one_alert(self, provider):
        """(b) The Nth consecutive contention emits exactly one alert with the
        symbol, streak count, and last error in context."""
        alerts = []
        provider.set_alert_sink(alerts.append)
        days = self._weekdays(3)
        n = self._threshold()

        for _ in range(n - 1):
            self._poll(provider, days, contended=True)
        assert alerts == []
        self._poll(provider, days, contended=True)

        assert len(alerts) == 1
        alert = alerts[0]
        assert alert.alert_type == "cache_write_contention_sustained"
        assert alert.severity == "warning"
        assert alert.symbol == "AAPL"
        assert alert.context_json["symbol"] == "AAPL"
        assert alert.context_json["streak"] == n
        assert alert.context_json["timeframe"] == Timeframe.DAY_1.value
        assert "stayed blocked" in alert.context_json["last_error"]

    def test_continued_streak_does_not_realert(self, provider):
        """(c) A streak running past N stays at one alert (no re-alert spam)."""
        alerts = []
        provider.set_alert_sink(alerts.append)
        days = self._weekdays(3)

        for _ in range(self._threshold() + 5):
            self._poll(provider, days, contended=True)

        assert len(alerts) == 1

    def test_successful_persist_resets_counter_and_realert_eligibility(self, provider):
        """(d) A successful persist resets the streak; the next sustained
        episode alerts again."""
        alerts = []
        provider.set_alert_sink(alerts.append)
        n = self._threshold()
        days = self._weekdays(3 + n)

        for _ in range(n):
            self._poll(provider, days[:3], contended=True)
        assert len(alerts) == 1

        # Successful persist for AAPL -> streak and re-alert eligibility reset.
        self._poll(provider, days[:3], contended=False)
        assert len(provider._cache.read("AAPL", Timeframe.DAY_1)) == 3

        # Second sustained episode. The on-disk cache now covers days[:3], so
        # each poll extends the requested end by one weekday to force a fetch
        # (new tail) and therefore a merge/persist attempt.
        for j in range(1, n):
            self._poll(provider, days[: 3 + j], contended=True)
        assert len(alerts) == 1, "streak must restart from zero after the successful persist"
        self._poll(provider, days[: 3 + n], contended=True)
        assert len(alerts) == 2, "a fresh streak reaching N must alert again"

    def test_no_sink_counter_still_works_no_crash(self, provider):
        """(e) With no sink configured the counter still tracks the streak and
        crossing N neither crashes nor emits."""
        days = self._weekdays(3)
        polls = self._threshold() + 2

        for _ in range(polls):
            result = self._poll(provider, days, contended=True)
            assert len(result["AAPL"]) == 3, "fail-soft serving must be unaffected"

        assert provider._cache_contention_streaks["AAPL"] == polls

    def test_cross_symbol_isolation(self, provider):
        """Streaks are per-symbol: a sibling symbol's successful persist
        neither resets another symbol's in-progress streak nor suppresses its
        alert, and the successful symbol's own counter is cleared."""
        alerts = []
        provider.set_alert_sink(alerts.append)
        days = self._weekdays(3)
        n = self._threshold()
        mid = 6

        # AAPL accrues an in-progress streak.
        for _ in range(mid):
            self._poll(provider, days, contended=True, symbol="AAPL")
        # MSFT contends a little, then persists successfully.
        for _ in range(3):
            self._poll(provider, days, contended=True, symbol="MSFT")
        self._poll(provider, days, contended=False, symbol="MSFT")

        assert provider._cache_contention_streaks["AAPL"] == mid, (
            "sibling's successful persist must not touch AAPL's streak"
        )
        assert "MSFT" not in provider._cache_contention_streaks, (
            "successful persist must clear MSFT's own counter"
        )
        assert alerts == []

        # AAPL's streak continues uninterrupted to N and still alerts.
        for _ in range(n - mid):
            self._poll(provider, days, contended=True, symbol="AAPL")
        assert len(alerts) == 1
        assert alerts[0].symbol == "AAPL"
        assert alerts[0].context_json["streak"] == n

    def test_sink_failure_is_swallowed(self, provider, caplog):
        """A raising sink must not break the poll path (the whole point of the
        #383 fail-soft is that a cache-side problem never kills a runner)."""

        def _exploding_sink(_event):
            raise sqlite3_error_stub()

        provider.set_alert_sink(_exploding_sink)
        days = self._weekdays(3)

        with caplog.at_level(logging.ERROR, logger="milodex.data.alpaca_provider"):
            for _ in range(self._threshold()):
                result = self._poll(provider, days, contended=True)

        assert len(result["AAPL"]) == 3
        assert any("alert" in r.getMessage() for r in caplog.records)


def sqlite3_error_stub() -> Exception:
    """A stand-in for the concurrent-writer SQLite lock error an event-store
    sink can raise (6 runners + GUI share data/milodex.db)."""
    return RuntimeError("database is locked (simulated)")


def test_timeframe_map_covers_every_timeframe_member() -> None:
    """Every Timeframe enum member must have an Alpaca TimeFrame mapping.

    A partial map is a latent KeyError: adding a Timeframe member without a
    mapping entry breaks any get_bars call for that timeframe.

    R-DAT-005: covers MINUTE_1, MINUTE_5, MINUTE_15, HOUR_1, DAY_1 mapping to Alpaca.
    """
    from milodex.data.alpaca_provider import _TIMEFRAME_MAP

    missing = [tf for tf in Timeframe if tf not in _TIMEFRAME_MAP]
    assert not missing, f"Timeframe members missing from _TIMEFRAME_MAP: {missing}"


class _FakeMarket:
    """Alpaca stand-in whose answers depend on the clock, like the real feed.

    A bar is published once its session opens (13:30Z) and keeps changing until the close
    (20:00Z): the daily bar is ``PARTIAL`` until then and ``FINAL`` after, and 5Min bars
    appear one by one. The open is final from the start. From ``ex_date`` on, every earlier
    bar is re-scaled by ``factor``, like Alpaca's adjusted series after a split or dividend.
    """

    OPEN, PARTIAL, FINAL = 89.0, 90.0, 100.0

    def __init__(self) -> None:
        self.now = datetime(2026, 7, 6, 21, tzinfo=UTC)
        self.ex_date: date | None = None
        self.factor = 1.0
        self.requests: list[tuple[list[str], date, date]] = []
        self.error: Exception | None = None

    def get_stock_bars(self, request):
        symbols = request.symbol_or_symbols
        symbols = [symbols] if isinstance(symbols, str) else list(symbols)
        start, end = request.start.date(), request.end.date()
        self.requests.append((symbols, start, end))
        if self.error is not None:
            raise self.error
        daily = request.timeframe.unit_value.value == "Day"
        bars = []
        for ts in pd.bdate_range(start, end):
            opens = datetime(ts.year, ts.month, ts.day, 13, 30, tzinfo=UTC)
            closes = opens.replace(hour=20, minute=0)
            scale = 1.0
            if self.ex_date and ts.date() < self.ex_date <= self.now.date():
                scale = self.factor
            if daily and self.now >= opens:
                close = self.FINAL if self.now >= closes else self.PARTIAL
                bar = _make_bar(opens.replace(hour=4, minute=0), close * scale)
                bar.open = self.OPEN * scale
                bars.append(bar)
            elif not daily:
                last = min(self.now, closes - timedelta(minutes=5))
                stamps = pd.date_range(opens, last, freq="5min") if last >= opens else []
                bars.extend(_make_bar(s.to_pydatetime(), self.FINAL * scale) for s in stamps)
        return MagicMock(data={symbol: list(bars) for symbol in symbols})


class TestLastCachedDayIsRefreshed:
    """The newest cached day may have been cached before its session finished.

    A day is only known complete once a later day is cached, so every tail fetch covers the
    last cached day and a warm read ending on it refreshes it. Before this, a bar cached
    mid-session was permanent as soon as the UTC date moved on: the gap scan looks for
    missing dates, and that date was not missing.
    """

    MON, TUE, WED = date(2026, 7, 6), date(2026, 7, 7), date(2026, 7, 8)
    START = date(2026, 6, 22)
    # Five completed sessions before TUE, re-read as evidence of an unchanged adjustment.
    WITNESS = date(2026, 6, 30)

    @pytest.fixture()
    def market(self, provider, monkeypatch):
        market = _FakeMarket()
        provider._client = market

        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return market.now

        monkeypatch.setattr("milodex.data.alpaca_provider.datetime", _Clock)
        return market

    @staticmethod
    def _read(provider, market, now, start, end, timeframe=Timeframe.DAY_1, symbols=("TLT",)):
        market.now = now
        market.requests.clear()
        return provider.get_bars(list(symbols), timeframe, start, end)["TLT"].to_dataframe()

    @staticmethod
    def _on(df, day):
        return df[pd.to_datetime(df["timestamp"]).dt.date == day]

    def test_daily_bar_cached_mid_session_is_replaced_next_day(self, provider, market):
        mid = self._read(
            provider, market, datetime(2026, 7, 7, 15, tzinfo=UTC), self.START, self.TUE
        )
        assert self._on(mid, self.TUE)["close"].tolist() == [market.PARTIAL]

        after = self._read(
            provider, market, datetime(2026, 7, 8, 21, tzinfo=UTC), self.START, self.WED
        )
        assert self._on(after, self.TUE)["close"].tolist() == [market.FINAL]
        assert market.requests == [(["TLT"], self.WITNESS, self.WED)]

    def test_intraday_session_cut_short_is_completed_next_day(self, provider, market):
        """A 5Min runner's last fetch is at 15:55 ET at best, or whenever it was stopped."""
        tf = Timeframe.MINUTE_5
        mid = self._read(
            provider, market, datetime(2026, 7, 7, 15, tzinfo=UTC), self.START, self.TUE, tf
        )
        assert len(self._on(mid, self.TUE)) == 19
        after = self._read(
            provider, market, datetime(2026, 7, 8, 15, tzinfo=UTC), self.START, self.WED, tf
        )
        assert len(self._on(after, self.TUE)) == 78

    def test_warm_read_ending_on_last_cached_day_refreshes_it(self, provider, market):
        """The backtest path: end < today and the cache ends exactly there."""
        self._read(provider, market, datetime(2026, 7, 7, 15, tzinfo=UTC), self.START, self.TUE)
        later = datetime(2026, 7, 20, 21, tzinfo=UTC)
        df = self._read(provider, market, later, self.START, self.TUE)
        assert self._on(df, self.TUE)["close"].tolist() == [market.FINAL]
        # Persisted, not just served: a direct cache read sees the final bar too.
        cached = provider._cache.read("TLT", Timeframe.DAY_1)
        assert self._on(cached, self.TUE)["close"].tolist() == [market.FINAL]

    def test_warm_read_before_last_cached_day_does_not_refresh(self, provider, market):
        """A later cached day proves the requested one complete: probe only."""
        now = datetime(2026, 7, 7, 21, tzinfo=UTC)
        self._read(provider, market, now, self.START, self.TUE)
        self._read(provider, market, now, self.START, self.MON)
        assert market.requests == [(["TLT"], self.START, self.START)]

    def test_warm_refresh_is_one_batched_call_for_the_universe(self, provider, market):
        """One probe per symbol already exists; the refresh must not double the call count."""
        now = datetime(2026, 7, 8, 21, tzinfo=UTC)
        universe = ("TLT", "SPY", "QQQ")
        self._read(provider, market, now, self.START, self.TUE, symbols=universe)
        self._read(provider, market, now, self.START, self.TUE, symbols=universe)
        refreshes = [r for r in market.requests if r[2] == self.TUE]
        assert refreshes == [(list(universe), self.WITNESS, self.TUE)]
        assert len(market.requests) == len(universe) + 1

    def test_warm_refresh_of_an_unchanged_day_does_not_rewrite_the_file(
        self, provider, market, monkeypatch
    ):
        """Every write contends with co-running runners on Windows."""
        now = datetime(2026, 7, 8, 21, tzinfo=UTC)
        self._read(provider, market, now, self.START, self.TUE)
        writes = MagicMock(wraps=provider._cache.write)
        monkeypatch.setattr(provider._cache, "write", writes)
        self._read(provider, market, now, self.START, self.TUE)
        assert (["TLT"], self.WITNESS, self.TUE) in market.requests
        writes.assert_not_called()

    def test_unchanged_day_is_recognised_in_a_nanosecond_cache_file(
        self, provider, market, monkeypatch
    ):
        """Files written under pandas 2 store ns timestamps; new frames are us."""
        now = datetime(2026, 7, 8, 21, tzinfo=UTC)
        self._read(provider, market, now, self.START, self.TUE)
        old_file = provider._cache.read("TLT", Timeframe.DAY_1)
        old_file["timestamp"] = old_file["timestamp"].astype("datetime64[ns, UTC]")
        provider._cache.write("TLT", Timeframe.DAY_1, old_file)
        stored = provider._cache.read("TLT", Timeframe.DAY_1)["timestamp"].dtype
        assert str(stored) == "datetime64[ns, UTC]"

        writes = MagicMock(wraps=provider._cache.write)
        monkeypatch.setattr(provider._cache, "write", writes)
        self._read(provider, market, now, self.START, self.TUE)
        writes.assert_not_called()

    def test_polls_before_the_open_do_not_rewrite_the_file(self, provider, market, monkeypatch):
        """A runner relaunched pre-open polls every minute with nothing new to store."""
        self._read(provider, market, datetime(2026, 7, 7, 21, tzinfo=UTC), self.START, self.TUE)
        writes = MagicMock(wraps=provider._cache.write)
        monkeypatch.setattr(provider._cache, "write", writes)
        for minute in range(3):
            pre_open = datetime(2026, 7, 8, 12, minute, tzinfo=UTC)
            df = self._read(provider, market, pre_open, self.START, self.WED)
            assert self._on(df, self.TUE)["close"].tolist() == [market.FINAL]
        writes.assert_not_called()

    def test_warm_refresh_write_failure_serves_cache(self, provider, market, monkeypatch):
        """A read-only cache directory must not fail a read that used to need no write."""
        mid_session = datetime(2026, 7, 7, 15, tzinfo=UTC)
        partial = self._read(provider, market, mid_session, self.START, self.TUE)

        def _read_only(*_args, **_kwargs):
            raise OSError(30, "Read-only file system")

        monkeypatch.setattr(provider._cache, "write", _read_only)
        now = datetime(2026, 7, 8, 21, tzinfo=UTC)
        served = self._read(provider, market, now, self.START, self.TUE)
        pd.testing.assert_frame_equal(served, partial)

    def test_window_starting_before_the_cache_still_refreshes_its_last_day(self, provider, market):
        """Not a full hit and nothing after the cache to fetch: a Saturday start, or a start
        before the feed's first bar, as every canonical 2020-01-01 backtest has."""
        saturday = date(2026, 6, 20)
        mid_session = datetime(2026, 7, 7, 15, tzinfo=UTC)
        self._read(provider, market, mid_session, saturday, self.TUE)
        later = datetime(2026, 7, 20, 21, tzinfo=UTC)
        df = self._read(provider, market, later, saturday, self.TUE)
        assert self._on(df, self.TUE)["close"].tolist() == [market.FINAL]

    @pytest.mark.parametrize(
        "error", [requests.exceptions.ConnectionError("offline"), _make_429_api_error()]
    )
    def test_warm_refresh_failure_serves_cache(self, provider, market, monkeypatch, error):
        """Offline backtests on a warm cache must keep working."""
        monkeypatch.setattr("time.sleep", lambda _s: None)
        now = datetime(2026, 7, 8, 21, tzinfo=UTC)
        warm = self._read(provider, market, now, self.START, self.TUE)
        market.error = error
        served = self._read(provider, market, now, self.START, self.TUE)
        pd.testing.assert_frame_equal(served, warm)

    def test_warm_refresh_cache_contention_serves_fresh_bars(self, provider, market, monkeypatch):
        """Same fail-soft contract as the main fetch path (2026-07-23)."""
        from milodex.data.cache import CacheWriteContentionError

        self._read(provider, market, datetime(2026, 7, 7, 15, tzinfo=UTC), self.START, self.TUE)

        def _contended(*_args, **_kwargs):
            raise CacheWriteContentionError("held open")

        monkeypatch.setattr(provider._cache, "merge", _contended)
        now = datetime(2026, 7, 8, 21, tzinfo=UTC)
        df = self._read(provider, market, now, self.START, self.TUE)
        assert self._on(df, self.TUE)["close"].tolist() == [market.FINAL]

    @pytest.mark.parametrize("factor", [0.9965, 0.5], ids=["dividend", "split"])
    @pytest.mark.parametrize("timeframe", [Timeframe.DAY_1, Timeframe.MINUTE_5])
    def test_runner_reads_never_change_history_after_an_ex_date(
        self, provider, market, timeframe, factor
    ):
        """The at-open drain re-evaluates yesterday's signal on this history.

        A re-adjusted bar among un-adjusted ones looks like a price move that never happened
        and discards a queued exit. The days after the ex-date matter too: by then the ex-date
        itself is a completed day that agrees, which vouches for nothing before it.
        """
        evening = datetime(2026, 7, 7, 21, tzinfo=UTC)
        self._read(provider, market, evening, self.START, self.TUE, timeframe)
        market.ex_date, market.factor = self.WED, factor
        for day in (8, 9, 10, 13, 14, 15, 16, 17):
            before = provider._cache.read("TLT", timeframe)
            for at in (
                datetime(2026, 7, day, 13, 31, tzinfo=UTC),
                datetime(2026, 7, day, 21, tzinfo=UTC),
            ):
                served = self._read(provider, market, at, self.START, at.date(), timeframe)
                history = served[served["timestamp"] <= before["timestamp"].max()]
                pd.testing.assert_frame_equal(history.reset_index(drop=True), before)
            assert set(self._on(served, at.date())["close"]) == {market.FINAL}

    def test_partial_day_after_an_ex_date_is_completed_without_touching_earlier_days(
        self, provider, market
    ):
        """The ex-date itself agrees, so the partial day after it can be replaced safely."""
        market.ex_date, market.factor = self.WED, 0.9965
        self._read(provider, market, datetime(2026, 7, 7, 21, tzinfo=UTC), self.START, self.TUE)
        self._read(provider, market, datetime(2026, 7, 8, 21, tzinfo=UTC), self.START, self.WED)
        thursday, friday = date(2026, 7, 9), date(2026, 7, 10)
        self._read(provider, market, datetime(2026, 7, 9, 15, tzinfo=UTC), self.START, thursday)
        served = self._read(
            provider, market, datetime(2026, 7, 10, 21, tzinfo=UTC), self.START, friday
        )
        assert set(served["close"]) == {market.FINAL}

    @pytest.mark.parametrize("timeframe", [Timeframe.DAY_1, Timeframe.MINUTE_5])
    def test_partial_ex_date_is_completed_the_next_day(self, provider, market, timeframe):
        """Every completed day differs then. Only the ex-date's own open shows that the partial
        bar is already on the new adjustment."""
        evening = datetime(2026, 7, 7, 21, tzinfo=UTC)
        self._read(provider, market, evening, self.START, self.TUE, timeframe)
        market.ex_date, market.factor = self.WED, 0.9965
        at_open = datetime(2026, 7, 8, 13, 31, tzinfo=UTC)
        self._read(provider, market, at_open, self.START, self.WED, timeframe)

        thursday = date(2026, 7, 9)
        next_evening = datetime(2026, 7, 9, 21, tzinfo=UTC)
        served = self._read(provider, market, next_evening, self.START, thursday, timeframe)
        assert set(served["close"]) == {market.FINAL}
        assert len(self._on(served, self.WED)) == len(self._on(served, thursday))

    def test_partial_day_before_an_ex_date_is_not_re_adjusted(self, provider, market):
        """Its open differs: replacing it would put the dividend one day too early."""
        self._read(provider, market, datetime(2026, 7, 7, 15, tzinfo=UTC), self.START, self.TUE)
        before = provider._cache.read("TLT", Timeframe.DAY_1)
        market.ex_date, market.factor = self.WED, 0.9965
        evening = datetime(2026, 7, 8, 21, tzinfo=UTC)
        served = self._read(provider, market, evening, self.START, self.WED)
        history = served[served["timestamp"] <= before["timestamp"].max()]
        pd.testing.assert_frame_equal(history.reset_index(drop=True), before)

    def test_bar_cached_at_the_open_is_replaced_by_the_close_the_same_day(self, provider, market):
        """The drain reads at the open; the evening evaluation must not see that price."""
        self._read(provider, market, datetime(2026, 7, 7, 21, tzinfo=UTC), self.START, self.TUE)
        at_open = datetime(2026, 7, 8, 13, 31, tzinfo=UTC)
        self._read(provider, market, at_open, self.START, self.WED)
        after_close = datetime(2026, 7, 8, 21, tzinfo=UTC)
        served = self._read(provider, market, after_close, self.START, self.WED)
        stored = provider._cache.read("TLT", Timeframe.DAY_1)
        for frame in (served, stored):
            assert self._on(frame, self.WED)["close"].tolist() == [market.FINAL]

    def test_corrected_open_does_not_freeze_today(self, provider, market):
        """On an ex-date nothing cached agrees except today's open, and that can be corrected."""
        self._read(provider, market, datetime(2026, 7, 7, 21, tzinfo=UTC), self.START, self.TUE)
        market.ex_date, market.factor = self.WED, 0.9965
        at_open = datetime(2026, 7, 8, 13, 31, tzinfo=UTC)
        self._read(provider, market, at_open, self.START, self.WED)
        market.OPEN = 89.5
        after_close = datetime(2026, 7, 8, 21, tzinfo=UTC)
        served = self._read(provider, market, after_close, self.START, self.WED)
        assert self._on(served, self.WED)["close"].tolist() == [market.FINAL]

    def test_warm_refresh_returns_the_whole_window(self, provider, market):
        now = datetime(2026, 7, 8, 21, tzinfo=UTC)
        cold = self._read(provider, market, now, self.START, self.TUE)
        warm = self._read(provider, market, now, self.START, self.TUE)
        pd.testing.assert_frame_equal(warm, cold)

    def test_unchanged_poll_ends_a_contention_streak(self, provider, market, monkeypatch):
        """A co-running runner stored the bars first, so the file is current again."""
        self._read(provider, market, datetime(2026, 7, 7, 21, tzinfo=UTC), self.START, self.TUE)
        provider._cache_contention_streaks["TLT"] = 3
        pre_open = datetime(2026, 7, 8, 12, tzinfo=UTC)
        self._read(provider, market, pre_open, self.START, self.WED)
        assert provider._cache_contention_streaks == {}

    def test_holiday_gap_does_not_refetch_the_next_cached_session(self, provider, market):
        """A holiday stays missing, so its gap is fetched on every in-session poll. Reading the
        next session with it re-adjusted that one day after a dividend."""
        self._read(provider, market, datetime(2026, 7, 8, 21, tzinfo=UTC), self.START, self.WED)
        self._drop_day(provider, date(2026, 7, 3))
        market.ex_date, market.factor = self.WED, 0.9965
        market.requests.clear()
        self._read(provider, market, datetime(2026, 7, 8, 21, 1, tzinfo=UTC), self.START, self.WED)
        assert (["TLT"], date(2026, 7, 3), date(2026, 7, 5)) in market.requests
        assert not any(first <= self.MON <= last for _, first, last in market.requests)

    @pytest.mark.parametrize(
        "end", [date(2026, 7, 7), date(2026, 7, 12)], ids=["weekday", "sunday"]
    )
    @pytest.mark.parametrize("start", [START, date(2026, 6, 20)], ids=["warm", "before-cache"])
    def test_historical_read_after_a_split_is_readjusted_as_a_whole(
        self, provider, market, start, end
    ):
        """No window shape may re-adjust only the bars it happened to refetch."""
        later = datetime(2026, 7, 13, 21, tzinfo=UTC)
        self._read(provider, market, later, start, end)
        market.ex_date, market.factor = date(2026, 7, 14), 0.5
        for _ in range(2):
            after_split = datetime(2026, 7, 20, 21, tzinfo=UTC)
            df = self._read(provider, market, after_split, start, end)
            assert set(df["close"]) == {market.FINAL * 0.5}

    def test_failed_heal_keeps_one_adjustment(self, provider, market, monkeypatch):
        """One re-adjusted bar at the end of an old series is worse than an old series."""
        later = datetime(2026, 7, 13, 21, tzinfo=UTC)
        sunday = date(2026, 7, 12)
        before = self._read(provider, market, later, self.START, sunday)
        market.ex_date, market.factor = date(2026, 7, 14), 0.5
        monkeypatch.setattr(provider, "_heal_stale_adjustment", lambda *_a, **_k: None)
        after_split = datetime(2026, 7, 20, 21, tzinfo=UTC)
        for end in (sunday, date(2026, 7, 10)):
            served = self._read(provider, market, after_split, self.START, end)
            pd.testing.assert_frame_equal(served, before)

    @staticmethod
    def _drop_day(provider, day):
        frame = provider._cache.read("TLT", Timeframe.DAY_1)
        kept = frame[pd.to_datetime(frame["timestamp"]).dt.date != day].reset_index(drop=True)
        provider._cache.write("TLT", Timeframe.DAY_1, kept)

    def test_one_bad_completed_day_does_not_block_the_refresh(self, provider, market):
        """Caches from before this rule hold partial days that differ for another reason."""
        self._read(provider, market, datetime(2026, 7, 7, 15, tzinfo=UTC), self.START, self.TUE)
        frame = provider._cache.read("TLT", Timeframe.DAY_1)
        monday = pd.to_datetime(frame["timestamp"]).dt.date == self.MON
        frame.loc[monday, "close"] = market.PARTIAL
        provider._cache.write("TLT", Timeframe.DAY_1, frame)
        evening = datetime(2026, 7, 8, 21, tzinfo=UTC)
        df = self._read(provider, market, evening, self.START, self.WED)
        assert set(df["close"]) == {market.FINAL}

    @pytest.mark.parametrize(
        ("now", "end"),
        [
            (datetime(2026, 8, 5, 21, tzinfo=UTC), date(2026, 8, 5)),
            (datetime(2026, 8, 5, 21, tzinfo=UTC), date(2026, 8, 3)),
        ],
        ids=["end-today", "end-past"],
    )
    def test_window_starting_after_the_cache_leaves_no_hole(self, provider, market, now, end):
        """After a long idle the window no longer overlaps the cache. Skipping the days in
        between would bury the partial day under a later one and leave an interior gap."""
        self._read(provider, market, datetime(2026, 7, 7, 15, tzinfo=UTC), self.START, self.TUE)
        self._read(provider, market, now, date(2026, 7, 20), end)
        cached = provider._cache.read("TLT", Timeframe.DAY_1)
        days = pd.to_datetime(cached["timestamp"]).dt.date.tolist()
        assert days == [d.date() for d in pd.bdate_range(self.START, end)]
        assert self._on(cached, self.TUE)["close"].tolist() == [market.FINAL]

    def test_window_ending_before_the_cache_leaves_no_hole(self, provider, market):
        now = datetime(2026, 7, 7, 21, tzinfo=UTC)
        self._read(provider, market, now, self.START, self.TUE)
        early = date(2026, 5, 4)
        df = self._read(provider, market, now, early, date(2026, 5, 15))
        assert len(df) == 10
        cached = provider._cache.read("TLT", Timeframe.DAY_1)
        days = pd.to_datetime(cached["timestamp"]).dt.date.tolist()
        assert days == [d.date() for d in pd.bdate_range(early, self.TUE)]
