"""same_session enforcement in the paper runner (V5, C1 PR 2, ADR 0059).

A ``same_session`` runner sells every open lot through ``submit_paper`` at the flatten
deadline (min(table close, broker next_close) - 5 min) or, for a carried lot, at the next
open; it fetches and evaluates only inside ``[session open, deadline)`` while the market is
open, sees only completed regular-hours bars, and never evaluates a previous session's bar.
A lot with an unresolved SELL attempt on record freezes the strategy (no flatten, no
evaluation), durably; a flatten that was not sent is retried, every cycle in the deadline
window and once per bar otherwise.

The runner clock is faked at fixed ET instants; the session table is the real committed XNYS
calendar (a literal one for the coverage path). The strategy stub emits a whole-lot (or
``exit_qty``) SELL while ``exit_signal`` is set. Fixtures come from ``test_runner``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pandas as pd
import pytest

from milodex.broker.exceptions import BrokerConnectionError, OrderRejectedError
from milodex.broker.models import AccountInfo, OrderSide, OrderType, Position, TimeInForce
from milodex.core.event_store import EventStore, ExplanationEvent, TradeEvent
from milodex.data.models import BarSet
from milodex.data.sessions import ET, SessionCalendar, session_day
from milodex.execution.models import TradeIntent
from milodex.execution.state import KillSwitchStateStore
from milodex.risk.attribution import strategy_open_lots
from milodex.strategies.base import DecisionReasoning, StrategyDecision
from milodex.strategies.runner import StrategyRunner
from tests.milodex._helpers.promotion import seed_frozen_manifest
from tests.milodex.strategies.test_runner import StubBroker, StubProvider, build_service

STRATEGY_ID = "regime.daily.sma200_rotation.spy_shy.v1"
EDT_DAY = date(2026, 7, 15)  # Wednesday, regular session (UTC-4)
EDT_NEXT = date(2026, 7, 16)
EST_DAY = date(2026, 1, 14)  # Wednesday, regular session (UTC-5)
HALF_DAY = date(2026, 11, 27)  # day after Thanksgiving, 13:00 close
LOT_QTY = 10.0


def et(day: date, hour: int, minute: int, second: int = 0) -> datetime:
    """An ET wall-clock instant as aware UTC (the runner's clock convention)."""
    return datetime.combine(day, time(hour, minute, second), tzinfo=ET).astimezone(UTC)


class ClockBroker(StubBroker):
    """StubBroker plus the broker clock's ``next_close`` read (counted).

    ``next_close_value`` may be an exception: the read fails. ``submit_error``, when set, is
    raised AFTER the order is recorded in ``submit_calls`` -- it landed at the broker, but
    the client saw a failure (audit V9).
    """

    def __init__(self, *, next_close: datetime | Exception | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.next_close_value = next_close
        self.next_close_calls = 0
        self.submit_error: Exception | None = None

    def next_close(self) -> datetime | None:
        self.next_close_calls += 1
        if isinstance(self.next_close_value, Exception):
            raise self.next_close_value
        return self.next_close_value

    def submit_order(self, **kwargs):
        order = super().submit_order(**kwargs)
        if self.submit_error is not None:
            raise self.submit_error
        return order


@dataclass
class Harness:
    runner: StrategyRunner
    broker: ClockBroker
    provider: StubProvider
    event_store: EventStore
    kill_switch: KillSwitchStateStore
    config_dir: Path
    clock: list[datetime]
    events: list[str] = field(default_factory=list)  # "submit" / "fetch" / "evaluate", in order
    submits: list[tuple] = field(default_factory=list)  # (intent, kwargs) seen by submit_paper
    evaluated: list[dict] = field(default_factory=list)  # per evaluation: bar starts + positions
    exit_signal: bool = False  # the strategy stub sells its SPY lot while set
    exit_qty: float | None = None  # None sells the whole lot

    def cycle(self, at: datetime, *, market_open: bool = True) -> list:
        self.clock[0] = at
        self.broker._market_open = market_open
        return self.runner.run_cycle()

    def restart(self) -> None:
        """A new runner process over the same event store, broker and data stubs."""
        evaluate = self.runner._loaded.strategy.evaluate
        self.runner = StrategyRunner(
            strategy_id=STRATEGY_ID,
            config_dir=self.config_dir,
            broker_client=self.broker,
            data_provider=self.provider,
            execution_service=self.runner._execution_service,
            event_store=self.event_store,
        )
        self.runner._now = lambda: self.clock[0]
        self.runner._loaded.strategy.evaluate = evaluate

    def sell_rules(self) -> list[str]:
        """The rule of every SELL that reached ``submit_paper``, in order."""
        return [kwargs["reasoning"].rule for intent, kwargs in self.submits]

    def flatten_alerts(self) -> list:
        return self.event_store.list_operator_alerts(alert_type="session_end_flatten_blocked")

    def unknown_alerts(self) -> list:
        return self.event_store.list_operator_alerts(
            alert_type="session_end_flatten_delivery_unknown"
        )


def _expired_calendar() -> SessionCalendar:
    """A literal session table whose coverage ends before the test days."""
    return SessionCalendar.from_rows(
        {
            "timezone": "America/New_York",
            "window_start": "2026-01-02",
            "window_end": "2026-06-30",
            "sessions": [],
        }
    )


def _age_submissions(event_store: EventStore, by: timedelta) -> None:
    """Backdate attempts and SELL trade rows: the real-clock duplicate window has passed."""
    aged = (datetime.now(tz=UTC) - by).isoformat()
    with event_store._connect() as connection:
        connection.execute("UPDATE execution_attempts SET created_at = ?", (aged,))
        connection.execute("UPDATE trades SET recorded_at = ? WHERE side = 'sell'", (aged,))
        connection.commit()


def _attempt_statuses(event_store: EventStore) -> list[str]:
    with event_store._connect() as connection:
        return [row[0] for row in connection.execute("SELECT status FROM execution_attempts")]


def _bars(*days: date) -> BarSet:
    """5Min bars 08:00-16:55 ET (pre-, regular and post-market) on each day."""
    stamps = [
        ts for day in days for ts in pd.date_range(et(day, 8, 0), et(day, 16, 55), freq="5min")
    ]
    closes = [10.0] * len(stamps)
    return BarSet(
        pd.DataFrame(
            {
                "timestamp": pd.DatetimeIndex(stamps),
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "volume": [1_000_000] * len(stamps),
                "vwap": closes,
            }
        )
    )


def _seed_lot(
    event_store: EventStore, opened_at: datetime, strategy_name: str = STRATEGY_ID
) -> None:
    """A submitted paper BUY of LOT_QTY SPY by ``strategy_name``: one open ledger lot."""
    explanation = ExplanationEvent(
        recorded_at=opened_at,
        decision_type="submit",
        status="submitted",
        strategy_name=strategy_name,
        strategy_stage="paper",
        strategy_config_path="configs/regime.yaml",
        config_hash="abc123",
        symbol="SPY",
        side="buy",
        quantity=LOT_QTY,
        order_type="market",
        time_in_force="day",
        submitted_by="strategy_runner",
        market_open=True,
        latest_bar_timestamp=opened_at,
        latest_bar_close=10.0,
        account_equity=10_000.0,
        account_cash=10_000.0,
        account_portfolio_value=10_000.0,
        account_daily_pnl=0.0,
        risk_allowed=True,
        risk_summary="OK",
        reason_codes=[],
        risk_checks=[],
        context={},
        session_id="seed-session",
    )
    trade = TradeEvent(
        explanation_id=0,
        recorded_at=opened_at,
        status="submitted",
        source="paper",
        symbol="SPY",
        side="buy",
        quantity=LOT_QTY,
        order_type="market",
        time_in_force="day",
        estimated_unit_price=10.0,
        estimated_order_value=LOT_QTY * 10.0,
        strategy_name=strategy_name,
        strategy_stage="paper",
        strategy_config_path="configs/regime.yaml",
        submitted_by="strategy_runner",
        broker_order_id=None,
        broker_status=None,
        message=None,
    )
    event_store.append_explanation_and_trade(explanation=explanation, trade=trade)


@pytest.fixture()
def harness(tmp_path: Path, strategy_config_dir: Path, risk_defaults_file: Path):
    def build(
        *,
        days: tuple[date, ...],
        lifecycle: str | None = "same_session",
        lot_opened_at: datetime | None = None,
        next_close: datetime | None = None,
    ) -> Harness:
        config_path = strategy_config_dir / "regime_runner.yaml"
        if lifecycle is not None:  # None keeps the fixture's daily (1D) config
            config_path.write_text(
                config_path.read_text(encoding="utf-8").replace(
                    'bar_size: "1D"', f'bar_size: "5Min"\n    position_lifecycle: "{lifecycle}"'
                ),
                encoding="utf-8",
            )
        # The non-1D staleness veto ages the provider's latest bar against the REAL now;
        # these fixed historical days need a wider budget than the fixture's ~11.6 days.
        risk_defaults_file.write_text(
            risk_defaults_file.read_text(encoding="utf-8").replace(
                "max_data_staleness_seconds: 999999", "max_data_staleness_seconds: 999999999"
            ),
            encoding="utf-8",
        )
        bars = _bars(*days)
        provider = StubProvider({"SPY": bars, "SHY": bars})
        held = [] if lot_opened_at is None else [_spy_position()]
        broker = ClockBroker(
            next_close=next_close,
            account=AccountInfo(
                equity=10_000.0,
                cash=9_900.0,
                buying_power=9_900.0,
                portfolio_value=10_000.0,
                daily_pnl=0.0,
            ),
            positions=held,
        )
        service, event_store, kill_switch = build_service(
            tmp_path=tmp_path,
            broker=broker,
            provider=provider,
            risk_defaults_file=risk_defaults_file,
        )
        seed_frozen_manifest(event_store, config_path)
        if lot_opened_at is not None:
            _seed_lot(event_store, lot_opened_at)
        runner = StrategyRunner(
            strategy_id=STRATEGY_ID,
            config_dir=strategy_config_dir,
            broker_client=broker,
            data_provider=provider,
            execution_service=service,
            event_store=event_store,
        )
        h = Harness(
            runner,
            broker,
            provider,
            event_store,
            kill_switch,
            config_dir=strategy_config_dir,
            clock=[et(days[0], 9, 0)],
        )
        runner._now = lambda: h.clock[0]

        real_submit = service.submit_paper

        def submit_paper(intent, **kwargs):
            h.events.append("submit")
            h.submits.append((intent, kwargs))
            return real_submit(intent, **kwargs)

        service.submit_paper = submit_paper
        real_get_bars = provider.get_bars

        def get_bars(*args, **kwargs):
            h.events.append("fetch")
            return real_get_bars(*args, **kwargs)

        provider.get_bars = get_bars

        def evaluate(primary_bars, context):
            h.events.append("evaluate")
            h.evaluated.append(
                {
                    "starts": {
                        symbol: list(barset.to_dataframe()["timestamp"])
                        for symbol, barset in context.bars_by_symbol.items()
                    },
                    "positions": dict(context.positions),
                }
            )
            held = context.positions.get("SPY", 0.0)
            if h.exit_signal and held > 0:
                exit_intent = TradeIntent(
                    symbol="SPY",
                    side=OrderSide.SELL,
                    quantity=h.exit_qty or held,
                    order_type=OrderType.MARKET,
                    time_in_force=TimeInForce.DAY,
                )
                return StrategyDecision(
                    intents=[exit_intent],
                    reasoning=DecisionReasoning(rule="test.exit", narrative="test exit"),
                )
            return StrategyDecision(
                intents=[], reasoning=DecisionReasoning(rule="no_signal", narrative="test")
            )

        runner._loaded.strategy.evaluate = evaluate
        return h

    return build


def _spy_position(quantity: float = LOT_QTY) -> Position:
    return Position(
        symbol="SPY",
        quantity=quantity,
        avg_entry_price=10.0,
        current_price=10.0,
        market_value=quantity * 10.0,
        unrealized_pnl=0.0,
        unrealized_pnl_pct=0.0,
    )


@pytest.mark.parametrize(
    ("day", "deadline_hm"),
    [
        pytest.param(EDT_DAY, (15, 55), id="edt"),
        pytest.param(EST_DAY, (15, 55), id="est"),
        pytest.param(HALF_DAY, (12, 55), id="half_day_1255"),
    ],
)
def test_flatten_sells_the_whole_lot_through_submit_paper_at_the_deadline(
    harness, day, deadline_hm
):
    h = harness(days=(day,), lot_opened_at=et(day, 10, 0))
    deadline = et(day, *deadline_hm)

    h.cycle(deadline - timedelta(seconds=1))
    assert h.submits == []
    assert h.events == ["fetch", "evaluate"], "evaluation still runs just before the deadline"

    assert h.cycle(deadline) == []

    assert h.events == ["fetch", "evaluate", "submit"], "the deadline cycle never fetches"
    [(intent, kwargs)] = h.submits
    assert (intent.symbol, intent.side, intent.quantity) == ("SPY", OrderSide.SELL, LOT_QTY)
    assert (intent.order_type, intent.time_in_force) == (OrderType.MARKET, TimeInForce.DAY)
    assert intent.submitted_by == "strategy_runner"
    # Ordinary risk evaluation: no idempotency key, bar override or pricing override.
    assert set(kwargs) == {"session_id", "reasoning"}
    reasoning = kwargs["reasoning"]
    assert reasoning.rule == "paper.session_end_flatten"
    assert dict(reasoning.triggering_values) == {
        "basis": "deadline",
        "deadline_utc": deadline.isoformat(),
        "table_close_utc": (deadline + timedelta(minutes=5)).isoformat(),
        "broker_next_close_utc": None,
        "flatten_lead_minutes": 5,
        "opened_on": day.isoformat(),
    }
    assert [call["side"] for call in h.broker.submit_calls] == [OrderSide.SELL]
    assert strategy_open_lots(STRATEGY_ID, h.event_store) == {}
    assert h.flatten_alerts() == []


def test_nothing_is_fetched_or_evaluated_at_or_after_the_deadline(harness):
    h = harness(days=(EDT_DAY,))

    for at in (et(EDT_DAY, 15, 55), et(EDT_DAY, 15, 57, 30), et(EDT_DAY, 15, 59, 59)):
        assert h.cycle(at) == []
    for at in (et(EDT_DAY, 16, 0, 30), et(EDT_DAY, 20, 0)):
        assert h.cycle(at, market_open=False) == []

    assert h.provider.get_bars_calls == []
    assert h.events == []


def test_carried_lot_is_sold_at_the_next_open_before_evaluation(harness):
    h = harness(days=(EDT_DAY, EDT_NEXT), lot_opened_at=et(EDT_DAY, 10, 0))

    h.cycle(et(EDT_NEXT, 9, 0), market_open=False)
    assert h.events == [], "nothing is submitted or fetched before the open"

    h.cycle(et(EDT_NEXT, 9, 35, 5))  # today's 09:30 bar has completed

    assert h.events == ["submit", "fetch", "evaluate"]
    [(intent, kwargs)] = h.submits
    assert (intent.side, intent.quantity) == (OrderSide.SELL, LOT_QTY)
    triggering = kwargs["reasoning"].triggering_values
    assert (triggering["basis"], triggering["opened_on"]) == ("overdue", EDT_DAY.isoformat())
    assert h.evaluated[0]["positions"] == {}, "the strategy evaluates already flat"


def test_vetoed_flatten_retries_every_open_cycle_but_never_after_the_close(harness):
    h = harness(days=(EDT_DAY, EDT_NEXT), lot_opened_at=et(EDT_DAY, 10, 0))
    h.kill_switch.activate("test: the risk layer vetoes every submit")

    for at in (et(EDT_DAY, 15, 55), et(EDT_DAY, 15, 57), et(EDT_DAY, 15, 59, 50)):
        h.cycle(at)
    assert len(h.submits) == 3, "in the deadline window a vetoed flatten retries every cycle"
    assert h.broker.submit_calls == []
    [alert] = h.flatten_alerts()
    assert (alert.severity, alert.symbol, alert.side) == ("warning", "SPY", "sell")
    assert alert.context_json["reason"] == "blocked"
    assert "kill_switch_active" in alert.context_json["reason_codes"]
    assert alert.context_json["session_day"] == EDT_DAY.isoformat()

    for at in (et(EDT_DAY, 16, 0, 10), et(EDT_DAY, 21, 0), et(EDT_NEXT, 9, 25)):
        h.cycle(at, market_open=False)
    assert len(h.submits) == 3, "nothing is submitted while the market is closed"
    assert strategy_open_lots(STRATEGY_ID, h.event_store)["SPY"]["quantity"] == LOT_QTY

    h.cycle(et(EDT_NEXT, 9, 30, 5))
    assert len(h.submits) == 4
    assert h.submits[-1][1]["reasoning"].triggering_values["basis"] == "overdue"
    assert len(h.flatten_alerts()) == 2, "one alert per lot per ET session"

    h.kill_switch.reset()
    h.cycle(et(EDT_NEXT, 9, 30, 20))
    assert len(h.submits) == 4, "an overdue flatten that was not sent waits a bar"
    h.cycle(et(EDT_NEXT, 9, 35, 5))
    assert [call["side"] for call in h.broker.submit_calls] == [OrderSide.SELL]
    assert strategy_open_lots(STRATEGY_ID, h.event_store) == {}
    assert len(h.flatten_alerts()) == 2


def test_rejected_flatten_is_never_resubmitted(harness):
    """A broker 5xx/504 is recorded REJECTED even when the order landed (audit V9)."""
    h = harness(days=(EDT_DAY, EDT_NEXT), lot_opened_at=et(EDT_DAY, 10, 0))
    h.broker.submit_error = OrderRejectedError("504 Gateway Time-out")

    for at in (et(EDT_DAY, 15, 55), et(EDT_DAY, 15, 55, 10), et(EDT_DAY, 15, 59, 50)):
        h.cycle(at)
    h.cycle(et(EDT_DAY, 16, 0, 30), market_open=False)
    for at in (et(EDT_NEXT, 9, 30, 5), et(EDT_NEXT, 9, 35, 5), et(EDT_NEXT, 12, 0)):
        h.cycle(at)

    assert len(h.broker.submit_calls) == 1, "one broker SELL, through the next open"
    alerts = h.unknown_alerts()
    assert [a.context_json["session_day"] for a in alerts] == [
        EDT_DAY.isoformat(),
        EDT_NEXT.isoformat(),
    ], "one alert per ET session while frozen"
    assert (alerts[0].severity, alerts[0].symbol, alerts[0].side) == ("error", "SPY", "sell")
    assert alerts[0].context_json["client_order_ids"] == [
        h.broker.submit_calls[0]["client_order_id"]
    ]
    assert "frozen: no evaluation and no flatten" in alerts[0].summary
    assert "Check the broker order by client_order_id" in alerts[0].summary
    assert "Restarting does not clear the freeze" in alerts[0].summary
    assert h.flatten_alerts() == []
    assert strategy_open_lots(STRATEGY_ID, h.event_store)["SPY"]["quantity"] == LOT_QTY


def test_flatten_raising_after_the_broker_call_is_never_resubmitted(harness):
    """A raise once the order left records an 'error' attempt: delivery is unknown."""
    h = harness(days=(EDT_DAY,), lot_opened_at=et(EDT_DAY, 10, 0))
    h.broker.submit_error = TimeoutError("read timed out after the broker accepted")

    h.cycle(et(EDT_DAY, 15, 55))
    assert len(h.broker.submit_calls) == 1
    assert _attempt_statuses(h.event_store) == ["error"]
    _age_submissions(h.event_store, timedelta(minutes=2))  # past the 60 s duplicate window
    for at in (et(EDT_DAY, 15, 57), et(EDT_DAY, 15, 59, 50)):
        h.cycle(at)

    assert len(h.broker.submit_calls) == 1, "one broker SELL"
    [alert] = h.unknown_alerts()
    assert alert.context_json["client_order_ids"] == [h.broker.submit_calls[0]["client_order_id"]]
    assert h.flatten_alerts() == []


def test_strategy_exit_recorded_rejected_freezes_the_strategy_and_the_flatten(harness):
    """(a) The strategy's own exit lands but is recorded REJECTED (V9): no second SELL."""
    h = harness(days=(EDT_DAY, EDT_NEXT), lot_opened_at=et(EDT_DAY, 10, 0))
    h.exit_signal = True
    h.broker.submit_error = OrderRejectedError("504 Gateway Time-out")

    h.cycle(et(EDT_DAY, 15, 40, 5))  # the strategy exits on the 15:35 bar
    assert h.sell_rules() == ["test.exit"]
    assert h.unknown_alerts() == []

    for at in (et(EDT_DAY, 15, 45, 5), et(EDT_DAY, 15, 55), et(EDT_DAY, 15, 59, 50)):
        h.cycle(at)
    [alert] = h.unknown_alerts()
    assert alert.context_json["client_order_ids"] == [h.broker.submit_calls[0]["client_order_id"]]

    h.cycle(et(EDT_DAY, 16, 0, 30), market_open=False)
    for at in (et(EDT_NEXT, 9, 30, 5), et(EDT_NEXT, 9, 35, 5)):
        h.cycle(at)

    assert len(h.broker.submit_calls) == 1, "one broker SELL through the next open"
    assert h.sell_rules() == ["test.exit"], "no flatten and no second strategy exit"
    assert h.events.count("evaluate") == 1, "frozen: nothing evaluates after the exit"
    assert len(h.unknown_alerts()) == 2, "re-alerted at the next session"


def test_strategy_exit_with_an_error_attempt_freezes_past_the_duplicate_window(harness):
    """(b) The strategy's exit raised after the broker call: an 'error' attempt."""
    h = harness(days=(EDT_DAY,), lot_opened_at=et(EDT_DAY, 10, 0))
    h.exit_signal = True
    h.broker.submit_error = TimeoutError("read timed out after the broker accepted")

    h.cycle(et(EDT_DAY, 15, 40, 5))
    assert _attempt_statuses(h.event_store) == ["error"]
    _age_submissions(h.event_store, timedelta(minutes=2))  # past the 60 s duplicate window
    for at in (et(EDT_DAY, 15, 45, 5), et(EDT_DAY, 15, 50, 5), et(EDT_DAY, 15, 55)):
        h.cycle(at)

    assert len(h.broker.submit_calls) == 1, "one broker SELL"
    assert h.sell_rules() == ["test.exit"]
    assert len(h.unknown_alerts()) == 1


def test_flatten_recorded_rejected_freezes_the_strategys_own_exit(harness):
    """(c) After a REJECTED-but-landed flatten, the strategy's exit signal sends nothing."""
    h = harness(days=(EDT_DAY, EDT_NEXT), lot_opened_at=et(EDT_DAY, 10, 0))
    h.broker.submit_error = OrderRejectedError("502 Bad Gateway")

    h.cycle(et(EDT_NEXT, 9, 30, 5))  # the overdue flatten lands, recorded REJECTED
    assert h.events == ["submit"], "frozen in the same cycle: no fetch, no evaluation"
    assert len(h.unknown_alerts()) == 1

    h.exit_signal = True
    for at in (et(EDT_NEXT, 9, 35, 5), et(EDT_NEXT, 9, 40, 5)):
        h.cycle(at)

    assert len(h.broker.submit_calls) == 1
    assert h.sell_rules() == ["paper.session_end_flatten"]
    assert "evaluate" not in h.events


def test_a_restarted_runner_stays_frozen(harness):
    """(d) The freeze is durable: a new runner over the same event store sends nothing."""
    h = harness(days=(EDT_DAY, EDT_NEXT), lot_opened_at=et(EDT_DAY, 10, 0))
    h.exit_signal = True
    h.broker.submit_error = OrderRejectedError("504 Gateway Time-out")
    h.cycle(et(EDT_DAY, 15, 40, 5))
    _age_submissions(h.event_store, timedelta(minutes=2))  # the restart comes later

    h.restart()
    h.broker.submit_error = None  # the broker is healthy again
    for at in (et(EDT_DAY, 15, 45, 5), et(EDT_DAY, 15, 55), et(EDT_NEXT, 9, 35, 5)):
        h.cycle(at)

    assert len(h.broker.submit_calls) == 1
    assert h.sell_rules() == ["test.exit"]
    assert [a.session_id for a in h.unknown_alerts()] == [h.runner.session_id] * 2


def test_a_frozen_strategy_does_not_sell_a_co_run_siblings_shares(harness):
    """(e) A sibling holds SPY too, so a second SELL would pass as exposure-reducing."""
    sibling = "meanrev.intraday.sibling.spy.v1"
    h = harness(days=(EDT_DAY,), lot_opened_at=et(EDT_DAY, 10, 0))
    _seed_lot(h.event_store, et(EDT_DAY, 10, 5), strategy_name=sibling)
    h.broker.positions = [_spy_position(2 * LOT_QTY)]
    h.exit_signal = True
    h.broker.submit_error = OrderRejectedError("504 Gateway Time-out")

    h.cycle(et(EDT_DAY, 15, 40, 5))  # lands: the broker now holds only the sibling's shares
    for at in (et(EDT_DAY, 15, 45, 5), et(EDT_DAY, 15, 55), et(EDT_DAY, 15, 59, 50)):
        h.cycle(at)

    assert len(h.broker.submit_calls) == 1
    assert h.sell_rules() == ["test.exit"]
    assert strategy_open_lots(sibling, h.event_store)["SPY"]["quantity"] == LOT_QTY


def test_a_blocked_flatten_retries_and_does_not_freeze(harness):
    """(f) A risk veto writes no attempt row: evaluation goes on and the flatten retries."""
    h = harness(days=(EDT_DAY, EDT_NEXT), lot_opened_at=et(EDT_DAY, 10, 0))
    h.kill_switch.activate("test: veto")

    h.cycle(et(EDT_NEXT, 9, 35, 5))
    assert h.events == ["submit", "fetch", "evaluate"], "a veto does not freeze evaluation"

    h.kill_switch.reset()
    h.cycle(et(EDT_NEXT, 9, 40, 5))  # one bar later

    assert [call["side"] for call in h.broker.submit_calls] == [OrderSide.SELL]
    assert strategy_open_lots(STRATEGY_ID, h.event_store) == {}
    assert h.unknown_alerts() == []


def test_a_prior_partial_submitted_sell_does_not_freeze(harness):
    """(h) A submitted SELL with its trade row is definitive: the rest still flattens."""
    h = harness(days=(EDT_DAY,), lot_opened_at=et(EDT_DAY, 10, 0))
    h.exit_signal, h.exit_qty = True, 4.0

    h.cycle(et(EDT_DAY, 15, 40, 5))  # partial exit, submitted with its trade row
    h.exit_signal = False
    _age_submissions(h.event_store, timedelta(minutes=2))  # past the 60 s duplicate window
    h.cycle(et(EDT_DAY, 15, 45, 5))
    assert h.events[-2:] == ["fetch", "evaluate"], "not frozen"
    h.cycle(et(EDT_DAY, 15, 55))

    assert [call["quantity"] for call in h.broker.submit_calls] == [4.0, LOT_QTY - 4.0]
    assert h.sell_rules() == ["test.exit", "paper.session_end_flatten"]
    assert strategy_open_lots(STRATEGY_ID, h.event_store) == {}
    assert h.unknown_alerts() == []


def test_the_freeze_survives_a_backward_clock_step(harness):
    """A SELL attempt stamped just before the lot opened (host clock stepped back) freezes."""
    h = harness(days=(EDT_DAY,), lot_opened_at=et(EDT_DAY, 10, 0))
    h.exit_signal = True
    h.broker.submit_error = OrderRejectedError("504 Gateway Time-out")
    h.cycle(et(EDT_DAY, 15, 40, 5))  # the strategy's exit lands, recorded REJECTED
    stepped_back = (et(EDT_DAY, 10, 0) - timedelta(minutes=3)).isoformat()
    with h.event_store._connect() as connection:
        connection.execute("UPDATE execution_attempts SET created_at = ?", (stepped_back,))
        connection.commit()

    h.cycle(et(EDT_DAY, 15, 55))

    assert len(h.broker.submit_calls) == 1, "no flatten of a lot whose SELL may have landed"
    assert len(h.unknown_alerts()) == 1
    assert h.unknown_alerts()[0].severity == "error"


def test_a_failing_freeze_check_halts_the_cycle_and_alerts_once_a_day(harness, monkeypatch):
    """The cycle fails closed (no flatten, no evaluation) and the operator is told."""
    h = harness(days=(EDT_DAY,), lot_opened_at=et(EDT_DAY, 10, 0))

    def broken(**kwargs):
        raise RuntimeError("no such table: execution_attempts")

    monkeypatch.setattr(h.event_store, "unresolved_sell_attempt_ids", broken)
    for at in (et(EDT_DAY, 15, 55), et(EDT_DAY, 15, 56)):
        h.cycle(at)

    assert h.broker.submit_calls == []
    assert "evaluate" not in h.events
    [alert] = h.event_store.list_operator_alerts(alert_type="session_delivery_check_failed")
    assert alert.severity == "error"


def test_flatten_raising_before_the_broker_call_is_retried(harness):
    """(g) No attempt row means no order left: retried like a veto, never frozen."""
    h = harness(days=(EDT_DAY,), lot_opened_at=et(EDT_DAY, 10, 0))
    real_submit = h.runner._execution_service.submit_paper
    failures = [RuntimeError("event store locked before the broker call")] * 2

    def flaky(intent, **kwargs):
        if failures:
            h.submits.append((intent, kwargs))
            raise failures.pop()
        return real_submit(intent, **kwargs)

    h.runner._execution_service.submit_paper = flaky

    h.cycle(et(EDT_DAY, 15, 55))
    assert _attempt_statuses(h.event_store) == []
    for at in (et(EDT_DAY, 15, 55, 10), et(EDT_DAY, 15, 55, 20)):
        h.cycle(at)

    assert [call["side"] for call in h.broker.submit_calls] == [OrderSide.SELL]
    assert strategy_open_lots(STRATEGY_ID, h.event_store) == {}
    [alert] = h.flatten_alerts()
    assert alert.context_json["reason"].startswith("submit_error")
    assert h.unknown_alerts() == []


def test_deadline_window_retries_a_vetoed_flatten_every_cycle(harness):
    """In [deadline, close) a transient veto can clear, so every ~10 s poll retries."""
    h = harness(days=(EDT_DAY,), lot_opened_at=et(EDT_DAY, 10, 0))
    h.kill_switch.activate("test: persistent veto")

    for k in range(30):
        h.cycle(et(EDT_DAY, 15, 55) + timedelta(seconds=10 * k))

    assert len(h.submits) == 30
    assert h.broker.submit_calls == []


@pytest.mark.parametrize("basis", ["overdue", "calendar_fail_closed"])
def test_overdue_and_fail_closed_retries_wait_one_bar(harness, basis):
    """Outside the deadline window a vetoed flatten retries at most once per bar."""
    if basis == "overdue":
        h = harness(days=(EDT_DAY, EDT_NEXT), lot_opened_at=et(EDT_DAY, 10, 0))
        start = et(EDT_NEXT, 9, 30, 5)
    else:
        h = harness(days=(EDT_DAY,), lot_opened_at=et(EDT_DAY, 10, 0))
        h.runner._session_policy = replace(h.runner._session_policy, calendar=_expired_calendar())
        start = et(EDT_DAY, 11, 0)
    h.kill_switch.activate("test: persistent veto")

    for k in range(61):  # ten minutes of ~10 s polls
        h.cycle(start + timedelta(seconds=10 * k))

    assert len(h.submits) == 3, "attempts at start, +5 min and +10 min only"
    assert {kwargs["reasoning"].triggering_values["basis"] for _, kwargs in h.submits} == {basis}
    assert h.broker.submit_calls == []


def test_next_close_read_failure_falls_back_to_the_table(harness):
    h = harness(
        days=(EDT_DAY,),
        lot_opened_at=et(EDT_DAY, 10, 0),
        next_close=BrokerConnectionError("next_close could not reach the broker"),
    )

    h.cycle(et(EDT_DAY, 15, 54, 59))
    assert h.submits == []
    assert h.events == ["fetch", "evaluate"]

    h.cycle(et(EDT_DAY, 15, 55))

    [(intent, kwargs)] = h.submits
    assert intent.side == OrderSide.SELL
    triggering = kwargs["reasoning"].triggering_values
    assert triggering["deadline_utc"] == et(EDT_DAY, 15, 55).isoformat()
    assert triggering["broker_next_close_utc"] is None
    assert h.broker.next_close_calls == 2


def test_premarket_bars_and_the_previous_session_bar_are_never_evaluated(harness):
    yesterday = date(2026, 7, 14)
    h = harness(days=(yesterday, EDT_DAY))

    h.cycle(et(EDT_DAY, 9, 20))  # even if the broker flag says open, the session has not
    assert h.events == []

    # Fresh start inside [open, open + bar): the newest completed regular-hours bar is
    # yesterday's 15:55 bar, which paper never evaluated (it completes after the deadline).
    fixture = pd.DatetimeIndex(h.provider._bars_by_symbol["SPY"].to_dataframe()["timestamp"])
    newest = fixture[h.runner._session_policy.visible(fixture, et(EDT_DAY, 9, 31))][-1]
    assert (session_day(newest), newest) == (yesterday, et(yesterday, 15, 55))
    h.cycle(et(EDT_DAY, 9, 31))
    assert h.events == ["fetch"], "a previous session's bar is never evaluated"

    h.cycle(et(EDT_DAY, 9, 35))
    assert h.events == ["fetch", "fetch", "evaluate"]
    [seen] = h.evaluated
    for symbol, starts in seen["starts"].items():
        eastern = pd.DatetimeIndex(starts).tz_convert(ET)
        minutes = eastern.hour * 60 + eastern.minute
        assert ((minutes >= 9 * 60 + 30) & (minutes <= 15 * 60 + 55)).all(), symbol
        assert starts[-1] == et(EDT_DAY, 9, 30), symbol
        assert session_day(starts[-1]) == EDT_DAY, symbol


def test_earlier_broker_next_close_moves_the_deadline_earlier(harness):
    h = harness(days=(EDT_DAY,), lot_opened_at=et(EDT_DAY, 10, 0), next_close=et(EDT_DAY, 14, 0))

    h.cycle(et(EDT_DAY, 13, 54, 59))
    assert h.submits == []
    assert h.events == ["fetch", "evaluate"]

    h.cycle(et(EDT_DAY, 13, 55))

    assert h.events == ["fetch", "evaluate", "submit"]
    triggering = h.submits[0][1]["reasoning"].triggering_values
    assert triggering["deadline_utc"] == et(EDT_DAY, 13, 55).isoformat()
    assert triggering["broker_next_close_utc"] == et(EDT_DAY, 14, 0).isoformat()
    assert triggering["table_close_utc"] == et(EDT_DAY, 16, 0).isoformat()
    assert h.broker.next_close_calls == 2


@pytest.mark.parametrize(
    ("day", "cause"),
    [
        # The committed table ends before today: CalendarCoverageError.
        pytest.param(EDT_DAY, "outside_calendar_coverage", id="coverage_error"),
        # Thanksgiving: the table says closed while the broker reports the market open.
        pytest.param(date(2026, 11, 26), "table_closed_while_market_open", id="table_closed"),
    ],
)
def test_no_trustworthy_deadline_fails_closed(harness, day, cause):
    h = harness(days=(day,), lot_opened_at=et(day, 10, 0))
    if cause == "outside_calendar_coverage":
        h.runner._session_policy = replace(h.runner._session_policy, calendar=_expired_calendar())

    for at in (et(day, 11, 0), et(day, 11, 5)):
        assert h.cycle(at) == []

    assert h.events == ["submit"], "no fetch or evaluation; every open lot is flattened"
    triggering = h.submits[0][1]["reasoning"].triggering_values
    assert (triggering["basis"], triggering["deadline_utc"]) == ("calendar_fail_closed", None)
    assert strategy_open_lots(STRATEGY_ID, h.event_store) == {}
    [alert] = h.event_store.list_operator_alerts(alert_type="session_calendar_fail_closed")
    assert alert.severity == "warning"
    assert alert.context_json["cause"].startswith(cause)


@pytest.mark.parametrize("lifecycle", ["multi_session", None], ids=["multi_session", "daily"])
def test_non_same_session_runners_have_no_session_deadline(harness, monkeypatch, lifecycle):
    """No ``next_close`` read and no session policy. Only a daily runner reads the XNYS table,
    to know which sessions have completed (ADR 0057 addendum 2026-12-28)."""

    def xnys(cls):
        raise AssertionError("a multi_session runner loaded the XNYS table")

    if lifecycle == "multi_session":
        monkeypatch.setattr(SessionCalendar, "xnys", classmethod(xnys))
    h = harness(days=(EDT_DAY,), lifecycle=lifecycle)

    h.cycle(et(EDT_DAY, 15, 57))
    h.cycle(et(EDT_DAY, 16, 30), market_open=False)

    assert h.broker.next_close_calls == 0
    assert h.runner._session_policy.calendar is None
    if lifecycle == "multi_session":
        # Unchanged multi_session behaviour: no deadline gate, extended-hours bars evaluated.
        assert h.events == ["fetch", "evaluate", "fetch", "evaluate"]
