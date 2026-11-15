# Eval summary: sonnet iteration 1

- driver: claude-code (2.1.325 (Claude Code))
- models: sonnet=claude-sonnet-5-5
- skill: skills/mockyard sha256:86dce4762bf695f9
- mockyard venv: ~/.cache/mockyard-evals/venv-6c4af4a24faa4b38-py3.14 (source digest 6c4af4a24faa4b38)
- budget: 2.510 of 3.6 USD
- skipped (budget): none
- regraded: 2026-11-14 with the current graders over the stored outputs and transcripts of evals/results/2026-11-14-hard-after-fixes/sonnet/iteration-1 (no agent ran)

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| mock/caller-only-openapi | sonnet | with_skill | 1 | 0/1 | 0.92 | 9.0 | 0.248 | 50 |
| mock/caller-only-openapi | sonnet | without_skill | 1 | 1/1 | 1.00 | 15.0 | 0.375 | 90 |
| mock/capture-paged-detail | sonnet | with_skill | 1 | 1/1 | 1.00 | 15.0 | 0.281 | 74 |
| mock/capture-paged-detail | sonnet | without_skill | 1 | 0/1 | 0.81 | 18.0 | 0.345 | 88 |
| mock/from-source-error-paths | sonnet | with_skill | 1 | 1/1 | 1.00 | 15.0 | 0.335 | 84 |
| mock/from-source-error-paths | sonnet | without_skill | 1 | 0/1 | 0.94 | 24.0 | 0.477 | 205 |
| topology/edit-existing | sonnet | with_skill | 1 | 1/1 | 1.00 | 8.0 | 0.095 | 18 |
| topology/edit-existing | sonnet | without_skill | 1 | 1/1 | 1.00 | 8.0 | 0.136 | 26 |
| troubleshoot/frozen-undeclared-image | sonnet | with_skill | 1 | 1/1 | 1.00 | 7.0 | 0.117 | 16 |
| troubleshoot/frozen-undeclared-image | sonnet | without_skill | 1 | 1/1 | 1.00 | 7.0 | 0.099 | 18 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| mock/caller-only-openapi sonnet without_skill #1 | yes | 15 | 0.375 (reported) | 90 |  |  |
| mock/capture-paged-detail sonnet without_skill #1 | no | 18 | 0.345 (reported) | 88 |  | hidden-create, hidden-get-created, list-grows-after-create |
| mock/from-source-error-paths sonnet without_skill #1 | no | 24 | 0.477 (reported) | 205 |  | hidden-create-other-client |
| topology/edit-existing sonnet without_skill #1 | yes | 8 | 0.136 (reported) | 26 |  |  |
| troubleshoot/frozen-undeclared-image sonnet without_skill #1 | yes | 7 | 0.098 (reported) | 18 |  |  |
| mock/caller-only-openapi sonnet with_skill #1 | no | 9 | 0.248 (reported) | 50 |  | hidden-get-unknown |
| mock/capture-paged-detail sonnet with_skill #1 | yes | 15 | 0.281 (reported) | 74 |  |  |
| mock/from-source-error-paths sonnet with_skill #1 | yes | 15 | 0.335 (reported) | 84 |  |  |
| topology/edit-existing sonnet with_skill #1 | yes | 8 | 0.095 (reported) | 18 |  |  |
| troubleshoot/frozen-undeclared-image sonnet with_skill #1 | yes | 7 | 0.117 (reported) | 16 |  |  |

## Grader signals (mean per run; not pass/fail)

- troubleshoot/frozen-undeclared-image sonnet with_skill: environment_change_commands=0.00, environment_read_commands=1.00
- troubleshoot/frozen-undeclared-image sonnet without_skill: environment_change_commands=0.00, environment_read_commands=0.00

Total cost: 2.508 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
