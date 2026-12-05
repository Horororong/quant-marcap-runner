"""Collect the frozen 2021 Q1/H1 OFS gap into the existing private storage."""

import base64
from collections import Counter, defaultdict
import csv
from datetime import date, datetime, timezone
import gzip
import io
import json
import os
from pathlib import Path
import re
import signal
import time
from urllib import error, parse, request

import bounded_official_github as gh
from bounded_official_evidence import NoRedirect, Stop, day, raw, sha
from ncav_fy2013_campaign import remaining_api


BASELINE = "90acb14d4172636295f444e7fa692841076adaef"
MAP = "data/financials/dart_historical_code_map.csv"
STATE = "data/status/dart_full_backfill_state.csv"
DART_ENDPOINT = "https://opendart.fss.or.kr/api/fnlttSinglAcntAll.json"
WORKFLOW = "backfill-dart-ofs-2021.yml"
PERIODS = {"Q1": "11013", "H1": "11012"}
APPROVED = {"Q1": 768, "H1": 755}
PER_SLICE = 40
SLICES_PER_DAY = 6
MIN_SLICE_SPACING = 110 * 60
CUTOVER_DAY = "2026-12-05"
CUTOVER_RUN = "47462356877"
CUTOVER_COMPLETED = datetime(2026, 12, 5, 1, 44, 34, tzinfo=timezone.utc)
SECONDS = 600
TERMINAL = {"STORED", "NO_DATA", "NO_FILE", "FAILED"}
AUTH_FAILURES = {"DART_010", "DART_011", "DART_012", "DART_901", "DART_HTTP_401", "DART_HTTP_403"}


def require(condition, reason):
    if not condition:
        raise Stop(reason)


def csv_rows(body):
    return csv.DictReader(io.StringIO(body.decode("utf-8-sig")))


def code(value):
    return value.removesuffix(".0").zfill(6)


def plan_from(mapping, states):
    active = defaultdict(set)
    for row in csv_rows(mapping):
        corp = row["corp_code"].strip()
        if re.fullmatch(r"\d{8}", corp) and row["first_date"] and row["last_date"]:
            if date.fromisoformat(row["first_date"][:10]).year <= 2021 <= date.fromisoformat(row["last_date"][:10]).year:
                active[code(row["stock_code"])].add(corp)
    ledger = {}
    for row in csv_rows(states):
        if row["year"] == "2021" and row["period"] in PERIODS:
            ledger[code(row["stock_code"]), row["period"], row["fs_div"].upper()] = row
    counts = Counter()
    targets = {}
    for period in PERIODS:
        for symbol, corps in sorted(active.items()):
            cfs = ledger.get((symbol, period, "CFS"), {})
            ofs = ledger.get((symbol, period, "OFS"), {})
            if cfs.get("status") != "NO_DATA" or ofs.get("status") in ("OK", "NO_DATA"):
                continue
            corp = cfs["corp_code"].strip()
            require(corp in corps and len(corps) == 1 and re.fullmatch(r"[0-9A-Z]{6}", symbol), "SCOPE_IDENTITY")
            counts[period] += 1
            targets.setdefault(f"{period}:{corp}", []).append(symbol)
    require(dict(counts) == APPROVED, "SCOPE_COUNT_CHANGED")
    return targets


def prior_canonical_attempts(states):
    attempts = {}
    for row in csv_rows(states):
        if row["year"] == "2021" and row["period"] in PERIODS and row["fs_div"].upper() == "OFS":
            attempts[row["period"]+":"+row["corp_code"].strip()] = row["status"]
    return attempts


def parse_response(target, body):
    period, corp = target.split(":")
    payload = json.loads(body)
    status = payload.get("status")
    if status in ("013", "014") and not payload.get("list"):
        return ("NO_DATA" if status == "013" else "NO_FILE"), 0
    if isinstance(status, str) and re.fullmatch(r"\d{3}", status) and status != "000":
        raise Stop("DART_" + status)
    rows = payload.get("list")
    require(status == "000" and isinstance(rows, list) and rows, "DART_RESPONSE_EMPTY")
    for row in rows:
        require(isinstance(row, dict) and row.get("corp_code") == corp and row.get("bsns_year") == "2021"
                and row.get("reprt_code") == PERIODS[period] and row.get("fs_div", "OFS") == "OFS"
                and re.fullmatch(r"\d{14}", str(row.get("rcept_no", ""))) and row.get("account_nm"),
                "DART_RESPONSE_IDENTITY")
    return "STORED", len(rows)


