# Eval summary: from-source-error-paths iteration 1

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5, sonnet=claude-sonnet-5-5
- skill: skills/mockyard sha256:0361b9b10eac3377
- mockyard venv: ~/.cache/mockyard-evals/venv-0cdd9d2d8d336099-py3.14 (source digest 0cdd9d2d8d336099)
- budget: 0.966 of 1.8 USD
- skipped (budget): none
- regraded: 2026-11-14 with the current graders over the stored outputs and transcripts of evals/results/2026-11-14-hard-baseline/from-source-error-paths/iteration-1 (no agent ran)

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| mock/from-source-error-paths | haiku | with_skill | 1 | 1/1 | 1.00 | 31.0 | 0.047 | 249 |
| mock/from-source-error-paths | haiku | without_skill | 1 | 1/1 | 1.00 | 27.0 | 0.045 | 226 |
| mock/from-source-error-paths | sonnet | with_skill | 1 | 1/1 | 1.00 | 11.0 | 0.275 | 75 |
| mock/from-source-error-paths | sonnet | without_skill | 1 | 1/1 | 1.00 | 24.0 | 0.597 | 318 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| mock/from-source-error-paths haiku without_skill #1 | yes | 27 | 0.045 (reported) | 226 |  |  |
| mock/from-source-error-paths haiku with_skill #1 | yes | 31 | 0.047 (reported) | 249 |  |  |
| mock/from-source-error-paths sonnet without_skill #1 | yes | 24 | 0.597 (reported) | 318 |  |  |
| mock/from-source-error-paths sonnet with_skill #1 | yes | 11 | 0.275 (reported) | 75 |  |  |

Total cost: 0.964 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
