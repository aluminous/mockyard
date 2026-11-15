# Eval summary: 2026-11-14-targeted iteration 1

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5, sonnet=claude-sonnet-5-5
- skill: skills/mockyard sha256:69bd747a8f27306b (snapshot taken at the start of the pass, used by every run)
- mockyard venv: ~/.cache/mockyard-evals/venv-de18cf53d5f4f55b-py3.14 (source digest de18cf53d5f4f55b)
- budget: 2.338 of 2.2 USD
- skipped (budget): none

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| mock/capture-paged-detail | haiku | with_skill | 3 | 3/3 | 1.00 | 32.3 | 0.042 | 184 |
| mock/capture-paged-detail | haiku | without_skill | 3 | 3/3 | 1.00 | 44.0 | 0.067 | 240 |
| mock/capture-paged-detail | sonnet | with_skill | 3 | 3/3 | 1.00 | 16.0 | 0.292 | 79 |
| mock/capture-paged-detail | sonnet | without_skill | 3 | 3/3 | 1.00 | 19.3 | 0.378 | 106 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| mock/capture-paged-detail haiku without_skill #1 | yes | 39 | 0.052 (reported) | 209 |  |  |
| mock/capture-paged-detail haiku without_skill #2 | yes | 53 | 0.096 (reported) | 293 |  |  |
| mock/capture-paged-detail haiku without_skill #3 | yes | 40 | 0.052 (reported) | 218 |  |  |
| mock/capture-paged-detail haiku with_skill #1 | yes | 39 | 0.049 (reported) | 224 |  |  |
| mock/capture-paged-detail haiku with_skill #2 | yes | 30 | 0.036 (reported) | 163 |  |  |
| mock/capture-paged-detail haiku with_skill #3 | yes | 28 | 0.040 (reported) | 164 |  |  |
| mock/capture-paged-detail sonnet without_skill #1 | yes | 20 | 0.362 (reported) | 102 |  |  |
| mock/capture-paged-detail sonnet without_skill #2 | yes | 20 | 0.384 (reported) | 108 |  |  |
| mock/capture-paged-detail sonnet without_skill #3 | yes | 18 | 0.388 (reported) | 108 |  |  |
| mock/capture-paged-detail sonnet with_skill #1 | yes | 15 | 0.280 (reported) | 74 |  |  |
| mock/capture-paged-detail sonnet with_skill #2 | yes | 15 | 0.300 (reported) | 80 |  |  |
| mock/capture-paged-detail sonnet with_skill #3 | yes | 18 | 0.297 (reported) | 82 |  |  |

Total cost: 2.337 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
