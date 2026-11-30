# Evaluation

Measures how three approaches judge contract clauses against real eCFR text:
a plain LLM (no retrieval), naive RAG (retrieval, no checks) and this
pipeline (rules + LLM + verification). See `run_eval.py` for metric definitions.

## 1. Fetch the real regulation text
```bash
uv run python -m eval.fetch_cfr_text      # writes eval/cases.jsonl
```

## 2. Verify every label by hand (the important part)
`cases_draft.jsonl` holds 35 draft cases across 7 CFR sections (HIPAA, FAR,
OSHA, Part 11, Uniform Guidance, FTC Safeguards). The drafted labels
were written **without** the regulation text in hand. The fastest way is the
review tool, which shows each clause next to the most relevant regulation
lines and saves after every key press:

```bash
uv run python -m eval.review_labels
```

What to decide for each row in `eval/cases.jsonl`:

1. Read `cfr_text` and find the sentence the clause relates to.
2. Decide: `Compliant`, `Non-Compliant`, or `Needs Review` (the clause is
   too vague or silent to judge from this section alone).
3. Fix `expected` and `notes` if needed, then set `"label_status": "verified"`.
4. Delete cases you cannot label with confidence. Fewer, correct labels
   beat more, guessed ones.

Never let an LLM write or "check" the labels. That makes the metric circular.

## 3. Run
```bash
export LLM_API_KEY=...  LLM_BASE_URL=...  LLM_MODEL=...
uv run python -m eval.run_eval --limit 3 --allow-unverified   # smoke test
uv run python -m eval.run_eval                                # real run
```
Results land in `eval/results/` as JSON (every case) and Markdown (table).
Report the numbers exactly as produced, with the model name and date.
