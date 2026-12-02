"""Keep official DART bulk snapshots private before any point-in-time review."""
import csv
from collections import Counter
from datetime import date
import hashlib
from http.cookiejar import CookieJar
import io
import json
import os
import re
import time
from urllib import error, parse, request
import zipfile

import bounded_official_github as gh
from bounded_official_evidence import Stop, raw, sha
from dart_ofs_2021_daily import PrivateStore, require
from financial_bulk_source import (
    BulkMaintenance, CATALOGUE, CATALOGUE_LIST, OfficialRedirect, catalogue_page,
)
from financial_archive_stage import iso_date, stock


ROOT = "financial-bulk-archive-v1/"
SOURCE = "https://opendart.fss.or.kr/cmm/downloadFnlttZip.do"
MAX_ZIP = 32 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024
MAX_BACKUP_KB = 950_000
PILOT = ("2015", "FY", "PL")
BRANCH = "refs/heads/ops/dart-financial-bulk-pilot"
PIT = False


def official_entries(catalogue):
    for name, params in sorted(catalogue.period_scripts):
        if name != "download_ext002" or len(params) != 4:
            continue
        year, period, kind, filename = params
        if (re.fullmatch(r"20[0-9]{2}", year) and period in ("FY", "Q1", "Q2", "Q3", "H1")
                and kind in ("BS", "PL", "CF", "CE")
                and re.fullmatch(year + r"_[1-4]Q_" + kind + r"_[0-9]{14}[.]zip", filename)):
            yield (year, period, kind), filename


class StopDownloadRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        endpoint = parse.urlsplit(newurl)
        if endpoint.scheme == "https" and endpoint.netloc == "opendart.fss.or.kr" and endpoint.path == "/notice.jsp":
            raise BulkMaintenance("OFFICIAL_BULK_MAINTENANCE")
        raise Stop("OFFICIAL_ZIP_REDIRECT_NOT_ADMITTED")


def download(filename, jar):
    url = SOURCE + "?" + parse.urlencode({"fl_nm": filename})
    req = request.Request(url, headers={
        "User-Agent": "quant-marcap-runner/financial-archive",
        "Accept": "application/zip, application/octet-stream",
        "Referer": CATALOGUE,
    })
    with request.build_opener(StopDownloadRedirect(), request.HTTPCookieProcessor(jar)).open(req, timeout=90) as res:
        length = res.headers.get("Content-Length")
        require(length is None or length.isdecimal() and int(length) <= MAX_ZIP, "OFFICIAL_ZIP_SIZE_LIMIT")
        payload = res.read(MAX_ZIP + 1)
        if not payload.startswith(b"PK"):
            media = res.headers.get_content_type()
            text = payload[:128000].decode(res.headers.get_content_charset() or "utf-8", errors="replace").lower()
            signals = {
                "MAINTENANCE": ("서비스 일시 중지", "시스템 점검"),
                "AUTH_REQUIRED": ("로그인이 필요한", "로그인 후", "로그인 해", "login required"),
                "ACCESS_RESTRICTED": ("잘못된 접근", "접근이 제한", "접근할 수 없", "access denied", "forbidden"),
                "FILE_UNAVAILABLE": ("파일이 존재하지", "파일을 찾을 수 없", "file not found"),
                "SERVER_ERROR": ("요청을 처리하는 중", "오류가 발생", "internal server error"),
            }
            label = next((tag for tag, clues in signals.items() if any(clue in text for clue in clues)), "UNCLASSIFIED")
            print(json.dumps({"official_file_http_status": res.status, "format": media if media in {"text/html", "text/plain", "application/json", "application/zip", "application/octet-stream"} else "OTHER",
                              "response_class": label, "bytes": len(payload)}, sort_keys=True), flush=True)
    require(len(payload) <= MAX_ZIP and payload.startswith(b"PK"), "OFFICIAL_RESPONSE_NOT_ZIP")
    return payload


def validate_zip(payload):
    with zipfile.ZipFile(io.BytesIO(payload)) as z:
        entries = z.infolist()
        require(0 < len(entries) <= 40 and sum(o.file_size for o in entries) <= MAX_EXPANDED, "BULK_ARCHIVE_SIZE")
        require(all(not o.is_dir() and o.filename.lower().endswith(".txt") for o in entries), "BULK_ARCHIVE_TYPES")
        require(z.testzip() is None, "BULK_ARCHIVE_CRC")
        return len(entries)


def text_stream(archive, member):
    # Check just the column header for encoding. Stream rows without loading an expanded file.
    with archive.open(member) as f:
        header = f.readline(8192)
    for codec in ("utf-8-sig", "cp949"):
        try:
            header.decode(codec)
        except UnicodeDecodeError:
            continue
        return io.TextIOWrapper(archive.open(member), encoding=codec, newline="")
    raise ValueError("BULK_TEXT_ENCODING")


def normalize_market(value):
    labels = {
        "유가증권시장": "KOSPI", "유가증권": "KOSPI", "코스피": "KOSPI",
        "코스닥시장": "KOSDAQ", "코스닥": "KOSDAQ",
        "코넥스시장": "KONEX", "코넥스": "KONEX",
    }
    return labels.get(value, "OTHER_OR_UNKNOWN")


