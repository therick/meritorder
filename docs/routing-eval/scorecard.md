# Routing scorecard

2000 simulated tasks (mix `standard`, seed 1), a price of $15 per failed attempt, 10% of later turns after a 5-60 minute pause, up to 3 attempts per task. Prices and quality scores from prices.json (2026-11-12T12:28:15+00:00). No model was called: outcomes are drawn from each model's published ability against each task's difficulty (docs/guides/routing.md#how-we-measure-routing).

A failed attempt costs someone time: noticing it, asking again, waiting, cleaning up; here that time has a price per failed attempt, an assumption you can change (`--human-cost`). Totals count model spend plus failed attempts times that price: they're what the work costs, not time saved.

## All tasks

| Strategy | Success | Model spend /finished | Time lost /finished | Total /finished, counting failed attempts | Model spend, all | Time lost to failed attempts, all | Escalated | Escalation helped | Too high | Too low | Saves vs Sonnet (model spend) | Saves vs Opus (model spend) | Saves vs Sonnet in total |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Always Claude Opus | 97.7% | $1.56 | $2.53 | $4.08 | $3,040.94 | $4,935 | 0.0% | – | 88.8% | 1.8% | -95.5% | 0.0% | -18.2% |
| Always Claude Sonnet | 97.4% | $0.7983 | $2.66 | $3.46 | $1,555.06 | $5,190 | 0.0% | – | 88.3% | 2.1% | 0.0% | 48.9% | 0.0% |
| Always the cheapest (deepseek-v4.1-flash) | 94.6% | $0.0208 | $4.15 | $4.17 | $39.31 | $7,845 | 0.0% | – | 25.4% | 5.2% | 97.5% | 98.7% | -16.9% |
| auto, model_choice threshold | 97.5% | $1.05 | $2.62 | $3.68 | $2,055.39 | $5,115 | 4.5% | 81.5% | 63.1% | 2.1% | -32.2% | 32.4% | -6.3% |
| auto, model_choice cost_per_success | 96.8% | $0.4027 | $3.07 | $3.47 | $779.28 | $5,940 | 4.3% | 79.3% | 37.2% | 3.1% | 49.9% | 74.4% | 0.4% |
| auto, model_choice expected_cost | 97.7% | $0.4109 | $2.67 | $3.08 | $802.98 | $5,220 | 7.5% | 78.3% | 63.2% | 2.7% | 48.4% | 73.6% | 10.7% |
| auto, threshold, escalating on evidence (example) | 97.6% | $1.14 | $2.52 | $3.67 | $2,234.27 | $4,920 | 10.7% | 65.1% | 63.5% | 1.7% | -43.7% | 26.5% | -6.1% |
| auto, expected_cost, with its cascade (one escalation) | 97.8% | $0.5477 | $2.54 | $3.09 | $1,071.30 | $4,965 | 12.1% | 61.7% | 70.0% | 2.1% | 31.1% | 64.8% | 10.5% |
| Oracle: the cheapest model that succeeds (lower bound) | 98.7% | $0.1649 | $1.87 | $2.04 | $325.40 | $3,690 | 0.0% | – | 0.0% | 0.0% | 79.1% | 89.3% | 40.5% |

## By task class

### coding-easy (559 tasks)

| Strategy | Success | Model spend /finished | Time lost /finished | Total /finished, counting failed attempts | Too high | Too low | Levels |
|---|---|---|---|---|---|---|---|
| Always Claude Opus | 100.0% | $0.4319 | $0.9392 | $1.37 | 93.7% | 0.0% | named 559 |
| Always Claude Sonnet | 100.0% | $0.2159 | $0.9392 | $1.16 | 93.7% | 0.0% | named 559 |
| Always the cheapest (deepseek-v4.1-flash) | 100.0% | $0.0039 | $0.9392 | $0.9431 | 3.8% | 0.0% | named 559 |
| auto, model_choice threshold | 100.0% | $0.0516 | $0.9392 | $0.9908 | 35.1% | 0.0% | coding:2 369, coding:3 106, coding:4 81, general:2 3 |
| auto, model_choice cost_per_success | 100.0% | $0.0244 | $0.9392 | $0.9636 | 16.6% | 0.0% | coding:2 369, coding:3 106, coding:4 81, general:2 3 |
| auto, model_choice expected_cost | 100.0% | $0.0269 | $0.9392 | $0.9660 | 38.6% | 0.0% | coding:2 369, coding:3 106, coding:4 81, general:2 3 |
| auto, threshold, escalating on evidence (example) | 100.0% | $0.0532 | $0.9392 | $0.9924 | 35.4% | 0.0% | coding:2 369, coding:3 106, coding:4 81, general:2 3 |
| auto, expected_cost, with its cascade (one escalation) | 100.0% | $0.0278 | $0.9392 | $0.9670 | 60.5% | 0.0% | coding:2 369, coding:3 106, coding:4 81, general:2 3 |
| Oracle: the cheapest model that succeeds (lower bound) | 100.0% | $0.0039 | $0.9392 | $0.9431 | 0.0% | 0.0% | named 559 |

### coding-medium (740 tasks)

| Strategy | Success | Model spend /finished | Time lost /finished | Total /finished, counting failed attempts | Too high | Too low | Levels |
|---|---|---|---|---|---|---|---|
| Always Claude Opus | 100.0% | $1.76 | $1.28 | $3.04 | 91.4% | 0.4% | named 740 |
| Always Claude Sonnet | 100.0% | $0.8794 | $1.26 | $2.14 | 91.5% | 0.3% | named 740 |
| Always the cheapest (deepseek-v4.1-flash) | 99.9% | $0.0185 | $1.54 | $1.56 | 4.9% | 1.9% | named 740 |
| auto, model_choice threshold | 100.0% | $0.3135 | $1.34 | $1.65 | 90.4% | 0.8% | coding:3 437, coding:4 296, general:2 7 |
| auto, model_choice cost_per_success | 100.0% | $0.2051 | $1.40 | $1.60 | 38.6% | 1.2% | coding:3 437, coding:4 296, general:2 7 |
| auto, model_choice expected_cost | 100.0% | $0.2299 | $1.34 | $1.57 | 90.4% | 0.8% | coding:3 437, coding:4 296, general:2 7 |
| auto, threshold, escalating on evidence (example) | 100.0% | $0.4296 | $1.26 | $1.69 | 90.5% | 0.3% | coding:3 437, coding:4 296, general:2 7 |
| auto, expected_cost, with its cascade (one escalation) | 100.0% | $0.2597 | $1.32 | $1.58 | 90.5% | 0.7% | coding:3 437, coding:4 296, general:2 7 |
| Oracle: the cheapest model that succeeds (lower bound) | 100.0% | $0.0251 | $1.22 | $1.24 | 0.0% | 0.0% | named 740 |

### coding-hard (128 tasks)

| Strategy | Success | Model spend /finished | Time lost /finished | Total /finished, counting failed attempts | Too high | Too low | Levels |
|---|---|---|---|---|---|---|---|
| Always Claude Opus | 76.6% | $12.05 | $20.36 | $32.41 | 51.6% | 14.1% | named 128 |
| Always Claude Sonnet | 75.0% | $6.33 | $21.41 | $27.73 | 48.4% | 15.6% | named 128 |
| Always the cheapest (deepseek-v4.1-flash) | 55.5% | $0.2596 | $43.73 | $43.99 | 0.0% | 31.2% | named 128 |
| auto, model_choice threshold | 81.2% | $13.97 | $16.44 | $30.41 | 49.2% | 9.4% | coding:3 11, coding:4 31, coding:5 86 |
| auto, model_choice cost_per_success | 79.7% | $4.98 | $17.79 | $22.77 | 41.4% | 11.7% | coding:3 11, coding:4 31, coding:5 86 |
| auto, model_choice expected_cost | 80.5% | $4.93 | $17.18 | $22.11 | 43.8% | 10.9% | coding:3 11, coding:4 31, coding:5 86 |
| auto, threshold, escalating on evidence (example) | 82.8% | $14.51 | $14.86 | $29.37 | 52.3% | 6.2% | coding:3 11, coding:4 31, coding:5 86 |
| auto, expected_cost, with its cascade (one escalation) | 82.0% | $6.61 | $15.71 | $22.32 | 46.9% | 8.6% | coding:3 11, coding:4 31, coding:5 86 |
| Oracle: the cheapest model that succeeds (lower bound) | 86.7% | $1.84 | $11.35 | $13.19 | 0.0% | 0.0% | named 128 |

### coding-very-hard (10 tasks)

| Strategy | Success | Model spend /finished | Time lost /finished | Total /finished, counting failed attempts | Too high | Too low | Levels |
|---|---|---|---|---|---|---|---|
| Always Claude Opus | 60.0% | $44.92 | $42.50 | $87.42 | 20.0% | 40.0% | named 10 |
| Always Claude Sonnet | 60.0% | $25.56 | $47.50 | $73.06 | 20.0% | 50.0% | named 10 |
| Always the cheapest (deepseek-v4.1-flash) | 30.0% | $1.44 | $120.00 | $121.44 | 0.0% | 60.0% | named 10 |
| auto, model_choice threshold | 60.0% | $56.05 | $40.00 | $96.05 | 30.0% | 30.0% | coding:3 1, coding:4 1, coding:5 8 |
| auto, model_choice cost_per_success | 60.0% | $17.53 | $37.50 | $55.03 | 20.0% | 30.0% | coding:3 1, coding:4 1, coding:5 8 |
| auto, model_choice expected_cost | 60.0% | $17.72 | $37.50 | $55.22 | 20.0% | 30.0% | coding:3 1, coding:4 1, coding:5 8 |
| auto, threshold, escalating on evidence (example) | 60.0% | $57.26 | $40.00 | $97.26 | 30.0% | 30.0% | coding:3 1, coding:4 1, coding:5 8 |
| auto, expected_cost, with its cascade (one escalation) | 60.0% | $27.30 | $35.00 | $62.30 | 20.0% | 20.0% | coding:3 1, coding:4 1, coding:5 8 |
| Oracle: the cheapest model that succeeds (lower bound) | 80.0% | $12.12 | $15.00 | $27.12 | 0.0% | 0.0% | named 10 |

### chat-short (159 tasks)

| Strategy | Success | Model spend /finished | Time lost /finished | Total /finished, counting failed attempts | Too high | Too low | Levels |
|---|---|---|---|---|---|---|---|
| Always Claude Opus | 100.0% | $0.0057 | $0.0000 | $0.0057 | 100.0% | 0.0% | named 159 |
| Always Claude Sonnet | 100.0% | $0.0029 | $0.0000 | $0.0029 | 100.0% | 0.0% | named 159 |
| Always the cheapest (deepseek-v4.1-flash) | 100.0% | $0.00011 | $0.0000 | $0.00011 | 100.0% | 0.0% | named 159 |
| auto, model_choice threshold | 100.0% | $2.7e-05 | $0.0000 | $2.7e-05 | 0.0% | 0.0% | general:1 159 |
| auto, model_choice cost_per_success | 100.0% | $2.7e-05 | $0.0000 | $2.7e-05 | 0.0% | 0.0% | general:1 159 |
| auto, model_choice expected_cost | 100.0% | $2.7e-05 | $0.0000 | $2.7e-05 | 0.0% | 0.0% | general:1 159 |
| auto, threshold, escalating on evidence (example) | 100.0% | $2.7e-05 | $0.0000 | $2.7e-05 | 0.0% | 0.0% | general:1 159 |
| auto, expected_cost, with its cascade (one escalation) | 100.0% | $2.7e-05 | $0.0000 | $2.7e-05 | 0.0% | 0.0% | general:1 159 |
| Oracle: the cheapest model that succeeds (lower bound) | 100.0% | $2.7e-05 | $0.0000 | $2.7e-05 | 0.0% | 0.0% | named 159 |

### chat (278 tasks)

| Strategy | Success | Model spend /finished | Time lost /finished | Total /finished, counting failed attempts | Too high | Too low | Levels |
|---|---|---|---|---|---|---|---|
| Always Claude Opus | 100.0% | $0.0540 | $1.13 | $1.19 | 92.4% | 0.0% | named 278 |
| Always Claude Sonnet | 100.0% | $0.0270 | $1.13 | $1.16 | 92.4% | 0.0% | named 278 |
| Always the cheapest (deepseek-v4.1-flash) | 100.0% | $0.00074 | $1.19 | $1.19 | 91.4% | 0.0% | named 278 |
| auto, model_choice threshold | 100.0% | $0.0027 | $1.13 | $1.14 | 92.4% | 0.0% | general:2 240, general:3 38 |
| auto, model_choice cost_per_success | 100.0% | $0.00082 | $1.19 | $1.19 | 91.7% | 0.0% | general:2 240, general:3 38 |
| auto, model_choice expected_cost | 100.0% | $0.0022 | $1.13 | $1.14 | 92.4% | 0.0% | general:2 240, general:3 38 |
| auto, threshold, escalating on evidence (example) | 100.0% | $0.0027 | $1.13 | $1.14 | 92.4% | 0.0% | general:2 240, general:3 38 |
| auto, expected_cost, with its cascade (one escalation) | 100.0% | $0.0023 | $1.13 | $1.14 | 92.4% | 0.0% | general:2 240, general:3 38 |
| Oracle: the cheapest model that succeeds (lower bound) | 100.0% | $0.00046 | $1.13 | $1.13 | 0.0% | 0.0% | named 278 |

### analysis (126 tasks)

| Strategy | Success | Model spend /finished | Time lost /finished | Total /finished, counting failed attempts | Too high | Too low | Levels |
|---|---|---|---|---|---|---|---|
| Always Claude Opus | 89.7% | $0.2516 | $7.96 | $8.22 | 73.8% | 9.5% | named 126 |
| Always Claude Sonnet | 87.3% | $0.1364 | $9.82 | $9.95 | 67.5% | 12.7% | named 126 |
| Always the cheapest (deepseek-v4.1-flash) | 65.9% | $0.0055 | $28.73 | $28.74 | 31.0% | 35.7% | named 126 |
| auto, model_choice threshold | 82.5% | $0.0427 | $12.84 | $12.88 | 59.5% | 16.7% | general:2 45, general:3 81 |
| auto, model_choice cost_per_success | 72.2% | $0.0084 | $22.09 | $22.10 | 44.4% | 28.6% | general:2 45, general:3 81 |
| auto, model_choice expected_cost | 86.5% | $0.0329 | $12.80 | $12.83 | 50.8% | 24.6% | general:2 45, general:3 81 |
| auto, threshold, escalating on evidence (example) | 82.5% | $0.0427 | $12.84 | $12.88 | 59.5% | 16.7% | general:2 45, general:3 81 |
| auto, expected_cost, with its cascade (one escalation) | 86.5% | $0.0490 | $11.83 | $11.88 | 57.9% | 19.8% | general:2 45, general:3 81 |
| Oracle: the cheapest model that succeeds (lower bound) | 93.7% | $0.0313 | $4.83 | $4.86 | 0.0% | 0.0% | named 126 |

## How sure

90% intervals from a paired bootstrap over the tasks (400 resamples). A few long, hard tasks carry much of the spend, so totals move more than success rates.

| Strategy | Success | Model spend /finished | Total /finished, counting failed attempts | Saves vs Sonnet (model spend) |
|---|---|---|---|---|
| Always Claude Opus | 97.1% to 98.2% | $1.43 to $1.70 | $3.70 to $4.48 | -101.9% to -88.4% |
| Always Claude Sonnet | 96.8% to 98.0% | $0.7309 to $0.8690 | $3.14 to $3.83 | 0.0% to 0.0% |
| Always the cheapest (deepseek-v4.1-flash) | 93.8% to 95.3% | $0.0188 to $0.0229 | $3.74 to $4.64 | 97.4% to 97.6% |
| auto, model_choice threshold | 96.9% to 98.0% | $0.8753 to $1.25 | $3.25 to $4.13 | -46.6% to -16.6% |
| auto, model_choice cost_per_success | 96.1% to 97.3% | $0.3463 to $0.4639 | $3.12 to $3.86 | 45.5% to 54.8% |
| auto, model_choice expected_cost | 97.1% to 98.2% | $0.3550 to $0.4717 | $2.77 to $3.44 | 44.1% to 53.0% |
| auto, threshold, escalating on evidence (example) | 97.0% to 98.1% | $0.9611 to $1.34 | $3.24 to $4.12 | -57.5% to -29.1% |
| auto, expected_cost, with its cascade (one escalation) | 97.2% to 98.2% | $0.4548 to $0.6463 | $2.77 to $3.45 | 23.1% to 38.7% |
| Oracle: the cheapest model that succeeds (lower bound) | 98.2% to 99.1% | $0.1220 to $0.2184 | $1.79 to $2.29 | 73.3% to 83.8% |

## Sensitivity: the price per failed attempt

Total per finished task, counting failed attempts, at each price per failed attempt ($0 is model spend alone).

| Strategy | $0 | $5 | $15 | $50 |
|---|---|---|---|---|
| Always Claude Opus | $1.56 | $2.40 | $4.08 | $9.98 |
| Always Claude Sonnet | $0.7983 | $1.69 | $3.46 | $9.68 |
| Always the cheapest (deepseek-v4.1-flash) | $0.0208 | $1.40 | $4.17 | $13.84 |
| auto, model_choice threshold | $1.05 | $1.93 | $3.68 | $9.80 |
| auto, model_choice cost_per_success | $0.4027 | $1.43 | $3.47 | $10.64 |
| auto, model_choice expected_cost | $0.4109 | $1.30 | $3.08 | $9.32 |
| auto, threshold, escalating on evidence (example) | $1.14 | $1.98 | $3.67 | $9.55 |
| auto, expected_cost, with its cascade (one escalation) | $0.5477 | $1.39 | $3.09 | $9.01 |
| Oracle: the cheapest model that succeeds (lower bound) | $0.1649 | $0.7883 | $2.04 | $6.40 |

## Sensitivity: mix

400 tasks per value. Each cell: success, model spend per finished task, and the total per finished task counting failed attempts.

| Strategy | mix easier | mix standard | mix harder |
|---|---|---|---|
| Always Claude Sonnet | 98.8%, $0.5548, $2.45 | 98.8%, $0.6978, $2.94 | 90.8%, $2.20, $9.06 |
| auto, model_choice threshold | 99.5%, $0.5851, $2.21 | 99.0%, $0.8522, $2.94 | 93.0%, $3.71, $9.47 |
| auto, model_choice cost_per_success | 98.2%, $0.2515, $2.35 | 98.8%, $0.3149, $2.63 | 89.0%, $1.53, $9.19 |
| auto, model_choice expected_cost | 99.0%, $0.2578, $2.15 | 99.0%, $0.3295, $2.60 | 90.0%, $1.54, $8.71 |

## Sensitivity: pause share

400 tasks per value. Each cell: success, model spend per finished task, and the total per finished task counting failed attempts.

| Strategy | pause_share 0.0 | pause_share 0.1 | pause_share 0.3 |
|---|---|---|---|
| Always Claude Sonnet | 98.8%, $0.5044, $2.74 | 98.8%, $0.6978, $2.94 | 98.8%, $0.7431, $2.98 |
| auto, model_choice threshold | 99.0%, $0.6418, $2.73 | 99.0%, $0.8522, $2.94 | 99.0%, $0.9564, $3.04 |
| auto, model_choice cost_per_success | 98.8%, $0.2123, $2.53 | 98.8%, $0.3149, $2.63 | 98.8%, $0.5648, $2.88 |
| auto, model_choice expected_cost | 98.8%, $0.2240, $2.50 | 99.0%, $0.3295, $2.60 | 98.8%, $0.5844, $2.90 |

## Sensitivity: quality error

400 tasks per value. Each cell: success, model spend per finished task, and the total per finished task counting failed attempts.

| Strategy | quality_error 0.0 | quality_error 3.0 |
|---|---|---|
| Always Claude Sonnet | 98.8%, $0.6978, $2.94 | 98.8%, $0.6908, $2.89 |
| auto, model_choice threshold | 99.0%, $0.8522, $2.94 | 98.2%, $0.9447, $3.31 |
| auto, model_choice cost_per_success | 98.8%, $0.3149, $2.63 | 98.2%, $0.3438, $2.90 |
| auto, model_choice expected_cost | 99.0%, $0.3295, $2.60 | 98.2%, $0.3554, $2.84 |

## Calibration

Simulated first-attempt success against Epoch's curves, by model (coding ability).

| Model | Ability | Hard class | FrontierSWE (Epoch) | SWE-bench mix | SWE-bench Verified (fit) |
|---|---|---|---|---|---|
| claude-fable | 171.1 | 69% | 70% | 89% | 88% |
| gemini-carbon | 168.5 | 61% | 61% | 88% | 87% |
| gpt-terra | 167.7 | 58% | 58% | 88% | 86% |
| gpt-astra | 167.5 | 57% | 58% | 88% | 86% |
| claude-opus | 167.4 | 57% | 57% | 88% | 86% |
| claude-sonnet | 166.8 | 54% | 55% | 88% | 86% |
| gemini-argon | 164.8 | 47% | 47% | 87% | 84% |
| gpt-sol | 163.9 | 44% | 44% | 87% | 84% |
| claude-haiku | 163.0 | 41% | 41% | 86% | 83% |
| kimi-k3.1 | 161.4 | 35% | 35% | 86% | 82% |
| grok | 161.2 | 35% | 34% | 86% | 82% |
| deepseek-v4.1-flash | 161.0 | 34% | 34% | 86% | 82% |
| gpt-luna | 160.3 | 32% | 31% | 85% | 81% |
| kimi-k3 | 159.8 | 30% | 30% | 85% | 81% |
| glm-5.3 | 159.6 | 29% | 29% | 85% | 81% |
| deepseek-v4.1-flash-1017 | 159.4 | 29% | 29% | 85% | 81% |
| mistral-large-4 | 158.9 | 27% | 27% | 85% | 80% |
| muse-spark | 158.5 | 26% | 26% | 84% | 80% |
| gemini-flash | 157.9 | 24% | 24% | 84% | 79% |
| muse-spark-open | 155.4 | 18% | 18% | 83% | 77% |
| glm-5.3-flash | 155.3 | 18% | 18% | 83% | 77% |
| deepseek-v4-pro | 146.0 | 4% | 5% | 74% | 68% |
| gemini-flash-lite | 145.6 | 4% | 5% | 74% | 68% |
| gemma-4-31b | 144.3 | 3% | 4% | 72% | 66% |
| minimax-m3 | 143.5 | 3% | 4% | 71% | 65% |
| qwen3-coder | 143.5 | 2% | 4% | 71% | 65% |
| nemotron-3-ultra | 142.5 | 2% | 3% | 69% | 64% |
| gpt-oss-120b | 140.2 | 1% | 2% | 65% | 61% |
| gpt-oss-20b | 135.0 | 0% | 1% | 53% | 55% |
| llama-4-maverick | 132.1 | 0% | 1% | 45% | 51% |

