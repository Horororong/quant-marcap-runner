# DART-evidenced corporate-action registration

Goal: register share-count corporate actions (splits, consolidations, bonus issues,
stock dividends, capital reductions) in `config/kr_corporate_actions.csv` only with
official filing evidence, so that broad strategies stop failing at the held-return
guard. The owner approved starting this with a small daily DART call limit
(2026-12-22). Nothing here relaxes the held-return guard or the registry contract.

## Stages

1. **Review queue (no API calls)** — `scripts/corporate_action_queue.py`.
   Reads `history_review_candidates.csv` from `krx_history_audit.py` and, for each
   session where the raw close change disagrees with the exchange return, computes
   the implied share ratio `(1 + exchange_return) * previous_close / close`, the
   nearest clean ratio and a hint (`split_like`, `consolidation_like`, `bonus_like`,
   `near_one`, `unmatched_ratio`). It maps codes to DART `corp_code` (preferred shares
   via their common code) and marks rows already in the registry. Hints are never
   events.
2. **Filing lookup (rate limited)** — DART disclosure search per queued candidate,
   at most 200 calls per day, recorded as evidence staging only.
3. **Promotion (reviewed PR)** — a candidate enters the registry only when the
   filing's stated ratio and dates agree with the observed exchange return within the
   existing 1bp contract and `corporate_action_reconciliation.py` passes. Each batch
   is proposed as a pull request for the owner to merge.

```bash
python scripts/krx_history_audit.py --start 2015-01-01 --end 2024-12-31 --output-dir /tmp/audit
python scripts/corporate_action_queue.py --candidates /tmp/audit/history_review_candidates.csv --output-dir /tmp/queue
```

First run, 2015-2024 (local, 2026-12-22): 2,916 candidates; 367 split-like,
182 consolidation-like, 245 bonus-like, 251 near-one (for example yearly ~2% stock
dividends), 1,871 unmatched; 6 already registered; 103 without a `corp_code` in
`corp_master.csv` (mostly delisted codes).
