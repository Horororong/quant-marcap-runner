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

## Stage 2: filing lookup

`scripts/collect_corporate_action_filings.py` makes one OpenDART disclosure-search
call (`list.json`, one more per extra page) per pending queue row, over the 180 days
up to the candidate session, and keeps only titles that match a fixed table:
bonus issue, stock dividend, split, consolidation, capital reduction, and, for the
reviewer only, rights offering, combined rights/bonus issue, merger, share exchange
and company split. Results go to `data/corporate_actions/dart_filing_evidence.csv`
(receipt number, receipt date, title, type, DART viewer URL). Registered rows are
skipped; rows without a `corp_code` are recorded without a call.

- **Cap:** at most 200 calls per run, one scheduled run per day
  (`.github/workflows/collect-corporate-action-filings.yml`, 14:15 KST). The workflow
  refuses a cap above 200. A DART rate-limit answer or a transport error stops the run
  and keeps earlier progress; the next run resumes where it stopped.
- **Order:** clean split-like, consolidation-like, bonus-like, near-one, then unmatched;
  most recent sessions first within each.
- **Scale:** 2000-2025 gives 8,550 candidates (1,071 split-like, 527 consolidation-like,
  788 bonus-like, 534 near-one, 5,630 unmatched; 136 without a `corp_code`). At
  200 calls a day the clean-ratio rows take about two weeks and the rest about six more.
- The API key comes from the `DART_API_KEY` Actions secret and is never written to
  files or logs (exception texts are not printed because request URLs carry the key).
