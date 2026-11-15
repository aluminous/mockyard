# Eval summary: 2026-11-14-smoke iteration 1

- driver: claude-code (2.1.318 (Claude Code))
- models: haiku=claude-haiku-5-5, sonnet=claude-sonnet-5-5
- skill: skills/mockyard sha256:689019ae2d351ee1
- mockyard venv: ~/.cache/mockyard-evals/venv-574685f401b7ec5c-py3.14 (source digest 574685f401b7ec5c)
- budget: 2.012 of 6.0 USD
- skipped (budget): none

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| mock/capture-catalog | haiku | with_skill | 1 | 1/1 | 1.00 | 30.0 | 0.036 | 168 |
| mock/capture-catalog | haiku | without_skill | 1 | 1/1 | 1.00 | 39.0 | 0.047 | 210 |
| mock/capture-catalog | sonnet | with_skill | 1 | 1/1 | 1.00 | 20.0 | 0.288 | 92 |
| mock/capture-catalog | sonnet | without_skill | 1 | 1/1 | 1.00 | 22.0 | 0.360 | 110 |
| mock/from-source-spring | haiku | with_skill | 1 | 1/1 | 1.00 | 32.0 | 0.051 | 209 |
| mock/from-source-spring | haiku | without_skill | 1 | 1/1 | 1.00 | 40.0 | 0.110 | 244 |
| mock/from-source-spring | sonnet | with_skill | 1 | 1/1 | 1.00 | 13.0 | 0.305 | 78 |
| mock/from-source-spring | sonnet | without_skill | 1 | 1/1 | 1.00 | 27.0 | 0.472 | 140 |
| topology/hub-two-targets | haiku | with_skill | 1 | 1/1 | 1.00 | 15.0 | 0.014 | 48 |
| topology/hub-two-targets | haiku | without_skill | 1 | 1/1 | 1.00 | 24.0 | 0.017 | 69 |
| topology/hub-two-targets | sonnet | with_skill | 1 | 1/1 | 1.00 | 8.0 | 0.115 | 28 |
| topology/hub-two-targets | sonnet | without_skill | 1 | 1/1 | 1.00 | 12.0 | 0.196 | 40 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| mock/capture-catalog haiku without_skill #1 | yes | 39 | 0.047 (reported) | 210 |  |  |
| mock/from-source-spring haiku without_skill #1 | yes | 40 | 0.110 (reported) | 244 |  |  |
| topology/hub-two-targets haiku without_skill #1 | yes | 24 | 0.017 (reported) | 69 |  |  |
| mock/capture-catalog haiku with_skill #1 | yes | 30 | 0.036 (reported) | 168 |  |  |
| mock/from-source-spring haiku with_skill #1 | yes | 32 | 0.051 (reported) | 209 |  |  |
| topology/hub-two-targets haiku with_skill #1 | yes | 15 | 0.014 (reported) | 48 |  |  |
| mock/capture-catalog sonnet without_skill #1 | yes | 22 | 0.360 (reported) | 110 |  |  |
| mock/from-source-spring sonnet without_skill #1 | yes | 27 | 0.472 (reported) | 140 |  |  |
| topology/hub-two-targets sonnet without_skill #1 | yes | 12 | 0.196 (reported) | 40 |  |  |
| mock/capture-catalog sonnet with_skill #1 | yes | 20 | 0.288 (reported) | 92 |  |  |
| mock/from-source-spring sonnet with_skill #1 | yes | 13 | 0.305 (reported) | 78 |  |  |
| topology/hub-two-targets sonnet with_skill #1 | yes | 8 | 0.115 (reported) | 28 |  |  |

Total cost: 2.010 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
