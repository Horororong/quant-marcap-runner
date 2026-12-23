from __future__ import annotations

"""Regression tests for the deterministic Korean natural-language compiler."""

from datetime import date
from pathlib import Path
import json
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, (ROOT / "scripts").as_posix())

from strategy_dsl import StrategySpec  # noqa: E402
from strategy_dsl_aliases import ALIAS_RULES  # noqa: E402
from strategy_nl_compiler import compile_request, latest_krx_session  # noqa: E402

DATA_END = date(2026, 12, 18)


def ok(text: str) -> dict:
    result = compile_request(text, data_end=DATA_END)
    assert result["status"] == "ok", (text, result["gaps"])
    assert result["gaps"] == []
    spec = StrategySpec.from_dict(result["strategy"])
    assert spec.fingerprint() == result["strategy_fingerprint"]
    return result


def gap(text: str, status: str) -> dict:
    result = compile_request(text, data_end=DATA_END)
    assert result["status"] == status, (text, result)
    assert result["strategy"] is None and result["strategy_fingerprint"] is None
    assert result["gaps"]
    return result


def factors(result: dict) -> list[tuple[str, str, str]]:
    return [(f["source"], f["field"], f["direction"]) for f in result["strategy"]["factors"]]


def explicit_request_test() -> None:
    r = ok("코스닥에서 PBR 낮은 20종목, 2015년부터 2024년까지 4월과 10월에 리밸런싱, 코스피 대비")
    s = r["strategy"]
    assert s["universe"]["markets"] == ["KOSDAQ"]
    assert factors(r) == [("dart", "book_to_price", "high")]  # PBR low == B/P high
    assert s["portfolio"] == {"weighting": "equal", "number_of_positions": 20}
    assert s["rebalance"] == {"frequency": "months", "months": [4, 10], "trading_day": "last"}
    assert s["period"] == {"start": "2015-01-01", "end": "2024-12-31", "book_start": "2015-01-01",
                           "book_end": "2024-12-31", "as_of_date": "2024-12-31"}
    assert s["benchmark"] == {"source": "index", "symbol": "KOSPI"}
    assert s["cost_scenarios"] == {"base": {"commission_bps": 1.5, "sell_tax_bps": 15.0,
                                            "spread_bps": 3.0, "slippage_bps": 5.0}}
    assert s["execution"] == {"lag_sessions": 1, "price": "next_close"}
    # Defaults that were filled in are always disclosed.
    assert any("초기 자금" in a for a in r["assumptions"])
    assert any("거래비용" in a for a in r["assumptions"])
    assert not any("시장" in a for a in r["assumptions"])
    assert s["metadata"]["assumptions"] == r["assumptions"]

    r = ok("시가총액 하위 20% 안에서 12-1 모멘텀 높은 30개 종목을 매월 리밸런싱해서 2010~2020 백테스트")
    s = r["strategy"]
    assert s["universe"]["filters"] == [{"field": "Marcap", "op": "bottom_pct", "value": 20.0}]
    assert factors(r) == [("technical", "momentum_12_1", "high")]
    assert s["portfolio"]["number_of_positions"] == 30
    assert s["rebalance"]["months"] == list(range(1, 13))
    assert (s["period"]["start"], s["period"]["end"]) == ("2010-01-01", "2020-12-31")
    assert s["universe"]["markets"] == ["KOSPI", "KOSDAQ"]

    r = ok("시총 1000억 이상 종목 중 6-1 모멘텀 상위 15개 6개월마다")
    s = r["strategy"]
    assert s["universe"]["filters"] == [{"field": "Marcap", "op": "gte", "value": 1e11}]
    assert factors(r) == [("technical", "momentum_6_1", "high")]
    assert s["portfolio"]["number_of_positions"] == 15
    assert s["rebalance"]["months"] == [6, 12]

    r = ok("코스피 거래대금 50억원 초과, 시총 상위 10% 제외, 저PBR 25개 분기마다 2018년 3월부터 2019년 6월까지 초기 자금 5000만원")
    s = r["strategy"]
    assert s["universe"]["markets"] == ["KOSPI"]
    assert s["universe"]["filters"] == [
        {"field": "Marcap", "op": "exclude_top_pct", "value": 10.0},
        {"field": "Amount", "op": "gt", "value": 5e9},
    ]
    assert factors(r) == [("dart", "book_to_price", "high")]
    assert s["rebalance"] == {"frequency": "months", "months": [3, 6, 9, 12], "trading_day": "last",
                              "dart_period_policy": "latest_disclosed_quarter"}
    assert (s["period"]["start"], s["period"]["end"]) == ("2018-03-01", "2019-06-30")
    assert s["initial_capital"] == 50_000_000.0


