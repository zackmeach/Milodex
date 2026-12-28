"""The Bench's Promote to Paper button agrees with what a submit would decide.

The agreement cases build a real event store and config, read the Bench row, then run
the real promotion with the run id that row would submit. Runs are walk-forward: the
Bench reads no gate metrics from a whole-period run, so only the lifecycle-exempt
strategy is offered on one.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from milodex.core.event_store import BacktestRunEvent, EventStore, PromotionEvent
from milodex.gui.read_models import build_bench_snapshot
from milodex.promotion.orchestrator import (
    PromoteBlocked,
    PromoteRequest,
    PromoteSuccess,
    prepare_and_record_promotion,
)

_SID = "meanrev.daily.rsi2pullback.v1"
_PROMOTE = "Promote to Paper"
_RERUN = "Initiate Backtest"
_REPO_CONFIGS = Path(__file__).resolve().parents[3] / "configs"


def _unquoted(path: Path) -> str:
    return path.read_text("utf-8").replace('"', "")


def _config(
    configs: Path,
    *,
    stage: str = "backtest",
    min_trades: str = "30",
    strategy_id: str = _SID,
) -> Path:
    family, template, variant, _ = strategy_id.split(".")
    configs.mkdir(exist_ok=True)
    path = configs / f"{family}.yaml"
    path.write_text(
        f"""
strategy:
  id: {strategy_id}
  family: {family}
  template: {template}
  variant: {variant}
  version: 1
  description: RSI-2 Pullback
  enabled: true
  universe: [SPY]
  parameters: {{rsi_period: 2}}
  tempo: {{bar_size: 1D, min_hold_days: 1, max_hold_days: 5}}
  risk:
    max_position_pct: 0.1
    max_positions: 1
    daily_loss_cap_pct: 0.03
    stop_loss_pct: 0.05
  stage: "{stage}"
  backtest:
    commission_per_trade: 0
    min_trades_required: {min_trades}
  disable_conditions_additional: []
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return path


def _run(
    store: EventStore,
    run_id: str,
    sharpe: float | None,
    dd: float | None,
    trades: int | None,
    *,
    strategy_id: str = _SID,
) -> None:
    store.append_backtest_run(
        BacktestRunEvent(
            run_id=run_id,
            strategy_id=strategy_id,
            config_path="configs/meanrev.yaml",
            config_hash="a" * 64,
            start_date=datetime(2020, 1, 1, tzinfo=UTC),
            end_date=datetime(2024, 12, 31, tzinfo=UTC),
            started_at=datetime(2026, 5, 20, tzinfo=UTC),
            status="completed",
            slippage_pct=0.0005,
            commission_per_trade=0.0,
            metadata={
                "walk_forward": True,
                "oos_aggregate": {
                    "sharpe": sharpe,
                    "max_drawdown_pct": dd,
                    "trade_count": trades,
                },
            },
        )
    )


def _ledger(store: EventStore, from_stage: str, to_stage: str, kind: str, **metrics: Any) -> None:
    store.append_promotion(
        PromotionEvent(
            strategy_id=_SID,
            from_stage=from_stage,
            to_stage=to_stage,
            promotion_type=kind,
            approved_by="operator",
            recorded_at=datetime(2026, 5, 21, tzinfo=UTC),
            **metrics,
        )
    )


def _row(tmp_path: Path) -> dict[str, Any]:
    snapshot = build_bench_snapshot(tmp_path / "m.db", tmp_path / "configs")
    (row,) = [row for section in snapshot["sections"] for row in section["strategies"]]
    return row


def _labels(row: dict[str, Any]) -> list[str]:
    return [action["label"] for action in row["actions"]]


def _submit(store: EventStore, config: Path, row: dict[str, Any]) -> Any:
    return prepare_and_record_promotion(
        PromoteRequest(
            strategy_id=_SID,
            config_path=config,
            to_stage="paper",
            recommendation="ready",
            known_risks=["regime change"],
            approved_by="operator",
            run_id=row["evidenceRunId"],
        ),
        store,
    )


