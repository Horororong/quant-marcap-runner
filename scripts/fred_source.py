"""FRED series download shared by the market-data workflows.

FRED's graph CSV endpoint (fredgraph.csv) began refusing GitHub-hosted runners
with HTTP 403 in December 2026. When FRED_API_KEY is configured, series come
from the official FRED API (api.stlouisfed.org) instead; without a key the old
CSV endpoint is still tried so local runs keep working where it is allowed.
"""
from __future__ import annotations

import io
import os

import pandas as pd
import requests

API_URL = 'https://api.stlouisfed.org/fred/series/observations'
CSV_URL = 'https://fred.stlouisfed.org/graph/fredgraph.csv'


def fetch_fred(series_id: str, start: str = '1970-01-01', timeout: int = 60) -> pd.DataFrame:
    """Return a frame with columns Date and ``series_id`` (missing values as NaN)."""
    key = os.environ.get('FRED_API_KEY', '').strip()
    if key:
        r = requests.get(
            API_URL,
            params={'series_id': series_id, 'api_key': key, 'file_type': 'json',
                    'observation_start': start},
            timeout=timeout,
        )
        if r.status_code != 200:
            # Never echo the request URL: it carries the API key.
            raise RuntimeError(f'FRED API HTTP {r.status_code} for {series_id}')
        rows = r.json().get('observations')
        if not isinstance(rows, list):
            raise RuntimeError(f'FRED API returned no observations list for {series_id}')
        df = pd.DataFrame(rows, columns=['date', 'value']).rename(
            columns={'date': 'Date', 'value': series_id})
    else:
        r = requests.get(CSV_URL, params={'id': series_id}, timeout=timeout)
        if r.status_code != 200:
            raise RuntimeError(
                f'FRED CSV HTTP {r.status_code} for {series_id}; set FRED_API_KEY to use the official API')
        df = pd.read_csv(io.StringIO(r.text))
        df = df.rename(columns={df.columns[0]: 'Date', df.columns[1]: series_id})
    df['Date'] = pd.to_datetime(df['Date'], errors='coerce')
    df[series_id] = pd.to_numeric(df[series_id], errors='coerce')
    df = df.dropna(subset=['Date'])
    df = df[df['Date'] >= pd.Timestamp(start)].sort_values('Date').drop_duplicates('Date')
    if df.empty or df[series_id].notna().sum() == 0:
        raise RuntimeError(f'FRED returned no data for {series_id}')
    return df.reset_index(drop=True)