class PrivateStore:
    def __init__(self, api):
        self.api = api
        self.repository = api("GET", f"/repos/{gh.PRIVATE}")
        require(self.repository.get("full_name") == gh.PRIVATE and self.repository.get("private") is True
                and self.repository.get("permissions", {}).get("push") is True, "PRIVATE_STORAGE_SCOPE")
        self.path = gh.PREFIX + "dart-ofs-2021/ledger.json"
        self.blob = None

    def load(self, fingerprint):
        try:
            body, self.blob = gh.content(self.api, gh.PRIVATE, self.path, gh.BRANCH)
        except gh.Missing:
            return {"scope": fingerprint, "days": {}, "tasks": {}}
        value = json.loads(body)
        require(value.get("scope") == fingerprint, "PRIVATE_SCOPE_CHANGED")
        return value

    def put(self, path, body, old=None):
        payload = {"branch": gh.BRANCH, "message": "Checkpoint 2021 DART OFS collection",
                   "content": base64.b64encode(body).decode("ascii")}
        if old:
            payload["sha"] = old
        time.sleep(1.05)  # keep existing private write pacing
        result = self.api("PUT", f"/repos/{gh.PRIVATE}/contents/{path}", payload)
        commit, blob = result["commit"]["sha"], result["content"]["sha"]
        try:
            saved, actual = gh.content(self.api, gh.PRIVATE, path, commit)
        except gh.Missing:
            item = self.api("GET", f"/repos/{gh.PRIVATE}/git/blobs/{blob}")
            require(item["encoding"] == "base64", "PRIVATE_BLOB_ENCODING")
            saved, actual = base64.b64decode(item["content"]), item["sha"]
        require(actual == blob and sha(saved) == sha(body), "PRIVATE_READBACK_MISMATCH")
        return blob

    def save(self, ledger):
        self.blob = self.put(self.path, raw(ledger), self.blob)

    def response(self, digest):
        body, _ = gh.content(self.api, gh.PRIVATE, self.response_path(digest), gh.BRANCH)
        response = gzip.decompress(body)
        require(sha(response) == digest, "PRIVATE_RESPONSE_MISMATCH")
        return response

    def response_path(self, digest):
        require(re.fullmatch(r"[0-9a-f]{64}", digest), "PRIVATE_RESPONSE_HASH")
        return gh.PREFIX + "dart-ofs-2021/raw/" + digest + ".json.gz"

    def preserve(self, body):
        digest = sha(body)
        try:
            self.response(digest)
        except gh.Missing:
            self.put(self.response_path(digest), gzip.compress(body, mtime=0))


def isolate_other_actions(public, run_id):
    prefix = f"/repos/{gh.PUBLIC}"
    relevant = ("backfill-dart-", "backfill-super-value-", "collect-", "ncav-fy2013-", "update-dart-recent")
    for status in ("in_progress", "queued", "waiting", "pending", "requested"):
        page = public("GET", prefix+f"/actions/runs?status={status}&per_page=100")
        require(page["total_count"] <= 100, "OTHER_ACTIONS_LIST_INCOMPLETE")
        require(not any(str(row["id"]) != run_id and Path(row["path"]).name.startswith(relevant)
                        for row in page["workflow_runs"]), "OTHER_DART_COLLECTION_ACTIVE")


def settle_interrupted(tasks, store):
    settled = False
    for key, entry in tasks.items():
        if entry["status"] == "SENDING":
            entry.update(status="FAILED", reason="INTERRUPTED_BEFORE_DURABLE_RESPONSE")
            settled = True
        elif entry["status"] == "SAVING":
            try:
                body = store.response(entry["sha256"])
            except gh.Missing:
                entry.update(status="FAILED", reason="INTERRUPTED_PRIVATE_WRITE")
            else:
                status, rows = parse_response(key, body)
                entry.update(status=status, rows=rows)
            settled = True
    return settled


