from __future__ import annotations

"""Stage 2: look up DART disclosure titles that may explain queued corporate actions.

For each row of ``corporate_action_queue.csv`` that is not yet registered and
not yet looked up, one OpenDART disclosure-search call (``list.json``) lists the
issuer's filings in the 180 days up to the candidate session. Titles are matched
against a fixed keyword table (bonus issue, split, consolidation, capital
reduction, stock dividend, rights offering, merger ...). Only the receipt
number, receipt date, title and matched type are kept, in
``data/corporate_actions/dart_filing_evidence.csv``.

This is evidence staging only. It never writes ``config/kr_corporate_actions.csv``,
never infers a ratio, and never changes prices or NAV. A hard daily cap on API
calls (default 200) is enforced, and a DART rate-limit answer stops the run.
The API key is read from the environment and never written anywhere.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
import argparse
import json
import os
import re
import sys
import time

import pandas as pd

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
EVIDENCE_FILE = ROOT / "data/corporate_actions/dart_filing_evidence.csv"
LIST_URL = "https://opendart.fss.or.kr/api/list.json"
VIEWER_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"
COLLECTOR_VERSION = "1"
DEFAULT_MAX_REQUESTS = 200
LOOKBACK_DAYS = 180
PAGE_COUNT = 100

EVIDENCE_COLUMNS = [
    "Code", "Date", "corp_code", "hint", "implied_ratio", "status", "matched_types",
    "filings_json", "search_start", "search_end", "requests", "checked_at", "collector_version",
]

# Order matters: the first matching rule labels a title. Types other than the
# first five are recorded so that a reviewer can see why a candidate is not a
# simple share-count event; they are never promoted automatically.
TITLE_RULES: tuple[tuple[str, str], ...] = (
    (r"유무상\s*증자\s*결정", "rights_and_bonus_issue"),
    (r"무상증자\s*결정", "bonus_issue"),
    (r"주식\s*배당\s*결정", "stock_dividend"),
    (r"(?:주식|액면)\s*분할\s*결정|액면분할", "stock_split"),
    (r"(?:주식|액면)\s*병합\s*결정|액면병합", "stock_consolidation"),
    (r"감자\s*결정", "capital_reduction"),
    (r"유상\s*증자\s*결정", "rights_offering"),
    (r"분할\s*합병|합병\s*결정|회사\s*합병", "merger"),
    (r"주식\s*(?:포괄적\s*)?교환|주식\s*이전", "share_exchange"),
    (r"회사\s*분할\s*결정|물적\s*분할|인적\s*분할", "company_split"),
)
SHARE_COUNT_TYPES = {"bonus_issue", "stock_dividend", "stock_split", "stock_consolidation", "capital_reduction"}


class RateLimited(RuntimeError):
    pass


@dataclass
class LookupResult:
    status: str
    filings: list[dict[str, str]]
    requests: int


def classify_title(title: str) -> str | None:
    t = re.sub(r"\s+", " ", str(title))
    for pattern, kind in TITLE_RULES:
        if re.search(pattern, t):
            return kind
    return None


def lookup_filings(corp_code: str, start: date, end: date, api_key: str,
                   get: Callable[..., Any], max_pages: int, sleep: float = 0.0) -> LookupResult:
    """Call list.json page by page (each page is one request) and keep matching titles."""
    filings: list[dict[str, str]] = []
    requests = 0
    page = 1
    while page <= max_pages:
        params = {"crtfc_key": api_key, "corp_code": corp_code, "bgn_de": start.strftime("%Y%m%d"),
                  "end_de": end.strftime("%Y%m%d"), "page_no": page, "page_count": PAGE_COUNT}
        payload = get(LIST_URL, params)
        requests += 1
        status = str(payload.get("status", ""))
        if status == "020":
            raise RateLimited(str(payload.get("message", "rate limited")))
        if status == "013":
            break
        if status != "000":
            return LookupResult(f"api_error_{status or 'unknown'}", filings, requests)
        for item in payload.get("list", []) or []:
            kind = classify_title(item.get("report_nm", ""))
            if kind:
                filings.append({"rcept_no": str(item.get("rcept_no", "")), "rcept_dt": str(item.get("rcept_dt", "")),
                                "report_nm": str(item.get("report_nm", "")).strip(), "type": kind,
                                "url": VIEWER_URL.format(rcept_no=item.get("rcept_no", ""))})
        total_pages = int(payload.get("total_page", 1) or 1)
        if page >= total_pages:
            break
        page += 1
        if sleep:
            time.sleep(sleep)
    else:
        return LookupResult("partial_page_limit", filings, requests)
    return LookupResult("found" if filings else "no_matching_filing", filings, requests)


def load_evidence(path: Path) -> pd.DataFrame:
    if path.exists():
        return pd.read_csv(path, dtype=str, encoding="utf-8-sig").reindex(columns=EVIDENCE_COLUMNS)
    return pd.DataFrame(columns=EVIDENCE_COLUMNS)


def pending_rows(queue: pd.DataFrame, evidence: pd.DataFrame) -> pd.DataFrame:
    q = queue.copy()
    q["Code"] = q["Code"].astype(str).str.zfill(6)
    q["Date"] = q["Date"].astype(str).str[:10]
    done = set(zip(evidence["Code"].astype(str), evidence["Date"].astype(str)))
    registered = q["registered"].astype(str).str.lower().isin({"true", "1"})
    q = q[~registered & ~pd.Series([k in done for k in zip(q["Code"], q["Date"])], index=q.index)]
    order = {"split_like": 0, "consolidation_like": 1, "bonus_like": 2, "near_one": 3, "unmatched_ratio": 4}
    q = q.assign(_o=q["hint"].map(order).fillna(9))
    # Clean ratios first, most recent sessions first within a hint.
    return q.sort_values(["_o", "Date", "Code"], ascending=[True, False, True], kind="mergesort").drop(columns="_o")


def collect(queue: pd.DataFrame, evidence: pd.DataFrame, api_key: str, get: Callable[..., Any],
            max_requests: int, now: datetime | None = None, sleep: float = 0.0) -> tuple[pd.DataFrame, dict]:
    if max_requests < 1:
        raise ValueError("max_requests must be >= 1")
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    used = 0
    new_rows: list[dict[str, Any]] = []
    stop_reason = "queue_exhausted"
    for row in pending_rows(queue, evidence).itertuples(index=False):
        corp = row.corp_code if isinstance(row.corp_code, str) and re.fullmatch(r"\d{8}", row.corp_code or "") else None
        event = pd.Timestamp(row.Date).date()
        start, end = event - timedelta(days=LOOKBACK_DAYS), event
        base = {"Code": row.Code, "Date": row.Date, "corp_code": corp or "", "hint": row.hint,
                "implied_ratio": row.implied_ratio, "search_start": start.isoformat(), "search_end": end.isoformat(),
                "checked_at": stamp, "collector_version": COLLECTOR_VERSION}
        if corp is None:
            new_rows.append({**base, "status": "no_corp_code", "matched_types": "", "filings_json": "[]", "requests": "0"})
            continue
        if used >= max_requests:
            stop_reason = "daily_request_cap"
            break
        try:
            result = lookup_filings(corp, start, end, api_key, get, max_pages=max_requests - used, sleep=sleep)
        except RateLimited:
            used += 1
            stop_reason = "dart_rate_limited"
            break
        except Exception as exc:  # transport/HTTP/JSON failure: keep progress, retry this row next run
            used += 1
            # Never print the exception text: request URLs can contain the API key.
            stop_reason = f"transport_error:{type(exc).__name__}"
            break
        used += result.requests
        types = sorted({f["type"] for f in result.filings})
        new_rows.append({**base, "status": result.status, "matched_types": ";".join(types),
                         "filings_json": json.dumps(result.filings, ensure_ascii=False, sort_keys=True),
                         "requests": str(result.requests)})
        if result.status == "partial_page_limit":
            stop_reason = "daily_request_cap"
            break
    added = pd.DataFrame(new_rows, columns=EVIDENCE_COLUMNS).astype(str)
    merged = pd.concat([evidence, added], ignore_index=True) if len(evidence) else added
    merged = merged.drop_duplicates(["Code", "Date"], keep="last").sort_values(["Date", "Code"], kind="mergesort")
    summary = {
        "collector_version": COLLECTOR_VERSION,
        "requests_used": used,
        "max_requests": max_requests,
        "stop_reason": stop_reason,
        "rows_added": len(new_rows),
        "status_counts": added["status"].value_counts().sort_index().to_dict() if len(added) else {},
        "pending_after": int(len(pending_rows(queue, merged))),
        "policy": "evidence staging only; registry, prices and NAV unchanged; API key never stored",
    }
    return merged.reset_index(drop=True), summary


def http_get(url: str, params: dict) -> dict:
    import requests

    resp = requests.get(url, params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Look up DART filings for queued corporate-action candidates")
    ap.add_argument("--queue", type=Path, required=True, help="corporate_action_queue.csv")
    ap.add_argument("--evidence", type=Path, default=EVIDENCE_FILE)
    ap.add_argument("--max-requests", type=int, default=int(os.environ.get("DART_CA_MAX_REQUESTS", DEFAULT_MAX_REQUESTS)))
    ap.add_argument("--summary", type=Path)
    ap.add_argument("--sleep", type=float, default=0.2, help="seconds between paged requests")
    args = ap.parse_args(list(argv) if argv is not None else None)
    api_key = os.environ.get("DART_API_KEY", "").strip()
    if not api_key:
        print("DART_API_KEY is not set; nothing collected.", file=sys.stderr)
        return 3
    queue = pd.read_csv(args.queue, dtype=str, encoding="utf-8-sig")
    evidence = load_evidence(args.evidence)

    def get(url: str, params: dict) -> dict:
        try:
            return http_get(url, params)
        finally:
            if args.sleep:
                time.sleep(args.sleep)

    merged, summary = collect(queue, evidence, api_key, get, args.max_requests)
    args.evidence.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.evidence.with_suffix(".tmp")
    merged.to_csv(tmp, index=False, encoding="utf-8-sig")
    tmp.replace(args.evidence)
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.summary:
        args.summary.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
