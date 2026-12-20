"""KRX Open API current-year source: mapping, append and fail-closed checks."""
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_krx_equities_daily as u  # noqa: E402


def row(day, code, name, market, close, change, sect=''):
    return {
        'BAS_DD': day, 'ISU_CD': code, 'ISU_NM': name, 'MKT_NM': market, 'SECT_TP_NM': sect,
        'TDD_CLSPRC': str(close), 'CMPPREVDD_PRC': str(change), 'FLUC_RT': '1.00',
        'TDD_OPNPRC': str(close), 'TDD_HGPRC': str(close), 'TDD_LWPRC': str(close),
        'ACC_TRDVOL': '1,000', 'ACC_TRDVAL': '5000000', 'MKTCAP': str(close * 1000), 'LIST_SHRS': '1000',
    }


CODES = [f'{i:06d}' for i in range(1, 201)]


def fake_day(prices, missing=()):
    def fetch(day):
        bas = day.strftime('%Y%m%d')
        if bas in missing or bas not in prices:
            raise u.KrxNoData(bas)
        kospi = [row(bas, c, f'K{c}', 'KOSPI', prices[bas] + i, 1) for i, c in enumerate(CODES[:100])]
        kosdaq = [row(bas, c, f'Q{c}', 'KOSDAQ GLOBAL' if i == 0 else 'KOSDAQ', prices[bas] + 100 + i, -1, '우량기업부')
                  for i, c in enumerate(CODES[100:])]
        frames = [u._krx_frame(kospi, 'KOSPI', day), u._krx_frame(kosdaq, 'KOSDAQ', day)]
        return u._finish_krx_panel(pd.concat(frames, ignore_index=True))
    return fetch


class KrxOpenApiSource(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.patch = patch.object(u, 'RAW_DIR', self.dir)
        self.patch.start()
        base = fake_day({'20261201': 1000})(pd.Timestamp('2026-12-01'))
        base.to_parquet(self.dir / 'marcap-2026.parquet', index=False)
        self.original = (self.dir / 'marcap-2026.parquet').read_bytes()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_mapping(self):
        df = fake_day({'20261202': 2000})(pd.Timestamp('2026-12-02'))
        self.assertEqual(set(df.Market), {'KOSPI', 'KOSDAQ'})
        self.assertEqual(df[df.Code.eq(CODES[100])].SourceMarket.iloc[0], 'KOSDAQ GLOBAL')
        self.assertTrue(df[df.Market.eq('KOSPI')].Dept.isna().all())
        self.assertEqual(df.Volume.iloc[0], 1000)
        self.assertEqual(set(df.ChangeCode), {'1', '2'})
        self.assertEqual(df.Rank.min(), 1)
        self.assertEqual(df.sort_values('Marcap', ascending=False).Rank.iloc[0], 1)

    def test_append_after_latest_with_holiday_and_trailing(self):
        prices = {'20261201': 1000, '20261202': 1010, '20261204': 1020}
        result = u._extend_year_from_krx(2026, date(2026, 12, 7), fetch_day=fake_day(prices))
        self.assertEqual(result['action'], 'appended_krx')
        self.assertEqual(result['added_dates'], 2)
        panel = pd.read_parquet(self.dir / 'marcap-2026.parquet')
        self.assertEqual(sorted(panel.Date.dt.strftime('%Y%m%d').unique()), ['20261201', '20261202', '20261204'])
        self.assertFalse(panel.duplicated(['Date', 'Code']).any())
        again = u._extend_year_from_krx(2026, date(2026, 12, 7), fetch_day=fake_day(prices))
        self.assertEqual(again['action'], 'kept_existing')

    def test_overlap_mismatch_keeps_file(self):
        with self.assertRaises(RuntimeError):
            u._extend_year_from_krx(2026, date(2026, 12, 7),
                                    fetch_day=fake_day({'20261201': 5000, '20261202': 1010}))
        self.assertEqual((self.dir / 'marcap-2026.parquet').read_bytes(), self.original)

    def test_new_year_file(self):
        result = u._extend_year_from_krx(2027, date(2027, 1, 6),
                                         fetch_day=fake_day({'20270104': 1000, '20270105': 1001}))
        self.assertEqual(result['action'], 'created_from_krx')
        self.assertEqual(result['first_date'], '2027-01-04')

    def test_get_rejects_bad_responses(self):
        class Resp:
            def __init__(self, status, payload):
                self.status_code, self.payload = status, payload
            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(self.status_code)
            def json(self):
                return self.payload
        with patch.dict('os.environ', {'KRX_AUTH_KEY': 'x'}), patch.object(u.time, 'sleep'):
            with patch.object(u.requests, 'get', return_value=Resp(401, {})):
                self.assertRaises(PermissionError, u._krx_get, 'stk_bydd_trd', '20261202')
            with patch.object(u.requests, 'get', return_value=Resp(200, {'respMsg': 'Unauthorized'})):
                self.assertRaises(RuntimeError, u._krx_get, 'stk_bydd_trd', '20261202')
            with patch.object(u.requests, 'get', return_value=Resp(200, {'OutBlock_1': [{'BAS_DD': '20261201'}]})):
                self.assertRaises(RuntimeError, u._krx_get, 'stk_bydd_trd', '20261202')
            with patch.object(u.requests, 'get', return_value=Resp(200, {'OutBlock_1': []})):
                self.assertEqual(u._krx_get('stk_bydd_trd', '20261202'), [])
        with patch.dict('os.environ', {'KRX_AUTH_KEY': ''}):
            self.assertRaises(RuntimeError, u._krx_get, 'stk_bydd_trd', '20261202')


if __name__ == '__main__':
    unittest.main()
