# Eval summary: 2026-11-14-targeted iteration 4

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5
- skill: skills/mockyard sha256:69bd747a8f27306b (snapshot taken at the start of the pass, used by every run)
- mockyard venv: ~/.cache/mockyard-evals/venv-de18cf53d5f4f55b-py3.14 (source digest de18cf53d5f4f55b)
- budget: 0.121 of 0.45 USD
- skipped (budget): none

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| mock/from-source-error-paths | haiku | with_skill | 3 | 3/3 | 1.00 | 27.3 | 0.040 | 227 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| mock/from-source-error-paths haiku with_skill #1 | yes | 27 | 0.039 (reported) | 168 |  |  |
| mock/from-source-error-paths haiku with_skill #2 | yes | 28 | 0.038 (reported) | 166 |  |  |
| mock/from-source-error-paths haiku with_skill #3 | yes | 27 | 0.043 (reported) | 346 |  |  |

Total cost: 0.121 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
