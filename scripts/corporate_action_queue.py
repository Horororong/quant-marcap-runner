from __future__ import annotations

"""Build a review queue of possible share-count corporate actions.

Stage 1 of DART-evidenced corporate-action registration. Input is the
``history_review_candidates.csv`` written by ``krx_history_audit.py``. Each
``close_reference_return_difference`` row is a session where the raw close
change disagrees with the exchange-reported return. For a same-code share-count
event (split, consolidation, bonus issue) the existing registry contract is

    share_ratio * close / previous_close - 1 == ChangesRatio / 100

so the implied ratio is ``(1 + exchange_return) * previous_close / close``.

This module only ranks and labels candidates so that a later, rate-limited DART
lookup can look for the filing that explains each one. It never infers an event,
never writes the registry, and never changes prices, eligibility or NAV. A label
here is a hint, not evidence.
"""

from fractions import Fraction
from pathlib import Path
from typing import Iterable
import argparse
import json
import math
import sys

import pandas as pd

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, SCRIPT_DIR.as_posix())

ROOT = SCRIPT_DIR.parent
QUEUE_CONTRACT_VERSION = "1"
# ChangesRatio has two decimals in percent (1bp) and closes are tick-rounded,
# so a clean share ratio still leaves a few bp of residual.
CLEAN_RATIO_TOLERANCE_BPS = 5.0
NEAR_ONE_BAND = 0.02
MAX_DENOMINATOR = 20

QUEUE_COLUMNS = [
    "Code", "Date", "previous_date", "previous_close", "close", "exchange_return",
    "implied_ratio", "nearest_simple_ratio", "simple_ratio_error_bps", "hint",
    "registered", "corp_code", "corp_name", "corp_code_source",
]

HINTS = {
    "split_like": "implied ratio is a clean integer >= 2 (e.g. 2, 5, 10, 50)",
    "consolidation_like": "implied ratio is a clean 1/k (reverse split or capital reduction)",
    "bonus_like": "implied ratio is a clean value between 1 and 2 (e.g. 1.5, 1.2 bonus issue)",
    "near_one": "implied ratio within 2% of 1; often a small stock dividend (주식배당) or a source issue",
    "unmatched_ratio": "no clean ratio; may be a bonus issue with an odd ratio, a rights offering, or a source issue",
}


def nearest_simple_ratio(ratio: float, max_denominator: int = MAX_DENOMINATOR) -> tuple[float, float]:
    """Closest p/q (q <= max_denominator) and its error in basis points."""
    if not math.isfinite(ratio) or ratio <= 0:
        return float("nan"), float("inf")
    best = Fraction(ratio).limit_denominator(max_denominator)
    candidates = {best}
    # Large integer splits (e.g. 50:1) and 1/k consolidations.
    candidates.add(Fraction(round(ratio)) if ratio >= 1 else Fraction(1, max(1, round(1 / ratio))))
    choice = min((c for c in candidates if c > 0), key=lambda c: abs(float(c) / ratio - 1))
    return float(choice), abs(ratio / float(choice) - 1) * 1e4


def classify(ratio: float, simple: float, error_bps: float) -> str:
    if not math.isfinite(ratio) or ratio <= 0:
        return "unmatched_ratio"
    if abs(ratio - 1) <= NEAR_ONE_BAND:
        return "near_one"
    if error_bps > CLEAN_RATIO_TOLERANCE_BPS:
        return "unmatched_ratio"
    if simple >= 2 and float(simple).is_integer():
        return "split_like"
    if simple < 1 and math.isclose(1 / simple, round(1 / simple), rel_tol=0, abs_tol=1e-9):
        return "consolidation_like"
    if 1 < simple < 2:
        return "bonus_like"
    return "unmatched_ratio"


