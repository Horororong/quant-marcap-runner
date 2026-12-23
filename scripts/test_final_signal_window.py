from __future__ import annotations

"""Final rebalance signals that cannot execute inside the window are skipped, never extended."""

from pathlib import Path
import json
import sys

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, (ROOT / "scripts").as_posix())

from strategy_dsl import StrategySpec  # noqa: E402
from strategy_dsl_runner import (  # noqa: E402
    drop_unexecutable_final_signals,
    signal_dates_from_panel,
    signal_schedule_from_panel,
)


def spec(months: list[int], start: str, end: str, lag: int = 1) -> StrategySpec:
    raw = json.loads((ROOT / "config/strategies/kr_equity_rank_demo.json").read_text(encoding="utf-8"))
    raw["rebalance"]["months"] = months
    raw["execution"]["lag_sessions"] = lag
    raw["period"] = {"start": start, "end": end, "book_start": start, "book_end": end, "as_of_date": end}
    return StrategySpec.from_dict(raw)


def panel(start: str, end: str) -> pd.DataFrame:
    return pd.DataFrame({"Date": pd.bdate_range(start, end), "Code": "000001"})


def iso(values) -> list[str]:
    return [pd.Timestamp(x).date().isoformat() for x in values]


def schedule_test() -> None:
    p = panel("2020-01-01", "2021-03-31")
    # Unaffected: the final selected month ends before the window does.
    s = spec([4, 10], "2020-01-01", "2020-12-31")
    assert tuple(map(iso, signal_schedule_from_panel(p, s))) == (["2020-04-30", "2020-10-30"], [])
    # A month-end signal on the final session would execute after period.end.
    s = spec([6, 12], "2020-01-01", "2020-12-31")
    assert tuple(map(iso, signal_schedule_from_panel(p, s))) == (["2020-06-30"], ["2020-12-31"])
    # Audits still list every selected-month signal (unchanged semantics).
    assert iso(signal_dates_from_panel(p, s)) == ["2020-06-30", "2020-12-31"]
    # A month cut short by period.end never invents its true month-end signal.
    s = spec(list(range(1, 13)), "2020-01-01", "2020-12-18")
    run, skipped = signal_schedule_from_panel(p, s)
    assert len(run) == 11 and iso(run)[-1] == "2020-11-30" and iso(skipped) == ["2020-12-18"]
    # Longer lags need more sessions inside the window.
    assert tuple(map(iso, signal_schedule_from_panel(p, spec([11], "2020-01-01", "2020-12-02", lag=2)))) == (["2020-11-30"], [])
    assert tuple(map(iso, signal_schedule_from_panel(p, spec([11], "2020-01-01", "2020-12-01", lag=2)))) == ([], ["2020-11-30"])


def execution_trim_test() -> None:
    idx = pd.bdate_range("2020-12-01", "2020-12-31")
    targets = pd.DataFrame({"000001": [1.0, 0.5, 1.0]}, index=pd.DatetimeIndex(["2020-12-01", "2020-12-30", "2020-12-31"]))
    kept, skipped = drop_unexecutable_final_signals(targets, idx, 1)
    assert iso(kept.index) == ["2020-12-01", "2020-12-30"] and iso(skipped) == ["2020-12-31"]
    assert kept.equals(targets.iloc[:2])  # kept rows are untouched
    kept, skipped = drop_unexecutable_final_signals(targets, idx, 2)
    assert iso(kept.index) == ["2020-12-01"] and iso(skipped) == ["2020-12-30", "2020-12-31"]
    kept, skipped = drop_unexecutable_final_signals(targets.iloc[:1], idx, 1)
    assert skipped == [] and kept.equals(targets.iloc[:1])
    try:
        drop_unexecutable_final_signals(targets.iloc[2:], idx, 1)
    except RuntimeError as exc:
        assert "no executable rebalance signal" in str(exc) and "2020-12-31" in str(exc)
    else:
        raise AssertionError("a window without any executable signal must fail explicitly")


def main() -> None:
    schedule_test()
    execution_trim_test()
    print("FINAL SIGNAL WINDOW TEST: PASS")


if __name__ == "__main__":
    main()
