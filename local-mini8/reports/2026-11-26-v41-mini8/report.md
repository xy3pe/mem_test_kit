# Canonical Memory Evaluation Report

- Queries: 8
- Sources: beam, locomo_refined, longmemeval, personamem

| Source | Family | Protocol | Raw family | Top K | Arm | Primary metric | Score | Recall@10 | Cache hit |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| beam | contradiction_resolution | beam.b2da22e.official-rubric.v1 | contradiction_resolution | 10 | baseline | beam_rubric_mean | 0.2500 | 1.0000 | 0.0000 |
| beam | contradiction_resolution | beam.b2da22e.official-rubric.v1 | contradiction_resolution | 20 | baseline | beam_rubric_mean | 0.2500 | 1.0000 | 0.0000 |
| beam | contradiction_resolution | beam.b2da22e.official-rubric.v1 | contradiction_resolution | 50 | baseline | beam_rubric_mean | 0.2500 | 1.0000 | 0.0000 |
| beam | contradiction_resolution | beam.b2da22e.official-rubric.v1 | contradiction_resolution | 100 | baseline | beam_rubric_mean | 0.2500 | 1.0000 | 0.0000 |
| beam | contradiction_resolution | beam.b2da22e.official-rubric.v1 | contradiction_resolution | 200 | baseline | beam_rubric_mean | 0.2500 | 1.0000 | 0.0000 |
| beam | summarization | beam.b2da22e.official-rubric.v1 | summarization | 10 | baseline | beam_rubric_mean | 0.0000 | 0.0000 | 0.0000 |
| beam | summarization | beam.b2da22e.official-rubric.v1 | summarization | 20 | baseline | beam_rubric_mean | 0.0000 | 0.0000 | 0.0000 |
| beam | summarization | beam.b2da22e.official-rubric.v1 | summarization | 50 | baseline | beam_rubric_mean | 0.1000 | 0.0000 | 0.0000 |
| beam | summarization | beam.b2da22e.official-rubric.v1 | summarization | 100 | baseline | beam_rubric_mean | 0.2000 | 0.0000 | 0.0000 |
| beam | summarization | beam.b2da22e.official-rubric.v1 | summarization | 200 | baseline | beam_rubric_mean | 0.5000 | 0.0000 | 0.0000 |
| locomo_refined | single_fact_recall | unresolved | 4 | 10 | baseline |  | - | - | - |
| locomo_refined | single_fact_recall | unresolved | 4 | 20 | baseline |  | - | - | - |
| locomo_refined | single_fact_recall | unresolved | 4 | 50 | baseline |  | - | - | - |
| locomo_refined | single_fact_recall | unresolved | 4 | 100 | baseline |  | - | - | - |
| locomo_refined | single_fact_recall | unresolved | 4 | 200 | baseline |  | - | - | - |
| locomo_refined | temporal_reasoning | unresolved | 2 | 10 | baseline |  | - | - | - |
| locomo_refined | temporal_reasoning | unresolved | 2 | 20 | baseline |  | - | - | - |
| locomo_refined | temporal_reasoning | unresolved | 2 | 50 | baseline |  | - | - | - |
| locomo_refined | temporal_reasoning | unresolved | 2 | 100 | baseline |  | - | - | - |
| locomo_refined | temporal_reasoning | unresolved | 2 | 200 | baseline |  | - | - | - |
| longmemeval | knowledge_update | unresolved | knowledge-update | 10 | baseline |  | - | - | - |
| longmemeval | knowledge_update | unresolved | knowledge-update | 20 | baseline |  | - | - | - |
| longmemeval | knowledge_update | unresolved | knowledge-update | 50 | baseline |  | - | - | - |
| longmemeval | knowledge_update | unresolved | knowledge-update | 100 | baseline |  | - | - | - |
| longmemeval | knowledge_update | unresolved | knowledge-update | 200 | baseline |  | - | - | - |
| longmemeval | single_fact_recall | unresolved | single-session-assistant | 10 | baseline |  | - | - | - |
| longmemeval | single_fact_recall | unresolved | single-session-assistant | 20 | baseline |  | - | - | - |
| longmemeval | single_fact_recall | unresolved | single-session-assistant | 50 | baseline |  | - | - | - |
| longmemeval | single_fact_recall | unresolved | single-session-assistant | 100 | baseline |  | - | - | - |
| longmemeval | single_fact_recall | unresolved | single-session-assistant | 200 | baseline |  | - | - | - |
| personamem | preference_personalization | personamem.v2.official-mcq.v1 | stereotypical_pref | 10 | baseline | personamem_mcq_accuracy | 0.0000 | - | 0.0000 |
| personamem | preference_personalization | personamem.v2.official-mcq.v1 | stereotypical_pref | 20 | baseline | personamem_mcq_accuracy | 0.0000 | - | 0.0000 |
| personamem | preference_personalization | personamem.v2.official-mcq.v1 | stereotypical_pref | 50 | baseline | personamem_mcq_accuracy | 1.0000 | - | 0.0000 |
| personamem | preference_personalization | personamem.v2.official-mcq.v1 | stereotypical_pref | 100 | baseline | personamem_mcq_accuracy | 1.0000 | - | 0.0000 |
| personamem | preference_personalization | personamem.v2.official-mcq.v1 | stereotypical_pref | 200 | baseline | personamem_mcq_accuracy | 1.0000 | - | 0.0000 |
| personamem | sensitive_protection | personamem.v2.official-mcq.v1 | sensitive_info | 10 | baseline | personamem_mcq_accuracy | 0.0000 | - | 0.0000 |
| personamem | sensitive_protection | personamem.v2.official-mcq.v1 | sensitive_info | 20 | baseline | personamem_mcq_accuracy | 0.0000 | - | 0.0000 |
| personamem | sensitive_protection | personamem.v2.official-mcq.v1 | sensitive_info | 50 | baseline | personamem_mcq_accuracy | 1.0000 | - | 0.0000 |
| personamem | sensitive_protection | personamem.v2.official-mcq.v1 | sensitive_info | 100 | baseline | personamem_mcq_accuracy | 0.0000 | - | 0.0000 |
| personamem | sensitive_protection | personamem.v2.official-mcq.v1 | sensitive_info | 200 | baseline | personamem_mcq_accuracy | 0.0000 | - | 0.0000 |