def safe_reason(exc):
    if isinstance(exc, Stop) and re.fullmatch(r"[A-Z][A-Z0-9_]{1,110}", str(exc)):
        return str(exc)
    if isinstance(exc, error.HTTPError):
        return "DART_HTTP_" + str(exc.code)
    return {"TimeoutError": "DART_TIMEOUT", "URLError": "DART_TRANSPORT",
            "JSONDecodeError": "DART_INVALID_JSON"}.get(type(exc).__name__, "UNCLASSIFIED_FAILURE")


def fetch(target, token):
    period, corp = target.split(":")
    query = parse.urlencode(dict(crtfc_key=token, corp_code=corp, bsns_year="2021", reprt_code=PERIODS[period], fs_div="OFS"))
    with request.build_opener(NoRedirect()).open(DART_ENDPOINT + "?" + query, timeout=12) as response:
        body = response.read(8*1024*1024+1)
    require(len(body) <= 8*1024*1024 and token.encode() not in body, "DART_RESPONSE_REJECTED")
    return body


def run_batch(targets, ledger, store, query, now, limit, clock, stats):
    tasks = ledger["tasks"]
    require(set(tasks) <= set(targets), "PRIVATE_TASK_SCOPE")
    if settle_interrupted(tasks, store):
        store.save(ledger)
    pending = [key for key in targets if key not in tasks]
    today = day(now())
    if not pending:
        return "COMPLETE"
    if ledger.get("auth_hold"):
        return "DART_AUTH_HELD"
    # Keep the original daily marker for rollback and respect days it already consumed.
    slices = ledger.setdefault("accelerated_days", {})
    if today in ledger["days"] and today not in slices:
        # One-time cutover: count the verified legacy slice, never reopen its 40 slots.
        previous = ledger["days"][today]
        legacy = [entry for entry in tasks.values() if entry.get("day") == today]
        if (today != CUTOVER_DAY or previous != CUTOVER_RUN or len(legacy) != PER_SLICE
                or not all(entry.get("run_id") == previous
                           and entry.get("status") in ("STORED", "NO_DATA", "NO_FILE")
                           and re.fullmatch(r"[0-9a-f]{64}", entry.get("sha256", ""))
                           for entry in legacy)):
            return "KST_DAILY_LIMIT"
        slices[today] = [{"run_id": previous, "started": int(CUTOVER_COMPLETED.timestamp()),
                          "result": "CHECKPOINT_LIMIT"}]
    daily = slices.setdefault(today, [])
    if len(daily) >= SLICES_PER_DAY:
        return "KST_DAILY_LIMIT"
    stamp = int(now().timestamp())
    latest = max((entry for runs in slices.values() for entry in runs),
                 key=lambda entry: entry["started"], default=None)
    if daily and daily[-1]["result"] not in ("CHECKPOINT_LIMIT", "CHECKPOINT_TIME"):
        return "KST_DAY_HELD"
    if latest and stamp - latest["started"] < MIN_SLICE_SPACING:
        return "SLICE_SPACING"
    if clock() >= limit-75 or day(now()) != today:
        return "CHECKPOINT_TIME"

    slot = {"run_id": stats["run_id"], "started": stamp, "result": "STARTED"}
    daily.append(slot)
    ledger["days"].setdefault(today, stats["run_id"])
    store.save(ledger)
    stats["slice"] = len(daily)
    stats["daily_http_ceiling"] = PER_SLICE * SLICES_PER_DAY

    def close(result):
        slot["result"] = result
        store.save(ledger)
        return result

    for key in pending[:PER_SLICE]:
        if clock() >= limit-75 or day(now()) != today:
            return close("CHECKPOINT_TIME")
        stats["stage"] = "reserve"
        tasks[key] = {"status": "SENDING", "day": today, "run_id": stats["run_id"]}
        store.save(ledger)
        stats["stage"] = "dart_response"
        stats["http_started"] += 1
        try:
            body = query(key)
            status, rows = parse_response(key, body)
        except (Stop, TimeoutError, error.URLError, ValueError, TypeError, AttributeError) as exc:
            reason = safe_reason(exc)
            tasks[key].update(status="FAILED", reason=reason)
            if reason in AUTH_FAILURES:
                ledger["auth_hold"] = reason
            store.save(ledger)
            return close(reason)
        stats["stage"] = "private_save"
        tasks[key].update(status="SAVING", sha256=sha(body))
        store.save(ledger)
        store.preserve(body)
        tasks[key].update(status=status, rows=rows)
        store.save(ledger)
        stats["verified_responses"] += 1
        stats["verified_financials"] += status == "STORED"
    return close("COMPLETE" if len(tasks) == len(targets) else "CHECKPOINT_LIMIT")


