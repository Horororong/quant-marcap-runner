from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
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
    stats = dict(run_id="1", http_started=0, verified_responses=0, verified_financials=0)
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
        self.assertEqual(run(targets, state, store, query)[0], "KST_DAILY_LIMIT")
        self.assertEqual(run(targets, state, store, query, TOMORROW)[0], "COMPLETE")
        self.assertEqual(calls, list(targets))
        self.assertEqual(run(targets, state, store, query, TOMORROW)[1]["http_started"], 0)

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