def multi_factor_and_deciles_test() -> None:
    r = ok("분기 ROE 높고 PBR 낮은 20개 반기마다 최근 3년 거래비용 없이")
    assert factors(r) == [("dart", "quarterly_roe", "high"), ("dart", "book_to_price", "high")]
    s = r["strategy"]
    assert all(f["weight"] == 1.0 and f["transform"] == "identity" for f in s["factors"])
    assert s["rebalance"]["dart_period_policy"] == "latest_disclosed_quarter"
    assert s["cost_scenarios"] == {"gross": {}}
    assert (s["period"]["start"], s["period"]["end"]) == ("2023-12-19", "2026-12-18")

    r = ok("저PBR 소형주 10분위 2019년 1월부터 2020년 12월까지")
    s = r["strategy"]
    assert factors(r) == [("dart", "book_to_price", "high"), ("krx", "Marcap", "low")]
    assert s["portfolio"] == {"weighting": "equal", "selection": "deciles", "number_of_positions": None}
    assert s["rebalance"] == {"frequency": "months", "months": [4, 10], "trading_day": "last"}
    assert any("4·10월" in a for a in r["assumptions"])

    r = ok("대형주 30개 2020년")
    assert factors(r) == [("krx", "Marcap", "high")]
    assert r["strategy"]["rebalance"]["months"] == [3, 6, 9, 12]
    assert (r["strategy"]["period"]["start"], r["strategy"]["period"]["end"]) == ("2020-01-01", "2020-12-31")

    # Duplicate mentions of the same factor collapse; opposite directions are not guessed.
    assert factors(ok("PBR 낮은 저PBR 20개")) == [("dart", "book_to_price", "high")]
    gap("PBR 낮은 PBR 높은 20개", "needs_clarification")


def default_period_test() -> None:
    r = ok("PBR 낮은 20개")
    p = r["strategy"]["period"]
    assert (p["start"], p["end"], p["as_of_date"]) == ("2021-12-19", "2026-12-18", "2026-12-18")
    assert any("최근 5년" in a for a in r["assumptions"])
    r = ok("12-1 모멘텀 높은 20개 2024년부터 2030년까지")
    assert r["strategy"]["period"]["end"] == "2026-12-18"
    assert any("2030-12-31" in a for a in r["assumptions"])  # clamping is disclosed, never silent
    r = ok("12-1 모멘텀 높은 20개 2020년부터")
    assert (r["strategy"]["period"]["start"], r["strategy"]["period"]["end"]) == ("2020-01-01", "2026-12-18")
    gap("12-1 모멘텀 높은 20개 2020년까지", "needs_clarification")


def clarification_test() -> None:
    r = gap("코스피·코스닥에서 시가총액 하위 종목을 고르고 모멘텀과 가치지표를 합산해 상위 20개를 분기마다 리밸런싱해서 백테스트해줘.",
            "needs_clarification")
    phrases = {g["phrase"]: g for g in r["gaps"]}
    assert set(phrases) == {"모멘텀", "가치지표"}, r["gaps"]
    assert "12-1 모멘텀" in phrases["모멘텀"]["options"]
    assert "PBR" in phrases["가치지표"]["options"]
    for text in ("PER 낮은 종목", "높은 ROE 20개", "변동성 낮은 20개", "PBR 20개", "매년 PBR 낮은 20개"):
        gap(text, "needs_clarification")
    r = gap("코스피 종목 20개", "needs_clarification")
    assert "기준" in r["gaps"][-1]["reason"]
    r = gap("PBR 낮은 20개 외계인 지표", "needs_clarification")
    assert {g["phrase"] for g in r["gaps"]} == {"외계인"}
    gap("PBR 낮은 20개 10분위", "needs_clarification")


