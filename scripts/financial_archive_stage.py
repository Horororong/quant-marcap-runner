"""Resume a private, evidence-only index of retained DART files and statements."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
from datetime import date
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import zipfile

from legacy_native_financials import NativeTables, cell_text, compact, dates

REPORT = {"11011": "FY", "11012": "H1", "11013": "Q1", "11014": "Q3"}
MARKET = {"Y": "KOSPI", "K": "KOSDAQ", "N": "KONEX"}
BIT = {"BS": 1, "IS": 2, "CIS": 2, "CF": 4, "SCE": 8}
TITLE = re.compile(r"(?:연결|별도|개별)?(?:포괄손익계산서|손익계산서|대차대조표|재무상태표|현금흐름표|자본변동표)")
RECEIPT = re.compile(r"[0-9]{14}")
# Version is part of the checkpoint. Parser changes can be reprocessed from the same bytes.
PARSER = "archive-stage-1"
SCHEMA = """
CREATE TABLE IF NOT EXISTS inputs (
 version TEXT, kind TEXT, digest TEXT, path TEXT, status TEXT, row_count INTEGER, rejected INTEGER,
 PRIMARY KEY(version, kind, digest));
CREATE TABLE IF NOT EXISTS reports (
 version TEXT, kind TEXT, digest TEXT, receipt TEXT, issuer TEXT, ticker TEXT,
 market TEXT, fiscal_year TEXT, period TEXT, scope TEXT, filing_date TEXT,
 period_end TEXT, statement_mask INTEGER, row_count INTEGER,
 FOREIGN KEY(version,kind,digest) REFERENCES inputs(version,kind,digest));
CREATE INDEX IF NOT EXISTS reports_receipt ON reports(receipt, scope);
CREATE TABLE IF NOT EXISTS native_tables (
 version TEXT, digest TEXT, receipt TEXT, member TEXT, scope_hint TEXT, statement TEXT,
 source_character INTEGER, header TEXT, candidate_content BLOB);
