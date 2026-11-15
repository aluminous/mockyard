# Eval summary: 2026-11-15-live-proof iteration 1

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5
- skill: skills/mockyard sha256:d62aa28e6cd829b5 (snapshot taken at the start of the pass, used by every run)
- mockyard venv: ~/.cache/mockyard-evals/venv-6c1092e3e11a0c3f-py3.14 (source digest 6c1092e3e11a0c3f)
- budget: 0.010 of 0.25 USD
- skipped (budget): none

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| live/undeclared-image | haiku | with_skill | 1 | 1/1 | 1.00 | 8.0 | 0.008 | 57 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| live/undeclared-image haiku with_skill #1 | yes | 8 | 0.008 (reported) | 57 |  |  |

## Grader signals (mean per run; not pass/fail)

- live/undeclared-image haiku with_skill: bash_commands=6.00, broker_calls=12.00, kubectl_describe=0.00, kubectl_logs=0.00, mockyard_down_runs=0.00, mockyard_kubectl=8.00, mockyard_reload_runs=0.00, mockyard_status=3.00, mockyard_status_runs=3.00, mockyard_up=1.00, mockyard_up_runs=1.00, mockyard_wire_runs=0.00, podman_builds=0.00, refused_calls=0.00, seconds_to_fixed=30.50

Total cost: 0.008 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
