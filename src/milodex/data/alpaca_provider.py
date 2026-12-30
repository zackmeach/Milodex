# src/milodex/data/alpaca_provider.py
"""Alpaca implementation of DataProvider.

This is the ONLY file in the data layer that imports alpaca-py.
All Alpaca-specific types are translated to milodex models before
being returned to callers.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

import pandas as pd
from alpaca.data.enums import DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import Adjustment, StockBarsRequest, StockLatestBarRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

from milodex.config import get_alpaca_credentials, get_cache_dir
from milodex.core._alpaca_retry import (
    _TRANSIENT_READ_ERRORS,
    call_with_retry_on_429,
    call_with_retry_on_transient,
)
from milodex.core.event_store import OperatorAlertEvent
from milodex.data.cache import CacheWriteContentionError, ParquetCache
from milodex.data.models import Bar, BarSet, Timeframe
from milodex.data.provider import DataConnectivityError, DataProvider

_logger = logging.getLogger(__name__)


# Cache schema version -- increment when the on-disk bar format changes in a way
# that makes existing parquet files incompatible or incorrect.
# v1 -> v2 (2026-05-05): switched StockBarsRequest to Adjustment.SPLIT so all
#   cached bars are now split-adjusted. Old raw-bar parquets must be discarded.
# v2 -> v3 (2026-05-06): switched to Adjustment.ALL so cached bars are now split-
#   AND dividend-adjusted. Without this, long-only equity backtests are
#   systematically pessimistic by ~1.5-3% per year (missing dividend
#   reinvestment). Old split-only parquets are silently incompatible with code
#   paths that assume Adjustment.ALL data, so v2 files must not be reused.
CACHE_VERSION = "v3"

# Relative tolerance for the full-cache-hit adjustment-epoch probe. A cached bar
# whose Adjustment.ALL close has drifted by more than this vs a fresh probe of
# the same bar means a corporate action re-scaled the adjusted series after the
# cache was built. 1e-4 (0.01%) sits below any MATERIAL dividend/split (a single
# SPY dividend moves the earliest bar ~3e-3, and the earliest bar compounds every
# later action, so multi-year caches drift far more) yet well above float64
# parquet round-trip noise (~0). A sub-cent special dividend (D/P <~ 1e-4) could
# slip under it — negligible for the liquid-ETF / large-cap Phase-One universe.
_ADJUSTMENT_EPOCH_EPSILON = 1e-4

# Consecutive same-symbol cache-write contentions (get_bars persistence step)
# before the per-poll fail-soft warning escalates to ONE durable operator
# alert. Transient co-run races — a sibling runner holding the parquet open
# past the writer's rename-retry budget — resolve in 1-2 polls; a streak of 10
# means the destination has been unwritable for ~10 straight poll cycles,
# which is sustained (e.g. a readonly-attribute parquet), not a race.
_SUSTAINED_CONTENTION_ALERT_STREAK = 10

_BAR_COLUMNS = ["timestamp", "open", "high", "low", "close", "volume", "vwap"]

# How many completed cached days a tail fetch re-reads before the last cached day. Their
# closes show whether prices were re-adjusted since they were cached (see _align_epoch).
# More than one, because a single day may itself hold a partial bar from an older version.
_EPOCH_WITNESS_DAYS = 5

# Map our Timeframe enum to Alpaca's TimeFrame objects
_TIMEFRAME_MAP: dict[Timeframe, TimeFrame] = {
    Timeframe.MINUTE_1: TimeFrame(1, TimeFrameUnit.Minute),
    Timeframe.MINUTE_5: TimeFrame(5, TimeFrameUnit.Minute),
    Timeframe.MINUTE_15: TimeFrame(15, TimeFrameUnit.Minute),
    Timeframe.MINUTE_30: TimeFrame(30, TimeFrameUnit.Minute),
    Timeframe.HOUR_1: TimeFrame(1, TimeFrameUnit.Hour),
    Timeframe.DAY_1: TimeFrame(1, TimeFrameUnit.Day),
}


class AlpacaDataProvider(DataProvider):
    """Market data provider backed by Alpaca's API.

    Uses StockHistoricalDataClient for bar data. Caches fetched data
    locally as Parquet files.
    """

    def __init__(self) -> None:
        api_key, secret_key = get_alpaca_credentials()
        self._client = StockHistoricalDataClient(api_key, secret_key)
        self._cache = ParquetCache(get_cache_dir(), version=CACHE_VERSION)
        # Optional durable operator-alert sink (see set_alert_sink). None by
        # default: backtests and CLI one-offs construct the provider bare and
        # get log-only behaviour.
        self._alert_sink: Callable[[OperatorAlertEvent], None] | None = None
        # symbol (upper) -> consecutive CacheWriteContentionError count on the
        # get_bars persistence step. In-memory on purpose (no schema change): a
        # restart legitimately restarts the evidence window. Reset on the first
        # successful persist for the symbol, which also re-arms the alert.
        self._cache_contention_streaks: dict[str, int] = {}
        # (symbol, timeframe, last affected day) already logged by _align_epoch.
        self._epoch_change_logged: set[tuple[str, Timeframe, date]] = set()

    def set_alert_sink(self, sink: Callable[[OperatorAlertEvent], None]) -> None:
        """Install the durable operator-alert sink (see DataProvider docs)."""
        self._alert_sink = sink

    def get_bars(
        self,
        symbols: list[str],
        timeframe: Timeframe,
        start: date,
        end: date,
    ) -> dict[str, BarSet]:
        """Fetch OHLCV bars, using cache where available.

        Cache strategy:
        - If cache fully covers the range and end < today, use cache only (plus the
          adjustment probe, and a refresh when ``end`` is the last cached day).
        - Otherwise, identify missing date ranges and fetch only those.
        - Today's date is always re-fetched (market may still be open).
        - Merge fetched data into cache for future use.

        The last cached day is refetched whenever a read reaches it. It may have been
        cached while its session was still trading, and nothing in the frame says so. A
        cached day is taken as complete only once a later day is cached, which holds
        because every tail fetch covers the last cached day and leaves no hole behind it.
        One case is left: a day cached mid-session and next read on or after a following
        ex-date keeps its partial bar in runner reads.

        Refetched bars carry today's price adjustment. They replace already-cached days
        only as far back as a completed cached day shows the adjustment has not changed;
        otherwise re-adjusted bars would sit next to un-adjusted ones as a false price
        jump (see ``_align_epoch``).

        Batching strategy:
        Symbols that share the same missing date range are grouped into a single
        multi-symbol StockBarsRequest, dramatically reducing API call volume for
        large universes (e.g. S&P-100: ~1 call instead of ~98 for a cold cache).
        Different missing ranges each get their own batched request; per-symbol
        cache layout is unchanged.
        """
        alpaca_tf = _TIMEFRAME_MAP[timeframe]
        today = datetime.now(tz=UTC).date()
        result: dict[str, BarSet] = {}

        # -- Phase 1: per-symbol cache check -----------------------------------
        # Symbols with a full cache hit go directly to `result`.
        # Symbols with any missing range are collected in `symbol_ranges`.
        # symbol -> list of (fetch_start, fetch_end) tuples it needs
        symbol_ranges: dict[str, list[tuple[date, date]]] = {}
        cached_frames: dict[str, pd.DataFrame] = {}
        # Full cache hits whose last cached day is `end`: served, but refreshed first.
        # range to re-read -> symbols
        refresh_ranges: dict[tuple[date, date], list[str]] = {}

        for symbol in symbols:
            # Fix #4: read parquet once; derive range from the in-memory frame
            # rather than calling get_cached_range() which re-reads the file.
            cached_df = self._cache.read(symbol, timeframe)
            if cached_df is not None and not cached_df.empty:
                _ts = pd.to_datetime(cached_df["timestamp"])
                cached_range: tuple[date, date] | None = (
                    _ts.min().date(),
                    _ts.max().date(),
                )
            else:
                cached_range = None

            # Full cache hit: range covered and not requesting today
            if (
                cached_range is not None
                and cached_df is not None
                and cached_range[0] <= start
                and cached_range[1] >= end
                and end < today
            ):
                # Corporate-action staleness guard (bug sweep #1, HIGH). Every bar
                # is cached with Adjustment.ALL AS OF FETCH TIME. A split or
                # dividend AFTER the cache was built re-scales Alpaca's adjusted
                # series, but ParquetCache.merge dedups by exact timestamp and
                # never refetches, so a warm read here would silently serve stale-
                # adjusted prices — corrupting walk-forward comparisons, straddling
                # indicators, and promotion-gate metrics. Probe the earliest cached
                # bar and, on divergence, heal by replacing the whole cached range
                # with freshly-adjusted bars. A probe that cannot be evaluated
                # (upstream error / no data) fails safe: serve the cache exactly as
                # before this guard existed — never a new failure mode.
                epoch = self._adjustment_epoch_current(symbol, timeframe, cached_df, alpaca_tf)
                if epoch is False:
                    healed = self._heal_stale_adjustment(
                        symbol, timeframe, cached_range[0], cached_range[1], alpaca_tf
                    )
                    if healed is not None and not healed.empty:
                        cached_df = healed
                elif epoch and cached_range[1] == end:
                    # A heal already refetched this day; an unanswered probe means the
                    # source is not reachable now.
                    refresh = (_witness_start(cached_df), end)
                    refresh_ranges.setdefault(refresh, []).append(symbol)
                    cached_frames[symbol] = cached_df
                result[symbol] = _slice_to_barset(cached_df, start, end)
                continue

            # Determine what ranges to fetch from Alpaca
            ranges_to_fetch: list[tuple[date, date]] = []
            if cached_range is None or cached_df is None:
                # No cache -- fetch everything
                ranges_to_fetch.append((start, end))
            else:
                cached_frames[symbol] = cached_df
                cache_start, cache_end = cached_range
                cached_dates = set(pd.to_datetime(cached_df["timestamp"]).dt.date)
                # Before cache start. Runs up to the cache even when `end` stops
                # short of it: a disjoint block would leave an interior hole that
                # later reads take for complete history.
                if start < cache_start:
                    ranges_to_fetch.append((start, cache_start))
                # After cache end (or today needs re-fetch). Fetch from the cache's end
                # through `end` so a cache that has fallen behind today fills its whole
                # stale tail -- not just (today, today), which returns empty from the
                # live daily feed and would leave the cache pinned (2026-05-28
                # silent-staleness bug). Including the last cached day replaces one
                # cached before its session finished; the few days before it show
                # whether that replacement is on the same price adjustment. Ignoring
                # `start` when it lies beyond cache_end keeps the cache contiguous.
                if end >= cache_end:
                    tail_start = today if cache_end >= today else _witness_start(cached_df)
                    ranges_to_fetch.append((tail_start, end))
                # Gaps in the middle: check for missing dates in range.
                # Only scan the recent window -- historical data from initial
                # backtest fetches is assumed complete. Skip weekend-only gaps
                # that produce empty API responses and are never written to cache.
                recent_gap_start = max(start, cache_start, today - timedelta(days=60))
                if start >= cache_start and end <= cache_end:
                    check = recent_gap_start
                    gap_start = None
                    while check <= min(end, cache_end):
                        if check not in cached_dates:
                            if gap_start is None:
                                gap_start = check
                        elif gap_start is not None:
                            if _range_has_weekday(gap_start, check - timedelta(days=1)):
                                # Not `check` itself: it is cached, and a holiday gap would
                                # re-read it on every poll.
                                ranges_to_fetch.append((gap_start, check - timedelta(days=1)))
                            gap_start = None
                        check += timedelta(days=1)
                    if gap_start is not None:
                        gap_end = min(end, cache_end)
                        if _range_has_weekday(gap_start, gap_end):
                            ranges_to_fetch.append((gap_start, gap_end))

            symbol_ranges[symbol] = ranges_to_fetch

        for (fetch_start, fetch_end), batch_symbols in refresh_ranges.items():
            result.update(
                self._refresh_last_cached_day(
                    {symbol: cached_frames[symbol] for symbol in batch_symbols},
                    timeframe,
                    (fetch_start, fetch_end),
                    start,
                    alpaca_tf,
                )
            )

        # -- Phase 2: batch API calls by date range ----------------------------
        # Group symbols by the date range they need so we can send one batched
        # StockBarsRequest per (fetch_start, fetch_end) tuple instead of one
        # request per symbol.  Symbols that share identical missing ranges -- the
        # common case for a cold cache or a daily incremental update -- collapse
        # into a single call.
        #
        # range_key -> list[symbol]
        range_to_symbols: dict[tuple[date, date], list[str]] = {}
        for symbol, ranges in symbol_ranges.items():
            for r in ranges:
                range_to_symbols.setdefault(r, []).append(symbol)

        # Accumulate per-symbol DataFrames across all batch responses.
        # symbol -> list[pd.DataFrame]
        fetched: dict[str, list[pd.DataFrame]] = {s: [] for s in symbol_ranges}

        for (fetch_start, fetch_end), batch_symbols in range_to_symbols.items():
            symbol_or_symbols: str | list[str] = (
                batch_symbols[0] if len(batch_symbols) == 1 else batch_symbols
            )
            request = self._stock_bars_request(symbol_or_symbols, fetch_start, fetch_end, alpaca_tf)
            # Transient retry + classification (live defect 2026-07-23): this is
            # THE fetch the daily close-eval rides. A TLS teardown (SSLEOFError,
            # surfaced as requests.exceptions.SSLError — a ConnectionError
            # subclass) crashed four daily runners at the identical second when
            # this call rode the 429-only helper. The read is idempotent, so it
            # takes the bounded transient retry; exhaustion is translated to
            # DataConnectivityError so the runner's poll loop can classify it
            # under its outage budget, exactly like broker reads surface
            # BrokerConnectionError. Non-transient errors propagate unchanged.
            try:
                response = call_with_retry_on_transient(
                    lambda: self._client.get_stock_bars(request)
                )
            except _TRANSIENT_READ_ERRORS as exc:
                msg = (
                    f"bars fetch for {', '.join(batch_symbols)} could not reach "
                    f"the data source after bounded retries: {exc}"
                )
                raise DataConnectivityError(msg) from exc

            # Split the batched response back into per-symbol DataFrames.
            # Alpaca returns an empty list (not an error) for symbols with no
            # data in the requested range, so missing symbols are handled
            # gracefully: fetched[sym] stays [] and the symbol gets an empty
            # BarSet in Phase 3.
            for sym in batch_symbols:
                bars_data = response.data.get(sym, [])
                if bars_data:
                    fetched[sym].append(self._bars_to_df(bars_data))

        # -- Phase 3: merge into cache, read back, slice to requested range ----
        for symbol in symbol_ranges:
            full_cache = self._merge_fetched(
                symbol,
                timeframe,
                cached_frames.get(symbol),
                fetched[symbol],
                alpaca_tf,
                heal=end < today,
            )
            result[symbol] = _slice_to_barset(full_cache, start, end)

        return result

    def _merge_fetched(
        self,
        symbol: str,
        timeframe: Timeframe,
        cached: pd.DataFrame | None,
        fetched: list[pd.DataFrame],
        alpaca_tf: TimeFrame,
        *,
        heal: bool,
    ) -> pd.DataFrame | None:
        """Merge the fetched ranges into the cache; return the symbol's full frame.

        Each range is checked on its own for a changed price adjustment. ``heal`` allows a
        full re-adjustment of the cached range when one is found. Bars that are already
        cached with the same values are not written again: polls outside market hours
        re-read completed days, and every write contends with co-running runners.
        """
        aligned: list[pd.DataFrame] = []
        for fresh in fetched:
            if cached is not None:
                cached, fresh = self._align_epoch(
                    symbol, timeframe, cached, fresh, alpaca_tf, heal=heal
                )
            if not fresh.empty:
                aligned.append(fresh)
        if not aligned:
            return cached
        new_data = pd.concat(aligned, ignore_index=True)
        if cached is not None and _already_cached(cached, new_data):
            # The file already holds these bars, so any contention streak is over.
            self._cache_contention_streaks.pop(symbol.upper(), None)
            return cached
        return self._persist(symbol, timeframe, new_data)

    def _align_epoch(
        self,
        symbol: str,
        timeframe: Timeframe,
        cached: pd.DataFrame,
        fresh: pd.DataFrame,
        alpaca_tf: TimeFrame,
        *,
        heal: bool,
    ) -> tuple[pd.DataFrame, pd.DataFrame]:
        """Stop a re-adjusted bar from replacing an already-cached completed day.

        A split or dividend re-scales every bar before its ex-date. Merging refetched bars
        over some of those days puts a false price jump next to the days not refetched. A
        cached bar that still agrees with its refetched copy proves the adjustment has not
        changed SINCE that bar, and says nothing about earlier ones: bars cached on or after
        an ex-date agree while everything before it differs. The last cached day may have been
        cached mid-session, so of that day only the first open can be compared.

        So everything merges only when the earliest comparable bar agrees. Otherwise ``heal``
        refetches the whole cached range. Without it, or if that fails, cached days before
        the first agreeing one stay as they are. Runner reads do not heal: whether they
        should is an open decision (V13, architecture audit 2026-10-05). Until then a split or
        dividend must never change a day that an earlier evaluation already used. A correction
        by the source still does.
        """
        cached_close, fresh_close = _closes(cached), _closes(fresh)
        cached_days, fresh_days = cached_close.index.normalize(), fresh_close.index.normalize()
        completed = cached_close[cached_days < cached_days.max()]
        if completed.empty:
            return cached, fresh
        common = completed.index.intersection(fresh_close.index).sort_values()
        drift = (fresh_close[common] / completed[common] - 1).abs().dropna()
        agreeing = drift.index[drift <= _ADJUSTMENT_EPOCH_EPSILON]
        if len(agreeing) and agreeing[0] == drift.index[0]:
            return cached, fresh
        if heal and len(drift):
            healed = self._heal_stale_adjustment(
                symbol, timeframe, cached_days.min().date(), cached_days.max().date(), alpaca_tf
            )
            if healed is not None:
                return healed, fresh
        today = pd.Timestamp(datetime.now(tz=UTC).date(), tz=UTC)
        kept = ~fresh_days.isin(cached_days) | (fresh_days >= today)
        if len(agreeing):
            kept |= fresh_days >= agreeing[0].normalize()
        elif _last_day_open_agrees(cached, fresh):
            kept |= fresh_days >= cached_days.max()
        if not kept.all():
            last_kept_back = fresh_days[~kept].max().date()
            key = (symbol.upper(), timeframe, last_kept_back)
            if key not in self._epoch_change_logged:
                self._epoch_change_logged.add(key)
                _logger.warning(
                    "adjustment_epoch_changed symbol=%s timeframe=%s; prices up to %s were "
                    "re-adjusted (split or dividend) and the cached ones are kept. Heal with "
                    "`milodex data fetch-universe --force` over the whole cached range",
                    symbol.upper(),
                    timeframe.value,
                    last_kept_back,
                )
        return cached, fresh[kept].reset_index(drop=True)

    def _persist(
        self, symbol: str, timeframe: Timeframe, new_data: pd.DataFrame
    ) -> pd.DataFrame | None:
        """Merge fetched bars into the cache and return the symbol's full merged frame.

        Fails SOFT on the cache PERSISTENCE step ONLY. This exhaustion was
        runner-fatal on 2026-07-23: five co-running SPY intraday runners held
        SPY.parquet open (parquet reads) past the whole rename-retry budget, and
        the PermissionError propagated out of the poll loop and killed two
        sessions. The fetched bars are already in memory and re-fetchable next
        poll, so serve the merged in-memory view now and let the next poll
        re-persist. ONLY CacheWriteContentionError is caught: upstream fetch
        errors and merge data-integrity errors (schema/dtype ValueError) must
        stay loud.
        """
        try:
            self._cache.merge(symbol, timeframe, new_data)
        except CacheWriteContentionError as exc:
            _logger.warning(
                "cache_write_contention symbol=%s timeframe=%s err=%s; "
                "serving in-memory merged bars (cache unchanged; next "
                "poll re-fetches and re-persists)",
                symbol.upper(),
                timeframe.value,
                exc,
            )
            self._register_cache_contention(symbol, timeframe, exc)
            return self._cache.merged_view(symbol, timeframe, new_data)
        # Successful persist ends any contention streak for this symbol and
        # re-arms the sustained-contention alert.
        self._cache_contention_streaks.pop(symbol.upper(), None)
        return self._cache.read(symbol, timeframe)

    def _refresh_last_cached_day(
        self,
        cached: dict[str, pd.DataFrame],
        timeframe: Timeframe,
        fetch_range: tuple[date, date],
        start: date,
        alpaca_tf: TimeFrame,
    ) -> dict[str, BarSet]:
        """Re-read the last cached day for warm reads whose ``cached`` frames end on it.

        Nothing later is cached, so that day may be a partial session (a runner stopped
        mid-session, or a daily bar cached at the open). One batched call covers every
        symbol that shares ``fetch_range``. Wholly fail-safe, like the adjustment probe: a
        symbol that could not be refreshed is left out of the result and the caller keeps
        serving its cache, so offline and read-only runs still work.
        """
        symbols = list(cached)
        fetch_start, end = fetch_range
        refreshed: dict[str, BarSet] = {}
        try:
            request = self._stock_bars_request(
                symbols if len(symbols) > 1 else symbols[0], fetch_start, end, alpaca_tf
            )
            response = call_with_retry_on_429(lambda: self._client.get_stock_bars(request))
            for symbol in symbols:
                bars = response.data.get(symbol, [])
                if bars:
                    frame = self._merge_fetched(
                        symbol,
                        timeframe,
                        cached[symbol],
                        [self._bars_to_df(bars)],
                        alpaca_tf,
                        heal=True,
                    )
                    refreshed[symbol] = _slice_to_barset(frame, start, end)
        except Exception as exc:  # noqa: BLE001 - best-effort refresh; any failure serves cache
            _logger.warning(
                "last_cached_day_refresh_error symbols=%s day=%s err=%s; "
                "serving cache (fail-safe), that session may be incomplete",
                ",".join(s for s in symbols if s not in refreshed),
                end,
                exc,
            )
        return refreshed

    def _register_cache_contention(
        self,
        symbol: str,
        timeframe: Timeframe,
        exc: CacheWriteContentionError,
    ) -> None:
        """Track one get_bars persistence contention; escalate a sustained streak.

        Increments the per-symbol consecutive-contention counter and, exactly
        on the ``_SUSTAINED_CONTENTION_ALERT_STREAK``-th consecutive hit, emits
        ONE ``cache_write_contention_sustained`` operator alert through the
        optional sink — never again while the same streak continues (the
        counter keeps growing past the threshold without re-firing). A
        successful persist in get_bars resets the counter, so a later
        sustained episode alerts afresh. Counts only the get_bars poll path —
        ``backfill_range`` and the adjustment heal are one-shot operator/
        fail-safe flows, not a poll cadence a streak is meaningful for.

        The sink call is fail-safe: this runs inside the #383 fail-soft branch
        whose entire purpose is that a cache-side problem never kills a
        runner, so a sink failure (e.g. a concurrent-writer SQLite lock on the
        shared event store) is logged and swallowed, mirroring the runner's
        own alert-write guard.
        """
        key = symbol.upper()
        streak = self._cache_contention_streaks.get(key, 0) + 1
        self._cache_contention_streaks[key] = streak
        if streak != _SUSTAINED_CONTENTION_ALERT_STREAK:
            return
        _logger.warning(
            "cache_write_contention_sustained symbol=%s timeframe=%s streak=%d; "
            "destination parquet appears persistently unwritable",
            key,
            timeframe.value,
            streak,
        )
        if self._alert_sink is None:
            return
        event = OperatorAlertEvent(
            alert_type="cache_write_contention_sustained",
            severity="warning",
            summary=(
                f"Cache writes for {key} ({timeframe.value}) have hit rename "
                f"contention {streak} polls in a row; the destination parquet "
                f"appears persistently unwritable. Bars are being served from "
                f"memory; the on-disk cache is going stale."
            ),
            strategy_id=None,
            session_id=None,
            symbol=key,
            side=None,
            context_json={
                "symbol": key,
                "timeframe": timeframe.value,
                "streak": streak,
                "threshold": _SUSTAINED_CONTENTION_ALERT_STREAK,
                "last_error": str(exc),
            },
            recorded_at=datetime.now(tz=UTC),
        )
        try:
            self._alert_sink(event)
        except Exception:  # noqa: BLE001 — alert emission must never break the poll path
            _logger.exception(
                "Failed to deliver cache_write_contention_sustained alert for %s; continuing.",
                key,
            )

    @staticmethod
    def _bars_to_df(bars: list) -> pd.DataFrame:
        """Translate a list of Alpaca bar objects to the canonical cache frame."""
        df = pd.DataFrame(
            [
                {
                    "timestamp": b.timestamp,
                    "open": float(b.open),
                    "high": float(b.high),
                    "low": float(b.low),
                    "close": float(b.close),
                    "volume": int(b.volume),
                    "vwap": float(b.vwap) if b.vwap else None,
                }
                for b in bars
            ]
        )
        df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
        return df

    def _stock_bars_request(
        self,
        symbol_or_symbols: str | list[str],
        start: date,
        end: date,
        alpaca_tf: TimeFrame,
    ) -> StockBarsRequest:
        """Build an IEX / Adjustment.ALL bars request for ``[start, end]`` inclusive.

        Shared by every bars fetch: the get_bars batch path, the last-cached-day
        refresh, the adjustment probe and heal, and ``backfill_range``."""
        return StockBarsRequest(
            symbol_or_symbols=symbol_or_symbols,
            timeframe=alpaca_tf,
            feed=DataFeed.IEX,
            adjustment=Adjustment.ALL,
            start=datetime(start.year, start.month, start.day, tzinfo=UTC),
            end=datetime(end.year, end.month, end.day, 23, 59, 59, tzinfo=UTC),
        )

    def _adjustment_epoch_current(
        self,
        symbol: str,
        timeframe: Timeframe,
        cached_df: pd.DataFrame,
        alpaca_tf: TimeFrame,
    ) -> bool | None:
        """Is the cached adjustment epoch still current for ``symbol``?

        Probes the EARLIEST cached bar with Adjustment.ALL and compares its close
        to the cached value (relative tolerance ``_ADJUSTMENT_EPOCH_EPSILON``).
        Returns ``True`` if they agree (serve cache), ``False`` if they diverge (a
        later split/dividend re-scaled the adjusted series → heal), or ``None`` if
        the probe cannot be evaluated — in which case the caller fails safe and
        serves the cache exactly as before this guard. The probe is best-effort:
        ANY failure (upstream error, no data, no matching bar, a zero/corrupt
        cached close, or an unexpected error reading the cached frame) yields
        ``None``, never an exception out of the warm read.

        Earliest-bar sampling is load-bearing: a corporate action at ex-date T
        re-scales every bar with date < T, so the earliest cached bar sits below
        any action and detects an epoch change anywhere in or after the cached
        range. A recent-tail probe would miss an action that falls inside the
        range. The probe bar is matched to the cached bar by exact timestamp (not
        positionally): for an intraday cache whose earliest day is partial, the
        API's first intraday bar need not be the earliest CACHED bar, and
        comparing two different bars would false-diverge. ponytail: one tiny call
        per full-cache-hit per symbol; backtests prefetch once per symbol so this
        is negligible — not batched across symbols (their earliest dates differ)."""
        # The whole probe is fail-safe: reading the cached frame, the API call,
        # and parsing the response are all wrapped so ANY failure degrades to
        # "serve cache" (return None) — the pre-guard behaviour — rather than
        # raising out of a warm read. The probe is a correctness enhancement,
        # never a new failure mode.
        try:
            ts = pd.to_datetime(cached_df["timestamp"])
            earliest_idx = ts.idxmin()
            earliest_ts = ts.loc[earliest_idx]
            earliest_date = earliest_ts.date()
            cached_close = float(cached_df.loc[earliest_idx, "close"])
            if cached_close == 0:
                return None
            request = self._stock_bars_request(symbol, earliest_date, earliest_date, alpaca_tf)
            response = call_with_retry_on_429(lambda: self._client.get_stock_bars(request))
            bars = response.data.get(symbol, [])
            # Match the probe bar to the cached bar by exact timestamp — never
            # positionally — so an intraday partial first day can't false-diverge.
            probe_bar = next((b for b in bars if pd.Timestamp(b.timestamp) == earliest_ts), None)
            if probe_bar is None:
                return None
            probe_close = float(probe_bar.close)
            rel_diff = abs(probe_close - cached_close) / abs(cached_close)
        except Exception as exc:  # noqa: BLE001 - best-effort probe; any failure serves cache
            _logger.warning(
                "adjustment_probe_error symbol=%s err=%s; serving cache (fail-safe)",
                symbol.upper(),
                exc,
            )
            return None
        if rel_diff > _ADJUSTMENT_EPOCH_EPSILON:
            _logger.info(
                "adjustment_epoch_stale symbol=%s date=%s cached_close=%.6f "
                "probe_close=%.6f rel_diff=%.2e; healing",
                symbol.upper(),
                earliest_date,
                cached_close,
                probe_close,
                rel_diff,
            )
            return False
        return True

    def _heal_stale_adjustment(
        self,
        symbol: str,
        timeframe: Timeframe,
        cache_start: date,
        cache_end: date,
        alpaca_tf: TimeFrame,
    ) -> pd.DataFrame | None:
        """Refetch the whole cached range with fresh adjustments and REPLACE it.

        Invoked when the probe finds the cached adjustment epoch is stale. Uses
        ``cache.write`` (full replace), NOT ``merge``: an action re-scales bars
        non-uniformly across the range (only bars before its ex-date shift), and
        ``merge``'s keep-last dedup would preserve any stale row the refetch does
        not cover. A full replace of ``[cache_start, cache_end]`` guarantees a
        single, current adjustment epoch across every cached bar. Returns the
        fresh frame, or ``None`` if the refetch came back empty or if any step
        (refetch, parse, or cache write) errored (caller keeps the stale cache as a
        fail-safe rather than serving nothing). The whole refetch→parse→write span
        is fail-safe: a parse error or a parquet-write IOError (documented Windows
        file-lock hazard) degrades to serving the stale cache, never a new
        exception out of the warm read."""
        request = self._stock_bars_request(symbol, cache_start, cache_end, alpaca_tf)
        try:
            response = call_with_retry_on_429(lambda: self._client.get_stock_bars(request))
            bars = response.data.get(symbol, [])
            if not bars:
                _logger.warning(
                    "adjustment_heal_empty symbol=%s range=%s..%s; serving stale cache (fail-safe)",
                    symbol.upper(),
                    cache_start,
                    cache_end,
                )
                return None
            df = self._bars_to_df(bars)
            self._cache.write(symbol, timeframe, df)
        except Exception as exc:  # noqa: BLE001 - heal failure must not break serving the cache
            _logger.warning(
                "adjustment_heal_error symbol=%s err=%s; serving stale cache (fail-safe)",
                symbol.upper(),
                exc,
            )
            return None
        _logger.info(
            "adjustment_epoch_healed symbol=%s range=%s..%s bars=%d",
            symbol.upper(),
            cache_start,
            cache_end,
            len(df),
        )
        return df

    def backfill_range(
        self,
        symbols: list[str],
        timeframe: Timeframe,
        start: date,
        end: date,
    ) -> dict[str, int]:
        """Force-fetch ``[start, end]`` from the source and merge into the cache.

        Unlike :meth:`get_bars`, this does NOT short-circuit on a cache hit and
        does NOT apply the recent-window gap heuristic — it fetches the entire
        requested range and merges it. Use it to heal an interior cache gap that
        is older than the ``get_bars`` recent-scan window (``today - 60d``): e.g.
        a missing year between an old backtest warm (ending 2024-12-31) and a
        later live-runner tail (starting 2026-03-09), which ``get_bars`` assumes
        is complete and never refetches. Merge is additive and de-duplicating,
        so overlapping an existing range is safe.

        Re-adjustment scope (be precise — this is NOT a whole-cache re-adjust):
        the fetched bars carry the CURRENT Adjustment.ALL epoch, and the merge
        dedups ``keep="last"`` (the fresh rows win), so backfilling a window DOES
        overwrite the cached bars IN THAT WINDOW with freshly-adjusted values —
        but only that window. Bars cached OUTSIDE ``[start, end]`` keep their old
        adjustment epoch. To re-adjust the whole cache after a corporate action,
        pass the full cached range (or just let :meth:`get_bars` heal it: its
        full-cache-hit path now probes the earliest bar and auto-heals a stale
        adjustment epoch — see :meth:`_adjustment_epoch_current`).

        Returns ``{symbol: bars_fetched}``.
        """
        if not symbols:
            return {}
        alpaca_tf = _TIMEFRAME_MAP[timeframe]
        request = self._stock_bars_request(
            symbols if len(symbols) > 1 else symbols[0], start, end, alpaca_tf
        )
        response = call_with_retry_on_429(lambda: self._client.get_stock_bars(request))
        fetched_counts: dict[str, int] = {}
        for sym in symbols:
            bars_data = response.data.get(sym, [])
            fetched_counts[sym] = len(bars_data)
            if not bars_data:
                continue
            self._cache.merge(sym, timeframe, self._bars_to_df(bars_data))
        return fetched_counts

    def get_latest_bar(self, symbol: str) -> Bar:
        """Fetch the most recent bar from Alpaca.

        Retries on transient network failures (ReadTimeout / ConnectTimeout /
        ConnectionError, which includes the SSLError TLS-teardown classes) as
        well as 429s: this is an idempotent read on the live trade path (drain
        fresh-price + cap pricing), so a single connection reset must not
        propagate out and kill the runner's poll loop. Mirrors the broker-read
        hardening that followed the 2026-06-17 same-symbol co-run soak
        (call_with_retry_on_transient). Transient exhaustion is translated to
        DataConnectivityError (2026-07-23) so callers with their own poll
        cadence classify it as a failed poll, not a crash.
        """
        try:
            response = call_with_retry_on_transient(
                lambda: self._client.get_stock_latest_bar(
                    StockLatestBarRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX)
                )
            )
        except _TRANSIENT_READ_ERRORS as exc:
            msg = (
                f"latest-bar fetch for {symbol} could not reach the data source "
                f"after bounded retries: {exc}"
            )
            raise DataConnectivityError(msg) from exc
        alpaca_bar = response[symbol]
        return Bar(
            timestamp=alpaca_bar.timestamp,
            open=float(alpaca_bar.open),
            high=float(alpaca_bar.high),
            low=float(alpaca_bar.low),
            close=float(alpaca_bar.close),
            volume=int(alpaca_bar.volume),
            vwap=float(alpaca_bar.vwap) if alpaca_bar.vwap else None,
        )


def _slice_to_barset(frame: pd.DataFrame | None, start: date, end: date) -> BarSet:
    """The rows of a cached frame inside ``[start, end]``; an empty BarSet when there are none."""
    if frame is None or frame.empty:
        return BarSet(pd.DataFrame(columns=_BAR_COLUMNS))
    ts = pd.to_datetime(frame["timestamp"])
    mask = (ts.dt.date >= start) & (ts.dt.date <= end)
    return BarSet(frame[mask].reset_index(drop=True))


def _indexed(frame: pd.DataFrame) -> pd.DataFrame:
    """Bars keyed by UTC timestamp in one unit: old cache files store ns, new frames us."""
    return frame.set_index(
        pd.DatetimeIndex(pd.to_datetime(frame["timestamp"], utc=True)).as_unit("us")
    )


def _closes(frame: pd.DataFrame) -> pd.Series:
    return _indexed(frame)["close"].astype(float)


def _last_day_open_agrees(cached: pd.DataFrame, fresh: pd.DataFrame) -> bool:
    """True when the last cached day was cached on the current price adjustment.

    Its first open is final even if the day was cached while it was still trading.
    """
    old, new = _indexed(cached)["open"], _indexed(fresh)["open"]
    first_bar = old.index[old.index.normalize() == old.index.max().normalize()].min()
    if first_bar not in new.index:
        return False
    return abs(float(new[first_bar]) - float(old[first_bar])) <= (
        _ADJUSTMENT_EPOCH_EPSILON * abs(float(old[first_bar]))
    )


def _already_cached(cached: pd.DataFrame, fresh: pd.DataFrame) -> bool:
    """True when every fetched bar is in the cache with the same values, dtypes aside."""
    columns = [column for column in _BAR_COLUMNS if column != "timestamp"]
    new = _indexed(fresh)[columns].astype(float)
    old = _indexed(cached)[columns]
    if not new.index.isin(old.index).all():
        return False
    return old.loc[new.index].astype(float).equals(new)


def _witness_start(cached: pd.DataFrame) -> date:
    """First day a tail fetch re-reads: up to ``_EPOCH_WITNESS_DAYS`` before the last cached."""
    days = pd.to_datetime(cached["timestamp"]).dt.date.unique()
    return sorted(days)[-1 - _EPOCH_WITNESS_DAYS :][0]


def _range_has_weekday(start: date, end: date) -> bool:
    """Return True if [start, end] contains at least one weekday (Mon-Fri).

    Used to skip fetching weekend-only gap ranges that never contain market
    data and are never written back to cache.
    """
    check = start
    while check <= end:
        if check.weekday() < 5:
            return True
        check += timedelta(days=1)
    return False
