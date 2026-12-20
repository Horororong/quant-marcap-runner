from __future__ import annotations

import io
import os
import time
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

import pandas as pd
import requests
from krx_market_normalization import normalize_markets

# -----------------------------------------------------------------------------
# KRX individual-stock panel updater for point-in-time backtests
# -----------------------------------------------------------------------------
# Sources
# - 1995~2025 history: FinanceData/marcap yearly parquet, already stored in this
#   repository and kept immutable. The upstream repository stopped serving files
#   in December 2026 (HTTP 404), so it is only used to backfill a missing year.
# - Current year (and the year-end finalisation of the previous year): official
#   KRX Open API daily trading data, KOSPI (stk_bydd_trd) and KOSDAQ
#   (ksq_bydd_trd), fetched one trading date at a time with KRX_AUTH_KEY and
#   appended after the latest stored date. Stored rows are never rewritten.
#
# Storage policy
# - Missing historical years (1995~prior year): backfill once, then keep immutable.
# - On the first refresh after a calendar-year rollover, refresh the immediately
#   preceding year once so its final trading sessions are not missed.
# - Current year: append every KRX trading date after the latest stored date.
#   The latest stored date is fetched again and must match the stored closes,
#   which checks the KRX field mapping against the existing panel before any
#   new row is written.
# - Current-year wide matrices are regenerated for convenience; canonical
#   backtests should read yearly parquet panels.
#
# Source fields retained include OHLCV, trading amount, market cap, listed shares,
# price change, change code and daily change ratio.
# -----------------------------------------------------------------------------

REPO_ROOT = Path('.')
RAW_DIR = REPO_ROOT / 'data' / 'krx_equities' / 'yearly'
DERIVED_DIR = REPO_ROOT / 'data' / 'krx_equities' / 'derived'
STATUS_DIR = REPO_ROOT / 'data' / 'status'
RAW_DIR.mkdir(parents=True, exist_ok=True)
DERIVED_DIR.mkdir(parents=True, exist_ok=True)
STATUS_DIR.mkdir(parents=True, exist_ok=True)

START_YEAR = 1995
BASE_URL = 'https://raw.githubusercontent.com/FinanceData/marcap/master/data/marcap-{year}.parquet'

KEEP_COLUMNS = [
    'Date', 'Rank', 'Code', 'Name', 'Market', 'SourceMarket', 'Dept', 'MarketId',
    'Open', 'High', 'Low', 'Close',
    'Volume', 'Amount',
    'Changes', 'ChangeCode', 'ChangesRatio', 'ChagesRatio',
    'Marcap', 'Stocks',
]
NUMERIC_COLUMNS = [
    'Rank', 'Open', 'High', 'Low', 'Close',
    'Volume', 'Amount', 'Changes', 'ChangesRatio', 'ChagesRatio',
    'Marcap', 'Stocks',
]
STRING_COLUMNS = ['Code', 'Name', 'Market', 'Dept', 'MarketId', 'ChangeCode']

KRX_API_BASE = 'https://data-dbg.krx.co.kr/svc/apis/sto/'
KRX_ENDPOINTS = (('stk_bydd_trd', 'KOSPI'), ('ksq_bydd_trd', 'KOSDAQ'))
KRX_FIELDS = {
    'ISU_CD': 'Code', 'ISU_NM': 'Name', 'SECT_TP_NM': 'Dept',
    'TDD_OPNPRC': 'Open', 'TDD_HGPRC': 'High', 'TDD_LWPRC': 'Low', 'TDD_CLSPRC': 'Close',
    'ACC_TRDVOL': 'Volume', 'ACC_TRDVAL': 'Amount',
    'CMPPREVDD_PRC': 'Changes', 'FLUC_RT': 'ChangesRatio',
    'MKTCAP': 'Marcap', 'LIST_SHRS': 'Stocks',
}
OVERLAP_MIN_MATCH = 0.99


def _download_year(year: int) -> bytes:
    url = BASE_URL.format(year=year)
    last_error = None
    for attempt in range(1, 4):
        try:
            r = requests.get(url, timeout=180)
            r.raise_for_status()
            if len(r.content) < 1_000:
                raise RuntimeError(
                    f'Upstream parquet unexpectedly small for {year}: {len(r.content)} bytes'
                )
            return r.content
        except Exception as exc:
            last_error = exc
            print(f'WARN download failed year={year} attempt={attempt}: {exc}', flush=True)
    raise RuntimeError(f'Failed to download marcap-{year}.parquet: {last_error!r}')