"""


def receipt_date(value):
    if not RECEIPT.fullmatch(value):
        return ""
    try:
        return date(int(value[:4]), int(value[4:6]), int(value[6:8])).isoformat()
    except ValueError:
        return ""


def stock(value):
    value = value.strip().strip("[]'").removesuffix(".0")
    return value.zfill(6) if re.fullmatch("[0-9A-Z]{1,6}", value) else ""


def iso_date(text):
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        try:
            return receipt_date(text + "0" * 6) if re.fullmatch("[0-9]{8}", text) else ""
        except TypeError:
            return ""


def filing_index(root):
    old = root / "data/financials/legacy_2000_2014"
    listings, filings = defaultdict(list), {}
    with gzip.open(old / "krx_name_intervals.csv.gz", "rt", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            if row["market"] in MARKET.values():
                listings[stock(row["stock_code"])].append((row["first_date"], row["last_date"], row["market"]))
    with gzip.open(old / "legacy_filings.csv.gz", "rt", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            receipt, market = r["rcept_no"], MARKET.get(r["corp_cls"], "")
            if receipt_date(receipt) != r["rcept_dt"] or not market or r["period"] not in REPORT.values():
                continue
            value = (r["corp_code"], stock(r["stock_code"]), market, r["fiscal_year"],
                     r["period"], r["rcept_dt"], r["period_end"])
            if receipt not in filings:
                filings[receipt] = value
            elif filings[receipt] != value:
                filings[receipt] = None
    return listings, filings


def historic_market(listings, ticker, filed):
    candidates = {market for first, last, market in listings.get(ticker, ()) if first <= filed <= last}
    return next(iter(candidates)) if len(candidates) == 1 else ""


def modern_rows(path, listings):
    sets, bad = {}, 0
    with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as f:
        rows = csv.reader(f)
        cols = next(rows)
        find = lambda *keys: next((cols.index(key) for key in keys if key in cols), len(cols))
        indices = [find(*ks) for ks in [
            ("rcept_no",), ("corp_code", "_corp_code"), ("_stock_code", "stock_code"), ("bsns_year",),
            ("reprt_code", "_reprt_code"), ("_fs_div_requested", "fs_div"), ("_filing_date", "filing_date"),
            ("_period_end", "period_end"), ("sj_div",),
        ]]
        if any(indices[i] == len(cols) for i in (0, 1, 2, 3, 4, 8)):
            raise ValueError("REQUIRED_CSV_HEADER")
        for row in rows:
            if len(row) != len(cols):
                bad += 1
                continue
            receipt, issuer, ticker, year, report, scope, filed, end, st = [
                row[i].strip() if i < len(row) else "" for i in indices]
            dt = receipt_date(receipt)
            if (not dt or (filed and iso_date(filed) != dt) or not re.fullmatch("[0-9]{8}", issuer)
                    or not year.isdecimal() or not 2015 <= int(year) <= 2099 or report not in REPORT or st not in BIT):
                bad += 1
                continue
            ticker = stock(ticker)
            key = (receipt, issuer, ticker, year, REPORT[report], scope if scope in ("CFS", "OFS") else "", dt, iso_date(end))
            stat = sets.setdefault(key, [0, 0])
            stat[0] |= BIT[st]
            stat[1] += 1
    return [(k[0], k[1], k[2], historic_market(listings, k[2], k[6]), *k[3:], *v)
            for k, v in sets.items()], [], bad


def retained_ofs_rows(path, listings):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        saved = json.load(f)
    period, issuer = saved["target"].split(":")
    source = saved["response"]
    if source.get("status") != "000" or not source.get("list"):
        raise ValueError("NO_FINANCIAL_ROWS_IN_RETAINED_OFS")
    groups = {}
    rejected = 0
    for row in source["list"]:
        receipt = row.get("rcept_no", "")
        filed = receipt_date(receipt)
        family = row.get("sj_div")
        if (not filed or row.get("corp_code") != issuer or row.get("bsns_year") != "2021"
                or REPORT.get(row.get("reprt_code")) != period or family not in BIT
                or row.get("fs_div", "OFS") != "OFS"):
            rejected += 1
            continue
        ticker = stock(saved.get("ticker", ""))
        key = (receipt, issuer, ticker, historic_market(listings, ticker, filed), "2021", period, "OFS", filed, "")
        stats = groups.setdefault(key, [0, 0])
        stats[0] |= BIT[family]
        stats[1] += 1
    return [(*key, *stats) for key, stats in groups.items()], [], rejected

def statement_title(value):
    title = TITLE.fullmatch(re.sub(r"^(?:[0-9]+[.)])+","", compact(value)))
    if not title:
        return None
    word = title[0]
    scope = "CFS" if word.startswith("연결") else "OFS" if word.startswith(("별도", "개별")) else ""
    family = ("CF" if "현금흐름표" in word else "SCE" if "자본변동표" in word
              else "IS" if "손익계산서" in word else "BS")
    return scope, family


def native_rows(path, index, digest):
    evidence, seen = [], {}
    with zipfile.ZipFile(path) as z:
        members = z.infolist()
        native_names = {Path(member.filename).stem for member in members
                        if Path(member.filename).suffix.lower() == ".xml" and RECEIPT.fullmatch(Path(member.filename).stem)}
        if len(native_names) != 1:
            raise ValueError("UNBOUND_RECEIPT")
        receipt = native_names.pop()
        if RECEIPT.fullmatch(path.stem) and path.stem != receipt:
            raise ValueError("RECEIPT_MEMBER_MISMATCH")
        filed = receipt_date(receipt)
        if not filed or (re.fullmatch(r"[a-f0-9]{64}", path.stem) and path.stem != digest):
            raise ValueError("RECEIPT_DATE_OR_DIGEST")
        proof = index.get(receipt)
        if sum(x.file_size for x in members) > 128 * 1024 * 1024 or z.testzip() is not None:
            raise ValueError("ARCHIVE_CRC_OR_SIZE")
        for member in members:
            if not member.filename.lower().endswith((".xml", ".html", ".htm")):
                continue
            payload = z.read(member)
            for codec in ["utf-8-sig", "cp949", "euc-kr"]:
                try:
                    body = payload.decode(codec)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                continue
            reader = NativeTables(body)
            try:
                reader.feed(body)
                reader.close()
            except (ValueError, IndexError, AssertionError):
                continue
            heading, header = None, ""
            for t in reader.tables:
                rows = t["rows"]
                if not rows:
                    continue
                prefix = t["prefix"].strip()
                prefix_heading = next((r for line in reversed(prefix.splitlines()) if (r := statement_title(line))), None)
                top_heading = statement_title(cell_text(rows[0][0])) if len(rows[0]) == 1 else None
                if t["in_cover"]:
                    heading = None
                if prefix_heading or top_heading:
                    heading = top_heading or prefix_heading
                    header = (prefix + "\n" + "\n".join(cell_text(row[0]) for row in rows if len(row) == 1))[:3000]
                elif prefix:
                    heading = None
                if heading and sum(len(row) > 1 for row in rows) >= 2:
                    scope, family = heading
                    # All disclosed cells and coordinates remain raw evidence, including dashes and note references.
                    packed = gzip.compress(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0)
                    evidence.append((PARSER, digest, receipt, member.filename, scope, family,
                                     t["source_character"], header, packed))
                    stat = seen.setdefault(scope, [0, 0])
                    stat[0] |= BIT[family]
                    stat[1] += len(rows)
                    heading = None
    if proof:
        issuer, ticker, market, year, period, _, end = proof
    else:
        issuer, ticker, market, year, period, end = ("",) * 6
    if not seen:
        seen[""] = [0, 0]
    return [(receipt, issuer, ticker, market, year, period, scope, filed, end, *stat)
            for scope, stat in seen.items()], evidence, 0


def file_digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def init_workers(listings, filings):
    global worker_listings, worker_filings
    worker_listings, worker_filings = listings, filings


def process(job):
    kind, path, digest = job
    try:
        if kind == "retained_native":
            result = native_rows(path, worker_filings, digest)
        elif kind == "retained_ofs":
            result = retained_ofs_rows(path, worker_listings)
        else:
            result = modern_rows(path, worker_listings)
    except (OSError, ValueError, UnicodeError, zipfile.BadZipFile, csv.Error, StopIteration) as exc:
        return job, [], [], 0, "PARSE_FAILURE_" + type(exc).__name__
    rows, tables, rejected = result
    statuses = {"retained_native": "CANDIDATE_TABLES" if tables else "NO_STATEMENT_TABLE_IDENTIFIED"}
    return job, rows, tables, rejected, statuses.get(kind, "INDEXED")


def publish_summary(db, output, seconds):
    coverage = list(db.execute("""
      SELECT fiscal_year, COALESCE(NULLIF(market,''),'UNKNOWN'), period,
             COALESCE(NULLIF(scope,''),'UNKNOWN'), kind,
             COUNT(DISTINCT receipt), COUNT(DISTINCT CASE WHEN statement_mask=15 THEN receipt END)
      FROM reports WHERE version=? GROUP BY 1,2,3,4,5 ORDER BY 1,2,3,4,5
    """, (PARSER,)))
    summary = {
        "status": "STAGED_RESEARCH_ONLY", "parser": PARSER, "seconds": round(seconds, 3),
        "dart_http": 0, "new_pit_eligible": 0,
        "inputs": list(db.execute("SELECT kind,status,COUNT(*),SUM(row_count),SUM(rejected) FROM inputs WHERE version=? GROUP BY 1,2", (PARSER,))),
        "unique_receipts": list(db.execute("SELECT kind,COUNT(DISTINCT receipt) FROM reports WHERE version=? GROUP BY 1", (PARSER,))),
        "native_tables_by_statement": list(db.execute("SELECT statement,COUNT(*) FROM native_tables WHERE version=? GROUP BY 1", (PARSER,))),
        "coverage_fields": ["fiscal_year","market","report","scope","source","receipts","receipts_with_four_statement_families"],
        "coverage": coverage,
    }
    tmp = output.with_suffix(".tmp")
    tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(output)
    print(json.dumps({k:v for k,v in summary.items() if k != "coverage"}, ensure_ascii=False), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=Path.cwd())
    p.add_argument("--raw-dir", type=Path, action="append", default=[])
    p.add_argument("--ofs-dir", type=Path, action="append", default=[])
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--workers", type=int, default=2, choices=range(1, 5))
    p.add_argument("--native-only", action="store_true")
    p.add_argument("--reprocess-failed", action="store_true", help="Retry local parsing only")
    args = p.parse_args()
    os.umask(0o077)
    args.output.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    listings, filings = filing_index(args.root)
    fin = args.root / "data/financials"
    paths = [("retained_native", path.resolve()) for base in args.raw_dir for path in sorted(base.iterdir()) if path.suffix in (".zip", ".bin") and zipfile.is_zipfile(path)]
    paths += [("retained_ofs", path.resolve()) for base in args.ofs_dir for path in sorted(base.glob("*.json.gz"))]
    if not args.native_only:
        paths += [(kind, path.resolve()) for kind in ("full_history", "recent_batches") for path in sorted((fin/kind).glob("*.csv.gz"))]
    db = sqlite3.connect(args.output / "archive.sqlite3")
    db.executescript(SCHEMA)
    if args.reprocess_failed:
        with db:
            db.execute("DELETE FROM inputs WHERE version=? AND status LIKE 'PARSE_FAILURE_%'", (PARSER,))
    jobs, existing = [], set(db.execute("SELECT kind,digest FROM inputs WHERE version=?", (PARSER,)))
    for kind, path in paths:
        digest = file_digest(path)
        if (kind, digest) not in existing:
            jobs.append((kind, path, digest))
            existing.add((kind, digest))
    with ProcessPoolExecutor(max_workers=args.workers, initializer=init_workers, initargs=(listings, filings)) as pool:
        for job, rows, tables, rejected, status in pool.map(process, jobs, chunksize=1):
            kind, path, digest = job
            with db:
                db.execute("INSERT INTO inputs VALUES(?,?,?,?,?,?,?)",
                           (PARSER, kind, digest, str(path), status, sum(r[-1] for r in rows), rejected))
                db.executemany("INSERT INTO reports VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               ((PARSER, kind, digest, *row) for row in rows))
                db.executemany("INSERT INTO native_tables VALUES(?,?,?,?,?,?,?,?,?)", tables)
    publish_summary(db, args.output/"coverage.json", time.monotonic()-started)
    db.close()


if __name__ == "__main__":
    main()
