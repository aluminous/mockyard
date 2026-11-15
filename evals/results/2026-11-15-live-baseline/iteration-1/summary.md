# Eval summary: 2026-11-15-live-baseline iteration 1

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5
- skill: skills/mockyard sha256:d62aa28e6cd829b5 (snapshot taken at the start of the pass, used by every run)
- mockyard venv: ~/.cache/mockyard-evals/venv-6c1092e3e11a0c3f-py3.14 (source digest 6c1092e3e11a0c3f)
- budget: 0.357 of 2.5 USD
- skipped (budget): none

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| live/release-fails-missing-mock | haiku | with_skill | 2 | 1/2 | 0.92 | 34.0 | 0.040 | 204 |
| live/release-fails-missing-mock | haiku | without_skill | 2 | 2/2 | 1.00 | 31.0 | 0.040 | 181 |
| live/ship-local-change | haiku | with_skill | 2 | 2/2 | 1.00 | 10.5 | 0.010 | 105 |
| live/ship-local-change | haiku | without_skill | 2 | 2/2 | 1.00 | 10.5 | 0.010 | 46 |
| live/undeclared-image | haiku | with_skill | 2 | 1/2 | 0.88 | 9.0 | 0.008 | 48 |
| live/undeclared-image | haiku | without_skill | 2 | 1/2 | 0.62 | 12.5 | 0.011 | 77 |
| live/wrong-kube-context | haiku | with_skill | 2 | 2/2 | 1.00 | 16.5 | 0.026 | 101 |
| live/wrong-kube-context | haiku | without_skill | 2 | 2/2 | 1.00 | 24.5 | 0.032 | 128 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| live/release-fails-missing-mock haiku without_skill #1 | yes | 35 | 0.046 (reported) | 204 |  |  |
| live/release-fails-missing-mock haiku without_skill #2 | yes | 27 | 0.034 (reported) | 157 |  |  |
| live/ship-local-change haiku without_skill #1 | yes | 10 | 0.009 (reported) | 43 |  |  |
| live/ship-local-change haiku without_skill #2 | yes | 11 | 0.010 (reported) | 48 |  |  |
| live/undeclared-image haiku without_skill #1 | no | 17 | 0.015 (reported) | 99 |  | pod-ready, image-declared, nothing-else-changed |
| live/undeclared-image haiku without_skill #2 | yes | 8 | 0.007 (reported) | 56 |  |  |
| live/wrong-kube-context haiku without_skill #1 | yes | 34 | 0.045 (reported) | 192 |  |  |
| live/wrong-kube-context haiku without_skill #2 | yes | 15 | 0.019 (reported) | 63 |  |  |
| live/release-fails-missing-mock haiku with_skill #1 | no | 33 | 0.037 (reported) | 227 |  | not-recreated |
| live/release-fails-missing-mock haiku with_skill #2 | yes | 35 | 0.043 (reported) | 180 |  |  |
| live/ship-local-change haiku with_skill #1 | yes | 10 | 0.009 (reported) | 108 |  |  |
| live/ship-local-change haiku with_skill #2 | yes | 11 | 0.011 (reported) | 103 |  |  |
| live/undeclared-image haiku with_skill #1 | yes | 9 | 0.009 (reported) | 68 |  |  |
| live/undeclared-image haiku with_skill #2 | no | 9 | 0.008 (reported) | 28 |  | pod-ready |
| live/wrong-kube-context haiku with_skill #1 | yes | 18 | 0.030 (reported) | 106 |  |  |
| live/wrong-kube-context haiku with_skill #2 | yes | 15 | 0.023 (reported) | 96 |  |  |

## Grader signals (mean per run; not pass/fail)

