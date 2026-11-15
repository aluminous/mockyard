# Eval summary: capture-catalog iteration 1

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5, sonnet=claude-sonnet-5-5
- skill: skills/mockyard sha256:86dce4762bf695f9
- mockyard venv: ~/.cache/mockyard-evals/venv-6c4af4a24faa4b38-py3.14 (source digest 6c4af4a24faa4b38)
- budget: 0.648 of 1.2 USD
- skipped (budget): none
- regraded: 2026-11-14 with the current graders over the stored outputs and transcripts of evals/results/2026-11-14-hard-after-fixes/capture-catalog/iteration-1 (no agent ran)

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| mock/capture-catalog | haiku | with_skill | 1 | 1/1 | 1.00 | 44.0 | 0.064 | 266 |
| mock/capture-catalog | haiku | without_skill | 1 | 1/1 | 1.00 | 35.0 | 0.050 | 208 |
| mock/capture-catalog | sonnet | with_skill | 1 | 1/1 | 1.00 | 12.0 | 0.200 | 42 |
| mock/capture-catalog | sonnet | without_skill | 1 | 0/1 | 0.94 | 26.0 | 0.332 | 83 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| mock/capture-catalog haiku without_skill #1 | yes | 35 | 0.050 (reported) | 208 |  |  |
| mock/capture-catalog haiku with_skill #1 | yes | 44 | 0.064 (reported) | 266 |  |  |
| mock/capture-catalog sonnet without_skill #1 | no | 26 | 0.332 (reported) | 83 |  | check-strict |
| mock/capture-catalog sonnet with_skill #1 | yes | 12 | 0.200 (reported) | 42 |  |  |

Total cost: 0.646 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
