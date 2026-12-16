"""The finite, approved FY2013 KOSDAQ document campaign, sharing the private journal."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace
from urllib import request
from zipfile import ZipFile

from bounded_official_evidence import NoRedirect, Stop, day
from fy20_metadata_github import complete_shared_history
from ncav_actions_bridge import Journal, collect_source, digest
from ncav_collection_queue import fingerprint, key, run

GRANT = "ncav-fy2013-kosdaq-20261130-remaining"
PILOT = "ncav-fy2013-kosdaq-20261130-pilot"
PILOT_SHA = "32da73c00e26f18f76709e936025bfdebc3344fa1ae2dea6edcc7ebdf81b5227"
START = "2026-11-30T21:07:16+09:00"
END = "2026-12-07T21:07:15+09:00"
TOTAL = 957
SEED = 80
PER_DAY_RUNS = 12
PER_DAY_HTTP = 480
PER_RUN = 40
SECONDS = 600
ACCEPTED = {"STORED", "NO_DATA"}
FINISHED = {"NORMAL_EXIT", "CHECKPOINT_HTTP", "CHECKPOINT_TIME"}
WORKFLOW = ".github/workflows/ncav-fy2013-kosdaq.yml"
# Only this reviewed incident may leave a failed receipt behind in this grant.
UNAVAILABLE_RECEIPT = "20140331002076"
RESUME_RECEIPT = "20140331002078"
TIMEOUT_ACTION = "46519565958"
# The second reviewed incident: one request ended in a control-path Stop on 2026-12-04.
SECOND_STOP_ACTION = "47334882915"
REVIEWED_HELD_ACTIONS = {TIMEOUT_ACTION, "46585277852", "46887574168", "47159867286",
                         SECOND_STOP_ACTION, "47438194836", "47575832189", "47709521932"}
REVIEWED_INCIDENTS = ((TIMEOUT_ACTION, 39, 346, "TimeoutError"), (SECOND_STOP_ACTION, 18, 328, "Stop"))
# The approved plan and its original window stay unchanged. This one later window opens
# only when the private ledger also holds the exactly matching approved extension.
EXTENSIONS = "ncav_window_extensions"
EXTENSION_START = "2026-12-17T00:00:00+09:00"
EXTENSION_END = "2026-12-23T23:59:59+09:00"
HANDOFF_RESERVE_SECONDS = 30

def require(condition, reason):
    if not condition:
        raise Stop(reason)

def inside_window(now, extension=True):
    windows = [(START, END), *([(EXTENSION_START, EXTENSION_END)] if extension else [])]
    return any(datetime.fromisoformat(a) <= now <= datetime.fromisoformat(b) for a, b in windows)

def window_end(now):
    return datetime.fromisoformat(END if inside_window(now, extension=False) else EXTENSION_END)

def validate_extension(ledger, plan_hash):
    rows = [x for x in ledger.get(EXTENSIONS, {}).values() if x.get("grant_id") == GRANT]
    require(len(rows) == 1 and rows[0] == {
        "approved": True, "grant_id": GRANT, "plan_fingerprint": plan_hash,
        "valid_from": EXTENSION_START, "valid_until": EXTENSION_END,
        "reviewed_stop_action": SECOND_STOP_ACTION}, "CAMPAIGN_EXTENSION_NOT_APPROVED")

def valid_task(task):
    return (set(task) == {"endpoint", "receipt", "corp_code", "legacy_fy_backfill"}
            and task["endpoint"] == "document.xml"
            and task["legacy_fy_backfill"] is True
            and bool(re.fullmatch(r"\d{14}", task["receipt"]))
            and bool(re.fullmatch(r"\d{8}", task["corp_code"])))

def validate_campaign(envelope, expected):
    p = envelope["plan"]
    require(envelope.get("approved") is True and fingerprint(p) == expected, "CAMPAIGN_APPROVAL")
    require((p.get("grant_id"), p.get("campaign"), p.get("scope")) ==
            (GRANT, "FY2013_KOSDAQ_ANNUAL", "arithmetic_coverage"), "CAMPAIGN_SCOPE")
    require((p.get("valid_from"), p.get("valid_until"), p.get("classification"),
             p.get("financial_publication")) == (START, END, "RESEARCH_ONLY", "HOLD"), "CAMPAIGN_WINDOW_QUALITY")
    tasks = p["tasks"]
    pilot_used = p.get("pilot_used_http", 0)
    require(type(pilot_used) is int and 0 < pilot_used <= PER_RUN, "CAMPAIGN_PILOT_USAGE")
    require(SEED - pilot_used <= len(tasks) <= TOTAL - pilot_used
            and all(valid_task(t) for t in tasks)
            and len({key(t) for t in tasks}) == len(tasks), "CAMPAIGN_RECEIPT_SET")
    require((p.get("max_http"), p.get("max_runs"), p.get("max_http_per_run"), p.get("retries"),
             p.get("seconds_per_execution"), p.get("max_reviewed_followups")) ==
            (len(tasks), 84, PER_RUN, 0, SECONDS, 0), "CAMPAIGN_BUDGET")
    require(not envelope.get("reviewed_followups") and not envelope.get("holding_review")
            and p.get("pilot_fingerprint") == PILOT_SHA, "CAMPAIGN_NO_FOLLOWUPS")
    return p

def statuses(state, tasks):
    return [state.get("tasks", {}).get(key(t), {}).get("status") for t in tasks]

def seed_pilot(journal):
    p = journal.plan
    pilot = journal.outer["prepared_ncav_plans"][p["pilot_fingerprint"]]["plan"]
    tasks = pilot["tasks"]
    require(fingerprint(pilot) == p["pilot_fingerprint"] and pilot["grant_id"] == PILOT
            and len(tasks) == PER_RUN and all(valid_task(t) for t in tasks), "CAMPAIGN_PILOT_BINDING")
    state = journal.outer["additional_finite_grants"].get(PILOT, {}).get("queue_state", {})
    used = p["pilot_used_http"]
    require(state.get("plan_hash") == p["pilot_fingerprint"] and state.get("used_http") == used
            and len(state.get("runs", [])) == 1 and state["runs"][0]["status"] in {"NORMAL_EXIT", "CHECKPOINT_TIME"}
            and all(s in ACCEPTED for s in statuses(state, tasks[:used]))
            and all(s is None for s in statuses(state, tasks[used:])), "CAMPAIGN_PILOT_NOT_CLEAN")
    require(set(map(key, tasks[:used])).isdisjoint(map(key, p["tasks"]))
            and p["tasks"][:PER_RUN-used] == tasks[used:], "CAMPAIGN_PILOT_NEXT_RECEIPT")
    return tasks[:used], state


def incident_failure(current, incident):
    rows = [k for k, row in current.get("tasks", {}).items()
            if row.get("status") == "FAILED" and incident.get("id") is not None
            and row.get("run_id") == incident.get("id")]
    return rows[0] if len(rows) == 1 else None


def reviewed_timeout(current):
    """Only the reviewed incidents, in order, may leave one failed receipt each."""
    held = [r for r in current.get("runs", []) if r["status"] not in FINISHED]
    if not 1 <= len(held) <= len(REVIEWED_INCIDENTS):
        return False
    tasks = current.get("tasks", {})
    failed_keys = set()
    for incident, (action, http, remaining, error) in zip(held, REVIEWED_INCIDENTS):
        failed_key = incident_failure(current, incident)
        failed = tasks.get(failed_key, {})
        if not ((str(incident.get("github_run_id")), incident["status"], incident.get("http"),
                 incident.get("remaining_unrequested")) == (action, "STOP_FAILURE", http, remaining)
                and failed_key is not None
                and failed.get("error_class") == error
                and not any(failed.get(k) for k in ("sha256", "response_file", "http_status"))):
            return False
        failed_keys.add(failed_key)
    return ("document:" + UNAVAILABLE_RECEIPT in failed_keys
            and all(row["status"] in ACCEPTED for k, row in tasks.items() if k not in failed_keys))


def allow_predecessor(previous, current):
    if previous is None or previous.get("conclusion") in ("success", "skipped"):
        return
    require(previous.get("status") == "completed" and previous.get("conclusion") == "failure"
            and str(previous.get("id")) in REVIEWED_HELD_ACTIONS and reviewed_timeout(current),
            "CAMPAIGN_PRIOR_WORKFLOW_HELD")


def run_limit(plan, pilot, current, now):
    combined = [*pilot["runs"], *current.get("runs", [])]
    today = [r for r in combined if day(datetime.fromisoformat(r["day"])) == day(now)]
    if len(today) >= PER_DAY_RUNS:
        return 0
    spent = sum(r["http"] for r in today)
    approved = plan["tasks"]
    pending = [task for task, status in zip(approved, statuses(current, approved)) if status is None]
    if any(r["status"] not in FINISHED for r in current.get("runs", [])):
        require(plan.get("grant_id") == GRANT and reviewed_timeout(current), "CAMPAIGN_PRIOR_RUN_HELD")
        last = current["runs"][-1]
        if last["status"] == "STOP_FAILURE":
            held = [r for r in current["runs"] if r["status"] not in FINISHED]
            failed_key = incident_failure(current, last)
            keys = [key(t) for t in approved]
            require(failed_key in keys, "CAMPAIGN_RESUME_POSITION")
            position = keys.index(failed_key) + 1
            require(pending and position < len(approved) and pending[0] == approved[position]
                    and (len(held) > 1 or pending[0]["receipt"] == RESUME_RECEIPT),
                    "CAMPAIGN_RESUME_POSITION")
    remaining = len(pending)
    # The carried remainder finishes the gated tranche of eighty.
    # Only normal verified terminal states open the additional tranche.
    seed_remaining = statuses(current, approved[:SEED - plan["pilot_used_http"]])
    if not all(s in ACCEPTED for s in seed_remaining):
        require(all(s is None or s in ACCEPTED for s in seed_remaining), "CAMPAIGN_SEED_HELD")
        remaining = sum(s is None for s in seed_remaining)
    return max(0, min(remaining, PER_RUN, PER_DAY_HTTP - spent))

def private_response(j, state, task):
    entry = state["tasks"][key(task)]
    h = entry["sha256"]
    packed, _ = j.m.content(j.api, j.m.PRIVATE, j.m.PREFIX + "raw/" + h + ".bin.gz", j.m.BRANCH)
    body = gzip.decompress(packed)
    require(digest(body) == h and len(body) == entry["bytes"], "CAMPAIGN_PRIVATE_HASH")
    return body

def amounts(body, receipt):
    # Match the established structural engine. Separate correction/as-of review is required.
    from legacy_native_financials import parse_native

    with ZipFile(io.BytesIO(body)) as folder:
        member = next(n for n in folder.namelist() if Path(n).name == receipt + ".xml")
        xml = folder.read(member)
    for codec in ("utf-8-sig", "cp949", "euc-kr"):
        try:
            decoded = xml.decode(codec)
            break
        except UnicodeDecodeError:
            continue
    else:
        return False
    groups = {}
    for row in parse_native(decoded)["candidates"]:
        if (row.get("period_end") != "2013-12-31" or row.get("period") != "FY"
                or row.get("structural_status") != "PASS"
                or row.get("metric") not in ("current_assets", "total_liabilities")
                or row.get("scope") not in ("CFS", "OFS")):
            continue
        table = tuple(row.get(k) for k in ("table_index", "value_col", "unit", "scope"))
        groups.setdefault(table, {}).setdefault(row["metric"], set()).add(row["amount_krw"])
    by_scope = {}
    for table, pair in groups.items():
        if len(pair) != 2 or any(len(v) != 1 for v in pair.values()):
            continue
        try:
            value = tuple(Decimal(next(iter(pair[k]))) for k in ("current_assets", "total_liabilities"))
        except (TypeError, InvalidOperation):
            continue
        if any(not x.is_finite() or x < 0 for x in value):
            continue
        by_scope.setdefault(table[-1], set()).add(value)
    return len(by_scope.get("CFS", by_scope.get("OFS", set()))) == 1

def guard_hour(starts, now):
    # Whole 10-minute slice reservations plus a rolling-hour buffer.
    # Each admitted slice can write at most 3*40+2 Contents mutations.
    return len([s for s in starts if now - s < timedelta(minutes=70)]) < 3

def remaining_api(token):
    q = request.Request("https://api.github.com/rate_limit", headers={
        "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"})
    with request.build_opener(NoRedirect()).open(q, timeout=15) as response:
        return int(json.load(response)["resources"]["core"]["remaining"])

def safe_report(j, pilot_tasks, pilot, state, today, observed_seconds, calc):
    runs = [*pilot["runs"], *state.get("runs", [])]
    todays = [r for r in runs if day(datetime.fromisoformat(r["day"])) == today]
    t_ids = {r["id"] for r in todays}
    rows = [*pilot["tasks"].values(), *state.get("tasks", {}).values()]
    counts = Counter(r["status"] for r in rows if r.get("run_id") in t_ids)
    record = dict(day_KST=today, requests=sum(r["http"] for r in todays), runs=len(todays),
                  verified_originals=counts["STORED"], file_not_found=counts["NO_DATA"],
                  new_NCAV_calculable=calc, new_signal_eligible=0,
                  remaining_unrequested=sum(x is None for x in statuses(state, j.plan["tasks"])),
                  slice_seconds=observed_seconds, financial_publication="HOLD")
    print(json.dumps(record), flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n\n")

def execute(out):
    import bounded_official_github as gh

    now = datetime.now(timezone.utc)
    if not inside_window(now):
        print(json.dumps({"status": "CAMPAIGN_WINDOW_CLOSED"}))
        return
    require(os.environ.get("GITHUB_REPOSITORY") == gh.PUBLIC and os.environ.get("GITHUB_REF") == "refs/heads/main"
            and os.environ.get("GITHUB_RUN_ATTEMPT") == "1", "CAMPAIGN_MAIN_ONLY")
    start_day = day(now)
    public_token = os.environ["GITHUB_TOKEN"]
    private_token = os.environ["B_PRIVATE_BACKUP_TOKEN"]
    dart_key = os.environ["DART_API_KEY"]
    require(bool(public_token and private_token and dart_key), "CAMPAIGN_SECRET_INJECTION")
    deadline = time.monotonic() + 1200
    class PaceMutations(gh.API):
        last_write = float("-inf")

        def __call__(self, method, path, body=None):
            if method != "GET":
                time.sleep(max(0, 1.05 - (time.monotonic() - self.last_write)))
                self.last_write = time.monotonic()
            return super().__call__(method, path, body)

    public, private = gh.API(public_token, deadline), PaceMutations(private_token, deadline)
    earlier = public("GET", f"/repos/{gh.PUBLIC}/actions/workflows/{Path(WORKFLOW).name}/runs?branch=main&per_page=10")
    predecessors = [r for r in earlier["workflow_runs"] if str(r["id"]) != os.environ["GITHUB_RUN_ID"]]
    data, _ = gh.content(private, gh.PRIVATE, gh.PREFIX + "budget.json", gh.BRANCH)
    ledger = json.loads(data)
    predecessor = predecessors[0] if predecessors else None
    allow_predecessor(predecessor, ledger.get("additional_finite_grants", {}).get(GRANT, {}).get("queue_state", {}))
    matches = [h for h, x in ledger["prepared_ncav_plans"].items()
               if x.get("approved") is True and x["plan"].get("grant_id") == GRANT]
    require(len(matches) == 1, "CAMPAIGN_PLAN_NOT_INSTALLED")
    extension = None
    if not inside_window(now, extension=False):
        validate_extension(ledger, matches[0])
        extension = (EXTENSION_START, EXTENSION_END)
    def extend(seconds):
        public.deadline = private.deadline = time.monotonic() + seconds

    need = len(ledger.get("additional_finite_grants", {}).get(GRANT, {}).get("queue_state", {}).get("tasks", {}))
    require(remaining_api(private_token) >= 4 * need + 350, "CAMPAIGN_GITHUB_QUOTA")
    j = Journal(private, gh, out, matches[0], envelope_validator=validate_campaign)
    allow_predecessor(predecessor, j.outer.get("additional_finite_grants", {}).get(GRANT, {}).get("queue_state", {}))
    j.reconcile_completed_runner(public)
    j.verify_requests()
    pilot_tasks, pilot = seed_pilot(j)
    p = j.plan
    # Cross-check the private hash of the initial tranche before authorizing more source calls.
    pilot_bodies = {key(t): private_response(j, pilot, t) for t in pilot_tasks}
    durations = []
    counted = set()
    calc = 0

    def update_counts(state):
        nonlocal calc
        today_ids = {r["id"] for r in [*pilot["runs"], *state.get("runs", [])]
                     if day(datetime.fromisoformat(r["day"])) == start_day}
        for tasks, runstate, cached in ((pilot_tasks, pilot, True), (p["tasks"], state, False)):
            for t in tasks:
                k = key(t)
                r = runstate.get("tasks", {}).get(k, {})
                if k in counted or r.get("run_id") not in today_ids or r.get("status") != "STORED":
                    continue
                b = pilot_bodies[k] if cached else (out / r["response_file"]).read_bytes()
                require(hashlib.sha256(b).hexdigest() == r["sha256"], "CAMPAIGN_PARSE_HASH")
                calc += amounts(b, t["receipt"])
                counted.add(k)

    while inside_window(now := datetime.now(timezone.utc)) and day(now) == start_day:
        state = j.outer.get("additional_finite_grants", {}).get(GRANT, {}).get("queue_state", {})
        cap = run_limit(p, pilot, state, now)
        if not cap:
            update_counts(state)
            break
        runs = [*pilot["runs"], *state.get("runs", [])]
        starts = [datetime.fromisoformat(r["day"]) for r in runs]
        if not guard_hour(starts, now):
            time.sleep(50)
            continue
        # Skip the scoped pilot and campaign in the old daily uniqueness check only.
        # Every other source channel keeps all its existing lease safeguards.
        slice_started = time.monotonic()
        extend(SECONDS)
        scope = {**j.outer, "additional_finite_grants": {
            k:v for k,v in j.outer["additional_finite_grants"].items() if k not in {PILOT, GRANT}}}
        require(remaining_api(private_token) >= 350, "CAMPAIGN_GITHUB_QUOTA")
        now = datetime.now(timezone.utc)
        h = complete_shared_history(public, private, now, os.environ["GITHUB_RUN_ID"], SimpleNamespace(outer=scope))
        for status in ("in_progress", "queued", "waiting", "requested", "pending"):
            rows = public("GET", f"/repos/{gh.PUBLIC}/actions/runs?status={status}&per_page=100")
            require(rows["total_count"] <= 100, "CAMPAIGN_ACTIONS_PAGINATION")
            require(not any(str(w["id"]) != os.environ["GITHUB_RUN_ID"] and w["path"] in
                        {".github/workflows/collect-ncav-reviewed.yml",".github/workflows/collect-fy20-completion.yml"}
                        for w in rows["workflow_runs"]), "CAMPAIGN_OTHER_SOURCE_ACTIVE")
        def lease(_grant, _now):
            actual = datetime.now(timezone.utc)
            require(day(actual) == start_day and inside_window(actual), "CAMPAIGN_DAY_ROLLOVER")
            require((actual - datetime.fromisoformat(h["observed_at"])).total_seconds() <= 120, "CAMPAIGN_LEASE_STALE")

        def fetch(t):
            check = datetime.now(timezone.utc)
            require(day(check) == start_day and inside_window(check), "CAMPAIGN_DAY_ROLLOVER")
            return collect_source(t, private.deadline, dart_key, request.build_opener(NoRedirect()), p)

        # No request is reserved if the whole slice cannot finish on this KST day.
        kst = timezone(timedelta(hours=9))
        local = now.astimezone(kst)
        midnight = (local + timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0)
        if (min(midnight, window_end(now)) - local).total_seconds() < SECONDS:
            update_counts(state)
            break
        # Keep time for private checkpoint writes before charging another request.
        transport_seconds = min(SECONDS, int(private.deadline-time.monotonic())) - HANDOFF_RESERVE_SECONDS
        if transport_seconds <= HANDOFF_RESERVE_SECONDS:
            update_counts(state)
            break
        result = run(p, out, approved=True, transport=fetch, acquire_shared_day=lease,
                     seconds=transport_seconds,
                     max_http=cap, now=now, mirror=j.mirror, preserve=j.preserve, window=extension)
        durations.append(round(time.monotonic() - slice_started, 2))
        updated = j.outer["additional_finite_grants"][GRANT]["queue_state"]
        print(json.dumps({**result, "seconds": durations[-1]}), flush=True)
        extend(1200)
        update_counts(updated)
        safe_report(j, pilot_tasks, pilot, updated, start_day, durations, calc)
        require(result["status"] in FINISHED, "CAMPAIGN_SLICE_HELD")
    final = j.outer.get("additional_finite_grants", {}).get(GRANT, {}).get("queue_state", {})
    safe_report(j, pilot_tasks, pilot, final, start_day, durations, calc)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args()
    try:
        execute(args.root)
    except Exception as exc:
        message = str(exc)
        safe = message if re.fullmatch(r"[A-Z][A-Z0-9_]{1,100}", message) else type(exc).__name__
        print(json.dumps({"status":"HELD_NO_RETRY", "reason":safe}), flush=True)
        sys.exit(2)
