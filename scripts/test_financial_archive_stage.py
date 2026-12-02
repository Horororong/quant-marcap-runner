import gzip
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

import financial_archive_stage as stage
import financial_archive_resume as resume
from financial_bulk_source import BulkMaintenance, Catalogue, OfficialRedirect


class ArchiveTests(unittest.TestCase):
    def test_modern_keeps_original_and_correction_as_distinct_receipts(self):
        with TemporaryDirectory() as directory:
            file = Path(directory) / "source.csv.gz"
            with gzip.open(file, "wt", encoding="utf-8") as out:
                out.write("rcept_no,corp_code,_stock_code,bsns_year,reprt_code,_fs_div_requested,_filing_date,sj_div,thstrm_amount\n")
                for receipt in ("20210517000001", "20210519000002"):
                    out.write(f"{receipt},00000001,12345A,2021,11013,OFS,{receipt[:8]},SCE,-\n")
            groups, _, rejected = stage.modern_rows(file, {"12345A":[("2020-01-01","2022-01-01","KOSDAQ")]})
            self.assertEqual(rejected, 0)
            self.assertEqual(len(groups), 2)
            self.assertEqual([x[4:7] for x in groups], [("2021","Q1","OFS")]*2)
            self.assertEqual([x[-2] for x in groups], [8, 8])

    def test_unknown_scope_stays_unknown(self):
        with TemporaryDirectory() as directory:
            file = Path(directory) / "source.csv.gz"
            with gzip.open(file, "wt") as out:
                out.write("rcept_no,corp_code,stock_code,bsns_year,reprt_code,sj_div\n"
                          "20210517000001,00000001,12345A,2021,11013,CF\n")
            groups, _, _ = stage.modern_rows(file, {})
            self.assertEqual((groups[0][3], groups[0][6]), ("",""))

    def test_archive_member_receipt_and_all_raw_cells(self):
        with TemporaryDirectory() as directory:
            receipt = "20140328000162"
            file = Path(directory) / (receipt+".zip")
            with ZipFile(file, "w") as z:
                z.writestr(receipt+".xml", "<DOCUMENT><TITLE>연결자본변동표</TITLE>"
                           "<TABLE><TR><TD>과목</TD><TD>당기</TD></TR>"
                           "<TR><TD>이익잉여금</TD><TD>-</TD></TR></TABLE></DOCUMENT>")
            reports, tables, rejected = stage.native_rows(file, {}, stage.file_digest(file))
            self.assertEqual(rejected, 0)
            self.assertEqual(reports[0][-2:], (8,2))
            self.assertEqual(tables[0][4:6], ("CFS","SCE"))
            self.assertIn(b'"lines":["-"]', gzip.decompress(tables[0][-1]))
            wrong = file.with_name("20140328000163.zip")
            file.rename(wrong)
            with self.assertRaisesRegex(ValueError, "RECEIPT_MEMBER_MISMATCH"):
                stage.native_rows(wrong, {}, stage.file_digest(wrong))

    def test_catalogue_path_returns_only_limited_fields(self):
        parser = Catalogue()
        parser.feed('<a onclick="fileDown(\'2026\', \'Q1\')">파일</a>')
        self.assertIn(("fileDown", ("2026", "Q1")), parser.period_scripts)

    def test_catalogue_stops_at_maintenance_notice(self):
        with self.assertRaises(BulkMaintenance):
            OfficialRedirect().redirect_request(None, None, 302, "", None, "https://opendart.fss.or.kr/notice.jsp")

    def test_lanes_interleave_within_their_own_limits(self):
        with patch.dict(resume.SLICE, {kind: 1 for kind in resume.SLICE}):
            pending = {kind: [{"id": "first"}, {"id": "next"}] for kind in resume.SLICE}
            self.assertEqual(list(resume.interleave(pending)), [(kind, {"id": "first"}) for kind in resume.SLICE])

    def test_checkpoint_counts_require_durable_ledger(self):
        entry = {"kind": "full_history", "source": {"id": "test"}, "status": "INDEXED"}
        metrics = {"unprocessed_retained_inputs": {"full_history": 1}, "retained_inputs_processed": {},
                   "committed_checkpoints": 0}
        store = Mock()
        store.save.side_effect = ValueError("write failed")
        with patch.object(resume.gh, "content", side_effect=resume.gh.Missing("not yet stored")):
            with self.assertRaisesRegex(ValueError, "write failed"):
                resume.checkpoint(store, None, {"tasks": {}}, [entry], metrics)
        self.assertEqual(store.method_calls[0][0], "put")
        self.assertEqual(metrics["committed_checkpoints"], 0)
        self.assertEqual(metrics["unprocessed_retained_inputs"], {"full_history": 1})


if __name__ == "__main__":
    unittest.main()