def capability_gap_test() -> None:
    for text, phrase in (
        ("PBR 낮은 30종목 매수하고 손절 10%", "손절"),
        ("PBR 낮은 20개 시가총액 가중", "시가총액 가중"),
        ("코스피200 종목 중 PBR 낮은 20개", "코스피200"),
        ("배당 높은 20개", "배당"),
        ("PBR 낮은 20개 매주 리밸런싱", "매주"),
        ("ETF 자산배분 백테스트", "ETF"),
        ("PBR 낮은 또는 ROE 높은 20개", "또는"),
        ("12-1 모멘텀 높은 20개 롱숏", "롱숏"),
    ):
        r = gap(text, "capability_gap")
        assert any(g["kind"] == "capability_gap" and g["phrase"] == phrase for g in r["gaps"]), (text, r["gaps"])
    # A benchmark index is fine even though index-constituent universes are not.
    assert ok("PBR 낮은 20개 코스피200 대비")["strategy"]["benchmark"]["symbol"] == "KOSPI200"


def alias_coverage_test() -> None:
    for rule in ALIAS_RULES:
        for term in rule.terms:
            text = f"{term} 20개" if rule.fixed_direction else f"{term} 낮은 20개"
            r = compile_request(text, data_end=DATA_END)
            assert r["status"] == "ok", (text, r["gaps"])
            got = r["strategy"]["factors"]
            assert [(f["source"], f["field"]) for f in got] == [(rule.source, rule.field)], (text, got)
            expected = rule.fixed_direction or ("high" if rule.direction_relation == "inverse" else "low")
            assert got[0]["direction"] == expected, (text, got)


def determinism_test() -> None:
    text = "코스닥 분기 EP 높은 20개 4월, 10월 2016~2020 코스닥 대비"
    a = compile_request(text, data_end=DATA_END)
    b = compile_request(text, data_end=DATA_END)
    assert a == b and a["status"] == "ok"
    assert a["strategy"]["strategy_id"].startswith("nl-")
    assert compile_request(text + " ", data_end=DATA_END)["strategy_fingerprint"] == a["strategy_fingerprint"]


def cli_test() -> None:
    script = ROOT / "scripts/strategy_nl_compiler.py"
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "nl.json"
        args = [sys.executable, script.as_posix(), "PBR 낮은 20개 2019~2020", "--data-end", "2026-12-18"]
        proc = subprocess.run(args + ["--write", out.as_posix()], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout)["written_to"] == out.as_posix()
        StrategySpec.from_dict(json.loads(out.read_text(encoding="utf-8")))
        again = subprocess.run(args + ["--write", out.as_posix()], capture_output=True, text=True)
        assert again.returncode != 0 and "refusing to overwrite" in again.stderr
        proc = subprocess.run([sys.executable, script.as_posix(), "PER 낮은 20개", "--data-end", "2026-12-18"],
                              capture_output=True, text=True)
        assert proc.returncode == 5 and json.loads(proc.stdout)["status"] == "needs_clarification"
        proc = subprocess.run([sys.executable, script.as_posix(), "PBR 낮은 20개 손절", "--data-end", "2026-12-18"],
                              capture_output=True, text=True)
        assert proc.returncode == 2 and json.loads(proc.stdout)["status"] == "capability_gap"


def data_end_test() -> None:
    files = sorted((ROOT / "data/krx_equities/yearly").glob("marcap-*.parquet"))
    if files:
        latest = latest_krx_session(ROOT)
        assert str(latest.year) in files[-1].name


def main() -> None:
    explicit_request_test()
    multi_factor_and_deciles_test()
    default_period_test()
    clarification_test()
    capability_gap_test()
    alias_coverage_test()
    determinism_test()
    cli_test()
    data_end_test()
    print("STRATEGY NL COMPILER TEST: PASS")


if __name__ == "__main__":
    main()