def build_queue(candidates: pd.DataFrame, corp_master: pd.DataFrame | None = None,
                registry: pd.DataFrame | None = None) -> pd.DataFrame:
    rows = candidates[candidates["kind"] == "close_reference_return_difference"].copy()
    if rows.empty:
        return pd.DataFrame(columns=QUEUE_COLUMNS)
    rows["Code"] = rows["Code"].astype(str).str.zfill(6)
    for col in ("previous_close", "close", "exchange_return"):
        rows[col] = pd.to_numeric(rows[col], errors="coerce")
    rows["implied_ratio"] = (1 + rows["exchange_return"]) * rows["previous_close"] / rows["close"]
    simple = rows["implied_ratio"].apply(nearest_simple_ratio)
    rows["nearest_simple_ratio"] = [s for s, _ in simple]
    rows["simple_ratio_error_bps"] = [e for _, e in simple]
    rows["hint"] = [classify(r, s, e) for r, s, e in
                    zip(rows["implied_ratio"], rows["nearest_simple_ratio"], rows["simple_ratio_error_bps"])]
    registered: set[tuple[str, str]] = set()
    if registry is not None and not registry.empty:
        registered = {(str(c).zfill(6), str(pd.Timestamp(d).date()))
                      for c, d in zip(registry["predecessor_code"], registry["event_date"])}
    rows["registered"] = [(c, str(pd.Timestamp(d).date())) in registered for c, d in zip(rows["Code"], rows["Date"])]
    if corp_master is not None and not corp_master.empty:
        cm = corp_master.dropna(subset=["stock_code"]).copy()
        cm["stock_code"] = cm["stock_code"].astype(str).str.strip().str.zfill(6)
        cm["corp_code"] = cm["corp_code"].astype(str).str.zfill(8)
        cm = cm.drop_duplicates("stock_code", keep="last").set_index("stock_code")
        direct = rows["Code"].map(cm["corp_code"])
        # Preferred shares (e.g. 005935) belong to the issuer of the common code ending in 0.
        common = rows["Code"].str[:5] + "0"
        via_common = common.map(cm["corp_code"]).where(rows["Code"].str[-1] != "0")
        rows["corp_code"] = direct.fillna(via_common)
        rows["corp_name"] = rows["Code"].map(cm["corp_name"]).fillna(common.map(cm["corp_name"]).where(via_common.notna()))
        rows["corp_code_source"] = ["stock_code" if pd.notna(d) else ("common_share" if pd.notna(v) else None)
                                    for d, v in zip(direct, via_common)]
    else:
        rows["corp_code"] = None
        rows["corp_name"] = None
        rows["corp_code_source"] = None
    order = {"split_like": 0, "consolidation_like": 1, "bonus_like": 2, "unmatched_ratio": 3, "near_one": 4}
    rows["_order"] = rows["hint"].map(order)
    rows = rows.sort_values(["_order", "Date", "Code"], kind="mergesort").drop(columns="_order")
    return rows.reindex(columns=QUEUE_COLUMNS).reset_index(drop=True)


def summarize(queue: pd.DataFrame) -> dict:
    return {
        "queue_contract_version": QUEUE_CONTRACT_VERSION,
        "rows": int(len(queue)),
        "by_hint": {k: int(v) for k, v in queue["hint"].value_counts().sort_index().items()},
        "registered": int(queue["registered"].sum()) if len(queue) else 0,
        "without_corp_code": int(queue["corp_code"].isna().sum()) if len(queue) else 0,
        "clean_ratio_tolerance_bps": CLEAN_RATIO_TOLERANCE_BPS,
        "hints": HINTS,
        "policy": "review queue only; labels are hints, never events; registry, prices and NAV unchanged",
    }


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build a review queue of possible share-count corporate actions")
    ap.add_argument("--candidates", type=Path, required=True,
                    help="history_review_candidates.csv from krx_history_audit.py")
    ap.add_argument("--corp-master", type=Path, default=ROOT / "data/financials/corp_master.csv")
    ap.add_argument("--registry", type=Path, default=ROOT / "config/kr_corporate_actions.csv")
    ap.add_argument("--output-dir", type=Path, required=True)
    args = ap.parse_args(list(argv) if argv is not None else None)
    candidates = pd.read_csv(args.candidates, dtype={"Code": str})
    corp_master = pd.read_csv(args.corp_master, dtype=str, encoding="utf-8-sig") if args.corp_master.exists() else None
    registry = pd.read_csv(args.registry, dtype=str) if args.registry.exists() else None
    queue = build_queue(candidates, corp_master, registry)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    queue.to_csv(args.output_dir / "corporate_action_queue.csv", index=False, encoding="utf-8-sig")
    summary = summarize(queue)
    (args.output_dir / "corporate_action_queue.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
