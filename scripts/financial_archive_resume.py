"""Bounded daily staging of already stored financial inputs. Never calls DART."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import base64
import gzip
import itertools
import json
import os
from pathlib import Path
import re
import tempfile
import time
import zipfile

import bounded_official_github as gh
from bounded_official_evidence import Stop, raw, sha
from dart_ofs_2021_daily import PrivateStore, require
import dart_ofs_2021_daily as ofs_source
import financial_archive_stage as stage
from ncav_collection_queue import key
from ncav_fy2013_campaign import GRANT, PILOT, remaining_api

ROOT = "financial-archive-stage-v1/"
TIME_LIMIT = 600
# Independent lanes let the older retained originals and modern shards advance together.
SLICE = {"retained_native": 96, "full_history": 32, "recent_batches": 12, "retained_ofs": 32}
CHECKPOINT_INPUTS = 32
MAX_DELTA_BYTES = 18 * 1024 * 1024
LEGACY_INDEX = "data/financials/legacy_2000_2014/"
MODERN = "data/financials/"


def existing_payloads(public, private, head):
    jobs = {kind: [] for kind in SLICE}
    for kind in ("full_history", "recent_batches"):
        entries = public("GET", f"/repos/{gh.PUBLIC}/contents/{MODERN}{kind}?ref={head}")
        require(isinstance(entries, list) and len(entries) < 1000, "MODERN_LIST_INCOMPLETE")
        for obj in entries:
            path = obj.get("path", "")
            if (obj.get("type") == "file" and path.startswith(MODERN + kind + "/")
                    and re.fullmatch("[A-Za-z0-9_.-]+[.]csv[.]gz", Path(path).name)):
                require(re.fullmatch("[a-f0-9]{40}", obj["sha"]), "MODERN_BLOB_INVALID")
                jobs[kind].append({"id": obj["sha"], "path": path})
    budget, _ = gh.content(private, gh.PRIVATE, gh.PREFIX + "budget.json", gh.BRANCH)
    ledger = json.loads(budget)
    for grant in (PILOT, GRANT):
        plans = [p["plan"] for p in ledger["prepared_ncav_plans"].values()
                 if p.get("approved") and p["plan"]["grant_id"] == grant]
        require(len(plans) == 1, "LEGACY_RETAINED_SCOPE_UNCERTAIN")
        states = ledger["additional_finite_grants"][grant]["queue_state"]["tasks"]
        for task in plans[0]["tasks"]:
            result = states.get(key(task), {})
            if result.get("status") == "STORED":
                receipt, digest = task["receipt"], result["sha256"]
                require(re.fullmatch("[0-9]{14}", receipt) and re.fullmatch("[a-f0-9]{64}", digest), "INVALID_LEGACY_REFERENCE")
                jobs["retained_native"].append({"id": digest, "receipt": receipt, "length": result["bytes"]})
    try:
        ofs, _ = gh.content(private, gh.PRIVATE, gh.PREFIX + "dart-ofs-2021/ledger.json", gh.BRANCH)
    except gh.Missing:
        pass
    else:
        previous = json.loads(ofs)
        mapping, _ = gh.content(public, gh.PUBLIC, ofs_source.MAP, ofs_source.BASELINE)
        state, _ = gh.content(public, gh.PUBLIC, ofs_source.STATE, ofs_source.BASELINE)
        plan = ofs_source.plan_from(mapping, state)
        require(previous["scope"] == sha(raw(plan)), "RETAINED_OFS_SCOPE_CHANGED")
        for target, item in previous["tasks"].items():
            if item["status"] == "STORED":
                require(re.fullmatch(r"(?:Q1|H1):[0-9]{8}", target)
                        and re.fullmatch("[a-f0-9]{64}", item["sha256"]), "INVALID_OFS_REFERENCE")
                jobs["retained_ofs"].append({"id": item["sha256"], "target": target, "ticker": plan[target][0]})
    for kind, entries in jobs.items():
        by_digest = {}
        for e in entries:
            prior = by_digest.setdefault(e["id"], e)
            require(prior == e or (kind in ("full_history", "recent_batches")), "RETAINED_VERSION_CONFLICT")
        jobs[kind] = list(by_digest.values())
    return jobs


def stage_one(kind, entry, root, listings, filings, public, private, head):
    began = time.monotonic()
    locator = dict(entry)
    if kind in ("full_history", "recent_batches"):
        compressed, blob = gh.content(public, gh.PUBLIC, entry["path"], head)
        require(blob == entry["id"], "RETAINED_PUBLIC_BLOB_CHANGED")
        locator["checkout_sha"] = head
        path = root / (blob + ".csv.gz")
    elif kind == "retained_native":
        packed, _ = gh.content(private, gh.PRIVATE, gh.PREFIX + "raw/" + entry["id"] + ".bin.gz", gh.BRANCH)
        compressed = gzip.decompress(packed)
        require(sha(compressed) == entry["id"] and len(compressed) == entry["length"], "RETAINED_LEGACY_SHA_MISMATCH")
        path = root / (entry["receipt"] + ".zip")
    else:
        packed, _ = gh.content(private, gh.PRIVATE, gh.PREFIX + "dart-ofs-2021/raw/" + entry["id"] + ".json.gz", gh.BRANCH)
        body = gzip.decompress(packed)
        require(sha(body) == entry["id"], "RETAINED_OFS_SHA_MISMATCH")
        compressed = gzip.compress(raw({"target": entry["target"], "ticker": entry["ticker"], "response": json.loads(body)}), mtime=0)
        path = root / (entry["id"] + ".json.gz")
    read_seconds = time.monotonic() - began
    path.write_bytes(compressed)
    began = time.monotonic()
    if kind == "retained_native":
        reports, tables, rejected = stage.native_rows(path, filings, entry["id"])
    elif kind == "retained_ofs":
        reports, tables, rejected = stage.retained_ofs_rows(path, listings)
    else:
        reports, tables, rejected = stage.modern_rows(path, listings)
    status = "CANDIDATE_TABLES" if tables else "NO_STATEMENT_TABLE_IDENTIFIED" if kind == "retained_native" else "INDEXED"
    result = {"kind": kind, "source": locator, "content_sha256": sha(compressed),
              "status": status, "report_rows": reports, "rejected_source_rows": rejected,
              "candidate_tables": [[*t[:-1], base64.b64encode(t[-1]).decode("ascii")] for t in tables]}
    return result, (read_seconds, time.monotonic() - began)


def interleave(pending):
    lanes = [iter(pending[kind][:limit]) for kind, limit in SLICE.items()]
    for row in itertools.zip_longest(*lanes):
        yield from ((kind, item) for kind, item in zip(SLICE, row) if item is not None)


def checkpoint(store, private, ledger, items, metrics):
    packed = gzip.compress(raw({"parser": stage.PARSER, "pit_eligible": False, "inputs": items}), mtime=0)
    if len(packed) > MAX_DELTA_BYTES and len(items) > 1:
        middle = len(items) // 2
        checkpoint(store, private, ledger, items[:middle], metrics)
        checkpoint(store, private, ledger, items[middle:], metrics)
        return
    require(len(packed) <= MAX_DELTA_BYTES, "PRIVATE_DELTA_SIZE_LIMIT")
    started_save = time.monotonic()
    delta = sha(packed)
    where = gh.PREFIX + ROOT + "runs/" + delta + ".json.gz"
    try:
        prior, _ = gh.content(private, gh.PRIVATE, where, gh.BRANCH)
    except gh.Missing:
        store.put(where, packed)
    else:
        require(sha(prior) == delta, "PRIVATE_DELTA_READBACK")
    for item in items:
        kind = item["kind"]
        digest = item["source"]["id"]
        ledger["tasks"][kind+":"+digest] = {"status": item["status"], "delta_sha256": delta}
    store.save(ledger)
    for item in items:
        kind = item["kind"]
        metrics["unprocessed_retained_inputs"][kind] -= 1
        metrics["retained_inputs_processed"][kind] += 1
        metrics["retained_parse_result"][item["status"]] += 1
        metrics["candidate_table_count"] += len(item.get("candidate_tables", ()))
        metrics["disclosed_rows_indexed"] += sum(row[-1] for row in item.get("report_rows", ()))
    metrics["private_save_seconds"] += time.monotonic() - started_save
    metrics["committed_checkpoints"] += 1


def run(public, private, head, began, metrics):
    store = PrivateStore(private)
    store.path = gh.PREFIX + ROOT + "ledger.json"
    ledger = store.load(sha(raw({"version": stage.PARSER, "lanes": sorted(SLICE)})))
    recorded = ledger["tasks"]
    inventory = existing_payloads(public, private, head)
    pending = {kind: [e for e in entries if kind + ":" + e["id"] not in recorded]
               for kind, entries in inventory.items()}
    metrics["available_retained_inputs"] = {kind: len(value) for kind, value in inventory.items()}
    metrics["unprocessed_retained_inputs"] = {kind: len(value) for kind, value in pending.items()}
    if not any(pending.values()):
        return "CAUGHT_UP_WITH_RETAINED_INPUTS"
    todo = list(interleave(pending))
    require(remaining_api(private.token) >= 4 * len(todo) + 100, "PRIVATE_API_QUOTA")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        older = root / LEGACY_INDEX
        older.mkdir(parents=True)
        for filename in ("krx_name_intervals.csv.gz", "legacy_filings.csv.gz"):
            body, _ = gh.content(public, gh.PUBLIC, LEGACY_INDEX + filename, head)
            (older / filename).write_bytes(body)
        listings, filings = stage.filing_index(root)
        finished = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            for base in range(0, len(todo), 2):
                if time.monotonic() - began > TIME_LIMIT - 100:
                    break
                pair = todo[base:base+2]
                futures = [pool.submit(stage_one, kind, e, root, listings, filings, public, private, head) for kind,e in pair]
                for (kind, e), future in zip(pair, futures):
                    try:
                        item, (read, parse) = future.result()
                    except (ValueError, IndexError, UnicodeError, OSError, zipfile.BadZipFile) as exc:
                        item = {"kind": kind, "source": e, "status": "PARSE_FAILURE_" + type(exc).__name__}
                    else:
                        metrics["input_read_seconds_sum"] += read
                        metrics["parse_seconds_sum"] += parse
                    finished.append(item)
                if len(finished) >= CHECKPOINT_INPUTS:
                    checkpoint(store, private, ledger, finished, metrics)
                    finished = []
        if finished:
            checkpoint(store, private, ledger, finished, metrics)
    return "CHECKPOINT_SAVED" if metrics["committed_checkpoints"] else "CHECKPOINT_BEFORE_PARSE"


def main():
    os.umask(0o077)
    began = time.monotonic()
    metrics = {"dart_http": 0, "bulk_http": 0, "new_pit_eligible": 0, "financial_publication": "HOLD",
               "input_read_seconds_sum": 0.0, "parse_seconds_sum": 0.0, "stage": "PREFLIGHT",
               "private_save_seconds": 0.0, "committed_checkpoints": 0,
               "retained_inputs_processed": Counter(), "retained_parse_result": Counter(),
               "candidate_table_count": 0, "disclosed_rows_indexed": 0}
    try:
        require(os.environ.get("GITHUB_REPOSITORY") == gh.PUBLIC
                and os.environ.get("GITHUB_REF") == "refs/heads/main"
                and os.environ.get("GITHUB_RUN_ATTEMPT") == "1", "APPROVED_MAIN_ONLY")
        public = gh.API(os.environ.get("GITHUB_TOKEN"), began+TIME_LIMIT)
        private = gh.API(os.environ.get("B_PRIVATE_BACKUP_TOKEN"), began+TIME_LIMIT)
        metrics["stage"] = run(public, private, os.environ["GITHUB_SHA"], began, metrics)
        return 0
    except Stop as exc:
        code = str(exc)
        metrics["stage"] = code if re.fullmatch("[A-Z][A-Z0-9_]{1,110}", code) else "FAILED_CLOSED"
        return 2
    except (OSError, ValueError, KeyError, TypeError) as exc:
        metrics["stage"] = "FAILED_" + type(exc).__name__
        return 2
    finally:
        metrics["elapsed_seconds"] = round(time.monotonic() - began, 2)
        print(json.dumps(metrics, sort_keys=True), flush=True)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with Path(summary).open("a", encoding="utf-8") as f:
                f.write(json.dumps(metrics, sort_keys=True) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
