"""The REST API and the evaluated pipeline must reach the same verdict.

The published eval numbers come from `compliance_pipeline._evaluate_match`.
The API (and any UI built on it) runs `api._evaluate_clause`, a separate
implementation. If the two drifted apart, the demo would not behave like
the results in the README. This test feeds both paths the same LLM output
for every eval case and many kinds of LLM answer (correct quote, invented
quote, no quote, low confidence, each status) and requires the same final
status from both.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import api as api_module
from agent import compliance_agent, compliance_pipeline
from agent.mcp_search import CfrMatch
from agent.models import Clause, ComplianceResult, EvidencePassage
from eval.run_eval import load_cases

CASES = load_cases(Path(__file__).resolve().parents[1] / "eval" / "cases.jsonl")

# (status, confidence, quote kind)
BEHAVIOURS = [
    ("Compliant", 0.95, "real"),
    ("Non-Compliant", 0.95, "real"),
    ("Compliant", 0.95, "fake"),
    ("Non-Compliant", 0.9, "none"),
    ("Compliant", 0.3, "real"),
    ("Needs Review", 0.6, "real"),
    ("Non-Compliant", 0.95, "real+fake"),
]


def _stub(case: dict, status: str, conf: float, kind: str):
    words = case["cfr_text"].split()
    real = " ".join(words[5:25])
    fake = "the contractor must certify compliance within ninety business days"
    spans = {"real": [real], "fake": [fake], "none": [], "real+fake": [real, fake]}[kind]

    def fake_llm(**kw) -> ComplianceResult:
        return ComplianceResult(
            clause_title=kw["clause_title"], clause_id="x", status=status, confidence=conf,
            reason="stub", evidence=[
                EvidencePassage(title=int(case["cfr_title"]), part=str(case["cfr_part"]),
                                section=str(case["cfr_section"]), text_span=s,
                                citation=case["cfr_citation"]) for s in spans],
        )
    return fake_llm


@pytest.mark.parametrize("behaviour", BEHAVIOURS, ids=lambda b: f"{b[0]}-{b[1]}-{b[2]}")
def test_api_and_pipeline_agree_on_every_case(monkeypatch, behaviour) -> None:
    monkeypatch.setattr(api_module, "LLM_AVAILABLE", True)
    monkeypatch.delenv("CFR_DETERMINISTIC_MODE", raising=False)
    disagreements = []
    seen: set[str] = set()
    for case in CASES:
        stub = _stub(case, *behaviour)
        monkeypatch.setattr(compliance_agent, "evaluate_compliance", stub)
        monkeypatch.setattr(compliance_pipeline, "evaluate_compliance", stub)
        clause = Clause(title=case["clause_title"], text=case["clause_text"])
        via_api = api_module._evaluate_clause(
            clause, cfr_text=case["cfr_text"], cfr_citation=case["cfr_citation"],
            cfr_title=int(case["cfr_title"]))
        match = CfrMatch(clause=clause, citation=case["cfr_citation"],
                         regulation_text=case["cfr_text"], part=case["cfr_part"],
                         section=case["cfr_section"], date="")
        via_pipeline = asyncio.run(compliance_pipeline._evaluate_match(match, memory=None))
        seen.add(via_api.status)
        if via_api.status != via_pipeline.status:
            disagreements.append((case["id"], via_api.status, via_pipeline.status))
    assert disagreements == [], disagreements
    # Not vacuous: a confident, correctly quoted verdict must get through.
    status, conf, kind = behaviour
    if kind == "real" and conf >= 0.9 and status != "Needs Review":
        assert status in seen, (behaviour, seen)
    if kind in ("fake", "none", "real+fake"):
        assert seen == {"Needs Review"}, (behaviour, seen)
