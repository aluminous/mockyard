# Eval summary: 2026-11-14-after-fixes iteration 1

- driver: claude-code (2.1.325 (Claude Code))
- models: haiku=claude-haiku-5-5, sonnet=claude-sonnet-5-5
- skill: skills/mockyard sha256:fa75394af6dc7533
- mockyard venv: ~/.cache/mockyard-evals/venv-dd9a38520e0173f4-py3.14 (source digest dd9a38520e0173f4)
- budget: 5.606 of 7.0 USD
- skipped (budget): none
- metrics: re-read from each run's transcript.jsonl by `run.py --summarize` (turns and tokens summed over all result events)

| case | model | arm | runs | pass rate | assertions | turns | cost USD | wall s |
|---|---|---|---|---|---|---|---|---|
| mock/capture-catalog | haiku | with_skill | 3 | 3/3 | 1.00 | 27.3 | 0.031 | 184 |
| mock/capture-catalog | haiku | without_skill | 3 | 2/3 | 0.97 | 37.7 | 0.047 | 203 |
| mock/capture-catalog | sonnet | with_skill | 3 | 2/3 | 0.97 | 14.7 | 0.231 | 99 |
| mock/capture-catalog | sonnet | without_skill | 3 | 2/3 | 0.97 | 23.3 | 0.329 | 95 |
| mock/from-source-spring | haiku | with_skill | 3 | 3/3 | 1.00 | 32.3 | 0.046 | 176 |
| mock/from-source-spring | haiku | without_skill | 3 | 3/3 | 1.00 | 30.3 | 0.051 | 237 |
| mock/from-source-spring | sonnet | with_skill | 3 | 3/3 | 1.00 | 12.0 | 0.295 | 60 |
| mock/from-source-spring | sonnet | without_skill | 3 | 3/3 | 1.00 | 19.7 | 0.465 | 119 |
| topology/hub-two-targets | haiku | with_skill | 3 | 3/3 | 1.00 | 13.0 | 0.015 | 65 |
| topology/hub-two-targets | haiku | without_skill | 3 | 3/3 | 1.00 | 17.7 | 0.020 | 74 |
| topology/hub-two-targets | sonnet | with_skill | 3 | 3/3 | 1.00 | 12.0 | 0.143 | 28 |
| topology/hub-two-targets | sonnet | without_skill | 3 | 3/3 | 1.00 | 12.0 | 0.195 | 38 |

## Runs

| run | passed | turns | cost USD (source) | wall s | limit | failed assertions |
|---|---|---|---|---|---|---|
| mock/capture-catalog haiku without_skill #1 | yes | 40 | 0.058 (reported) | 246 |  |  |
| mock/capture-catalog haiku without_skill #2 | yes | 32 | 0.036 (reported) | 161 |  |  |
| mock/capture-catalog haiku without_skill #3 | no | 41 | 0.048 (reported) | 201 |  | hidden-unknown-product |
| mock/from-source-spring haiku without_skill #1 | yes | 33 | 0.050 (reported) | 196 |  |  |
| mock/from-source-spring haiku without_skill #2 | yes | 30 | 0.052 (reported) | 314 |  |  |
| mock/from-source-spring haiku without_skill #3 | yes | 28 | 0.051 (reported) | 201 |  |  |
| topology/hub-two-targets haiku without_skill #1 | yes | 14 | 0.015 (reported) | 55 |  |  |
| topology/hub-two-targets haiku without_skill #2 | yes | 18 | 0.019 (reported) | 76 |  |  |
| topology/hub-two-targets haiku without_skill #3 | yes | 21 | 0.025 (reported) | 91 |  |  |
| mock/capture-catalog haiku with_skill #1 | yes | 30 | 0.036 (reported) | 294 |  |  |
| mock/capture-catalog haiku with_skill #2 | yes | 24 | 0.023 (reported) | 98 |  |  |
| mock/capture-catalog haiku with_skill #3 | yes | 28 | 0.034 (reported) | 161 |  |  |
| mock/from-source-spring haiku with_skill #1 | yes | 36 | 0.044 (reported) | 170 |  |  |
| mock/from-source-spring haiku with_skill #2 | yes | 29 | 0.043 (reported) | 171 |  |  |
| mock/from-source-spring haiku with_skill #3 | yes | 32 | 0.051 (reported) | 188 |  |  |
| topology/hub-two-targets haiku with_skill #1 | yes | 10 | 0.014 (reported) | 50 |  |  |
| topology/hub-two-targets haiku with_skill #2 | yes | 15 | 0.015 (reported) | 48 |  |  |
| topology/hub-two-targets haiku with_skill #3 | yes | 14 | 0.014 (reported) | 98 |  |  |
| mock/capture-catalog sonnet without_skill #1 | yes | 26 | 0.322 (reported) | 92 |  |  |
| mock/capture-catalog sonnet without_skill #2 | yes | 24 | 0.364 (reported) | 102 |  |  |
| mock/capture-catalog sonnet without_skill #3 | no | 20 | 0.302 (reported) | 92 |  | hidden-product-not-shown-by-the-flows |
| mock/from-source-spring sonnet without_skill #1 | yes | 20 | 0.438 (reported) | 113 |  |  |
| mock/from-source-spring sonnet without_skill #2 | yes | 20 | 0.474 (reported) | 119 |  |  |
| mock/from-source-spring sonnet without_skill #3 | yes | 19 | 0.484 (reported) | 125 |  |  |
| topology/hub-two-targets sonnet without_skill #1 | yes | 12 | 0.212 (reported) | 41 |  |  |
| topology/hub-two-targets sonnet without_skill #2 | yes | 12 | 0.199 (reported) | 38 |  |  |
| topology/hub-two-targets sonnet without_skill #3 | yes | 12 | 0.174 (reported) | 35 |  |  |
| mock/capture-catalog sonnet with_skill #1 | yes | 14 | 0.239 (reported) | 67 |  |  |
| mock/capture-catalog sonnet with_skill #2 | yes | 15 | 0.249 (reported) | 179 |  |  |
| mock/capture-catalog sonnet with_skill #3 | no | 15 | 0.206 (reported) | 49 |  | hidden-product-not-shown-by-the-flows |
| mock/from-source-spring sonnet with_skill #1 | yes | 13 | 0.299 (reported) | 58 |  |  |
| mock/from-source-spring sonnet with_skill #2 | yes | 12 | 0.298 (reported) | 64 |  |  |
| mock/from-source-spring sonnet with_skill #3 | yes | 11 | 0.289 (reported) | 57 |  |  |
| topology/hub-two-targets sonnet with_skill #1 | yes | 15 | 0.148 (reported) | 29 |  |  |
| topology/hub-two-targets sonnet with_skill #2 | yes | 9 | 0.136 (reported) | 24 |  |  |
| topology/hub-two-targets sonnet with_skill #3 | yes | 12 | 0.146 (reported) | 30 |  |  |

Runs with more than one `result` event (a late task-notification started another turn; turns and tokens are summed across them):
- mock/from-source-spring haiku with_skill #3: 2 result events, 32 turns

Total cost: 5.605 USD (sources: reported). `reported` is the `total_cost_usd` Claude Code prints, also on a subscription login (usage counts against the plan, not a bill); `estimated` comes from harness/models.py PRICES.
