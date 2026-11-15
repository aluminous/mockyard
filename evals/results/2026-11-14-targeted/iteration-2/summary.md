# Eval summary: 2026-11-14-targeted iteration 2

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5
- skill: skills/mockyard sha256:69bd747a8f27306b (snapshot taken at the start of the pass, used by every run)
- mockyard venv: ~/.cache/mockyard-evals/venv-de18cf53d5f4f55b-py3.14 (source digest de18cf53d5f4f55b)
- budget: 0.109 of 0.45 USD
- skipped (budget): none

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| mock/caller-only-openapi | haiku | with_skill | 3 | 3/3 | 1.00 | 27.0 | 0.036 | 146 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| mock/caller-only-openapi haiku with_skill #1 | yes | 31 | 0.038 (reported) | 150 |  |  |
| mock/caller-only-openapi haiku with_skill #2 | yes | 26 | 0.037 (reported) | 143 |  |  |
| mock/caller-only-openapi haiku with_skill #3 | yes | 24 | 0.035 (reported) | 145 |  |  |

Total cost: 0.109 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