@pytest.mark.parametrize("min_trades", ["30", "50", "0", "null"])
@pytest.mark.parametrize(
    ("sharpe", "dd", "trades"),
    [
        (0.6, 10.0, 100),  # clears both gates
        (0.19, 13.43, 930),  # clears paper only (nr7_inside's recorded figures)
        (0.01, 24.99, 30),  # just inside every paper limit
        (0.0, 10.0, 100),  # Sharpe on the limit
        (0.3, 25.0, 100),  # drawdown on the limit
        (0.6, 10.0, 29),
        (0.6, 10.0, 40),
        (-0.12, 4.89, 404),
        (None, None, None),
    ],
)
def test_promote_is_offered_exactly_when_the_submit_would_succeed(
    tmp_path: Path, sharpe: float | None, dd: float | None, trades: int | None, min_trades: str
) -> None:
    config = _config(tmp_path / "configs", min_trades=min_trades)
    store = EventStore(tmp_path / "m.db")
    _run(store, "run-1", sharpe, dd, trades)
    row = _row(tmp_path)

    result = _submit(store, config, row)

    assert isinstance(result, PromoteSuccess | PromoteBlocked)
    assert (_PROMOTE in _labels(row)) == isinstance(result, PromoteSuccess)


def test_paper_eligible_row_is_not_shown_as_blocked(tmp_path: Path) -> None:
    _config(tmp_path / "configs")
    _run(EventStore(tmp_path / "m.db"), "run-1", 0.19, 13.43, 930)

    row = _row(tmp_path)

    assert row["gateFailures"] == []
    assert row["evidencePacket"]["gate"]["tier"] == "paper"
    assert row["archetype"] == "research"
    assert row["statusWord"] == "Paper gate passes"
    assert row["statusTail"] == "but not capital (Sharpe)."


@pytest.mark.parametrize(
    ("sharpe", "rerun_offered"),
    [(0.19, True), (0.6, False)],
    ids=["short of capital gate", "clears capital gate"],
)
def test_rerun_stays_available_until_the_capital_gate_is_cleared(
    tmp_path: Path, sharpe: float, rerun_offered: bool
) -> None:
    _config(tmp_path / "configs")
    _run(EventStore(tmp_path / "m.db"), "run-1", sharpe, 10.0, 100)

    labels = _labels(_row(tmp_path))

    assert _PROMOTE in labels
    assert (_RERUN in labels) == rerun_offered


def test_paper_row_rerun_follows_its_latest_run_not_its_promotion(tmp_path: Path) -> None:
    _config(tmp_path / "configs", stage="paper")
    store = EventStore(tmp_path / "m.db")
    _run(store, "old", 0.7, 9.0, 100)
    _ledger(
        store,
        "backtest",
        "paper",
        "statistical",
        backtest_run_id="old",
        sharpe_ratio=0.7,
        max_drawdown_pct=9.0,
        trade_count=100,
    )
    _run(store, "new", 0.19, 10.0, 100)

    row = _row(tmp_path)

    assert row["stage"] == "paper"
    assert row["evidenceRunId"] == "old"
    assert row["evidencePacket"]["gate"]["tier"] == "capital"
    assert _RERUN in _labels(row)


def test_demoted_strategy_shows_and_submits_its_newest_run(tmp_path: Path) -> None:
    config = _config(tmp_path / "configs")
    store = EventStore(tmp_path / "m.db")
    _run(store, "old", 0.7, 9.0, 100)
    _ledger(
        store,
        "backtest",
        "paper",
        "statistical",
        backtest_run_id="old",
        sharpe_ratio=0.7,
        max_drawdown_pct=9.0,
        trade_count=100,
    )
    _ledger(store, "paper", "backtest", "demotion")
    _run(store, "new", 0.3, 12.0, 80)

    row = _row(tmp_path)

    assert (row["evidenceRunId"], row["sharpe"], row["tradeCount"]) == ("new", 0.3, 80)
    assert row["metaEvidenceLabel"] == "backtest"
    assert _PROMOTE in _labels(row)
    assert isinstance(_submit(store, config, row), PromoteSuccess)
    latest = store.get_latest_promotion_for_strategy(_SID)
    assert (latest.backtest_run_id, latest.sharpe_ratio) == ("new", 0.3)


def test_config_already_claiming_paper_gets_no_promote_button(tmp_path: Path) -> None:
    config = _config(tmp_path / "configs", stage="paper")
    store = EventStore(tmp_path / "m.db")
    _run(store, "run-1", 0.6, 10.0, 100)

    row = _row(tmp_path)

    assert row["stage"] == "backtest"
    assert _PROMOTE not in _labels(row)
    assert row["statusWord"] == "Promotion unrecorded"
    assert row["statusTail"] == "but config already says paper."
    assert isinstance(_submit(store, config, row), PromoteBlocked)


