from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

import dart_ofs_2021_daily as collector
import bounded_official_github as gh
from bounded_official_evidence import Stop, raw, sha


TODAY = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
TOMORROW = datetime(2026, 12, 2, 23, tzinfo=timezone.utc)
EMPTY = raw({"status": "013"})


def response(target):
    period, corp = target.split(":")
    return raw({"status": "000", "list": [dict(corp_code=corp, reprt_code=collector.PERIODS[period],
                bsns_year="2021", rcept_no="20211119001234", account_nm="자산총계")]})


class Archive:
    def __init__(self):
        self.writes = []
        self.files = {}

    def save(self, ledger):
        self.writes.append(deepcopy(ledger))

    def preserve(self, body):
        self.files[sha(body)] = body

    def response(self, key):
        if key not in self.files:
            raise gh.Missing("not present")
        return self.files[key]


def ledger():
    return {"scope": "fixture", "days": {}, "tasks": {}}


def run(targets, state, store, query, now=TODAY, expired=False):
    stats = dict(run_id=str(now.timestamp()), http_started=0, verified_responses=0, verified_financials=0)
    result = collector.run_batch(targets, state, store, query, lambda: now, 600,
                                 lambda: 529 if expired else 0, stats)
    return result, stats


class OfsDailyTests(unittest.TestCase):
    def test_scope_deduplicates_same_issuer_and_refuses_fiscal_changes(self):
        mapping = b"stock_code,corp_code,first_date,last_date\n000001,00000001,2018-01-01,2022-01-01\n000002,00000001,2020-01-01,2023-01-01\n"
        states = b"stock_code,corp_code,year,period,fs_div,status\n000001,00000001,2021,Q1,CFS,NO_DATA\n000002,00000001,2021,Q1,CFS,NO_DATA\n"
        with patch.object(collector, "APPROVED", {"Q1": 2}):
            self.assertEqual(collector.plan_from(mapping, states), {"Q1:00000001": ["000001", "000002"]})
            with self.assertRaisesRegex(Stop, "SCOPE_COUNT_CHANGED"):
                collector.plan_from(mapping, states.replace(b"2021", b"2022"))

    def test_response_identity_failure_and_official_empty(self):
        key = "Q1:00000001"
        self.assertEqual(collector.parse_response(key, response(key)), ("STORED", 1))
        self.assertEqual(collector.parse_response(key, EMPTY), ("NO_DATA", 0))
        self.assertEqual(collector.parse_response(key, raw({"status":"014"})), ("NO_FILE", 0))
        with self.assertRaisesRegex(Stop, "DART_RESPONSE_IDENTITY"):
            collector.parse_response(key, response("H1:00000001"))
        with self.assertRaisesRegex(Stop, "DART_020"):
            collector.parse_response(key, raw({"status":"020"}))

    def test_resume_pending_daily_limits_and_complete(self):
        targets = {f"Q1:{n:08d}": [] for n in range(43)}
        state, store = ledger(), Archive()
        calls = []

        def query(target):
            self.assertEqual(store.writes[-1]["tasks"][target]["status"], "SENDING")
            calls.append(target)
            return response(target)

        phase, stats = run(targets, state, store, query)
        self.assertEqual((phase, stats["http_started"], stats["verified_financials"]), ("CHECKPOINT_LIMIT", 40, 40))
        self.assertEqual(run(targets, state, store, query)[0], "SLICE_SPACING")
        self.assertEqual(run(targets, state, store, query, TOMORROW)[0], "COMPLETE")
        self.assertEqual(calls, list(targets))
        self.assertEqual(run(targets, state, store, query, TOMORROW)[1]["http_started"], 0)

    def test_six_slices_stop_at_240_even_if_called_again(self):
        targets = {f"Q1:{n:08d}": [] for n in range(241)}
        state, store = ledger(), Archive()
        start = TODAY.replace(hour=0)
        calls = []
        for step in range(6):
            phase, stats = run(targets, state, store, lambda k: calls.append(k) or EMPTY,
                               start + timedelta(hours=2 * step))
            self.assertEqual((phase, stats["http_started"], stats["slice"]),
                             ("CHECKPOINT_LIMIT", 40, step + 1))
        self.assertEqual(run(targets, state, store, self.fail, start + timedelta(hours=12))[0],
                         "KST_DAILY_LIMIT")
        self.assertEqual(calls, list(targets)[:240])
        self.assertEqual(run(targets, state, store, lambda k: EMPTY, TOMORROW)[0], "COMPLETE")

    def test_legacy_daily_marker_not_reopened(self):
        state = ledger()
        state["days"][collector.day(TODAY)] = "old_run"
        self.assertEqual(run({"Q1:00000001": []}, state, Archive(), self.fail)[0], "KST_DAILY_LIMIT")
        self.assertEqual(state["days"][collector.day(TODAY)], "old_run")

    def test_verified_cutover_counts_legacy_as_first_slice(self):
        targets = {f"Q1:{n:08d}": [] for n in range(281)}
        state, store = ledger(), Archive()
        legacy = list(targets)[:40]
        state["days"][collector.CUTOVER_DAY] = collector.CUTOVER_RUN
        for key in legacy:
            state["tasks"][key] = dict(day=collector.CUTOVER_DAY, run_id=collector.CUTOVER_RUN,
                                       status="NO_DATA", sha256=sha(EMPTY))
        start = collector.CUTOVER_COMPLETED
        self.assertEqual(run(targets, state, store, self.fail, start + timedelta(hours=1))[0],
                         "SLICE_SPACING")
        calls = []
        for step in range(1, 6):
            result, stats = run(targets, state, store, lambda k: calls.append(k) or EMPTY,
                                start + timedelta(hours=2 * step))
            self.assertEqual((result, stats["http_started"], stats["slice"]),
                             ("CHECKPOINT_LIMIT", 40, step + 1))
        self.assertEqual(run(targets, state, store, self.fail, start + timedelta(hours=12))[0],
                         "KST_DAILY_LIMIT")
        self.assertEqual(calls, list(targets)[40:240])
        self.assertEqual(state["days"][collector.CUTOVER_DAY], collector.CUTOVER_RUN)

    def test_cutover_bad_legacy_evidence_stays_held(self):
        targets = {f"Q1:{n:08d}": [] for n in range(41)}
        state = ledger()
        state["days"][collector.CUTOVER_DAY] = collector.CUTOVER_RUN
        for key in list(targets)[:40]:
            state["tasks"][key] = dict(day=collector.CUTOVER_DAY, run_id=collector.CUTOVER_RUN,
                                       status="NO_DATA", sha256=sha(EMPTY))
        state["tasks"][next(iter(targets))]["status"] = "FAILED"
        self.assertEqual(run(targets, state, Archive(), self.fail, collector.CUTOVER_COMPLETED
                             + timedelta(hours=4))[0], "KST_DAILY_LIMIT")

    def test_quota_or_unclean_run_holds_remaining_slots_same_day(self):
        targets = dict.fromkeys(["Q1:00000001", "Q1:00000002"])
        later = TODAY + timedelta(hours=2)
        state, store = ledger(), Archive()
        self.assertEqual(run(targets, state, store, lambda target: raw({"status":"020"}))[0], "DART_020")
        self.assertEqual(run(targets, state, store, self.fail, later)[0], "KST_DAY_HELD")
        state["accelerated_days"][collector.day(TODAY)][0]["result"] = "STARTED"
        self.assertEqual(run(targets, state, store, self.fail, later)[0], "KST_DAY_HELD")

    def test_spacing_applies_across_kst_midnight(self):
        state, store = ledger(), Archive()
        targets = {f"Q1:{n:08d}": [] for n in range(41)}
        before = TODAY.replace(hour=14, minute=45)
        after = TODAY.replace(hour=15, minute=10)
        self.assertEqual(run(targets, state, store, lambda k: EMPTY, before)[0], "CHECKPOINT_LIMIT")
        self.assertEqual(run(targets, state, store, self.fail, after)[0], "SLICE_SPACING")

    def test_failed_item_is_not_resent_and_storage_is_reconciled(self):
        keys = ["Q1:00000001", "Q1:00000002", "H1:00000001"]
        targets = dict.fromkeys(keys)
        state, store = ledger(), Archive()
        body = response(keys[0])
        store.preserve(body)
        state["tasks"] = {keys[0]:{"status":"SAVING","sha256":sha(body)}, keys[1]:{"status":"SENDING"}}
        phase, stats = run(targets, state, store, lambda target: EMPTY if target == keys[2] else self.fail(target))
        self.assertEqual((phase, stats["http_started"]), ("COMPLETE", 1))
        self.assertEqual(Counter(r["status"] for r in store.writes[-1]["tasks"].values()),
                         {"STORED": 1, "FAILED": 1, "NO_DATA": 1})
        self.assertEqual(run(targets, ledger(), Archive(), self.fail, expired=True)[1]["http_started"], 0)

    def test_auth_hold_prevents_repeated_requests_on_new_days(self):
        targets = dict.fromkeys(["Q1:00000001", "Q1:00000002"])
        state, store = ledger(), Archive()
        self.assertEqual(run(targets, state, store, lambda target: raw({"status":"010"}))[0], "DART_010")
        result, stats = run(targets, state, store, self.fail, TOMORROW)
        self.assertEqual((result, stats["http_started"]), ("DART_AUTH_HELD", 0))

    def test_private_write_failure_prevents_source_request(self):
        class RefusesReservation(Archive):
            def save(self, state):
                if state["tasks"]:
                    raise Stop("PRIVATE_WRITE_DENIED")
                super().save(state)

        with self.assertRaisesRegex(Stop, "PRIVATE_WRITE_DENIED"):
            run({"Q1:00000001": []}, ledger(), RefusesReservation(), self.fail)