def _standardize(raw: bytes) -> pd.DataFrame:
    df = pd.read_parquet(io.BytesIO(raw))
    if 'Date' not in df.columns:
        df = df.reset_index()
    if 'Date' not in df.columns:
        df = df.rename(columns={df.columns[0]: 'Date'})

    # FinanceData/marcap historically used the typo "ChagesRatio". Newer source
    # code uses "ChangesRatio". Normalize to the correctly spelled canonical name.
    if 'ChangesRatio' not in df.columns and 'ChagesRatio' in df.columns:
        df['ChangesRatio'] = df['ChagesRatio']

    missing = [c for c in ['Date', 'Code', 'Close', 'Market'] if c not in df.columns]
    if missing:
        raise RuntimeError(f'Missing required columns: {missing}')

    cols = [c for c in KEEP_COLUMNS if c in df.columns]
    df = df[cols].copy()

    # If both spellings exist, keep only the canonical spelling in our panel.
    if 'ChagesRatio' in df.columns:
        if 'ChangesRatio' not in df.columns:
            df['ChangesRatio'] = df['ChagesRatio']
        df = df.drop(columns=['ChagesRatio'])

    df['Date'] = pd.to_datetime(df['Date'], errors='coerce')
    df['Code'] = df['Code'].astype(str).str.zfill(6)
    df = normalize_markets(df)

    for c in STRING_COLUMNS:
        if c in df.columns:
            df[c] = df[c].astype('string')

    for c in NUMERIC_COLUMNS:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors='coerce')

    # KOSPI/KOSDAQ individual securities only. Preferred stocks are deliberately
    # preserved. KOSDAQ GLOBAL belongs to KOSDAQ; KONEX remains outside.
    df = df[df['Market'].isin(['KOSPI', 'KOSDAQ'])].copy()
    df = df[df['Date'].notna() & df['Code'].notna()].copy()

    # Convenience aliases matching the user's uploaded per-symbol CSV convention.
    # change: decimal return (10.66% -> 0.1066)
    # updown: source change code
    # comp: absolute price change vs prior close
    if 'ChangesRatio' in df.columns:
        df['Change'] = pd.to_numeric(df['ChangesRatio'], errors='coerce') / 100.0
    if 'ChangeCode' in df.columns:
        df['UpDown'] = df['ChangeCode']
    if 'Changes' in df.columns:
        df['Comp'] = pd.to_numeric(df['Changes'], errors='coerce')

    df = (
        df.sort_values(['Date', 'Code'])
        .drop_duplicates(['Date', 'Code'], keep='last')
        .reset_index(drop=True)
    )
    return df


def _write_year(year: int, overwrite: bool) -> dict:
    out_path = RAW_DIR / f'marcap-{year}.parquet'
    existed_before = out_path.exists()

    if existed_before and not overwrite:
        df = pd.read_parquet(out_path)
        df['Date'] = pd.to_datetime(df['Date'], errors='coerce')
        return {
            'year': year,
            'action': 'kept_existing',
            'rows': int(len(df)),
            'first_date': str(df['Date'].min().date()) if len(df) else '',
            'latest_date': str(df['Date'].max().date()) if len(df) else '',
            'unique_codes': int(df['Code'].nunique()) if 'Code' in df.columns else 0,
        }

    raw = _download_year(year)
    df = _standardize(raw)
    if df.empty:
        raise RuntimeError(f'KRX equity panel is empty for {year}')

    df.to_parquet(out_path, index=False, compression='snappy')
    return {
        'year': year,
        'action': 'overwritten_existing' if existed_before else 'backfilled_missing',
        'rows': int(len(df)),
        'first_date': str(pd.Timestamp(df['Date'].min()).date()),
        'latest_date': str(pd.Timestamp(df['Date'].max()).date()),
        'unique_codes': int(df['Code'].nunique()),
    }


class KrxNoData(Exception):
    """KRX returned an empty block: a holiday or a date not published yet."""


