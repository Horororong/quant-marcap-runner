"""FRED download: official API with key, CSV fallback, stored-file fallback."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fred_source  # noqa: E402
import download_long_proxy_inputs as proxy  # noqa: E402


class Resp:
    def __init__(self, status, payload=None, text=''):
        self.status_code, self.payload, self.text = status, payload, text

    def json(self):
        return self.payload


class FredSource(unittest.TestCase):
    def test_api_with_key(self):
        payload = {'observations': [{'date': '1969-12-31', 'value': '1'}, {'date': '2026-12-18', 'value': '4.1'},
                                    {'date': '2026-12-19', 'value': '.'}]}
        with patch.dict('os.environ', {'FRED_API_KEY': 'k'}), \
                patch.object(fred_source.requests, 'get', return_value=Resp(200, payload)) as get:
            df = fred_source.fetch_fred('DGS10')
        self.assertEqual(get.call_args.args[0], fred_source.API_URL)
        self.assertEqual(list(df.columns), ['Date', 'DGS10'])
        self.assertEqual(len(df), 2)
        self.assertEqual(df.DGS10.iloc[0], 4.1)

    def test_api_error_hides_key(self):
        with patch.dict('os.environ', {'FRED_API_KEY': 'secret-key'}), \
                patch.object(fred_source.requests, 'get', return_value=Resp(400, {})):
            with self.assertRaises(RuntimeError) as ctx:
                fred_source.fetch_fred('DGS10')
        self.assertNotIn('secret-key', str(ctx.exception))

    def test_csv_without_key(self):
        csv = 'observation_date,DGS10\n2026-12-18,4.1\n'
        with patch.dict('os.environ', {'FRED_API_KEY': ''}), \
                patch.object(fred_source.requests, 'get', return_value=Resp(200, text=csv)):
            self.assertEqual(fred_source.fetch_fred('DGS10').DGS10.iloc[-1], 4.1)
        with patch.dict('os.environ', {'FRED_API_KEY': ''}), \
                patch.object(fred_source.requests, 'get', return_value=Resp(403)):
            self.assertRaises(RuntimeError, fred_source.fetch_fred, 'DGS10')

    def test_proxy_keeps_stored_file_on_failure(self):
        with tempfile.TemporaryDirectory() as td, patch.object(proxy, 'OUTPUT_DIR', Path(td)), \
                patch.object(proxy, 'fetch_fred', side_effect=RuntimeError('FRED CSV HTTP 403')):
            stored = Path(td) / 'US_10Y_YIELD.csv'
            stored.write_text('Date,Value\n2026-09-17,4.94\n')
            proxy.download_fred_series('DGS10', 'US_10Y_YIELD.csv')
            self.assertEqual(stored.read_text(), 'Date,Value\n2026-09-17,4.94\n')
            self.assertRaises(RuntimeError, proxy.download_fred_series, 'DGS30', 'US_30Y_YIELD.csv')

    def test_proxy_writes_value_column(self):
        import pandas as pd
        frame = pd.DataFrame({'Date': pd.to_datetime(['2026-12-18']), 'DGS10': [4.1]})
        with tempfile.TemporaryDirectory() as td, patch.object(proxy, 'OUTPUT_DIR', Path(td)), \
                patch.object(proxy, 'fetch_fred', return_value=frame):
            proxy.download_fred_series('DGS10', 'US_10Y_YIELD.csv')
            out = pd.read_csv(Path(td) / 'US_10Y_YIELD.csv', encoding='utf-8-sig')
        self.assertEqual(list(out.columns), ['Date', 'Value'])
        self.assertEqual(out.Value.iloc[0], 4.1)


if __name__ == '__main__':
    unittest.main()
