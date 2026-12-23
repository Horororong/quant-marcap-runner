from __future__ import annotations

"""DART filing lookup for queued corporate actions: cap, rate limit, staging only."""

from datetime import datetime, timezone
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, (ROOT / "scripts").as_posix())

import collect_corporate_action_filings as c  # noqa: E402

KEY = "test-key-should-never-be-stored"
NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)


def queue() -> pd.DataFrame:
    return pd.DataFrame([
        {"Code": "005930", "Date": "2018-05-04", "hint": "split_like", "implied_ratio": "50.0", "registered": "False", "corp_code": "00126380"},
        {"Code": "086520", "Date": "2024-04-25", "hint": "split_like", "implied_ratio": "5.0", "registered": "True", "corp_code": "00536541"},
        {"Code": "091990", "Date": "2020-12-29", "hint": "near_one", "implied_ratio": "1.0197", "registered": "False", "corp_code": "00554024"},
        {"Code": "222220", "Date": "2021-06-01", "hint": "consolidation_like", "implied_ratio": "0.1", "registered": "False", "corp_code": ""},
        {"Code": "333330", "Date": "2022-01-03", "hint": "unmatched_ratio", "implied_ratio": "1.0494", "registered": "False", "corp_code": "00000003"},
        {"Code": "444440", "Date": "2023-03-02", "hint": "split_like", "implied_ratio": "10.0", "registered": "False", "corp_code": "00000004"},
    ])


class FakeDart:
    def __init__(self, pages=None, fail_on=None):
        self.calls = []
        self.pages = pages or {}
        self.fail_on = fail_on

    def __call__(self, url, params):
        assert url == c.LIST_URL and params["crtfc_key"] == KEY and params["page_count"] == 100
        self.calls.append(dict(params))
        corp, page = params["corp_code"], params["page_no"]
        if self.fail_on == corp:
            raise ConnectionError(f"https://x?crtfc_key={KEY}")
        if corp == "00000099":
            return {"status": "020", "message": "limit"}
        data = self.pages.get(corp)
        if data is None:
            return {"status": "013", "message": "no data"}
        return {"status": "000", "total_page": len(data), "list": data[page - 1]}


FILINGS = {
    "00126380": [[{"rcept_no": "20180131800001", "rcept_dt": "20180131", "report_nm": "주식분할결정"},
                  {"rcept_no": "20180131800002", "rcept_dt": "20180131", "report_nm": "현금ㆍ현물배당결정"}]],
    "00554024": [[{"rcept_no": "20201201000001", "rcept_dt": "20201201", "report_nm": "주요사항보고서(무상증자결정)"}],
                 [{"rcept_no": "20201202000001", "rcept_dt": "20201202", "report_nm": "[기재정정]주식배당결정"}]],
    "00000003": [[{"rcept_no": "20211101000001", "rcept_dt": "20211101", "report_nm": "주요사항보고서(유상증자결정)"}]],
}


def title_tests() -> None:
    assert c.classify_title("주요사항보고서(무상증자결정)") == "bonus_issue"
    assert c.classify_title("[기재정정]주식분할결정") == "stock_split"
    assert c.classify_title("주식병합결정") == "stock_consolidation"
    assert c.classify_title("주요사항보고서(감자결정)") == "capital_reduction"
    assert c.classify_title("주식배당결정") == "stock_dividend"
    assert c.classify_title("주요사항보고서(유무상증자결정)") == "rights_and_bonus_issue"
    assert c.classify_title("주요사항보고서(유상증자결정)") == "rights_offering"
    assert c.classify_title("주요사항보고서(회사합병결정)") == "merger"
    assert c.classify_title("분기보고서 (2020.09)") is None


