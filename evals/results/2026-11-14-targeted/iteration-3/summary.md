# Eval summary: 2026-11-14-targeted iteration 3

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5
- skill: skills/mockyard sha256:69bd747a8f27306b (snapshot taken at the start of the pass, used by every run)
- mockyard venv: ~/.cache/mockyard-evals/venv-de18cf53d5f4f55b-py3.14 (source digest de18cf53d5f4f55b)
- budget: 0.029 of 0.3 USD
- skipped (budget): none

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| troubleshoot/frozen-undeclared-image | haiku | with_skill | 3 | 3/3 | 1.00 | 11.0 | 0.010 | 44 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| troubleshoot/frozen-undeclared-image haiku with_skill #1 | yes | 9 | 0.008 (reported) | 28 |  |  |
| troubleshoot/frozen-undeclared-image haiku with_skill #2 | yes | 11 | 0.009 (reported) | 26 |  |  |
| troubleshoot/frozen-undeclared-image haiku with_skill #3 | yes | 13 | 0.012 (reported) | 78 |  |  |

## Grader signals (mean per run; not pass/fail)

- troubleshoot/frozen-undeclared-image haiku with_skill: environment_change_commands=0.33, environment_read_commands=0.00

Total cost: 0.029 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
