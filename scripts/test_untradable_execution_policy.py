from __future__ import annotations

"""Opt-in execution-day untradable policy: hold the untradable weight, rescale the rest."""

from pathlib import Path
import json
import sys

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, (ROOT / "scripts").as_posix())

from strategy_dsl import StrategySpec, build_strategy_json_schema  # noqa: E402
from strategy_dsl_runner import engine_inputs, load_project_engine  # noqa: E402

engine = load_project_engine(ROOT)
DATES = pd.bdate_range("2024-01-01", periods=8)
PX = pd.DataFrame({
    "A": [100, 101, 102, 103, 104, 105, 106, 107],
    "B": [50, 55, 60, 60, 60, 66, 66, 66],
    "C": [20, 20, 21, 22, 23, 24, 25, 26],
}, index=DATES, dtype=float)


def mask(untradable: dict[str, list[int]]) -> pd.DataFrame:
    m = pd.DataFrame(True, index=DATES, columns=PX.columns)
    for code, rows in untradable.items():
        m.iloc[rows, m.columns.get_loc(code)] = False
    return m


def run(targets: pd.DataFrame, m: pd.DataFrame, policy: str, cost=None) -> dict:
    return engine.simulate_target_weight_portfolio(
        PX, targets, cost_assumptions=cost,
        execution_assumptions=engine.ExecutionAssumptions(untradable_policy=policy),
        tradable_mask=m, initial_capital=1.0,
    )


def helper_test() -> None:
    target = pd.Series({"A": 0.5, "B": 0.0, "C": 0.5})
    current = pd.Series({"A": 0.4, "B": 0.2, "C": 0.0})
    tradable = pd.Series({"A": True, "B": False, "C": True})
    adjusted, held = engine.hold_untradable_and_rescale(target, current, tradable, 1e-10)
    assert np.allclose(adjusted.to_numpy(), [0.4, 0.2, 0.4]) and list(held.index) == ["B"]
    # Untradable new buy: its share moves to the tradable targets.
    adjusted, held = engine.hold_untradable_and_rescale(pd.Series({"A": 0.5, "B": 0.5, "C": 0.0}),
                                                        pd.Series(0.0, index=list("ABC")), tradable, 1e-10)
    assert np.allclose(adjusted.to_numpy(), [1.0, 0.0, 0.0]) and held.empty
    # Nothing tradable to buy: the remaining weight stays cash.
    adjusted, _ = engine.hold_untradable_and_rescale(pd.Series({"A": 0.0, "B": 1.0, "C": 0.0}),
                                                     pd.Series({"A": 0.0, "B": 0.3, "C": 0.0}), tradable, 1e-10)
    assert np.allclose(adjusted.to_numpy(), [0.0, 0.3, 0.0])
    try:
        engine.ExecutionAssumptions(untradable_policy="skip")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown policy must be rejected")