def collect_tests() -> None:
    fake = FakeDart(FILINGS)
    merged, summary = c.collect(queue(), c.load_evidence(Path("/nonexistent")), KEY, fake, max_requests=200, now=NOW)
    by = merged.set_index("Code")
    # Registered rows are skipped; missing corp_code costs no request.
    assert "086520" not in by.index and by.loc["222220", "status"] == "no_corp_code"
    assert by.loc["005930", "status"] == "found" and by.loc["005930", "matched_types"] == "stock_split"
    filings = json.loads(by.loc["005930", "filings_json"])
    assert filings[0]["url"] == "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20180131800001"
    assert by.loc["091990", "matched_types"] == "bonus_issue;stock_dividend" and by.loc["091990", "requests"] == "2"
    assert by.loc["333330", "matched_types"] == "rights_offering"
    assert by.loc["444440", "status"] == "no_matching_filing"
    assert summary["requests_used"] == len(fake.calls) == 5 and summary["stop_reason"] == "queue_exhausted"
    assert summary["pending_after"] == 0
    # Search window: 180 days up to the candidate session.
    first = next(x for x in fake.calls if x["corp_code"] == "00126380")
    assert first["bgn_de"] == "20171105" and first["end_de"] == "20180504"
    # The key never reaches the staging file.
    assert KEY not in merged.to_csv(index=False)
    # Order: clean split-like first, most recent first.
    assert [x["corp_code"] for x in fake.calls][:2] == ["00000004", "00126380"]

    # Daily cap: stop exactly at the limit and resume next run without repeating work.
    fake = FakeDart(FILINGS)
    part, s1 = c.collect(queue(), c.load_evidence(Path("/nonexistent")), KEY, fake, max_requests=2, now=NOW)
    assert s1["requests_used"] == 2 and s1["stop_reason"] == "daily_request_cap" and len(fake.calls) == 2
    fake2 = FakeDart(FILINGS)
    full, s2 = c.collect(queue(), part, KEY, fake2, max_requests=200, now=NOW)
    assert s2["pending_after"] == 0 and len(fake.calls) + len(fake2.calls) == 5
    assert set(full["Code"]) == {"005930", "091990", "222220", "333330", "444440"}

    # Multi-page lookup that would cross the cap is recorded as partial and retried later.
    fake = FakeDart(FILINGS)
    q = queue()[queue()["Code"] == "091990"]
    part, s = c.collect(q, c.load_evidence(Path("/nonexistent")), KEY, fake, max_requests=1, now=NOW)
    assert part.iloc[0]["status"] == "partial_page_limit" and s["stop_reason"] == "daily_request_cap"

    # Rate limit and transport errors stop the run and keep earlier progress.
    q = queue()
    q.loc[q["Code"] == "005930", "corp_code"] = "00000099"
    merged, s = c.collect(q, c.load_evidence(Path("/nonexistent")), KEY, FakeDart(FILINGS), max_requests=200, now=NOW)
    assert s["stop_reason"] == "dart_rate_limited" and "005930" not in set(merged["Code"])
    merged, s = c.collect(queue(), c.load_evidence(Path("/nonexistent")), KEY, FakeDart(FILINGS, fail_on="00126380"),
                          max_requests=200, now=NOW)
    assert s["stop_reason"] == "transport_error:ConnectionError" and KEY not in json.dumps(s)
    assert "005930" not in set(merged["Code"]) and "444440" in set(merged["Code"])
    try:
        c.collect(queue(), c.load_evidence(Path("/nonexistent")), KEY, FakeDart(), max_requests=0)
    except ValueError:
        pass
    else:
        raise AssertionError("cap must be positive")


def cli_test() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        queue().to_csv(tmp / "q.csv", index=False)
        env = {k: v for k, v in os.environ.items() if k != "DART_API_KEY"}
        registry_before = (ROOT / "config/kr_corporate_actions.csv").read_bytes()
        proc = subprocess.run([sys.executable, (ROOT / "scripts/collect_corporate_action_filings.py").as_posix(),
                               "--queue", (tmp / "q.csv").as_posix(), "--evidence", (tmp / "e.csv").as_posix()],
                              capture_output=True, text=True, env=env)
        assert proc.returncode == 3 and not (tmp / "e.csv").exists()
        assert (ROOT / "config/kr_corporate_actions.csv").read_bytes() == registry_before


def main() -> None:
    title_tests()
    collect_tests()
    cli_test()
    print("CORPORATE ACTION FILING LOOKUP TEST: PASS")


if __name__ == "__main__":
    main()
