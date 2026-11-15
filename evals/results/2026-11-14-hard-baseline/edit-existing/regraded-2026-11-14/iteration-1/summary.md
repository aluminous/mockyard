# Eval summary: edit-existing iteration 1

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5, sonnet=claude-sonnet-5-5
- skill: skills/mockyard sha256:0361b9b10eac3377
- mockyard venv: ~/.cache/mockyard-evals/venv-0cdd9d2d8d336099-py3.14 (source digest 0cdd9d2d8d336099)
- budget: 0.171 of 1.8 USD
- skipped (budget): none
- regraded: 2026-11-14 with the current graders over the stored outputs and transcripts of evals/results/2026-11-14-hard-baseline/edit-existing/iteration-1 (no agent ran)

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| topology/edit-existing | haiku | with_skill | 1 | 1/1 | 1.00 | 8.0 | 0.007 | 88 |
| topology/edit-existing | haiku | without_skill | 1 | 1/1 | 1.00 | 12.0 | 0.011 | 45 |
| topology/edit-existing | sonnet | with_skill | 1 | 1/1 | 1.00 | 6.0 | 0.079 | 14 |
| topology/edit-existing | sonnet | without_skill | 1 | 1/1 | 1.00 | 7.0 | 0.071 | 15 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| topology/edit-existing haiku without_skill #1 | yes | 12 | 0.011 (reported) | 45 |  |  |
| topology/edit-existing haiku with_skill #1 | yes | 8 | 0.008 (reported) | 88 |  |  |
| topology/edit-existing sonnet without_skill #1 | yes | 7 | 0.071 (reported) | 15 |  |  |
| topology/edit-existing sonnet with_skill #1 | yes | 6 | 0.079 (reported) | 14 |  |  |

Total cost: 0.169 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
