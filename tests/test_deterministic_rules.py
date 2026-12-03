"""Tests for the deterministic compliance rules module.

Verifies that rule-based compliance checking produces correct, auditable
results for common compliance scenarios. These tests ensure the deterministic
rules are a reliable LLM-free alternative for clear-cut cases.
"""

from __future__ import annotations

import pytest

from agent.deterministic_rules import (
    _build_citation,
    _extract_keywords,
    evaluate_deterministic,
    rule_1_mandatory_obligation,
    rule_2_prohibited_violation,
    rule_3_specific_requirement,
)
from agent.models import Clause


class TestKeywordExtraction:
    """Test the keyword extraction utility used by all deterministic rules."""

    def test_basic_extraction(self) -> None:
        text = "Contractor shall properly dispose hazardous waste according to EPA rules"
        keywords = _extract_keywords(text)
        # shall, dispose, hazardous, epa, rules should be extracted (length >= 3)
        # stopwords like "according", "to" should be filtered
        assert "hazardous" in keywords
        assert "dispose" in keywords
        assert "epa" in keywords

    def test_stopword_filtering(self) -> None:
        text = "The contractor shall comply with all applicable requirements"
        keywords = _extract_keywords(text)
        # "shall" is in the STOP_WORDS set, so it should be filtered out
        # "comply" is also a stopword
        assert "contractor" not in keywords  # "contractor" is a stopword
        # "requirements" is also a stopword

    def test_minimum_length(self) -> None:
        text = "AI cat dog a an"
        keywords = _extract_keywords(text)
        # Only words with length >= 3 should remain
        # "cat" (3) and "dog" (3) should qualify, "a" and "an" should not
        assert len(keywords) <= 2


class TestRule3SpecificRequirement:
    """Test Rule 3: Specific requirement check."""

    def test_clause_references_required_terms(self) -> None:
        c = Clause(title="40", text="Contractor must manage hazardous waste per 257.3")
        cfr_text = "257.3 - Standards for hazardous waste land disposal."

        result = rule_3_specific_requirement(c, cfr_text, 40, part="257", section="3")
        assert result["verdict"] == "Compliant"
        assert result["confidence"] == 0.90
        assert "40 CFR 257.3" in result["reason"]

    def test_clause_missing_required_terms(self) -> None:
        c = Clause(title="40", text="Contractor shall follow all safety procedures")
        cfr_text = "257.3 - Standards for hazardous waste land disposal."

        result = rule_3_specific_requirement(c, cfr_text, 40, part="257", section="3")
        # Clause doesn't mention the specific CFR-required terms for 257.3
        assert result["verdict"] == "Non-Compliant"

    def test_no_part_section_provided(self) -> None:
        c = Clause(title="40", text="Contractor shall properly dispose hazardous waste")
        cfr_text = "Solid waste disposal facilities must comply with environmental protection criteria."  # noqa: E501

        result = rule_3_specific_requirement(c, cfr_text, 40)
        # No part/section scope - should be Needs Review
        assert result["verdict"] == "Needs Review"


class TestRule1MandatoryObligation:
    """Test Rule 1: Mandatory obligation check."""

    def test_clause_omits_key_topics(self) -> None:
        c = Clause(title="Environmental", text="Contractor shall provide fresh drinking water")
        cfr_text = """
Solid waste disposal facilities and practices must comply with environmental protection criteria.
Hazardous waste must be identified and listed per EPA guidelines.
Generators must ensure proper disposal of hazardous waste.
"""

        result = rule_1_mandatory_obligation(c, cfr_text, 40)
        # Clause mentions "water" which is not a key CFR topic for hazardous waste
        # So the overlap is empty -> Non-Compliant
        assert result["verdict"] == "Non-Compliant"
        assert result["confidence"] == 0.80

    def test_clause_has_topic_overlap(self) -> None:
        c = Clause(title="Environmental", text="Contractor shall properly dispose hazardous waste")
        cfr_text = """
Solid waste disposal facilities and practices must comply with environmental protection criteria.
Hazardous waste must be identified and listed per EPA guidelines.
Generators must ensure proper disposal of hazardous waste.
"""

        result = rule_1_mandatory_obligation(c, cfr_text, 40)
        # Clause has topic overlap (hazardous, waste) -> Needs Review
        assert result["verdict"] == "Needs Review"
        assert result["confidence"] == 0.0

    def test_cfr_has_no_mandatory_language(self) -> None:
        c = Clause(title="Environmental", text="Contractor shall provide fresh drinking water")
        cfr_text = "Guidance on best practices for waste management."

        result = rule_1_mandatory_obligation(c, cfr_text, 40)
        # CFR has no mandatory language -> Needs Review
        assert result["verdict"] == "Needs Review"


class TestRule2ProhibitedViolation:
    """Test Rule 2: Prohibited violation check."""

    def test_cfr_has_no_prohibited_language(self) -> None:
        c = Clause(title="Environmental", text="Contractor shall dispose hazardous waste")
        cfr_text = "Solid waste disposal facilities must comply with environmental protection criteria."  # noqa: E501

        result = rule_2_prohibited_violation(c, cfr_text, 40)
        # CFR has no prohibited language -> Needs Review
        assert result["verdict"] == "Needs Review"

    def test_cfr_prohibited_but_clause_no_mandatory_action(self) -> None:
        c = Clause(title="Environmental", text="Contractor agrees to dispose hazardous waste")
        cfr_text = "Hazardous waste disposal is prohibited without special authorization."

        result = rule_2_prohibited_violation(c, cfr_text, 40)
        # CFR has prohibited language, clause has "agree to" -> Non-Compliant
        assert result["verdict"] == "Non-Compliant"


