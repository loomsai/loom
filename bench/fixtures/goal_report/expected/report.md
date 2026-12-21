# Measured-goal report

- Step: cutover-week-2 (after cutover), started 2026-03-20T00:00:00Z
- Judge J: 0.900 (calibration)
- Decision rule: margin 7 or 5 points; 3 judged trials per question; judge J at least 0.6; at least 30 units to gate; the main cohorts carry 80% of spend; a decomposition at most 14 days old; 10,000 bootstrap resamples, seed 7

## Cohorts

| Cohort | Spend share | Traffic share | Units | Guarded | Main | Status |
| --- | --- | --- | --- | --- | --- | --- |
| cohort-a | 70.0% | 66.7% | 30 | yes | yes | gated |
| cohort-b | 20.0% | 22.2% | 6 | yes | yes | reported, not gated (6 units, below 30) |
| cohort-c | 10.0% | 11.1% | 6 | no | no | reported, not gated (outside the main cohorts) |

## Decomposition

| Cohort | Window | tokens per question | tool definitions (per call) | calls and turns | time to first evidence | time to answer | Basis |
| --- | --- | --- | --- | --- | --- | --- | --- |
| cohort-a | 2026-03-02 to 2026-03-15 | 7,000 | 900 | 3.00 calls, 3.00 turns | 2,600 ms | 6,500 ms | measured |
| cohort-b | 2026-03-02 to 2026-03-15 | 6,500 | 900 | 3.00 calls, 3.00 turns | 2,600 ms | 6,500 ms | measured |
| cohort-c | 2026-03-02 to 2026-03-15 | 5,000 | 900 | 2.00 calls, 2.00 turns | 2,600 ms | 6,500 ms | measured |

## Lever caps

| Cohort | tool definitions | tool results | history | output | tool time |
| --- | --- | --- | --- | --- | --- |
| cohort-a | 38.6% | 25.0% | 30.0% | 5.0% | 30.0% |
| cohort-b | 41.5% | 25.0% | 30.0% | 5.0% | 30.0% |
| cohort-c | 36.0% | 25.0% | 30.0% | 5.0% | 30.0% |

## cohort-a

Status: gated; guarded.

### Held-back comparison

| Measure | B vs held-back A0 | Units (B, A0) |
| --- | --- | --- |
| tokens per question (cost-weighted) | -20.0% (ratio 0.800, 95% CI 0.751 to 0.852) | 30, 30 |
| time to answer | -20.0% (ratio 0.800, 95% CI 0.750 to 0.854) | 30, 30 |

