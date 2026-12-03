"""Build the static results explorer (docs/index.html) from committed data.

Everything on the page comes from files in this repo: the verified cases
(eval/cases.jsonl) and published result files (eval/results/). Nothing is
typed in by hand. Each quote is re-checked with the current verifier, and
quotes found in the regulation get character ranges so the page can
highlight them in the regulation text.

    uv run python scripts/build_site.py
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.verification_agent import _ELLIPSIS, _normalize_text, span_is_grounded  # noqa: E402
from eval.run_eval import load_cases  # noqa: E402

RESULTS = ROOT / "eval" / "results"
LATEST = "openai_gpt-oss-120b-20261203-051525"
EARLIER = "openai_gpt-oss-120b-20261202-071645"
TEMPLATE = ROOT / "site" / "template.html"
OUT = ROOT / "docs" / "index.html"
REPO = "https://github.com/vvXranjan/cfr-compliance-mcp-v2"

SYSTEMS = [
    ("plain_llm", "Plain LLM", "No regulation text. Answers from memory."),
    ("naive_rag", "Naive RAG", "Given the regulation text. No checks."),
    ("pipeline_rules_decide", "Rules decide", "Hard-coded rules issue the verdict. No LLM."),
    ("pipeline", "This pipeline", "Regulation text, then every quote checked word for word."),
]
_WORD = re.compile(r"\S+")
_EDGE = ".,;:\"'()[]"


def locate(quote: str, source: str) -> list[list[int]]:
    """Character ranges of a grounded quote's segments in ``source``.

    Matching is word by word on normalized words (the verifier's own
    normalization), so dash and quote variants still line up. Returns []
    when a segment cannot be placed; the quote's grounded flag comes from
    the verifier, not from this.
    """
    toks = [(m.start(), m.end(), _normalize_text(m.group()).strip(_EDGE))
            for m in _WORD.finditer(source)]
    words = [t[2] for t in toks]
    ranges, start_at = [], 0
    for seg in _ELLIPSIS.split(quote):
        want = [w.strip(_EDGE) for w in _normalize_text(seg).split()]
        want = [w for w in want if w]
        if len(want) < 3:
            continue
        hit = next((i for i in range(start_at, len(words) - len(want) + 1)
                    if words[i:i + len(want)] == want), None)
        if hit is None:
            return []
        end = hit + len(want) - 1
        ranges.append([toks[hit][0], toks[end][1]])
        start_at = end + 1
    return ranges


def quotes_for(system: str, row: dict, source: str) -> list[dict] | None:
    if system == "pipeline_rules_decide":
        return None  # rule excerpts were not stored in the result file
    spans = row.get("spans")
    if spans is None:
        # Older rows store only the flagged quotes. For the plain LLM every
        # quote was flagged (n_ungrounded == n_spans), so that is all of them.
        if row["n_ungrounded"] != row["n_spans"]:
            return None
        spans = row["ungrounded"]
    out = []
    for s in spans:
        ok = span_is_grounded(s, source)
        out.append({"text": s, "found": ok, "at": locate(s, source) if ok else []})
    return out


def build() -> dict:
    cases = load_cases(ROOT / "eval" / "cases.jsonl")
    latest = json.loads((RESULTS / f"{LATEST}.json").read_text())
    earlier = json.loads((RESULTS / f"{EARLIER}.json").read_text())
    rows = {s: {r["id"]: r for r in latest["rows"][s]} for s, *_ in SYSTEMS}
    early_rag = {r["id"]: r for r in earlier["rows"]["naive_rag"]}
    early_pipe = {r["id"]: r for r in earlier["rows"]["pipeline"]}

    regs, out_cases = {}, []
    for c in cases:
        cite = c["cfr_citation"]
        regs.setdefault(cite, {"text": c["cfr_text"], "date": c.get("cfr_date", ""),
                               "topic": c["topic"]})
        systems = []
        for key, *_ in SYSTEMS:
            r = rows[key][c["id"]]
            systems.append({"key": key, "verdict": r["predicted"],
                            "correct": r["predicted"] == r["expected"] and not r["error"],
                            "reason": r["reason"], "quotes": quotes_for(key, r, c["cfr_text"])})
        # Earlier run: naive RAG accepted a quote that is not in the
        # regulation, and what the pipeline did with the same case.
        caught = None
        er = early_rag[c["id"]]
        fake = [q for q in er["ungrounded"] if not span_is_grounded(q, c["cfr_text"])]
        if fake and er["predicted"] != "Needs Review":
            caught = {"quote": fake[0], "rag_verdict": er["predicted"],
                      "pipeline_verdict": early_pipe[c["id"]]["predicted"]}
        out_cases.append({
            "id": c["id"], "title": c["clause_title"], "clause": c["clause_text"],
            "citation": cite, "expected": c["expected"], "note": c.get("notes", ""),
            "systems": systems, "earlier_catch": caught,
        })

    summary = []
    for key, name, desc in SYSTEMS:
        s = latest["summary"][key]
        summary.append({"key": key, "name": name, "desc": desc, "correct": s["correct"],
                        "n": s["cases"], "wrong": s["wrong_decision"],
                        "fake": s["ungrounded_spans"], "quotes": s["evidence_spans"],
                        "accepted_fake": s["accepted_with_ungrounded_evidence"]})
    m = latest["meta"]
    return {
        "model": m["model"], "run_at": m["run_at"], "base_run_at": m.get("base_run_at"),
        "rerun": m.get("rerun_systems", []), "repo": REPO,
        "files": {"latest": f"{REPO}/blob/main/eval/results/{LATEST}.md",
                  "earlier": f"{REPO}/blob/main/eval/results/{EARLIER}.md",
                  "cases": f"{REPO}/blob/main/eval/cases.jsonl"},
        "summary": summary, "systems": [{"key": k, "name": n, "desc": d} for k, n, d in SYSTEMS],
        "regs": regs, "cases": out_cases,
    }


def main() -> int:
    data = build()
    html = TEMPLATE.read_text()
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(html.replace("/*__DATA__*/null", payload))
    n_q = sum(len(s["quotes"] or []) for c in data["cases"] for s in c["systems"])
    n_hl = sum(1 for c in data["cases"] for s in c["systems"] for q in (s["quotes"] or [])
               if q["found"] and q["at"])
    n_found = sum(1 for c in data["cases"] for s in c["systems"] for q in (s["quotes"] or [])
                  if q["found"])
    print(f"wrote {OUT.relative_to(ROOT)}: {len(data['cases'])} cases, {n_q} quotes, "
          f"{n_found} found in regulation, {n_hl} highlighted")
    return 0 if n_hl == n_found else 1


if __name__ == "__main__":
    sys.exit(main())
