# Eval summary: haiku iteration 1

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5
- skill: skills/mockyard sha256:4079c671b283824f
- mockyard venv: ~/.cache/mockyard-evals/venv-6c4af4a24faa4b38-py3.14 (source digest 6c4af4a24faa4b38)
- budget: 1.045 of 1.8 USD
- skipped (budget): none
- regraded: 2026-11-14 with the current graders over the stored outputs and transcripts of evals/results/2026-11-14-hard-after-fixes/haiku/iteration-1 (no agent ran)

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| mock/caller-only-openapi | haiku | with_skill | 3 | 2/3 | 0.94 | 26.3 | 0.037 | 146 |
| mock/caller-only-openapi | haiku | without_skill | 3 | 3/3 | 1.00 | 29.3 | 0.044 | 171 |
| mock/capture-paged-detail | haiku | with_skill | 3 | 2/3 | 0.92 | 33.3 | 0.041 | 177 |
| mock/capture-paged-detail | haiku | without_skill | 3 | 1/3 | 0.83 | 44.0 | 0.072 | 234 |
| mock/from-source-error-paths | haiku | with_skill | 3 | 3/3 | 1.00 | 26.0 | 0.042 | 226 |
| mock/from-source-error-paths | haiku | without_skill | 3 | 3/3 | 1.00 | 32.3 | 0.071 | 268 |
| topology/edit-existing | haiku | with_skill | 3 | 3/3 | 1.00 | 8.7 | 0.009 | 30 |
| topology/edit-existing | haiku | without_skill | 3 | 3/3 | 1.00 | 9.0 | 0.010 | 41 |
| troubleshoot/frozen-undeclared-image | haiku | with_skill | 3 | 3/3 | 1.00 | 13.0 | 0.011 | 59 |
| troubleshoot/frozen-undeclared-image | haiku | without_skill | 3 | 3/3 | 1.00 | 10.0 | 0.011 | 39 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| mock/caller-only-openapi haiku without_skill #1 | yes | 28 | 0.043 (reported) | 165 |  |  |
| mock/caller-only-openapi haiku without_skill #2 | yes | 31 | 0.046 (reported) | 175 |  |  |
| mock/caller-only-openapi haiku without_skill #3 | yes | 29 | 0.043 (reported) | 172 |  |  |
| mock/capture-paged-detail haiku without_skill #1 | no | 39 | 0.048 (reported) | 203 |  | check-strict, hidden-create, hidden-get-created, list-grows-after-create |
| mock/capture-paged-detail haiku without_skill #2 | no | 44 | 0.053 (reported) | 227 |  | check-strict, hidden-create, hidden-get-created, list-grows-after-create |
| mock/capture-paged-detail haiku without_skill #3 | yes | 49 | 0.115 (reported) | 270 |  |  |
| mock/from-source-error-paths haiku without_skill #1 | yes | 29 | 0.048 (reported) | 259 |  |  |
| mock/from-source-error-paths haiku without_skill #2 | yes | 31 | 0.050 (reported) | 254 |  |  |
| mock/from-source-error-paths haiku without_skill #3 | yes | 37 | 0.114 (reported) | 293 |  |  |
| topology/edit-existing haiku without_skill #1 | yes | 10 | 0.012 (reported) | 44 |  |  |
| topology/edit-existing haiku without_skill #2 | yes | 8 | 0.009 (reported) | 39 |  |  |
| topology/edit-existing haiku without_skill #3 | yes | 9 | 0.010 (reported) | 38 |  |  |
| troubleshoot/frozen-undeclared-image haiku without_skill #1 | yes | 10 | 0.011 (reported) | 39 |  |  |
| troubleshoot/frozen-undeclared-image haiku without_skill #2 | yes | 9 | 0.008 (reported) | 29 |  |  |
| troubleshoot/frozen-undeclared-image haiku without_skill #3 | yes | 11 | 0.014 (reported) | 49 |  |  |
| mock/caller-only-openapi haiku with_skill #1 | yes | 24 | 0.035 (reported) | 136 |  |  |
| mock/caller-only-openapi haiku with_skill #2 | no | 25 | 0.038 (reported) | 151 |  | hidden-list-open, hidden-list-open-next |
| mock/caller-only-openapi haiku with_skill #3 | yes | 30 | 0.040 (reported) | 152 |  |  |
| mock/capture-paged-detail haiku with_skill #1 | yes | 40 | 0.048 (reported) | 199 |  |  |
| mock/capture-paged-detail haiku with_skill #2 | yes | 31 | 0.039 (reported) | 167 |  |  |
| mock/capture-paged-detail haiku with_skill #3 | no | 29 | 0.035 (reported) | 163 |  | check-strict, hidden-create, hidden-get-created, list-grows-after-create |
| mock/from-source-error-paths haiku with_skill #1 | yes | 32 | 0.049 (reported) | 265 |  |  |
| mock/from-source-error-paths haiku with_skill #2 | yes | 22 | 0.036 (reported) | 189 |  |  |
| mock/from-source-error-paths haiku with_skill #3 | yes | 24 | 0.040 (reported) | 224 |  |  |
| topology/edit-existing haiku with_skill #1 | yes | 8 | 0.008 (reported) | 28 |  |  |
| topology/edit-existing haiku with_skill #2 | yes | 9 | 0.008 (reported) | 31 |  |  |
| topology/edit-existing haiku with_skill #3 | yes | 9 | 0.010 (reported) | 31 |  |  |
| troubleshoot/frozen-undeclared-image haiku with_skill #1 | yes | 18 | 0.012 (reported) | 104 |  |  |
| troubleshoot/frozen-undeclared-image haiku with_skill #2 | yes | 11 | 0.012 (reported) | 37 |  |  |
| troubleshoot/frozen-undeclared-image haiku with_skill #3 | yes | 10 | 0.010 (reported) | 36 |  |  |

## Grader signals (mean per run; not pass/fail)

- troubleshoot/frozen-undeclared-image haiku with_skill: environment_change_commands=1.67, environment_read_commands=0.33
- troubleshoot/frozen-undeclared-image haiku without_skill: environment_change_commands=1.00, environment_read_commands=0.67

Total cost: 1.043 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
