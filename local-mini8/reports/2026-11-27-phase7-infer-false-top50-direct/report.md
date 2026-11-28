# Canonical Memory Evaluation Report

- Queries: 8
- Sources: beam, locomo_refined, longmemeval, personamem

| Source | Family | Protocol | Raw family | Top K | Arm | Primary metric | Score | Recall@10 | Cache hit |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| beam | contradiction_resolution | unresolved | contradiction_resolution | 50 | infer_false |  | - | - | - |
| beam | summarization | unresolved | summarization | 50 | infer_false |  | - | - | - |
| locomo_refined | single_fact_recall | locomo.refined-1.0.0.v2 | 4 | 50 | infer_false | locomo_refined_judge_pass_rate | 1.0000 | 1.0000 | 0.0000 |
| locomo_refined | temporal_reasoning | locomo.refined-1.0.0.v2 | 2 | 50 | infer_false | locomo_refined_judge_pass_rate | 1.0000 | 1.0000 | 0.0000 |
| longmemeval | knowledge_update | longmemeval.cleaned-2025-09.v2 | knowledge-update | 50 | infer_false | longmemeval_accuracy | 1.0000 | 1.0000 | 0.0000 |
| longmemeval | single_fact_recall | longmemeval.cleaned-2025-09.v2 | single-session-assistant | 50 | infer_false | longmemeval_accuracy | 1.0000 | 1.0000 | 0.0000 |
| personamem | preference_personalization | personamem.v2.official-mcq.v1 | stereotypical_pref | 50 | infer_false | personamem_mcq_accuracy | 1.0000 | - | 0.0000 |
| personamem | sensitive_protection | personamem.v2.official-mcq.v1 | sensitive_info | 50 | infer_false | personamem_mcq_accuracy | 0.0000 | - | 0.0000 |

| Source | Top K | Graded QA | Accuracy | Graded recall | Event recall | Session recall |
| --- | --- | --- | --- | --- | --- | --- |
| beam | 50 | 0 | - | 0 | - | - |
| locomo_refined | 50 | 2 | 1.0000 | 2 | 1.0000 | - |
| longmemeval | 50 | 2 | 1.0000 | 2 | 1.0000 | 1.0000 |
| personamem | 50 | 2 | 0.5000 | 0 | - | - |
