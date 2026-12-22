# Natural-language request compiler (v1)

`scripts/strategy_nl_compiler.py` turns a Korean strategy request into a Strategy
DSL document, or into an explicit list of what is missing. It is the
"natural language -> deterministic canonical interpretation -> Strategy DSL" step
of AGENTS.md section 17. It does no free-form NLP and no model reasoning.

```bash
python scripts/strategy_nl_compiler.py "코스닥에서 PBR 낮은 20종목, 2015년부터 2024년까지 4월과 10월에 리밸런싱, 코스피 대비" --write /tmp/nl.json
python scripts/strategy_dsl_runner.py /tmp/nl.json   # checked run: preflight, NAV, CURRENT report
```

## Result statuses

| status | exit | meaning |
|---|---|---|
| `ok` | 0 | `strategy` holds a DSL document that already passed `StrategySpec.from_dict` |
| `capability_gap` | 2 | the request asks for something the DSL cannot represent (stop loss, cap weighting, index-constituent universe, ETF, dividend factor, OR conditions, weekly rebalance ...) |
| `needs_clarification` | 5 | a phrase is ambiguous (bare `모멘텀`, `PER`, `가치지표`, a factor without direction) or could not be read |

Every result lists `interpretation` (phrase -> meaning), `assumptions` (every
default that was filled in) and `gaps`. Unknown words are reported as gaps; they
are never dropped silently. Ambiguous gaps carry the registered `options`.

## What it reads

- Factors: only the registered aliases in `strategy_dsl_aliases.py`, with a
  direction word next to them (`PBR 낮은`, `저PBR`, `분기 ROE 높고`, `시가총액 하위`).
  Fixed-direction aliases (`소형주`, `3개월 저변동성`) need no direction.
  Several factors are combined with equal weight 1.0.
- Universe: markets (`코스피`, `코스닥`; default both), `시가총액/거래대금 상위|하위 N% (제외)`,
  `시가총액/거래대금 N억/조 이상|초과|이하|미만`.
- Portfolio: `N개`, `N종목` (default 20) or `10분위`.
- Rebalance: `매월`, `분기`, `반기`, `N개월마다`, explicit months (`4월과 10월`). Default:
  4/10 when a DART factor is used, otherwise quarterly. DART factors in other months
  set `dart_period_policy=latest_disclosed_quarter` (disclosed as an assumption).
- Period: `2015~2020`, `2015년부터 2020년까지`, `2018년 3월부터 2019년 6월까지`,
  `최근 3년`, a single year. Default: last 5 years to the latest KRX session in the
  repository. A requested end after that session is clamped and the clamp is
  listed in `assumptions`.
- Benchmark: `코스피 대비`, `벤치마크 코스닥150` (price index, no dividends).
- Initial capital: `초기 자금 5000만원` (default KRW 10,000,000).
- Costs: repository default fixed-bps `base` scenario, or `거래비용 없이` for `gross` only.

## Boundaries

- The compiler only produces DSL. Data readiness is decided by preflight and the
  checked runner (`data_gap` vs `capability_gap` stay distinct).
- The same normalized request text and the same `--data-end` produce the same DSL
  and fingerprint. Relative periods depend on the repository's latest KRX session.
- Tests: `python scripts/test_strategy_nl_compiler.py` (also run in the Strategy DSL CI workflow).

## Local web screen

```bash
python scripts/nl_backtest_server.py          # then open http://127.0.0.1:8765
```

- Type a Korean request, or build one from drop-downs (market, factors with direction,
  number of stocks, rebalance, years, benchmark). The page shows what was read, every
  default that was filled in, and clickable options for ambiguous phrases.
- **백테스트 실행** compiles the request again on the server and runs the ordinary checked
  runner (`strategy_dsl_runner.py`, automatic preflight, PIT execution, CURRENT report)
  with one requested-period report over the whole requested window.
  Results show the canonical `metrics_CURRENT.csv` rows and link to `report_CURRENT.html`.
  The page computes no metrics itself.
- Runs are kept under `results/nl_ui/runs/<run_id>/` (ignored by git): the request,
  the compiled DSL, the runner log and the full run directory.
- Safety boundaries: listens on 127.0.0.1 only, one backtest at a time, never executes
  DSL that did not come from the compiler, serves files only from its own run directories.
- Tests: `python scripts/test_nl_backtest_server.py`.