def _krx_get(endpoint: str, bas_dd: str) -> list[dict]:
    key = os.environ.get('KRX_AUTH_KEY', '').strip()
    if not key:
        raise RuntimeError('KRX_AUTH_KEY is not configured')
    url = KRX_API_BASE + endpoint
    last_error = None
    for attempt in range(1, 4):
        try:
            r = requests.get(
                url,
                params={'basDd': bas_dd},
                headers={'AUTH_KEY': key, 'Accept': 'application/json'},
                timeout=60,
            )
            if r.status_code in (401, 403):
                raise PermissionError(
                    f'KRX Open API refused {endpoint} (HTTP {r.status_code}); '
                    'check that KRX_AUTH_KEY is approved for this service'
                )
            r.raise_for_status()
            payload = r.json()
            rows = payload.get('OutBlock_1') if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                message = payload.get('respMsg') if isinstance(payload, dict) else None
                raise RuntimeError(f'KRX {endpoint} {bas_dd}: unexpected response {message!r}')
            if any(str(row.get('BAS_DD')) != bas_dd for row in rows):
                raise RuntimeError(f'KRX {endpoint} {bas_dd}: rows for another date')
            return rows
        except PermissionError:
            raise
        except Exception as exc:
            last_error = exc
            print(f'WARN KRX {endpoint} {bas_dd} attempt={attempt}: {exc}', flush=True)
            time.sleep(2 * attempt)
    raise RuntimeError(f'KRX Open API failed for {endpoint} {bas_dd}: {last_error!r}')


def _krx_frame(rows: list[dict], market: str, day: pd.Timestamp) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    missing = [c for c in KRX_FIELDS if c not in df.columns]
    if missing:
        raise RuntimeError(f'KRX {market} {day.date()}: missing fields {missing}')
    observed = df['MKT_NM'].astype('string').str.upper().str.strip() if 'MKT_NM' in df else None
    df = df[list(KRX_FIELDS)].rename(columns=KRX_FIELDS)
    df['Date'] = day
    for col in NUMERIC_COLUMNS:
        if col in df.columns:
            cleaned = df[col].astype(str).str.replace(',', '', regex=False).str.strip()
            df[col] = pd.to_numeric(cleaned.replace({'': None, '-': None}), errors='coerce')
    df['Market'] = market
    # Keep the observed segment label (e.g. KOSDAQ GLOBAL) as provenance when it
    # belongs to the endpoint's market; normalize_markets checks it again.
    source = observed if observed is not None else pd.Series(market, index=df.index, dtype='string')
    source = source.where(source.isin(['KOSDAQ GLOBAL']) & (market == 'KOSDAQ'), market)
    df['SourceMarket'] = source.astype('string')
    df['MarketId'] = 'STK' if market == 'KOSPI' else 'KSQ'
    dept = df['Dept'].astype('string').str.strip()
    df['Dept'] = dept.where(dept.ne(''), pd.NA)
    changes = df['Changes']
    df['ChangeCode'] = pd.Series('3', index=df.index, dtype='string')
    df.loc[changes > 0, 'ChangeCode'] = '1'
    df.loc[changes < 0, 'ChangeCode'] = '2'
    return df


def _krx_day(day: pd.Timestamp) -> pd.DataFrame:
    bas_dd = day.strftime('%Y%m%d')
    frames = []
    for endpoint, market in KRX_ENDPOINTS:
        rows = _krx_get(endpoint, bas_dd)
        if rows:
            frames.append(_krx_frame(rows, market, day))
    if not frames:
        raise KrxNoData(bas_dd)
    if len(frames) != len(KRX_ENDPOINTS):
        raise RuntimeError(f'KRX {bas_dd}: only one market published data')
    return _finish_krx_panel(pd.concat(frames, ignore_index=True))


def _finish_krx_panel(df: pd.DataFrame) -> pd.DataFrame:
    df['Code'] = df['Code'].astype(str).str.strip().str.zfill(6)
    df = normalize_markets(df)
    for c in STRING_COLUMNS:
        if c in df.columns:
            df[c] = df[c].astype('string')
    df = df[df['Close'].notna() & df['Close'].gt(0)].copy()
    # Rank is the market-cap order among KOSPI and KOSDAQ stocks on that date.
    # (The marcap archive ranked KONEX rows too, so its ranks have gaps.)
    df['Rank'] = (
        df.groupby('Date')['Marcap'].rank(ascending=False, method='first').astype('int64')
    )
    df['Stocks'] = pd.to_numeric(df['Stocks'], errors='coerce').fillna(0).astype('int64')
    df['Change'] = df['ChangesRatio'] / 100.0
    df['UpDown'] = df['ChangeCode']
    df['Comp'] = df['Changes']
    return df.sort_values(['Date', 'Code']).drop_duplicates(['Date', 'Code'], keep='last')


