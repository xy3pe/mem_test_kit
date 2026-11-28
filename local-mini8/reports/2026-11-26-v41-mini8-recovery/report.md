# Canonical Memory Evaluation Report

- Queries: 3
- Sources: locomo_refined, longmemeval

| Source | Family | Protocol | Raw family | Top K | Arm | Primary metric | Score | Recall@10 | Cache hit |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| locomo_refined | single_fact_recall | locomo.refined-1.0.0.v1 | 4 | 10 | baseline | locomo_refined_judge_pass_rate | 0.0000 | 1.0000 | 0.0000 |
| locomo_refined | single_fact_recall | locomo.refined-1.0.0.v1 | 4 | 20 | baseline | locomo_refined_judge_pass_rate | 0.0000 | 1.0000 | 0.0000 |
| locomo_refined | single_fact_recall | locomo.refined-1.0.0.v1 | 4 | 50 | baseline | locomo_refined_judge_pass_rate | 0.0000 | 1.0000 | 0.0000 |
| locomo_refined | single_fact_recall | locomo.refined-1.0.0.v1 | 4 | 100 | baseline | locomo_refined_judge_pass_rate | 0.0000 | 1.0000 | 0.0000 |
| locomo_refined | single_fact_recall | locomo.refined-1.0.0.v1 | 4 | 200 | baseline | locomo_refined_judge_pass_rate | 0.0000 | 1.0000 | 0.0000 |
| locomo_refined | temporal_reasoning | locomo.refined-1.0.0.v1 | 2 | 10 | baseline | locomo_refined_judge_pass_rate | 0.0000 | 1.0000 | 0.0000 |
| locomo_refined | temporal_reasoning | locomo.refined-1.0.0.v1 | 2 | 20 | baseline | locomo_refined_judge_pass_rate | 0.0000 | 1.0000 | 0.0000 |
| locomo_refined | temporal_reasoning | locomo.refined-1.0.0.v1 | 2 | 50 | baseline | locomo_refined_judge_pass_rate | 0.0000 | 1.0000 | 0.0000 |
| locomo_refined | temporal_reasoning | locomo.refined-1.0.0.v1 | 2 | 100 | baseline | locomo_refined_judge_pass_rate | 0.0000 | 1.0000 | 0.0000 |
| locomo_refined | temporal_reasoning | locomo.refined-1.0.0.v1 | 2 | 200 | baseline | locomo_refined_judge_pass_rate | 0.0000 | 1.0000 | 0.0000 |
| longmemeval | single_fact_recall | longmemeval.cleaned-2025-09.v1 | single-session-assistant | 10 | baseline | longmemeval_accuracy | 1.0000 | 1.0000 | 0.0000 |
| longmemeval | single_fact_recall | longmemeval.cleaned-2025-09.v1 | single-session-assistant | 20 | baseline | longmemeval_accuracy | 1.0000 | 1.0000 | 0.0000 |
| longmemeval | single_fact_recall | longmemeval.cleaned-2025-09.v1 | single-session-assistant | 50 | baseline | longmemeval_accuracy | 1.0000 | 1.0000 | 0.0000 |
| longmemeval | single_fact_recall | longmemeval.cleaned-2025-09.v1 | single-session-assistant | 100 | baseline | longmemeval_accuracy | 1.0000 | 1.0000 | 0.0000 |
| longmemeval | single_fact_recall | longmemeval.cleaned-2025-09.v1 | single-session-assistant | 200 | baseline | longmemeval_accuracy | 1.0000 | 1.0000 | 0.0000 |

| Source | Top K | Graded QA | Accuracy | Graded recall | Event recall | Session recall |
| --- | --- | --- | --- | --- | --- | --- |
| locomo_refined | 10 | 2 | 0.0000 | 2 | 1.0000 | - |
| locomo_refined | 20 | 2 | 0.0000 | 2 | 1.0000 | - |
| locomo_refined | 50 | 2 | 0.0000 | 2 | 1.0000 | - |
| locomo_refined | 100 | 2 | 0.0000 | 2 | 1.0000 | - |
| locomo_refined | 200 | 2 | 0.0000 | 2 | 1.0000 | - |
| longmemeval | 10 | 1 | 1.0000 | 1 | 1.0000 | 1.0000 |
| longmemeval | 20 | 1 | 1.0000 | 1 | 1.0000 | 1.0000 |
| longmemeval | 50 | 1 | 1.0000 | 1 | 1.0000 | 1.0000 |
| longmemeval | 100 | 1 | 1.0000 | 1 | 1.0000 | 1.0000 |
| longmemeval | 200 | 1 | 1.0000 | 1 | 1.0000 | 1.0000 |
