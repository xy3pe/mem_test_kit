# daily-v1 evaluation bundle

This directory freezes the daily-v1 sample used by the evaluation kit: 390 queries,
94 histories and 41,738 input events across LoCoMo Refined, LongMemEval,
PersonaMem-v2 and BEAM 100K.

## Files

- `daily-v1-queries.csv`: one row per query; identity, gold evidence and source metadata.
- `daily-v1-histories.csv`: one row per history; event counts, time range, query links.
- `daily-v1-histories.jsonl.gz`: full event content, one history record per JSON line.
- `daily-v1-manifest.json`: selection hashes, run identity, model/prompt alignment and file hashes.
- `README.md`: this usage contract.

The CSV files use UTF-8 and RFC 4180 quoting. Multi-value fields are compact JSON
arrays; source-specific structures are compact JSON objects.

## Alignment contract

1. Add only `daily-v1-histories.jsonl.gz` events to the memory engine.
2. Send only `question`, `question_time` and source-specific query metadata to the SUT.
3. Treat `reference_answers_json`, `answer_options_json`, `rubric_items_json`,
   `evidence_event_ids_json` and `answer_session_ids_json` as evaluator-only data.
4. Compare at the cutoffs declared in the manifest. The primary cutoff used by the
   published comparison is Top 100.
5. Verify file hashes and `selection_digest` before claiming an aligned experiment.

Do not feed gold answers or evidence IDs into memory construction, query rewriting or
Answer generation. These fields exist for judging and recall computation only.

The source datasets remain subject to their upstream licenses and terms of use.