def _check_overlap(stored: pd.DataFrame, fetched: pd.DataFrame, day: pd.Timestamp) -> int:
    a = stored[stored['Date'] == day].set_index('Code')['Close']
    b = fetched.set_index('Code')['Close']
    common = a.index.intersection(b.index)
    if len(common) < max(100, int(0.9 * len(a))):
        raise RuntimeError(
            f'KRX overlap check {day.date()}: only {len(common)} of {len(a)} stored codes returned'
        )
    match = float((a.loc[common] == b.loc[common]).mean())
    if match < OVERLAP_MIN_MATCH:
        raise RuntimeError(f'KRX overlap check {day.date()}: close match {match:.4f}')
    print(f'KRX overlap {day.date()}: {len(common)} codes, close match {match:.4f}', flush=True)
    return len(common)


def _extend_year_from_krx(year: int, through: date, fetch_day=None) -> dict:
    """Append KRX trading dates after the latest stored date of ``year``."""
    fetch_day = fetch_day or _krx_day
    out_path = RAW_DIR / f'marcap-{year}.parquet'
    existed_before = out_path.exists()
    stored = pd.read_parquet(out_path) if existed_before else pd.DataFrame()
    if len(stored):
        stored['Date'] = pd.to_datetime(stored['Date'], errors='coerce')
        last = pd.Timestamp(stored['Date'].max()).normalize()
        _check_overlap(stored, fetch_day(last), last)
        start = last + pd.Timedelta(days=1)
    else:
        start = pd.Timestamp(year, 1, 1)
    end = min(pd.Timestamp(through), pd.Timestamp(year, 12, 31))

    new_frames = []
    pending_empty = []
    for day in pd.bdate_range(start, end):
        try:
            frame = fetch_day(day)
        except KrxNoData:
            pending_empty.append(day.date().isoformat())
            continue
        if pending_empty:
            print(f'KRX holidays/no session: {pending_empty}', flush=True)
            pending_empty = []
        new_frames.append(frame)
    if pending_empty:
        # Trailing dates are not published yet (or are holidays); the next run
        # starts again from the latest stored date and picks them up.
        print(f'KRX not published yet, retried next run: {pending_empty}', flush=True)

    added = pd.concat(new_frames, ignore_index=True) if new_frames else pd.DataFrame()
    if len(stored) and len(added):
        added = added[[c for c in stored.columns if c in added.columns]]
        combined = pd.concat([stored, added], ignore_index=True)
    else:
        combined = stored if len(stored) else added
    if combined.empty:
        raise RuntimeError(f'KRX equity panel is empty for {year}')
    if combined.duplicated(['Date', 'Code']).any():
        raise RuntimeError(f'Duplicate Date/Code rows after KRX append for {year}')
    if len(added):
        tmp = out_path.with_suffix('.parquet.tmp')
        combined.to_parquet(tmp, index=False, compression='snappy')
        os.replace(tmp, out_path)
    action = 'appended_krx' if len(added) else 'kept_existing'
    if len(added) and not existed_before:
        action = 'created_from_krx'
    return {
        'year': year,
        'action': action,
        'rows': int(len(combined)),
        'added_rows': int(len(added)),
        'added_dates': int(added['Date'].nunique()) if len(added) else 0,
        'first_date': str(pd.Timestamp(combined['Date'].min()).date()),
        'latest_date': str(pd.Timestamp(combined['Date'].max()).date()),
        'unique_codes': int(combined['Code'].nunique()),
    }


def _write_wide(df: pd.DataFrame, value_col: str, filename: str) -> None:
    if value_col not in df.columns:
        return
    wide = df.pivot(index='Date', columns='Code', values=value_col).sort_index()
    wide.to_csv(DERIVED_DIR / filename, encoding='utf-8-sig')