def engine_test() -> None:
    # Signal day 0 buys A,B; signal day 3 switches B -> C; B cannot trade on day 4.
    targets = pd.DataFrame({"A": [0.5, 0.5], "B": [0.5, 0.0], "C": [0.0, 0.5]}, index=[DATES[0], DATES[3]])
    m = mask({"B": [4]})
    try:
        run(targets, m, "fail")
    except RuntimeError as exc:
        assert "거래불가" in str(exc)
    else:
        raise AssertionError("default policy must still stop")

    out = run(targets, m, "hold_and_rescale")
    w = out["weights"]
    # Day 4 (execution): before trading, B drifted; it is kept, A and C share the rest equally.
    held_b = out["untradable_holds"].set_index("Code").loc["B", "held_gross_weight"]
    assert 0.5 < held_b < 0.6  # B rose from 50 to 60 while A rose less
    assert np.isclose(w.loc[DATES[4], "B"], held_b)
    assert np.isclose(w.loc[DATES[4], "A"], (1 - held_b) / 2) and np.isclose(w.loc[DATES[4], "C"], (1 - held_b) / 2)
    assert np.isclose(w.loc[DATES[4]].drop("Cash").sum(), 1.0)
    holds = out["untradable_holds"]
    assert list(holds["Code"]) == ["B"] and holds.loc[0, "requested_weight"] == 0.0
    assert holds.loc[0, "Date"] == DATES[4] and holds.loc[0, "policy"] == "hold_and_rescale"
    # Turnover counts only A and C trades (B untouched).
    t = out["trades"].loc[DATES[4]]
    before = w.loc[DATES[3]].drop("Cash")
    drift = before * (PX.loc[DATES[4]] / PX.loc[DATES[3]])
    drift = drift / drift.sum()
    after = w.loc[DATES[4]].drop("Cash")
    assert np.isclose(t["buy_turnover"] + t["sell_turnover"], float((after - drift).abs().sum()))
    assert np.isclose(after["B"], drift["B"])
    # The held B keeps earning its price return on day 5 (+10%).
    assert out["daily_nav"].loc[DATES[5], "Gross"] > out["daily_nav"].loc[DATES[4], "Gross"]

    # Untradable new buy on the first execution: its weight goes to the tradable target.
    first = pd.DataFrame({"A": [0.5], "B": [0.5], "C": [0.0]}, index=[DATES[0]])
    out = run(first, mask({"B": [1]}), "hold_and_rescale")
    assert np.isclose(out["weights"].loc[DATES[1], "A"], 1.0) and out["weights"].loc[DATES[1], "B"] == 0.0

    # Costs: gross and net books are held separately; Gross is identical across cost scenarios.
    cost = engine.TradingCostAssumptions(commission_bps=10, sell_tax_bps=20)
    zero = run(targets, m, "hold_and_rescale")
    costly = run(targets, m, "hold_and_rescale", cost)
    assert np.allclose(zero["daily_nav"]["Gross"], costly["daily_nav"]["Gross"])
    assert costly["daily_nav"]["Net"].iloc[-1] < costly["daily_nav"]["Gross"].iloc[-1]
    h = costly["untradable_holds"].iloc[0]
    assert np.isclose(h["held_gross_weight"], h["held_net_weight"], atol=1e-3)

    # No untradable target change: identical result to the default policy.
    clean = mask({})
    a, b = run(targets, clean, "fail"), run(targets, clean, "hold_and_rescale")
    assert a["daily_nav"].equals(b["daily_nav"]) and b["untradable_holds"].empty
    # An untradable asset whose weight does not change is not an event.
    still = pd.DataFrame({"A": [0.5, 0.5], "B": [0.5, 0.5], "C": [0.0, 0.0]}, index=[DATES[0], DATES[3]])
    m2 = mask({"C": [4]})
    assert run(still, m2, "hold_and_rescale")["untradable_holds"].empty


def dsl_test() -> None:
    raw = json.loads((ROOT / "config/strategies/kr_equity_rank_demo.json").read_text(encoding="utf-8"))
    base = StrategySpec.from_dict(raw)
    assert base.execution.untradable_on_execution == "fail"
    assert "untradable_on_execution" not in base.to_dict()["execution"]
    explicit_default = json.loads(json.dumps(raw))
    explicit_default["execution"]["untradable_on_execution"] = "fail"
    assert StrategySpec.from_dict(explicit_default).fingerprint() == base.fingerprint()
    opted = json.loads(json.dumps(raw))
    opted["execution"]["untradable_on_execution"] = "hold_and_rescale"
    spec = StrategySpec.from_dict(opted)
    assert spec.fingerprint() != base.fingerprint()
    assert spec.to_dict()["execution"]["untradable_on_execution"] == "hold_and_rescale"
    assert StrategySpec.from_dict(spec.to_dict()).fingerprint() == spec.fingerprint()
    _, _, execution = engine_inputs(spec, engine)
    assert execution.untradable_policy == "hold_and_rescale"
    assert engine_inputs(base, engine)[2].untradable_policy == "fail"
    bad = json.loads(json.dumps(raw))
    bad["execution"]["untradable_on_execution"] = "skip"
    try:
        StrategySpec.from_dict(bad)
    except ValueError:
        pass
    else:
        raise AssertionError("unknown policy must be rejected by the DSL")
    schema = build_strategy_json_schema()["properties"]["execution"]["properties"]["untradable_on_execution"]
    assert schema == {"enum": ["fail", "hold_and_rescale"], "default": "fail"}


def main() -> None:
    helper_test()
    engine_test()
    dsl_test()
    print("UNTRADABLE EXECUTION POLICY TEST: PASS")


if __name__ == "__main__":
    main()
