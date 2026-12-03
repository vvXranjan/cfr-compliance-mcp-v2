"""Fuzz the LLM-response parser with the messy output real models produce.

Whatever the model returns, `evaluate_compliance` must either give a valid
ComplianceResult (status in the allowed set, confidence within 0..1) or
raise RuntimeError, which the pipeline turns into a counted error. It must
never crash with another exception type or invent confidence it was not
given.
"""

from __future__ import annotations

import json
import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agent import compliance_agent

VALUES = st.one_of(
    st.none(), st.booleans(), st.integers(-10**6, 10**6),
    st.floats(allow_nan=True, allow_infinity=True), st.text(max_size=30),
    st.sampled_from(["0.9", "1.5", "-1", "high", "NaN", "Infinity", "90%"]),
)
STATUS = st.one_of(VALUES, st.sampled_from([
    "Compliant", "compliant", "NON-COMPLIANT", "Non Compliant", "not compliant",
    "Needs review", "needs_review", "Partially compliant", "UNKNOWN"]))
EVIDENCE_ITEM = st.one_of(VALUES, st.fixed_dictionaries({}, optional={
    "title": VALUES, "part": VALUES, "section": VALUES, "text_span": VALUES,
    "citation": VALUES, "date": VALUES, "source": VALUES}))
PAYLOAD = st.fixed_dictionaries({}, optional={
    "status": STATUS, "confidence": VALUES, "reason": VALUES,
    "evidence": st.one_of(VALUES, st.lists(EVIDENCE_ITEM, max_size=4))})


def _content(obj) -> str:
    # allow_nan: Python's json module (and some providers) emit NaN/Infinity.
    return json.dumps(obj, allow_nan=True)


def _run(monkeypatch, content):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setattr(compliance_agent, "_post_with_retries",
                        lambda *a, **k: {"choices": [{"message": {"content": content}}]})
    return compliance_agent.evaluate_compliance(
        clause_title="T", clause_text="Clause text.", cfr_citation="45 CFR 164.404",
        cfr_text="A covered entity shall notify each individual.")


@settings(max_examples=500, deadline=None)
@given(payload=PAYLOAD)
def test_any_json_reply_gives_valid_result_or_runtime_error(payload) -> None:
    with pytest.MonkeyPatch.context() as mp:
        try:
            res = _run(mp, _content(payload))
        except RuntimeError:
            return
        assert res.status in ("Compliant", "Non-Compliant", "Needs Review")
        assert 0.0 <= res.confidence <= 1.0 and not math.isnan(res.confidence)
        for ev in res.evidence:
            assert isinstance(ev.text_span, str) and ev.date == ""


@settings(max_examples=300, deadline=None)
@given(raw=st.one_of(st.text(max_size=200), st.binary(max_size=50).map(repr)))
def test_non_json_reply_is_a_runtime_error(raw) -> None:
    with pytest.MonkeyPatch.context() as mp:
        try:
            res = _run(mp, raw)
        except RuntimeError:
            return
        assert res.status in ("Compliant", "Non-Compliant", "Needs Review")


@pytest.mark.parametrize("conf", [float("nan"), "NaN", "high", None, True])
def test_unusable_confidence_is_never_reported_as_certainty(monkeypatch, conf) -> None:
    """A NaN or missing confidence must not turn into 1.0 (full certainty)."""
    res = _run(monkeypatch, _content({"status": "Compliant", "confidence": conf,
                                      "reason": "r", "evidence": []}))
    assert res.confidence < 0.5


@pytest.mark.parametrize("conf,expected", [
    (1.5, 1.0), ("1.5", 1.0), ("0.8", 0.8), (-2, 0.0), ("90%", 0.9)])
def test_confidence_is_clamped_whatever_its_type(monkeypatch, conf, expected) -> None:
    res = _run(monkeypatch, _content({"status": "Compliant", "confidence": conf,
                                      "reason": "r", "evidence": []}))
    assert res.confidence == pytest.approx(expected)


@pytest.mark.parametrize("raw,expected", [
    ("Non Compliant", "Non-Compliant"), ("not compliant", "Non-Compliant"),
    ("NON-COMPLIANT", "Non-Compliant"), ("Needs review", "Needs Review"),
    ("Partially compliant", "Needs Review"), ("Compliant.", "Compliant"),
])
def test_status_spellings(monkeypatch, raw, expected) -> None:
    res = _run(monkeypatch, _content({"status": raw, "confidence": 0.9,
                                      "reason": "r", "evidence": []}))
    assert res.status == expected


def test_json_wrapped_in_markdown_fence_is_accepted(monkeypatch) -> None:
    """Some providers ignore response_format and wrap JSON in ```json fences."""
    body = _content({"status": "Compliant", "confidence": 0.9, "reason": "r", "evidence": []})
    res = _run(monkeypatch, f"```json\n{body}\n```")
    assert res.status == "Compliant"
