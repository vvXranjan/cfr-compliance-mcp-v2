"""Evidence spans must be verbatim excerpts of the retrieved CFR text.

These tests pin the rule that stops the LLM from inventing or
paraphrasing regulation quotes: any ungrounded span sends the result to
human review instead of being accepted.
"""

from __future__ import annotations

import pytest

from agent.models import Clause, ComplianceResult, EvidencePassage
from agent.verification_agent import span_is_grounded, verify_compliance

CFR_TEXT = (
    "(a) Generators must store hazardous waste in containers that are "
    "labeled with the words “Hazardous Waste.”\n"
    "(b) Containers must be inspected at least weekly for leaks and "
    "deterioration caused by corrosion."
)


@pytest.mark.parametrize(
    "span",
    [
        "must store hazardous waste in containers",
        "MUST STORE   hazardous\nwaste in containers",  # case + whitespace
        'labeled with the words "Hazardous Waste."',  # straight vs curly quotes
        "must store hazardous waste ... inspected at least weekly",  # ellipsis, in order
    ],
)
def test_verbatim_spans_are_grounded(span: str) -> None:
    assert span_is_grounded(span, CFR_TEXT)


@pytest.mark.parametrize(
    "span",
    [
        "",
        "   ",
        "must",  # too short to be meaningful evidence
        "Containers must be inspected monthly for leaks",  # altered fact
        "Generators should keep hazardous waste in labeled drums",  # paraphrase
        "Facilities must file an annual hazardous waste report",  # invented
        "inspected at least weekly ... must store hazardous waste",  # wrong order
    ],
)
def test_fabricated_or_paraphrased_spans_are_not_grounded(span: str) -> None:
    assert not span_is_grounded(span, CFR_TEXT)


def _clause() -> Clause:
    return Clause(
        title="Waste storage",
        text="Contractor shall store hazardous waste in labeled containers.",
    )


def _result(span: str) -> ComplianceResult:
    return ComplianceResult(
        clause_title="Waste storage",
        clause_id=_clause().clause_id,
        status="Compliant",
        confidence=0.9,
        reason="Clause matches the storage requirement.",
        evidence=[EvidencePassage(title=40, part="262", section="262.15",
                                  text_span=span, citation="40 CFR 262.15")],
    )


def test_invented_quote_routes_to_review() -> None:
    report = verify_compliance(
        result=_result("Facilities must file an annual hazardous waste report"),
        clause=_clause(), cfr_text=CFR_TEXT, title=40,
    )
    assert report.recommendation == "review"
    assert report.verified is False
    cov = report.checks["evidence_coverage"]
    assert cov["sufficient"] is False
    assert cov["ungrounded"] == ["40 CFR 262.15"]


def test_verbatim_quote_is_accepted_by_coverage_check() -> None:
    report = verify_compliance(
        result=_result("must store hazardous waste in containers"),
        clause=_clause(), cfr_text=CFR_TEXT, title=40,
    )
    cov = report.checks["evidence_coverage"]
    assert cov["sufficient"] is True
    assert cov["grounded"] == 1