| Measure | B vs A0 | B vs A5 |
| --- | --- | --- |
| tokens per question | -45.5% (ratio 0.545, 95% CI 0.540 to 0.549, n 28); left out: no_ok_trial 2 | -27.4% (ratio 0.726, 95% CI 0.719 to 0.732, n 28); left out: no_ok_trial 2 |
| tool definitions | -70.0% (ratio 0.300, 95% CI 0.300 to 0.300, n 28); left out: no_ok_trial 2; p50 A 3,000, B 900; p95 A 3,000, B 900 tokens per call; tools offered A 40.0, B 9.0 | -25.0% (ratio 0.750, 95% CI 0.750 to 0.750, n 28); left out: no_ok_trial 2; p50 A 1,200, B 900; p95 A 1,200, B 900 tokens per call; tools offered A 12.0, B 9.0 |
| calls and turns | tool calls -2.00 (A 6.00, B 4.00; 95% CI -2.00 to -2.00, n 28); left out: no_ok_trial 2; model calls -2.00 (A 5.00, B 3.00; 95% CI -2.00 to -2.00, n 28); left out: no_ok_trial 2; tool calls per turn +0.50 (A 1.50, B 2.00; 95% CI +0.50 to +0.50, n 28); left out: no_ok_trial 2 | tool calls -1.00 (A 5.00, B 4.00; 95% CI -1.00 to -1.00, n 28); left out: no_ok_trial 2; model calls -1.00 (A 4.00, B 3.00; 95% CI -1.00 to -1.00, n 28); left out: no_ok_trial 2; tool calls per turn +0.33 (A 1.67, B 2.00; 95% CI +0.33 to +0.33, n 28); left out: no_ok_trial 2 |
| time to first evidence | -29.1% (ratio 0.709, 95% CI 0.686 to 0.732, n 28); left out: no_ok_trial 2; p50 A 3,434 ms, B 2,549 ms; p95 A 4,732 ms, B 3,707 ms; p95 ratio 0.783 (95% CI 0.673 to 0.783) | -24.7% (ratio 0.753, 95% CI 0.725 to 0.781, n 28); left out: no_ok_trial 2; p50 A 3,239 ms, B 2,549 ms; p95 A 4,473 ms, B 3,707 ms; p95 ratio 0.829 (95% CI 0.698 to 0.922) |
| time to answer | -30.5% (ratio 0.695, 95% CI 0.688 to 0.702, n 28); left out: no_ok_trial 2; p50 A 9,173 ms, B 6,305 ms; p95 A 12,398 ms, B 8,399 ms; p95 ratio 0.677 (95% CI 0.666 to 0.697) | -22.6% (ratio 0.774, 95% CI 0.765 to 0.784, n 28); left out: no_ok_trial 2; p50 A 8,173 ms, B 6,305 ms; p95 A 10,714 ms, B 8,399 ms; p95 ratio 0.784 (95% CI 0.760 to 0.813) |
| answer quality | withheld: an arm's broken-run share exceeds the failure limit | withheld: an arm's broken-run share exceeds the failure limit |
| cost-of-pass | -42.5% (ratio 0.575, 95% CI 0.510 to 0.659, n 28) | -23.4% (ratio 0.766, 95% CI 0.700 to 0.853, n 28) |
| upstream calls | -6.00 (A 6.00, B 0.00; 95% CI -6.00 to -6.00, n 28); left out: no_ok_trial 2 | -5.00 (A 5.00, B 0.00; 95% CI -5.00 to -5.00, n 28); left out: no_ok_trial 2 |
| selection errors | A 14.3%; B 7.1%; B − A -0.07 (A 0.14, B 0.07; 95% CI -0.16 to +0.03, n 28); left out: no_ok_trial 2 | A 16.7%; B 7.1%; B − A -0.10 (A 0.17, B 0.07; 95% CI -0.22 to +0.04, n 28); left out: no_ok_trial 2 |
| Loom-side cost | +0.001400 (A 0.000000, B 0.001400; 95% CI +0.001400 to +0.001400, n 28); left out: no_ok_trial 2 | +0.001400 (A 0.000000, B 0.001400; 95% CI +0.001400 to +0.001400, n 28); left out: no_ok_trial 2 |

### Attribution

| Arm | tokens per question against B |
| --- | --- |
| b_fanout | not interpretable (guard refused 6.0%) |
| b_snippet | no score: proof failed |

Addressable share: not measured: b_snippet: no score: proof failed.

### After the cutover

| Measure | Figure |
| --- | --- |
| fallback rate, integration-a, week of 2026-03-02 | 2.5% (1 of 40; read-before-write lookups 0, counted apart) |
| fallback rate, integration-a, week of 2026-03-09 | 0.0% (0 of 38; read-before-write lookups 2, counted apart) |
| upstream calls | 0.30 per-system calls per question; 1.00 live legs per question (deployment-wide, 2026-03-02 to 2026-03-15) |

- Fallback rate is 2.5% for integration-a in the week of 2026-03-02: its cutover is reopened.

### Before and after the cutover