def scope_for(label):
    if "연결" in label:
        return "CFS"
    if "별도" in label or "개별" in label:
        return "OFS"
    return "UNKNOWN"


def inspect(payload):
    rows, groups = Counter(), Counter()
    columns_seen = set()
    with zipfile.ZipFile(io.BytesIO(payload)) as z:
        for member in z.infolist():
            with text_stream(z, member) as stream:
                r = csv.DictReader(stream, delimiter="\t")
                columns = {key.strip(): key for key in r.fieldnames or ()}
                columns_seen.update(columns)
                if not {"종목코드", "재무제표종류", "시장구분", "결산기준일", "항목명"} <= columns.keys():
                    raise ValueError("BULK_TEXT_COLUMNS")
                items = set()
                for entry in r:
                    val = lambda c: (entry.get(columns.get(c)) or "").strip()
                    market = normalize_market(val("시장구분"))
                    scope = scope_for(val("재무제표종류"))
                    row_id = (market, scope, stock(val("종목코드")), iso_date(val("결산기준일")))
                    rows[market, scope] += 1
                    if row_id[2] and row_id[3]:
                        items.add(row_id)
                for market, scope, _, _ in items:
                    groups[market, scope] += 1
    return {"rows_by_market_and_scope": [[*k, n] for k,n in sorted(rows.items())],
            "member_stock_scope_date_groups": [[*k, n] for k,n in sorted(groups.items())],
            "source_has_receipt_column": "접수번호" in columns_seen,
            "source_has_currency_column": "통화" in columns_seen}


def main():
    began = time.monotonic()
    metrics = {"bulk_http_started": 0, "dart_keyed_http": 0, "bulk_package_saved": 0, "pit_eligible": PIT}
    try:
        require(os.getenv("GITHUB_REPOSITORY") == gh.PUBLIC and os.getenv("GITHUB_REF") == BRANCH
                and os.getenv("GITHUB_RUN_ATTEMPT") == "1", "PILOT_SCOPE")
        private = gh.API(os.getenv("B_PRIVATE_BACKUP_TOKEN"), began + 450)
        store = PrivateStore(private)
        store.path = gh.PREFIX + ROOT + "ledger.json"
        ledger = store.load(sha(raw({"format": 1, "source": SOURCE})))
        previous = next((r for r in ledger["tasks"].values() if r["cohort"] == list(PILOT)), None)
        if previous:
            metrics["status"] = "PILOT_ALREADY_PRESERVED"
            return 0
        require(store.repository["size"] + MAX_ZIP // 1024 <= MAX_BACKUP_KB, "BACKUP_GIT_SIZE_LIMIT")
        jar = CookieJar()
        redirect = OfficialRedirect()
        opener = request.build_opener(redirect, request.HTTPCookieProcessor(jar))
        metrics["bulk_http_started"] += 1
        catalogue_page(CATALOGUE, opener)
        metrics["bulk_http_started"] += 1
        catalogue = catalogue_page(CATALOGUE_LIST, opener)
        options = [filename for cohort, filename in official_entries(catalogue) if cohort == PILOT]
        require(len(options) == 1, "PILOT_OFFICIAL_PACKAGE_UNCONFIRMED")
        filename = options[0]
        metrics["bulk_http_started"] += 1
        body = download(filename, jar)
        count = validate_zip(body)
        digest = hashlib.sha256(body).hexdigest()
        path = gh.PREFIX + ROOT + "packages/" + digest + ".zip"
        try:
            existing, _ = gh.content(private, gh.PRIVATE, path, gh.BRANCH)
        except gh.Missing:
            store.put(path, body)
        else:
            require(sha(existing) == digest, "BULK_PREV_READBACK")
        metrics["bulk_package_saved"] = 1
        state = {"file": filename, "cohort": list(PILOT), "sha256":digest, "size":len(body),
                 "members":count, "pit_eligible":False}
        try:
            state.update(inspect(body), status="PRESERVED_SNAPSHOT")
        except (ValueError, UnicodeError, csv.Error):
            state["status"] = "PRESERVED_SCHEMA_REVIEW"
        ledger["tasks"][filename] = state
        store.save(ledger)
        metrics.update(state)
        return 0
    except BulkMaintenance:
        metrics["status"] = "OFFICIAL_BULK_MAINTENANCE"
        return 2
    except Stop as exc:
        reason = str(exc)
        metrics["status"] = reason if re.fullmatch("[A-Z][A-Z0-9_]{1,110}", reason) else "PILOT_BLOCKED"
        return 2
    except (OSError, ValueError, zipfile.BadZipFile, KeyError) as exc:
        metrics["status"] = ("OFFICIAL_HTTP_" + str(exc.code) if isinstance(exc, error.HTTPError)
                             else "PILOT_FAILED_" + type(exc).__name__)
        return 2
    finally:
        metrics["elapsed_seconds"] = round(time.monotonic() - began, 3)
        print(json.dumps(metrics, sort_keys=True), flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