def test_lifecycle_proof_strategy_is_offered_without_passing_metrics(tmp_path: Path) -> None:
    """The policy-listed regime strategy is exempt from the statistical gate."""
    strategy_id = "regime.daily.sma200_rotation.spy_shy.v1"
    configs = tmp_path / "configs"
    configs.mkdir()
    (source,) = [p for p in _REPO_CONFIGS.glob("*.yaml") if f"id: {strategy_id}" in _unquoted(p)]
    text = re.sub(r'(?m)^(\s*stage:\s*)"?\w+"?', r'\g<1>"backtest"', source.read_text("utf-8"))
    (configs / source.name).write_text(text, encoding="utf-8")
    store = EventStore(tmp_path / "m.db")
    _run(store, "run-1", -0.5, 30.0, 5, strategy_id=strategy_id)

    row = _row(tmp_path)

    assert row["strategyId"] == strategy_id
    assert row["gateFailures"] == []
    assert _PROMOTE in _labels(row)
    assert row["statusWord"] == "Gate-exempt"


def test_regime_family_alone_is_not_exempt(tmp_path: Path) -> None:
    """The exemption is by policy-listed id, as it is on submit."""
    strategy_id = "regime.daily.other.v1"
    _config(tmp_path / "configs", strategy_id=strategy_id)
    _run(EventStore(tmp_path / "m.db"), "run-1", -0.5, 10.0, 100, strategy_id=strategy_id)

    row = _row(tmp_path)

    assert row["gateFailures"] == ["S"]
    assert _PROMOTE not in _labels(row)


@pytest.mark.parametrize("stage", ["paper", "micro_live", "live"])
def test_promoted_row_is_still_judged_on_the_capital_gate(tmp_path: Path, stage: str) -> None:
    _config(tmp_path / "configs", stage=stage)
    store = EventStore(tmp_path / "m.db")
    _run(store, "run-1", 0.3, 18.0, 60)
    _ledger(
        store,
        "backtest",
        stage,
        "statistical",
        backtest_run_id="run-1",
        sharpe_ratio=0.3,
        max_drawdown_pct=18.0,
        trade_count=60,
    )

    row = _row(tmp_path)

    assert row["stage"] == stage
    assert row["gateFailures"] == ["S", "D"]
    assert row["evidencePacket"]["gate"]["tier"] == "capital"
    assert row["statusWord"] == "Sharpe, Max-dd gate failing"


def test_shelved_strategy_shows_its_newest_run_on_the_paper_gate(tmp_path: Path) -> None:
    _config(tmp_path / "configs", stage="idle")
    store = EventStore(tmp_path / "m.db")
    _run(store, "old", 0.7, 9.0, 100)
    _ledger(
        store,
        "backtest",
        "paper",
        "statistical",
        backtest_run_id="old",
        sharpe_ratio=0.7,
        max_drawdown_pct=9.0,
        trade_count=100,
    )
    _ledger(store, "paper", "idle", "demotion")
    _run(store, "new", 0.16, 16.44, 769)

    row = _row(tmp_path)

    assert (row["stage"], row["evidenceRunId"], row["sharpe"]) == ("idle", "new", 0.16)
    assert row["gateFailures"] == []
    assert row["statusTail"] == "but not capital (Sharpe, Max-dd)."
    assert _PROMOTE not in _labels(row)


@pytest.mark.parametrize("min_trades", ["thirty", "[30]", ".nan", ".inf"])
def test_unreadable_trade_floor_fails_only_its_own_row(tmp_path: Path, min_trades: str) -> None:
    other = "breakout.daily.fine.v1"
    _config(tmp_path / "configs", min_trades=min_trades)
    _config(tmp_path / "configs", strategy_id=other)
    store = EventStore(tmp_path / "m.db")
    for strategy_id in (_SID, other):
        _run(store, f"run-{strategy_id}", 0.6, 10.0, 100, strategy_id=strategy_id)

    snapshot = build_bench_snapshot(tmp_path / "m.db", tmp_path / "configs")
    rows = {r["strategyId"]: r for s in snapshot["sections"] for r in s["strategies"]}

    assert rows[_SID]["gateFailures"] == ["N"]
    assert _PROMOTE not in _labels(rows[_SID])
    assert _PROMOTE in _labels(rows[other])


def test_capital_verdict_uses_the_configs_own_trade_floor(tmp_path: Path) -> None:
    """A floor-0 config with 20 trades is not short on trades, but may still re-run."""
    _config(tmp_path / "configs", min_trades="0")
    _run(EventStore(tmp_path / "m.db"), "run-1", 0.6, 10.0, 20)

    row = _row(tmp_path)

    assert (row["statusWord"], row["statusTail"]) == ("Gates pass", "paper and capital.")
    assert _RERUN in _labels(row)
