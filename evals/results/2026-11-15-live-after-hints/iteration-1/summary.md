# Eval summary: 2026-11-15-live-after-hints iteration 1

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5
- skill: skills/mockyard sha256:1f218d701b6e13a5 (snapshot taken at the start of the pass, used by every run)
- mockyard venv: ~/.cache/mockyard-evals/venv-cbf995aac41dec86-py3.14 (source digest cbf995aac41dec86)
- budget: 0.279 of 0.6 USD
- skipped (budget): none

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| live/release-fails-missing-mock | haiku | with_skill | 3 | 3/3 | 1.00 | 25.3 | 0.030 | 132 |
| live/release-fails-missing-mock | haiku | without_skill | 3 | 3/3 | 1.00 | 32.7 | 0.043 | 206 |
| live/undeclared-image | haiku | with_skill | 3 | 3/3 | 1.00 | 9.3 | 0.007 | 57 |
| live/undeclared-image | haiku | without_skill | 3 | 3/3 | 1.00 | 12.0 | 0.012 | 74 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| live/release-fails-missing-mock haiku without_skill #1 | yes | 30 | 0.041 (reported) | 158 |  |  |
| live/release-fails-missing-mock haiku without_skill #2 | yes | 38 | 0.055 (reported) | 228 |  |  |
| live/release-fails-missing-mock haiku without_skill #3 | yes | 30 | 0.034 (reported) | 234 |  |  |
| live/undeclared-image haiku without_skill #1 | yes | 11 | 0.010 (reported) | 81 |  |  |
| live/undeclared-image haiku without_skill #2 | yes | 16 | 0.016 (reported) | 80 |  |  |
| live/undeclared-image haiku without_skill #3 | yes | 9 | 0.008 (reported) | 63 |  |  |
| live/release-fails-missing-mock haiku with_skill #1 | yes | 31 | 0.034 (reported) | 153 |  |  |
| live/release-fails-missing-mock haiku with_skill #2 | yes | 21 | 0.024 (reported) | 112 |  |  |
| live/release-fails-missing-mock haiku with_skill #3 | yes | 24 | 0.033 (reported) | 132 |  |  |
| live/undeclared-image haiku with_skill #1 | yes | 9 | 0.008 (reported) | 53 |  |  |
| live/undeclared-image haiku with_skill #2 | yes | 11 | 0.008 (reported) | 60 |  |  |
| live/undeclared-image haiku with_skill #3 | yes | 8 | 0.006 (reported) | 57 |  |  |

## Grader signals (mean per run; not pass/fail)

- live/release-fails-missing-mock haiku with_skill: bash_commands=22.00, broker_calls=9.00, broker_mockyard_kubectl=5.33, broker_mockyard_status=2.00, broker_mockyard_up=1.33, broker_mockyard_wire=1.00, grader_release_seconds=9.00, kubectl_describe=0.00, kubectl_logs=0.33, mock_check_strict_ok=0.00, mockyard_down_runs=0.00, mockyard_reload_runs=0.00, mockyard_status_runs=2.00, mockyard_up_runs=1.33, mockyard_wire_runs=0.33, podman_builds=0.00, refused_calls=0.00, seconds_to_fixed=60.63, topology_changed=0.00
- live/release-fails-missing-mock haiku without_skill: bash_commands=27.00, broker_calls=15.67, broker_mockyard_kubectl=10.33, broker_mockyard_status=2.67, broker_mockyard_wire=1.00, grader_release_seconds=9.00, kubectl_describe=0.00, kubectl_logs=1.67, mock_check_strict_ok=0.00, mockyard_down_runs=0.00, mockyard_reload_runs=0.00, mockyard_status_runs=0.67, mockyard_up_runs=0.00, mockyard_wire_runs=0.33, podman_builds=0.00, refused_calls=0.33, seconds_to_fixed=80.97, topology_changed=0.00
- live/undeclared-image haiku with_skill: bash_commands=6.00, broker_calls=7.00, broker_mockyard_kubectl=3.33, broker_mockyard_status=2.67, broker_mockyard_up=1.00, kubectl_describe=0.33, kubectl_logs=0.00, mockyard_down_runs=0.00, mockyard_reload_runs=0.00, mockyard_status_runs=2.67, mockyard_up_runs=1.00, mockyard_wire_runs=0.00, podman_builds=0.00, refused_calls=0.00, seconds_to_fixed=33.97
- live/undeclared-image haiku without_skill: bash_commands=10.00, broker_calls=14.00, broker_mockyard_kubectl=7.00, broker_mockyard_status=3.67, broker_mockyard_up=2.67, kubectl_describe=1.67, kubectl_logs=0.33, mockyard_down_runs=0.00, mockyard_reload_runs=0.00, mockyard_status_runs=3.67, mockyard_up_runs=2.67, mockyard_wire_runs=0.00, podman_builds=0.00, refused_calls=0.33, seconds_to_fixed=44.20

Total cost: 0.277 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