| Measure | Before | After | Change |
| --- | --- | --- | --- |
| tokens per question | 12,000.00 | 7,000.00 | -41.7% |
| tool definitions (tokens per call) | 3,000.00 | 900.00 | -70.0% |
| model calls per question | 5.00 | 3.00 | -40.0% |
| turns per question | 5.00 | 3.00 | -40.0% |
| tool calls per question | 6.00 | 4.00 | -33.3% |
| time to first evidence (ms) | 3,600.00 | 2,600.00 | -27.8% |
| time to answer (ms) | 9,000.00 | 6,500.00 | -27.8% |

Token basis: before measured, after measured.

### Verdicts

- answer quality, B vs A0: withheld: an arm's broken-run share exceeds the failure limit
- answer quality, B vs A5: withheld: an arm's broken-run share exceeds the failure limit
- Cost: Quality was not shown non-inferior (`fail`, `unresolved` or `withheld`): no saving is claimed.
- Time: Time saving claimed: the upper bound of B/A5 time to answer is below 1.

## cohort-b

Status: reported, not gated (6 units, below 30); guarded.

### Held-back comparison

No held-back window.

| Measure | B vs A0 | B vs A5 |
| --- | --- | --- |
| tokens per question | -45.2% (ratio 0.548, 95% CI 0.546 to 0.551, n 6) | -25.2% (ratio 0.748, 95% CI 0.746 to 0.750, n 6) |
| tool definitions | -70.0% (ratio 0.300, 95% CI 0.300 to 0.300, n 6); p50 A 3,000, B 900; p95 A 3,000, B 900 tokens per call; tools offered A 40.0, B 9.0 | -25.0% (ratio 0.750, 95% CI 0.750 to 0.750, n 6); p50 A 1,200, B 900; p95 A 1,200, B 900 tokens per call; tools offered A 12.0, B 9.0 |
| calls and turns | tool calls -2.00 (A 6.00, B 4.00; 95% CI -2.00 to -2.00, n 6); model calls -2.00 (A 5.00, B 3.00; 95% CI -2.00 to -2.00, n 6); tool calls per turn +0.50 (A 1.50, B 2.00; 95% CI +0.50 to +0.50, n 6) | tool calls -1.00 (A 5.00, B 4.00; 95% CI -1.00 to -1.00, n 6); model calls -1.00 (A 4.00, B 3.00; 95% CI -1.00 to -1.00, n 6); tool calls per turn +0.33 (A 1.67, B 2.00; 95% CI +0.33 to +0.33, n 6) |
| time to first evidence | -31.8% (ratio 0.682, 95% CI 0.629 to 0.739, n 6); p50 A 2,993 ms, B 2,287 ms; p95 A 5,115 ms, B 3,103 ms; p95 ratio 0.607 (95% CI 0.607 to 0.651) | -24.6% (ratio 0.754, 95% CI 0.675 to 0.842, n 6); p50 A 2,715 ms, B 2,287 ms; p95 A 3,850 ms, B 3,103 ms; p95 ratio 0.806 (95% CI 0.699 to 0.806) |
| time to answer | -31.3% (ratio 0.687, 95% CI 0.686 to 0.688, n 6); p50 A 7,603 ms, B 5,209 ms; p95 A 11,340 ms, B 7,914 ms; p95 ratio 0.698 (95% CI 0.688 to 0.698) | -22.7% (ratio 0.773, 95% CI 0.764 to 0.783, n 6); p50 A 6,753 ms, B 5,209 ms; p95 A 9,934 ms, B 7,914 ms; p95 ratio 0.797 (95% CI 0.757 to 0.797) |
| answer quality | unresolved: +0.0 points (95% CI +0.0 to +0.0; margin −7 points, band ±4.0, n 6); judge-calibrated +0.0 points (95% CI +0.0 to +0.0) | unresolved: +0.0 points (95% CI +0.0 to +0.0; margin −7 points, band ±4.0, n 6); judge-calibrated +0.0 points (95% CI +0.0 to +0.0) |
| cost-of-pass | -40.3% (ratio 0.597, 95% CI 0.555 to 0.629, n 6) | -23.7% (ratio 0.763, 95% CI 0.669 to 0.888, n 6) |
| upstream calls | -6.00 (A 6.00, B 0.00; 95% CI -6.00 to -6.00, n 6) | -5.00 (A 5.00, B 0.00; 95% CI -5.00 to -5.00, n 6) |
| selection errors | A 22.2%; B 5.6%; B − A -0.17 (A 0.22, B 0.06; 95% CI -0.33 to +0.00, n 6) | A 27.8%; B 5.6%; B − A -0.22 (A 0.28, B 0.06; 95% CI -0.33 to -0.11, n 6) |
| Loom-side cost | +0.001400 (A 0.000000, B 0.001400; 95% CI +0.001400 to +0.001400, n 6) | +0.001400 (A 0.000000, B 0.001400; 95% CI +0.001400 to +0.001400, n 6) |