def main() -> None:
    now_utc = datetime.now(timezone.utc)
    now_kst = now_utc + timedelta(hours=9)
    current_year = now_kst.year

    # Detect the first run after a calendar-year rollover. The previous year may
    # have received its final trading session after our last December refresh, so
    # finalize it exactly once when the pipeline moves into the new year.
    previous_pipeline_year = None
    status_path = STATUS_DIR / 'krx_equities_status.csv'
    if status_path.exists():
        try:
            old_status = pd.read_csv(status_path)
            if len(old_status):
                if 'current_year' in old_status.columns:
                    previous_pipeline_year = int(old_status.iloc[-1]['current_year'])
                elif 'year' in old_status.columns:
                    previous_pipeline_year = int(old_status.iloc[-1]['year'])
        except Exception as exc:
            print(f'WARN could not read previous status year: {exc}', flush=True)

    rollover_refresh_previous_year = (
        previous_pipeline_year is None or previous_pipeline_year < current_year
    )

    manifest_rows = []

    # KRX publishes a trading date after the close; asking for today returns
    # nothing until then, which is treated as "not published yet".
    through = now_kst.date()

    # 1) Historical years are immutable. A missing year can only come from the
    # FinanceData/marcap archive. At year rollover, the previous year receives
    # its final sessions from KRX once.
    for year in range(START_YEAR, current_year):
        finalize = year == current_year - 1 and rollover_refresh_previous_year
        print(f'HISTORY {year} finalize_from_krx={finalize}', flush=True)
        if not (RAW_DIR / f'marcap-{year}.parquet').exists():
            manifest_rows.append(_write_year(year, overwrite=False))
        elif finalize:
            manifest_rows.append(_extend_year_from_krx(year, through))
        else:
            manifest_rows.append(_write_year(year, overwrite=False))

    # 2) Current year: append KRX trading dates after the latest stored date.
    print(f'CURRENT {current_year}', flush=True)
    manifest_rows.append(_extend_year_from_krx(current_year, through))

    current_path = RAW_DIR / f'marcap-{current_year}.parquet'
    current_df = pd.read_parquet(current_path)
    current_df['Date'] = pd.to_datetime(current_df['Date'], errors='coerce')

    latest_date = pd.Timestamp(current_df['Date'].max())
    first_date = pd.Timestamp(current_df['Date'].min())

    # Biweekly refresh means an age of up to roughly 14 days can be intentional.
    # Fail only if upstream freshness exceeds 21 calendar days.
    age_days = (pd.Timestamp(now_kst.date()) - latest_date.normalize()).days
    if age_days > 21:
        raise RuntimeError(
            f'Upstream KRX equity data is stale: latest={latest_date.date()}, age_days={age_days}'
        )

    # Current-year convenience matrices. Historical research should use the
    # yearly PIT panel so securities that later disappear remain available.
    _write_wide(current_df, 'Open', 'open_daily.csv')
    _write_wide(current_df, 'Close', 'close_daily.csv')
    _write_wide(current_df, 'Volume', 'volume_daily.csv')
    _write_wide(current_df, 'Amount', 'amount_daily.csv')
    _write_wide(current_df, 'Marcap', 'marcap_daily.csv')
    _write_wide(current_df, 'Stocks', 'shares_daily.csv')

    latest_cross_section = current_df[current_df['Date'] == latest_date].copy()
    latest_market_counts = latest_cross_section.groupby('Market')['Code'].nunique().to_dict()

    manifest = pd.DataFrame(manifest_rows).sort_values('year')
    manifest['updated_at_utc'] = now_utc.isoformat()
    manifest.to_csv(
        STATUS_DIR / 'krx_equities_manifest.csv',
        index=False,
        encoding='utf-8-sig',
    )

    all_year_files = sorted(RAW_DIR.glob('marcap-*.parquet'))
    status = pd.DataFrame([{
        'status': 'OK',
        'source': 'KRX Open API (current year); FinanceData/marcap archive (history)',
        'history_start_year': START_YEAR,
        'current_year': current_year,
        'year_files_present': len(all_year_files),
        'first_date_current_year': first_date.date().isoformat(),
        'latest_date': latest_date.date().isoformat(),
        'age_days': int(age_days),
        'rows_current_year': int(len(current_df)),
        'unique_codes_current_year': int(current_df['Code'].nunique()),
        'latest_cross_section_rows': int(len(latest_cross_section)),
        'latest_kospi_codes': int(latest_market_counts.get('KOSPI', 0)),
        'latest_kosdaq_codes': int(latest_market_counts.get('KOSDAQ', 0)),
        'duplicate_date_code_rows': int(current_df.duplicated(['Date', 'Code']).sum()),
        'missing_close_rows': int(current_df['Close'].isna().sum()),
        'refresh_policy': 'biweekly; historical years immutable; current year appended from KRX',
        'updated_at_utc': now_utc.isoformat(),
    }])
    status.to_csv(
        STATUS_DIR / 'krx_equities_status.csv',
        index=False,
        encoding='utf-8-sig',
    )

    print(manifest.tail(5).to_string(index=False), flush=True)
    print(status.to_string(index=False), flush=True)


if __name__ == '__main__':
    main()
