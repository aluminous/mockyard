# Eval summary: capture-paged-detail iteration 1

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5, sonnet=claude-sonnet-5-5
- skill: skills/mockyard sha256:0361b9b10eac3377
- mockyard venv: ~/.cache/mockyard-evals/venv-0cdd9d2d8d336099-py3.14 (source digest 0cdd9d2d8d336099)
- budget: 0.776 of 1.8 USD
- skipped (budget): none
- regraded: 2026-11-14 with the current graders over the stored outputs and transcripts of evals/results/2026-11-14-hard-baseline/capture-paged-detail/iteration-1 (no agent ran)

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| mock/capture-paged-detail | haiku | with_skill | 1 | 0/1 | 0.69 | 21.0 | 0.020 | 102 |
| mock/capture-paged-detail | haiku | without_skill | 1 | 0/1 | 0.75 | 39.0 | 0.046 | 213 |
| mock/capture-paged-detail | sonnet | with_skill | 1 | 1/1 | 1.00 | 24.0 | 0.372 | 114 |
| mock/capture-paged-detail | sonnet | without_skill | 1 | 1/1 | 1.00 | 20.0 | 0.337 | 117 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| mock/capture-paged-detail haiku without_skill #1 | no | 39 | 0.046 (reported) | 213 |  | check-strict, hidden-create, hidden-get-created, list-grows-after-create |
| mock/capture-paged-detail haiku with_skill #1 | no | 21 | 0.020 (reported) | 102 |  | check-strict, hidden-detail-later-page, hidden-create, hidden-get-created, list-grows-after-create |
| mock/capture-paged-detail sonnet without_skill #1 | yes | 20 | 0.337 (reported) | 117 |  |  |
| mock/capture-paged-detail sonnet with_skill #1 | yes | 24 | 0.372 (reported) | 114 |  |  |

Total cost: 0.774 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