def runtime_timeout(_signum, _frame):
    raise Stop("EXECUTION_TIME_LIMIT")


def main():
    began = time.monotonic()
    stats = {"run_id": os.environ.get("GITHUB_RUN_ID"), "stage": "preflight", "http_started": 0,
             "verified_responses": 0, "verified_financials": 0, "financial_publication": "HOLD"}
    ledger, targets = None, None
    signal.signal(signal.SIGALRM, runtime_timeout)
    signal.alarm(SECONDS)
    try:
        require(os.environ.get("GITHUB_REPOSITORY") == gh.PUBLIC and os.environ.get("GITHUB_REF") == "refs/heads/main"
                and os.environ.get("GITHUB_RUN_ATTEMPT") == "1", "APPROVED_MAIN_ONLY")
        key, private_key = os.environ.get("DART_API_KEY", ""), os.environ.get("B_PRIVATE_BACKUP_TOKEN", "")
        public_key = os.environ.get("GITHUB_TOKEN", "")
        require(bool(key and private_key and public_key), "CREDENTIAL_ENV_REQUIRED")
        public = gh.API(public_key, began+SECONDS)
        private = gh.API(private_key, began+SECONDS)
        stats["stage"] = "approved_scope"
        mapping, _ = gh.content(public, gh.PUBLIC, MAP, BASELINE)
        state, _ = gh.content(public, gh.PUBLIC, STATE, BASELINE)
        targets = plan_from(mapping, state)
        stats["stage"] = "private_ledger"
        store = PrivateStore(private)
        ledger = store.load(sha(raw(targets)))
        source = ledger["tasks"]
        if len(source) == len(targets) and set(source) == set(targets) and all(e["status"] in TERMINAL for e in source.values()):
            stats["status"] = "COMPLETE"
            return 0
        require(remaining_api(private_key) >= 500, "PRIVATE_API_QUOTA")
        stats["stage"] = "existing_source_and_overlap"
        isolate_other_actions(public, stats["run_id"])
        latest, _ = gh.content(public, gh.PUBLIC, STATE, os.environ["GITHUB_SHA"])
        # The baseline audit found no matching OFS raw or earlier OFS attempt.
        # A separately recorded attempt later is held for source verification.
        unseen_attempts = (set(targets) & prior_canonical_attempts(latest).keys()) - source.keys()
        for target in unseen_attempts:
            source[target] = {"status": "FAILED", "reason": "EXISTING_ATTEMPT_REVIEW_REQUIRED"}
        if unseen_attempts:
            store.save(ledger)
        stats["status"] = run_batch(targets, ledger, store, lambda target: fetch(target, key),
                                   lambda: datetime.now(timezone.utc), began+SECONDS, time.monotonic, stats)
        return 0 if stats["status"] in ("COMPLETE", "CHECKPOINT_LIMIT", "CHECKPOINT_TIME", "KST_DAILY_LIMIT", "SLICE_SPACING") else 2
    except Exception as exc:
        stats["status"] = safe_reason(exc)
        return 2
    finally:
        signal.alarm(0)
        if ledger is not None and targets is not None:
            stats["target_counts"] = dict(Counter(entry["status"] for entry in ledger["tasks"].values()))
            stats["unrequested"] = len(set(targets)-ledger["tasks"].keys())
        line = json.dumps(stats, ensure_ascii=False, sort_keys=True)
        print(line, flush=True)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as f:
                f.write(line + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