Addressable share: not measured: b_snippet did not run.

### After the cutover

| Measure | Figure |
| --- | --- |
| fallback rate | not measured: the integration map names no integration of the cohort |
| upstream calls | 0.30 per-system calls per question; 1.00 live legs per question (deployment-wide, 2026-03-02 to 2026-03-15) |

### Before and after the cutover

not measured: the baseline report has no decomposition of the cohort.

## cohort-c

Status: reported, not gated (outside the main cohorts); answer app.

| Measure | Figure |
| --- | --- |
| answer quality | unresolved: +0.0 points (95% CI +0.0 to +0.0; margin −7 points, band ±4.0, n 6); judge-calibrated +0.0 points (95% CI +0.0 to +0.0) |
| cost per answer | A0 $0.0360, B $0.0195 |
| answer latency | A0 p50 9,924 ms, p95 10,970 ms; B p50 7,044 ms, p95 7,757 ms |
| time to answer, B vs A0 | -30.6% (ratio 0.694, 95% CI 0.689 to 0.698, n 6) |

Addressable share: not measured: b_snippet did not run.

### After the cutover

| Measure | Figure |
| --- | --- |
| fallback rate | not measured: the decomposition ran without --integration-map |
| upstream calls | 0.30 per-system calls per question; 1.00 live legs per question (deployment-wide, 2026-03-02 to 2026-03-15) |

### Before and after the cutover

not measured: the baseline report has no decomposition of the cohort.

## After the cutover, deployment-wide

| Measure | Figure |
| --- | --- |
| legs skipped for identity | 5.0% (10 of 200 live legs, 2026-03-02 to 2026-03-15; deployment-wide) |
| stale-hit rate | 5.0% (3 of 60 sampled hits, 2026-03-02 to 2026-03-15) |
| Loom-side cost | $0.001000 per question of background work over 1200 questions, 2026-03-02 to 2026-03-15 (measured) |
| turn roll-up (estimated, for trend only) | response tokens per turn 1,000.0, time to first evidence (ms) 1,600.0 |

## Modelled, not results

None.

## Triggers

| Trigger | State | Figure | Reason |
| --- | --- | --- | --- |
| dependent-chain share | not met | 12.5% of live-query turns in cohort-a | — |
| selection or multi-hop failure | not measurable | — | 40 judged questions; the floor is 250 |
| linked multi-hop failure | not measurable | — | 5 linked multi-hop and 29 single-hop questions; the floors are 50 and 200 |
| semantic-class recall | met | semantic +4.5 points (lower bound +3.2); identifier -0.5 points (lower bound -2.0) | — |
| batched-query saving | not measurable | — | no arm tagged batched_queries: the prototype is not in this run |
| table-default quality | not measurable | — | no b_table arm in this run |

## Lint

| Code | Severity | Cohort | Arm | Finding |
| --- | --- | --- | --- | --- |
| cohort_small | notice | cohort-b | — | 6 units, below 30: reported, not gated |
