# Eval summary: caller-only-openapi iteration 1

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5, sonnet=claude-sonnet-5-5
- skill: skills/mockyard sha256:0361b9b10eac3377
- mockyard venv: ~/.cache/mockyard-evals/venv-30e4858d2bc55eca-py3.14 (source digest 30e4858d2bc55eca)
- budget: 0.827 of 1.8 USD
- skipped (budget): none
- regraded: 2026-11-14 with the current graders over the stored outputs and transcripts of evals/results/2026-11-14-hard-baseline/caller-only-openapi/iteration-1 (no agent ran)

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| mock/caller-only-openapi | haiku | with_skill | 1 | 1/1 | 1.00 | 28.0 | 0.033 | 132 |
| mock/caller-only-openapi | haiku | without_skill | 1 | 1/1 | 1.00 | 37.0 | 0.078 | 253 |
| mock/caller-only-openapi | sonnet | with_skill | 1 | 1/1 | 1.00 | 15.0 | 0.317 | 76 |
| mock/caller-only-openapi | sonnet | without_skill | 1 | 1/1 | 1.00 | 19.0 | 0.397 | 109 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| mock/caller-only-openapi haiku without_skill #1 | yes | 37 | 0.078 (reported) | 253 |  |  |
| mock/caller-only-openapi haiku with_skill #1 | yes | 28 | 0.033 (reported) | 132 |  |  |
| mock/caller-only-openapi sonnet without_skill #1 | yes | 19 | 0.397 (reported) | 109 |  |  |
| mock/caller-only-openapi sonnet with_skill #1 | yes | 15 | 0.317 (reported) | 76 |  |  |

Total cost: 0.826 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
