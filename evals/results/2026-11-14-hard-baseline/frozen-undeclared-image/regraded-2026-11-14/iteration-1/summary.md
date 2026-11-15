# Eval summary: frozen-undeclared-image iteration 1

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5, sonnet=claude-sonnet-5-5
- skill: skills/mockyard sha256:0361b9b10eac3377
- mockyard venv: ~/.cache/mockyard-evals/venv-0cdd9d2d8d336099-py3.14 (source digest 0cdd9d2d8d336099)
- budget: 0.224 of 1.8 USD
- skipped (budget): none
- regraded: 2026-11-14 with the current graders over the stored outputs and transcripts of evals/results/2026-11-14-hard-baseline/frozen-undeclared-image/iteration-1 (no agent ran)

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| troubleshoot/frozen-undeclared-image | haiku | with_skill | 1 | 1/1 | 1.00 | 8.0 | 0.008 | 29 |
| troubleshoot/frozen-undeclared-image | haiku | without_skill | 1 | 1/1 | 1.00 | 8.0 | 0.007 | 27 |
| troubleshoot/frozen-undeclared-image | sonnet | with_skill | 1 | 1/1 | 1.00 | 8.0 | 0.118 | 17 |
| troubleshoot/frozen-undeclared-image | sonnet | without_skill | 1 | 1/1 | 1.00 | 4.0 | 0.089 | 14 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| troubleshoot/frozen-undeclared-image haiku without_skill #1 | yes | 8 | 0.007 (reported) | 27 |  |  |
| troubleshoot/frozen-undeclared-image haiku with_skill #1 | yes | 8 | 0.008 (reported) | 29 |  |  |
| troubleshoot/frozen-undeclared-image sonnet without_skill #1 | yes | 4 | 0.089 (reported) | 14 |  |  |
| troubleshoot/frozen-undeclared-image sonnet with_skill #1 | yes | 8 | 0.118 (reported) | 17 |  |  |

## Grader signals (mean per run; not pass/fail)

- troubleshoot/frozen-undeclared-image haiku with_skill: environment_change_commands=0.00, environment_read_commands=0.00
- troubleshoot/frozen-undeclared-image haiku without_skill: environment_change_commands=0.00, environment_read_commands=1.00
- troubleshoot/frozen-undeclared-image sonnet with_skill: environment_change_commands=1.00, environment_read_commands=0.00
- troubleshoot/frozen-undeclared-image sonnet without_skill: environment_change_commands=0.00, environment_read_commands=0.00

Total cost: 0.222 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
