"""Offline regression checks for opt-in NCAV queue diagnostics."""
import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.ncav_collection_queue import run


class Stop(RuntimeError):
    pass


class FailureStageTests(unittest.TestCase):
    def exercise(self, fail_at, *, enabled=True):
        tasks = [{"endpoint": "document.xml", "receipt": f"{n:014d}"} for n in (1, 2)]
        plan = dict(grant_id="offline-test", tasks=tasks, max_http=2, max_runs=2,
                    valid_from="2026-01-01T00:00:00+00:00", valid_until="2027-01-01T00:00:00+00:00")
        calls = []
        private_calls = []
        secret = "synthetic token and raw URL must not be logged"
        def transport(task):
            calls.append(task["receipt"])
            if fail_at == "source_fetch_or_parse":
                raise Stop(secret)
            if fail_at == "response_validation":
                return {"status": "INVALID", "body": b"offline"}
            return {"status": "STORED", "body": b"offline"}
        def preserve(body):
            private_calls.append(body)
            if fail_at == "private_response_preservation":
                raise Stop(secret)
        real_replace = __import__("os").replace
        def replace(src, dst):
            if fail_at == "local_response_write" and Path(dst).suffix == ".bin":
                raise OSError(secret)
            return real_replace(src, dst)
        with TemporaryDirectory() as tmp, patch("scripts.ncav_collection_queue.os.replace", side_effect=replace):
            result = run(plan, tmp, approved=True, transport=transport,
                         acquire_shared_day=lambda *_: None, max_http=2,
                         now=datetime(2026, 12, 1, tzinfo=timezone.utc),
                         preserve=preserve, record_failure_stage=enabled)
            ledger = (Path(tmp) / "ledger.json").read_text()
        self.assertNotIn(secret, ledger + json.dumps(result))
        self.assertNotIn("offline", json.dumps(result))
        return result, json.loads(ledger), calls, private_calls

    def test_stages_still_hold_after_one_charged_attempt(self):
        for stage in ("source_fetch_or_parse", "response_validation",
                      "local_response_write", "private_response_preservation"):
            with self.subTest(stage=stage):
                result, ledger, calls, private_calls = self.exercise(stage)
                self.assertEqual(result["failure_stage"], stage)
                self.assertEqual(result["status"], "STOP_FAILURE")
                self.assertEqual(result["remaining_unrequested"], 1)
                self.assertEqual(result["http"], 1)
                self.assertEqual(ledger["used_http"], 1)
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(private_calls), int(stage == "private_response_preservation"))
                row, = ledger["tasks"].values()
                self.assertEqual(row["status"], "FAILED")
                self.assertEqual(row["failure_stage"], stage)
                self.assertNotIn("response_file", row)
                self.assertNotIn("sha256", row)

    def test_other_callers_keep_previous_output(self):
        result, ledger, *_ = self.exercise("private_response_preservation", enabled=False)
        self.assertNotIn("failure_stage", result)
        self.assertNotIn("failure_stage", next(iter(ledger["tasks"].values())))

    def test_success_has_no_failure_stage(self):
        result, ledger, calls, _ = self.exercise(None)
        self.assertEqual(result["status"], "NORMAL_EXIT")
        self.assertNotIn("failure_stage", result)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(row["status"] == "STORED" for row in ledger["tasks"].values()))


if __name__ == "__main__":
    unittest.main()
