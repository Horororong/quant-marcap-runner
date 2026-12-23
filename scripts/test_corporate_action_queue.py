from __future__ import annotations

"""Corporate-action review queue: ratio hints only, never events."""

from pathlib import Path
import json
import subprocess
import sys
import tempfile

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, (ROOT / "scripts").as_posix())

from corporate_action_queue import build_queue, classify, nearest_simple_ratio, summarize  # noqa: E402


def candidate(code: str, date: str, prev: float, close: float, ex: float, kind: str = "close_reference_return_difference") -> dict:
    return {"kind": kind, "Code": code, "Date": date, "previous_date": "2024-01-01", "missing_sessions": None,
            "previous_close": prev, "close": close, "close_return": close / prev - 1, "exchange_return": ex,
            "difference_bps": 0.0}


def ratio_tests() -> None:
    assert nearest_simple_ratio(49.9977)[0] == 50.0
    assert nearest_simple_ratio(0.2)[0] == 0.2 and nearest_simple_ratio(0.2)[1] < 1e-6
    assert nearest_simple_ratio(1.50002)[0] == 1.5
    s, e = nearest_simple_ratio(1.0494)
    assert e > 5  # 1.0494 is not a clean ratio
    assert nearest_simple_ratio(float("nan"))[1] == float("inf")
    assert classify(10.0, 10.0, 0.0) == "split_like"
    assert classify(0.1, 0.1, 0.0) == "consolidation_like"
    assert classify(1.5, 1.5, 0.0) == "bonus_like"
    assert classify(1.01, 1.0, 100.0) == "near_one"
    assert classify(1.0494, 1.05, 5.7) == "unmatched_ratio"
    assert classify(-1.0, float("nan"), float("inf")) == "unmatched_ratio"


def queue_tests() -> None:
    rows = pd.DataFrame([
        # Samsung-like 50:1 split: prev 2,650,000 -> close 53,000, exchange return 0%.
        candidate("005930", "2018-05-04", 2_650_000, 53_000, 0.0),
        candidate("005935", "2018-05-04", 2_000_000, 40_000, 0.0),
        # 1:1 bonus issue on the ex-rights day, exchange return +3%.
        candidate("123450", "2020-03-02", 10_000, 5_150, 0.03),
        # 10:1 consolidation.
        candidate("222220", "2021-06-01", 100, 1_000, 0.0),
        # Rights-offering style residual.
        candidate("333330", "2022-01-03", 10_000, 9_000, -0.0563),
        candidate("444440", "2022-01-04", 10_000, 9_900, 0.0),
        candidate("555550", "2024-04-25", 500_000, 100_000, 0.0),
        # 0.5 new share per share bonus issue: ratio 1.5.
        candidate("666660", "2020-05-04", 9_000, 6_000, 0.0),
        candidate("999990", "2023-01-02", 1, 1, 0.0, kind="right_censored_observation_end"),
    ])
    corp = pd.DataFrame({"corp_code": ["00126380", "00000001", "00000002"], "corp_name": ["삼성전자", "가", "나"],
                         "stock_code": ["005930", "123450", "555550"]})
    registry = pd.DataFrame({"event_date": ["2024-04-25"], "predecessor_code": ["555550"]})
    q = build_queue(rows, corp, registry)
    assert len(q) == 8 and "999990" not in set(q["Code"])  # only return-difference rows
    by = q.set_index("Code")
    assert by.loc["005930", "hint"] == "split_like" and by.loc["005930", "nearest_simple_ratio"] == 50.0
    assert by.loc["005935", "corp_code"] == "00126380" and by.loc["005935", "corp_code_source"] == "common_share"
    assert by.loc["005930", "corp_code_source"] == "stock_code"
    # A 1:1 bonus issue looks like a 2:1 split; the filing, not the hint, decides the event type.
    assert by.loc["123450", "hint"] == "split_like"
    assert by.loc["666660", "hint"] == "bonus_like" and by.loc["666660", "nearest_simple_ratio"] == 1.5
    assert abs(by.loc["123450", "implied_ratio"] - 10_000 * 1.03 / 5_150) < 1e-12
    assert by.loc["222220", "hint"] == "consolidation_like" and pd.isna(by.loc["222220", "corp_code"])
    assert by.loc["333330", "hint"] == "unmatched_ratio"
    assert by.loc["444440", "hint"] == "near_one"
    assert bool(by.loc["555550", "registered"]) and not bool(by.loc["005930", "registered"])
    # Deterministic priority: clean ratios first, near-one last.
    assert list(q["hint"])[0] == "split_like" and list(q["hint"])[-1] == "near_one"
    pd.testing.assert_frame_equal(q, build_queue(rows.sample(frac=1, random_state=1), corp, registry))
    # Inputs are never modified.
    assert list(rows.columns) == ["kind", "Code", "Date", "previous_date", "missing_sessions", "previous_close",
                                  "close", "close_return", "exchange_return", "difference_bps"]
    s = summarize(q)
    assert s["rows"] == 8 and s["registered"] == 1 and s["without_corp_code"] == 4
    assert "never events" in s["policy"]
    empty = build_queue(rows[rows["kind"] != "close_reference_return_difference"], corp, registry)
    assert empty.empty and list(empty.columns)[:2] == ["Code", "Date"]


def cli_test() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        pd.DataFrame([candidate("005930", "2018-05-04", 2_650_000, 53_000, 0.0)]).to_csv(tmp / "c.csv", index=False)
        registry_before = (ROOT / "config/kr_corporate_actions.csv").read_bytes()
        proc = subprocess.run([sys.executable, (ROOT / "scripts/corporate_action_queue.py").as_posix(),
                               "--candidates", (tmp / "c.csv").as_posix(), "--output-dir", (tmp / "out").as_posix()],
                              capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert json.loads((tmp / "out/corporate_action_queue.json").read_text(encoding="utf-8"))["by_hint"] == {"split_like": 1}
        q = pd.read_csv(tmp / "out/corporate_action_queue.csv", dtype=str, encoding="utf-8-sig")
        assert q.loc[0, "Code"] == "005930"
        assert (ROOT / "config/kr_corporate_actions.csv").read_bytes() == registry_before


def main() -> None:
    ratio_tests()
    queue_tests()
    cli_test()
    print("CORPORATE ACTION QUEUE TEST: PASS")


if __name__ == "__main__":
    main()