class TestEvaluateDeterministic:
    """Test the main evaluate_deterministic function."""

    def test_hazardous_waste_clause_needs_review(self) -> None:
        c = Clause(title="Environmental", text="Contractor shall properly dispose hazardous waste according to EPA requirements")  # noqa: E501
        cfr_text = """
Solid waste disposal facilities and practices must comply with environmental protection criteria.
Hazardous waste must be identified and listed per EPA guidelines.
Generators must ensure proper disposal of hazardous waste.
"""

        result = evaluate_deterministic(c, cfr_text, 40)
        # Some topic overlap exists but no rule clearly decides -> Needs Review
        assert result.status == "Needs Review"
        assert result.confidence == 0.0

    def test_unrelated_clause_non_compliant(self, monkeypatch) -> None:
        monkeypatch.setenv("CFR_DETERMINISTIC_MODE", "decisive")
        c = Clause(title="Environmental", text="Contractor shall provide fresh drinking water to employees")  # noqa: E501
        cfr_text = """
Solid waste disposal facilities and practices must comply with environmental protection criteria.
Hazardous waste must be identified and listed per EPA guidelines.
"""

        result = evaluate_deterministic(c, cfr_text, 40)
        # No topic overlap -> Non-Compliant
        assert result.status == "Non-Compliant"
        assert result.confidence == 0.80

    def test_specific_section_reference(self) -> None:
        c = Clause(title="40", text="Contractor must manage hazardous waste per 257.3")
        cfr_text = "257.3 - Standards for hazardous waste land disposal."

        result = evaluate_deterministic(c, cfr_text, 40, part="257", section="3")
        # Rule 3 should fire: clause doesn't reference the required terms properly
        # Actually the clause does reference 257.3 but the text_span check...
        # Let's see what happens
        print(f"  status={result.status}, confidence={result.confidence:.2f}")
        print(f"  reason={result.reason}")


class TestBuildCitation:
    """Test citation building utility."""

    def test_basic_citation(self) -> None:
        citation = _build_citation(40, "257", "3")
        assert citation == "40 CFR 257.3"

    def test_no_part(self) -> None:
        citation = _build_citation(40, None, None)
        assert citation == "40 CFR"

    def test_no_section(self) -> None:
        citation = _build_citation(40, "257", None)
        assert citation == "40 CFR 257"


class TestEvidencePassage:
    """Test EvidencePassage model serialization."""

    def test_evidence_roundtrip(self) -> None:
        from agent.models import EvidencePassage

        ev = EvidencePassage(
            title=40,
            part="257",
            section="3",
            date="2026-01-15",
            text_span="Standards for hazardous waste land disposal.",
            citation="40 CFR 257.3",
        )
        d = ev.model_dump()
        assert d["title"] == 40
        assert d["citation"] == "40 CFR 257.3"
        # Frozen model - should not be modifiable
        # ev.title = 41  # Should raise error due to frozen=True

class TestAdvisoryDefault:
    """By default rules never decide: every clause goes to the LLM and
    verification. The labeled eval showed the decisive rules wrong on
    23 of 35 clauses (rule 3 keys off whether a section number is cited)."""

    def test_default_mode_never_decides(self, monkeypatch) -> None:
        monkeypatch.delenv("CFR_DETERMINISTIC_MODE", raising=False)
        c = Clause(title="Records", text="Records shall be retained for three years.")
        cfr = "§ 200.334 Financial records must be retained for a period of three years."
        result = evaluate_deterministic(c, cfr, 2, "200", "200.334")
        assert result.status == "Needs Review"
        assert "advisory" in result.reason
        assert "rule_3 suggests Non-Compliant" in result.reason

    def test_citing_section_number_is_not_proof_of_compliance(self, monkeypatch) -> None:
        monkeypatch.delenv("CFR_DETERMINISTIC_MODE", raising=False)
        c = Clause(title="Records", text="Per 200.334, records are destroyed at closeout.")
        cfr = "§ 200.334 Financial records must be retained for a period of three years."
        assert evaluate_deterministic(c, cfr, 2, "200", "200.334").status == "Needs Review"

    def test_unknown_mode_falls_back_to_advisory(self, monkeypatch) -> None:
        monkeypatch.setenv("CFR_DETERMINISTIC_MODE", "yolo")
        c = Clause(title="Records", text="Records shall be retained for three years.")
        cfr = "§ 200.334 Financial records must be retained for a period of three years."
        assert evaluate_deterministic(c, cfr, 2, "200", "200.334").status == "Needs Review"


@pytest.mark.parametrize("part,section,expected", [
    ("164", "404", "45 CFR 164.404"),
    ("164", "164.404", "45 CFR 164.404"),
    ("164", None, "45 CFR 164"),
    (None, "164.404", "45 CFR 164.404"),
    (None, None, "45 CFR"),
])
def test_build_citation_never_doubles_the_part(part, section, expected) -> None:
    from agent.deterministic_rules import _build_citation

    assert _build_citation(45, part, section) == expected
