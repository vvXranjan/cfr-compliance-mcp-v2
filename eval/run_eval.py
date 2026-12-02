"""Compare three ways of judging contract clauses against CFR text.

Systems (all use the same LLM, configured by LLM_API_KEY / LLM_BASE_URL /
LLM_MODEL):

  A  plain_llm   The model gets the clause and only the citation, with its
                 own prompt asking it to judge and quote from memory. Shows
                 what happens without retrieval (incl. invented quotes).
  B  naive_rag   The model gets the clause and the real eCFR text. Its
                 answer is accepted as-is: no rules, no verification.
  C  pipeline_rules_decide
                 Legacy behaviour: deterministic rules may decide a clause
                 and skip the LLM (CFR_DETERMINISTIC_MODE=decisive).
  D  pipeline    This project's default: security gate -> advisory rules
                 -> LLM -> verification (incl. verbatim span check) ->
                 NEEDS_REVIEW on any doubt.

Metrics per system (labels come from eval/cases.jsonl):
  accuracy            exact match with the human label, over all cases
                      (a case that hit an API error never counts as correct)
  decided             share of cases answered Compliant/Non-Compliant
  wrong_decision      decided AND wrong (the dangerous error), over all cases
  ungrounded_spans    evidence quotes NOT found verbatim in the real CFR text
  accepted_ungrounded decided cases whose evidence holds >=1 ungrounded quote
  latency p50 / p95   seconds per clause

The final run refuses to start while any label is unverified, because
a metric computed against unchecked labels means nothing. Use
--allow-unverified for a dry run; its output is stamped DRY RUN.

Usage:
    uv run python -m eval.run_eval                       # all systems
    uv run python -m eval.run_eval --systems pipeline --limit 5 --allow-unverified
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent import compliance_pipeline
from agent.compliance_pipeline import _evaluate_match
from agent.mcp_search import CfrMatch
from agent.models import Clause, ComplianceResult, EvidencePassage
from agent.verification_agent import span_is_grounded

HERE = Path(__file__).resolve().parent
CASES = HERE / "cases.jsonl"
RESULTS = HERE / "results"
SYSTEMS = ("plain_llm", "naive_rag", "pipeline_rules_decide", "pipeline")
DECIDED = {"Compliant", "Non-Compliant"}
# Reasons that mean the LLM call failed, not that the model judged the
# clause. The pipeline catches LLM errors itself and returns Needs Review
# with the second prefix, so both must count as errors.
ERROR_PREFIXES = ("evaluation error:", "Compliance evaluation failed")

PLAIN_SYSTEM = (
    "You are a federal contract compliance reviewer. Judge the contract clause "
    "against the cited CFR regulation using your own knowledge of that "
    "regulation (no regulation text is provided). Return ONLY a JSON object "
    "with: status (Compliant, Non-Compliant or Needs Review), confidence "
    "(0.0-1.0), reason (short), and evidence: a list of objects with "
    "citation and text_span, where text_span quotes the regulation as "
    "exactly as you can recall it."
)


def load_cases(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            rows.append(json.loads(line))
    return rows


def _llm(**kwargs: Any) -> ComplianceResult:
    # One patch point for tests: the same function the pipeline calls.
    return compliance_pipeline.evaluate_compliance(**kwargs)


def _plain_llm(clause: Clause, citation: str, case: dict) -> ComplianceResult:
    """Baseline A: the model answers from memory with its own prompt.

    It deliberately does not reuse the pipeline's system prompt, which tells
    the model to refuse when no regulation text is given -- that made this
    baseline answer Needs Review for every clause and measure nothing."""
    from agent import compliance_agent as ca

    api_key = ca._llm_api_key()
    if not api_key:
        raise RuntimeError("No LLM API key configured")
    payload: dict[str, Any] = {
        "model": ca._llm_model(),
        "messages": [
            {"role": "system", "content": PLAIN_SYSTEM},
            {"role": "user", "content": (
                f"Regulation: {citation}\nClause title: {clause.title}\n"
                f"Clause text: {clause.text}"
            )},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    effort = os.getenv("LLM_REASONING_EFFORT", "").strip()
    if effort:
        payload["reasoning_effort"] = effort
    data = ca._post_with_retries(
        f"{ca._llm_base_url()}/chat/completions",
        {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        payload, ca._llm_timeout_s(),
    )
    parsed = json.loads(data["choices"][0]["message"]["content"])
    status = {
        "compliant": "Compliant", "non-compliant": "Non-Compliant",
        "noncompliant": "Non-Compliant", "needs review": "Needs Review",
    }.get(str(parsed.get("status", "")).strip().lower(), "Needs Review")
    evidence = []
    for ev in parsed.get("evidence") or []:
        if isinstance(ev, dict) and str(ev.get("text_span", "")).strip():
            evidence.append(EvidencePassage(
                title=int(case["cfr_title"]), part=str(case["cfr_part"]),
                section=str(case["cfr_section"]),
                text_span=str(ev["text_span"]), citation=str(ev.get("citation") or citation),
            ))
    conf = parsed.get("confidence")
    return ComplianceResult(
        clause_title=clause.title, clause_id=clause.clause_id, status=status,
        confidence=max(0.0, min(1.0, float(conf))) if isinstance(conf, (int, float)) else 0.0,
        reason=str(parsed.get("reason") or "no reason given"), evidence=evidence,
    )


def _error_result(clause: Clause, exc: Exception) -> ComplianceResult:
    return ComplianceResult(
        clause_title=clause.title, clause_id=clause.clause_id, status="Needs Review",
        confidence=0.0, reason=f"evaluation error: {type(exc).__name__}: {exc}", evidence=[],
    )


async def run_one(system: str, case: dict) -> tuple[ComplianceResult, float]:
    clause = Clause(title=case["clause_title"], text=case["clause_text"])
    citation = case.get("cfr_citation") or f"{case['cfr_title']} CFR {case['cfr_section']}"
    start = time.perf_counter()
    try:
        if system == "plain_llm":
            result = await asyncio.to_thread(_plain_llm, clause, citation, case)
        elif system == "naive_rag":
            result = await asyncio.to_thread(
                _llm, clause_title=clause.title, clause_text=clause.text,
                cfr_citation=citation, cfr_text=case["cfr_text"],
            )
        elif system in ("pipeline", "pipeline_rules_decide"):
            match = CfrMatch(
                clause=clause, citation=citation, regulation_text=case["cfr_text"],
                part=case["cfr_part"], section=case["cfr_section"], date=case.get("cfr_date", ""),
            )
            mode = "decisive" if system == "pipeline_rules_decide" else "advisory"
            prev = os.environ.get("CFR_DETERMINISTIC_MODE")
            os.environ["CFR_DETERMINISTIC_MODE"] = mode
            try:
                result = await _evaluate_match(match, memory=None)
            finally:
                if prev is None:
                    os.environ.pop("CFR_DETERMINISTIC_MODE", None)
                else:
                    os.environ["CFR_DETERMINISTIC_MODE"] = prev
        else:
            raise ValueError(f"unknown system {system!r}")
    except Exception as exc:  # noqa: BLE001 -- one failure must not stop the run
        result = _error_result(clause, exc)
    return result, time.perf_counter() - start


def score(rows: list[dict]) -> dict[str, Any]:
    n = len(rows)
    # An API/runtime error is never a correct answer, even when the error
    # path's "Needs Review" happens to match a "Needs Review" label.
    correct = sum(r["predicted"] == r["expected"] and not r["error"] for r in rows)
    decided = [r for r in rows if r["predicted"] in DECIDED]
    wrong_decided = sum(r["predicted"] != r["expected"] for r in decided)
    spans = sum(r["n_spans"] for r in rows)
    ungrounded = sum(r["n_ungrounded"] for r in rows)
    accepted_ungrounded = sum(1 for r in decided if r["n_ungrounded"] > 0)
    lat = sorted(r["latency_s"] for r in rows)
    p95 = lat[min(len(lat) - 1, int(round(0.95 * (len(lat) - 1))))] if lat else 0.0
    return {
        "cases": n,
        "accuracy": round(correct / n, 4) if n else 0.0,
        "correct": correct,
        "decided": len(decided),
        "wrong_decision": wrong_decided,
        "wrong_decision_rate": round(wrong_decided / n, 4) if n else 0.0,
        "evidence_spans": spans,
        "ungrounded_spans": ungrounded,
        "ungrounded_span_rate": round(ungrounded / spans, 4) if spans else 0.0,
        "accepted_with_ungrounded_evidence": accepted_ungrounded,
        "errors": sum(r["error"] for r in rows),
        "latency_p50_s": round(statistics.median(lat), 3) if lat else 0.0,
        "latency_p95_s": round(p95, 3),
    }


async def evaluate(cases: list[dict], systems: list[str]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for system in systems:
        rows = []
        for case in cases:
            result, latency = await run_one(system, case)
            ungrounded = [ev.text_span for ev in result.evidence
                          if not span_is_grounded(ev.text_span, case["cfr_text"])]
            rows.append({
                "id": case["id"], "expected": case["expected"], "predicted": result.status,
                "confidence": result.confidence, "n_spans": len(result.evidence),
                "n_ungrounded": len(ungrounded), "ungrounded": ungrounded,
                # Every quoted span, so a later scoring change can be
                # re-checked offline without new API calls.
                "spans": [ev.text_span for ev in result.evidence],
                "error": result.reason.startswith(ERROR_PREFIXES),
                "reason": result.reason[:300], "latency_s": round(latency, 3),
            })
            print(f"  [{system}] {case['id']}: expected={case['expected']:<13} "
                  f"got={result.status:<13} ungrounded={len(ungrounded)} {latency:.1f}s")
            if result.status == "Needs Review":
                print(f"      why: {result.reason[:160]}")
        out[system] = rows
    return out


def _load_comparable(path: Path, cases: list[dict], meta: dict) -> dict | None:
    """Load an earlier result file, or None (with a message) if its model
    or any case/label differs from the current run -- mixing those would
    make the combined table compare unlike things."""
    prev = json.loads(path.read_text())
    if prev["meta"]["model"] != meta["model"]:
        print(f"Refusing: {path.name} used model {prev['meta']['model']!r}, "
              f"current LLM_MODEL is {meta['model']!r}. Results would not be comparable.")
        return None
    by_id = {c["id"]: c for c in cases}
    for srows in prev["rows"].values():
        ids = {r["id"] for r in srows}
        if ids != set(by_id) or any(by_id[r["id"]]["expected"] != r["expected"] for r in srows):
            print(f"Refusing: cases or labels changed since {path.name}. "
                  "Run the full eval instead.")
            return None
    return prev


def _retry_errors(path: Path, cases: list[dict], meta: dict) -> dict[str, list[dict]] | None:
    """Re-run only (system, case) pairs that errored in an earlier run.

    Refuses if the earlier run used a different model or different labels,
    so the merged table compares like with like. Rows that did not error
    are kept unchanged; the result records exactly which rows were redone.
    """
    prev = _load_comparable(path, cases, meta)
    if prev is None:
        return None
    by_id = {c["id"]: c for c in cases}
    rows: dict[str, list[dict]] = {s: list(r) for s, r in prev["rows"].items()}
    todo = {s: [r["id"] for r in srows if r["error"]] for s, srows in rows.items()}
    todo = {s: ids for s, ids in todo.items() if ids}
    if not todo:
        print("No errored cases to retry.")
    for system, ids in todo.items():
        print(f"Retrying {len(ids)} errored case(s) for {system}: {', '.join(ids)}")
        redo = asyncio.run(evaluate([by_id[i] for i in ids], [system]))[system]
        redo_by_id = {r["id"]: r for r in redo}
        rows[system] = [redo_by_id.get(r["id"], r) for r in rows[system]]
    meta["base_run"] = path.name
    meta["base_run_at"] = prev["meta"].get("run_at")
    meta["retried"] = todo
    return rows


def to_markdown(summary: dict[str, dict], meta: dict) -> str:
    head = "DRY RUN (unverified labels) -- do not publish\n\n" if meta["dry_run"] else ""
    if any(s["errors"] for s in summary.values()):
        head += ("INCOMPLETE: some cases failed with API errors (see Errors column) "
                 "-- re-run before publishing\n\n")
    retried = meta.get("retried")
    note = ""
    if meta.get("rerun_systems"):
        note = (f"Systems {', '.join(meta['rerun_systems'])} run {meta['run_at']}; other "
                f"rows copied from {meta['base_run']} ({meta['base_run_at']}), same model "
                "and labels.\n")
    if retried:
        n = sum(len(v) for v in retried.values())
        note = (f"Base run {meta['base_run_at']} ({meta['base_run']}); {n} row(s) that hit "
                f"API errors were re-run on {meta['run_at']} with the same model and "
                f"labels: {', '.join(f'{s}: {len(v)}' for s, v in retried.items())}.\n")
    lines = [
        f"{head}Model `{meta['model']}`, {meta['cases']} hand-labeled cases, "
        f"run {meta['run_at']}.\n",
        note,
        "| System | Accuracy | Decided | Wrong decisions | Ungrounded quotes | "
        "Accepted w/ ungrounded quote | Errors | p50 s | p95 s |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for system, s in summary.items():
        lines.append(
            f"| {system} | {s['correct']}/{s['cases']} ({s['accuracy']:.0%}) | {s['decided']} | "
            f"{s['wrong_decision']} | {s['ungrounded_spans']}/{s['evidence_spans']} | "
            f"{s['accepted_with_ungrounded_evidence']} | {s['errors']} | "
            f"{s['latency_p50_s']} | {s['latency_p95_s']} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--cases", type=Path, default=CASES)
    ap.add_argument("--systems", nargs="+", choices=SYSTEMS, default=list(SYSTEMS))
    ap.add_argument("--limit", type=int, default=0, help="only the first N cases")
    ap.add_argument("--allow-unverified", action="store_true",
                    help="dry run even if some labels are not verified")
    ap.add_argument("--base", type=Path, metavar="RESULT_JSON",
                    help="re-run only --systems and copy every other system's rows "
                         "from an earlier result file (same model and labels required)")
    ap.add_argument("--retry-errors", type=Path, metavar="RESULT_JSON",
                    help="re-run only the cases that hit API errors in an earlier "
                         "result file (same model required) and merge them in")
    args = ap.parse_args(argv)

    cases = [c for c in load_cases(args.cases) if c.get("label_status") != "excluded"]
    missing = [c["id"] for c in cases if not c.get("cfr_text")]
    if missing:
        print(f"{len(missing)} case(s) have no cfr_text; "
              "run `python -m eval.fetch_cfr_text` first.")
        return 2
    unverified = [c["id"] for c in cases if c.get("label_status") != "verified"]
    if unverified and not args.allow_unverified:
        print(f"{len(unverified)} of {len(cases)} labels are unverified "
              f"(e.g. {', '.join(unverified[:5])}). Check them by hand and set "
              '"label_status": "verified", or pass --allow-unverified for a dry run.')
        return 2
    if args.limit:
        cases = cases[: args.limit]

    meta = {
        "model": os.getenv("LLM_MODEL", "gpt-4o-mini"),
        "base_url": os.getenv("LLM_BASE_URL", "https://api.openai.com/v1"),
        "cases": len(cases),
        "dry_run": bool(unverified),
        "run_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
    }
    if args.retry_errors:
        rows = _retry_errors(args.retry_errors, cases, meta)
        if rows is None:
            return 2
    elif args.base:
        prev = _load_comparable(args.base, cases, meta)
        if prev is None:
            return 2
        rerun = [s for s in SYSTEMS if s in args.systems]
        rows = asyncio.run(evaluate(cases, rerun))
        kept = {s: r for s, r in prev["rows"].items() if s not in rerun}
        rows = {s: (rows[s] if s in rows else kept[s]) for s in SYSTEMS
                if s in rows or s in kept}
        meta["base_run"] = args.base.name
        meta["base_run_at"] = prev["meta"].get("run_at")
        meta["rerun_systems"] = rerun
    else:
        rows = asyncio.run(evaluate(cases, args.systems))
    summary = {s: score(r) for s, r in rows.items()}

    RESULTS.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    tag = "dryrun-" if meta["dry_run"] else ""
    safe_model = meta["model"].replace("/", "_")
    (RESULTS / f"{tag}{safe_model}-{stamp}.json").write_text(
        json.dumps({"meta": meta, "summary": summary, "rows": rows}, indent=2))
    md = to_markdown(summary, meta)
    (RESULTS / f"{tag}{safe_model}-{stamp}.md").write_text(md)
    print("\n" + md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