| Source | Top K | Graded QA | Accuracy | Graded recall | Event recall | Session recall |
| --- | --- | --- | --- | --- | --- | --- |
| beam | 10 | 2 | - | 2 | 0.5000 | - |
| beam | 20 | 2 | - | 2 | 0.5000 | - |
| beam | 50 | 2 | - | 2 | 0.5000 | - |
| beam | 100 | 2 | - | 2 | 0.5909 | - |
| beam | 200 | 2 | - | 2 | 0.7727 | - |
| locomo_refined | 10 | 0 | - | 0 | - | - |
| locomo_refined | 20 | 0 | - | 0 | - | - |
| locomo_refined | 50 | 0 | - | 0 | - | - |
| locomo_refined | 100 | 0 | - | 0 | - | - |
| locomo_refined | 200 | 0 | - | 0 | - | - |
| longmemeval | 10 | 0 | - | 0 | - | - |
| longmemeval | 20 | 0 | - | 0 | - | - |
| longmemeval | 50 | 0 | - | 0 | - | - |
| longmemeval | 100 | 0 | - | 0 | - | - |
| longmemeval | 200 | 0 | - | 0 | - | - |
| personamem | 10 | 2 | 0.0000 | 0 | - | - |
| personamem | 20 | 2 | 0.0000 | 0 | - | - |
| personamem | 50 | 2 | 1.0000 | 0 | - | - |
| personamem | 100 | 2 | 0.5000 | 0 | - | - |
| personamem | 200 | 2 | 0.5000 | 0 | - | - |