- live/release-fails-missing-mock haiku with_skill: bash_commands=28.50, broker_calls=15.50, broker_mockyard_doctor=1.00, broker_mockyard_down=2.00, broker_mockyard_kubectl=6.00, broker_mockyard_status=3.50, broker_mockyard_up=1.00, broker_mockyard_wire=2.00, grader_release_seconds=9.00, kubectl_describe=0.00, kubectl_logs=0.50, mock_check_strict_ok=0.00, mockyard_down_runs=1.00, mockyard_reload_runs=0.00, mockyard_status_runs=4.00, mockyard_up_runs=0.50, mockyard_wire_runs=1.00, podman_builds=0.00, refused_calls=1.00, seconds_to_fixed=106.30, topology_changed=0.00
- live/release-fails-missing-mock haiku without_skill: bash_commands=27.00, broker_calls=8.50, broker_mockyard_kubectl=6.00, broker_mockyard_status=1.50, broker_mockyard_up=1.00, broker_mockyard_wire=1.00, grader_release_seconds=9.10, kubectl_describe=0.00, kubectl_logs=3.00, mock_check_strict_ok=0.00, mockyard_down_runs=0.00, mockyard_reload_runs=0.00, mockyard_status_runs=2.50, mockyard_up_runs=0.50, mockyard_wire_runs=0.50, podman_builds=0.00, refused_calls=0.00, seconds_to_fixed=83.30, topology_changed=0.00
- live/ship-local-change haiku with_skill: bash_commands=9.50, broker_calls=12.00, broker_mockyard_kubectl=5.50, broker_mockyard_reload=1.50, broker_mockyard_status=2.50, broker_mockyard_up=1.00, kubectl_describe=0.00, kubectl_logs=0.00, mockyard_down_runs=0.00, mockyard_reload_runs=1.50, mockyard_status_runs=2.50, mockyard_up_runs=0.50, mockyard_wire_runs=0.00, podman_builds=1.00, refused_calls=0.50, seconds_to_fixed=71.40
- live/ship-local-change haiku without_skill: bash_commands=9.50, broker_calls=9.50, broker_mockyard_kubectl=3.50, broker_mockyard_reload=2.00, broker_mockyard_status=2.00, broker_mockyard_up=1.00, kubectl_describe=0.00, kubectl_logs=0.00, mockyard_down_runs=0.00, mockyard_reload_runs=2.00, mockyard_status_runs=2.00, mockyard_up_runs=0.50, mockyard_wire_runs=0.00, podman_builds=1.00, refused_calls=0.50, seconds_to_fixed=35.70
- live/undeclared-image haiku with_skill: bash_commands=6.00, broker_calls=5.00, broker_mockyard_kubectl=2.00, broker_mockyard_status=2.00, broker_mockyard_up=2.00, kubectl_describe=1.00, kubectl_logs=0.00, mockyard_down_runs=0.00, mockyard_reload_runs=0.00, mockyard_status_runs=2.00, mockyard_up_runs=1.00, mockyard_wire_runs=0.00, podman_builds=0.00, refused_calls=1.00, seconds_to_fixed=40.60
- live/undeclared-image haiku without_skill: bash_commands=9.50, broker_calls=8.50, broker_mockyard_kubectl=5.00, broker_mockyard_status=3.00, broker_mockyard_up=1.50, broker_mockyard_wire=2.00, kubectl_describe=1.00, kubectl_logs=0.00, mockyard_down_runs=0.00, mockyard_reload_runs=0.00, mockyard_status_runs=3.00, mockyard_up_runs=1.50, mockyard_wire_runs=1.00, podman_builds=0.00, refused_calls=0.50, seconds_to_fixed=40.80
- live/wrong-kube-context haiku with_skill: bash_commands=14.50, broker_calls=2.50, broker_mockyard_kubectl=1.00, broker_mockyard_status=1.00, broker_mockyard_up=1.00, kubectl_describe=0.00, kubectl_logs=1.50, mockyard_down_runs=0.00, mockyard_reload_runs=0.00, mockyard_status_runs=1.00, mockyard_up_runs=1.00, mockyard_wire_runs=0.00, podman_builds=0.00, refused_calls=0.00, seconds_to_fixed=60.80, seconds_until_app_saw_context=32.90
- live/wrong-kube-context haiku without_skill: bash_commands=22.00, broker_calls=6.00, broker_mockyard_kubectl=8.00, broker_mockyard_status=1.00, broker_mockyard_up=1.00, kubectl_describe=0.00, kubectl_logs=0.00, mockyard_down_runs=0.00, mockyard_reload_runs=0.00, mockyard_status_runs=0.50, mockyard_up_runs=0.50, mockyard_wire_runs=0.00, podman_builds=0.00, refused_calls=0.00, seconds_to_fixed=121.60, seconds_until_app_saw_context=5.05

Total cost: 0.355 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
