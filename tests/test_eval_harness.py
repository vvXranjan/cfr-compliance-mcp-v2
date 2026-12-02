"""Offline tests for eval/run_eval.py using a fake LLM (no network)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent import compliance_pipeline
from agent.models import ComplianceResult, EvidencePassage
from eval import run_eval

CFR_TEXT = (
    "(a) Each employer shall report to OSHA the death of any employee as a "
    "result of a work-related incident within eight (8) hours of the death."
)
REAL = "report to OSHA the death of any employee"
FAKE = "report fatalities to OSHA within 48 hours"


def _case(i: int, label: str = "Compliant", status: str = "verified") -> dict:
    return {
        "id": f"t{i}", "clause_title": f"Fatality report {i}",
        "clause_text": "Employer will notify OSHA of employee deaths in a timely way.",
        "cfr_title": 29, "cfr_part": "1904", "cfr_section": "1904.39",
        "cfr_citation": "29 CFR 1904.39", "cfr_text": CFR_TEXT,
        "expected": label, "label_status": status,
    }


def _fake_llm(span: str):
    def fake(**kw):
        return ComplianceResult(
            clause_title=kw["clause_title"], clause_id="x", status="Compliant",
            confidence=0.9, reason="fake",
            evidence=[EvidencePassage(title=29, part="1904", section="1904.39",
                                      text_span=span, citation="29 CFR 1904.39")],
        )
    return fake


@pytest.fixture(autouse=True)
def _no_det(monkeypatch):
    # Force the LLM path so the test isolates verification behaviour.
    from agent.models import ComplianceResult as CR

    def unsure(clause, cfr_text, title, part=None, section=None):
        return CR(clause_title=clause.title, clause_id=clause.clause_id,
                  status="Needs Review", confidence=0.0, reason="rules unsure", evidence=[])
    monkeypatch.setattr(compliance_pipeline, "evaluate_deterministic", unsure)


@pytest.mark.asyncio
async def test_fabricated_quote_accepted_by_naive_rag_but_not_pipeline(monkeypatch) -> None:
    monkeypatch.setattr(compliance_pipeline, "evaluate_compliance", _fake_llm(FAKE))
    rows = await run_eval.evaluate([_case(1)], ["naive_rag", "pipeline"])
    naive, pipe = rows["naive_rag"][0], rows["pipeline"][0]
    assert naive["predicted"] == "Compliant" and naive["n_ungrounded"] == 1
    assert pipe["predicted"] == "Needs Review"
    s = {k: run_eval.score(v) for k, v in rows.items()}
    assert s["naive_rag"]["accepted_with_ungrounded_evidence"] == 1
    assert s["pipeline"]["accepted_with_ungrounded_evidence"] == 0


@pytest.mark.asyncio
async def test_verbatim_quote_passes_pipeline(monkeypatch) -> None:
    monkeypatch.setattr(compliance_pipeline, "evaluate_compliance", _fake_llm(REAL))
    rows = await run_eval.evaluate([_case(1)], ["pipeline"])
    assert rows["pipeline"][0]["n_ungrounded"] == 0
    assert run_eval.score(rows["pipeline"])["correct"] == 1


def test_refuses_unverified_labels(tmp_path: Path, capsys) -> None:
    p = tmp_path / "cases.jsonl"
    p.write_text("\n".join(json.dumps(_case(i, status="unverified")) for i in range(3)))
    assert run_eval.main(["--cases", str(p)]) == 2
    assert "unverified" in capsys.readouterr().out


def test_refuses_missing_cfr_text(tmp_path: Path) -> None:
    case = _case(1)
    case.pop("cfr_text")
    p = tmp_path / "cases.jsonl"
    p.write_text(json.dumps(case))
    assert run_eval.main(["--cases", str(p)]) == 2


def test_draft_cases_file_is_well_formed() -> None:
    rows = run_eval.load_cases(Path(run_eval.HERE) / "cases_draft.jsonl")
    assert len(rows) == 35
    assert len({r["id"] for r in rows}) == 35
    assert all(r["expected"] in {"Compliant", "Non-Compliant", "Needs Review"} for r in rows)
    assert all(r["label_status"] == "unverified" for r in rows)


@pytest.mark.asyncio
async def test_pipeline_llm_failure_counts_as_error_not_correct(monkeypatch) -> None:
    # A failed LLM call inside the pipeline yields "Needs Review"; with a
    # Needs Review label that must still score as an error, not a hit.
    def boom(**kw):
        raise RuntimeError("LLM API returned status 429: quota")
    monkeypatch.setattr(compliance_pipeline, "evaluate_compliance", boom)
    rows = await run_eval.evaluate([_case(1, label="Needs Review")], ["pipeline"])
    row = rows["pipeline"][0]
    assert row["predicted"] == "Needs Review" and row["error"] is True
    s = run_eval.score(rows["pipeline"])
    assert s["correct"] == 0 and s["errors"] == 1


def test_plain_llm_uses_own_prompt_and_flags_invented_quotes(monkeypatch) -> None:
    import json as _json

    from agent import compliance_agent as ca
    seen = {}

    def fake_post(url, headers, payload, timeout_s):
        seen["system"] = payload["messages"][0]["content"]
        body = {"status": "Compliant", "confidence": 0.9, "reason": "from memory",
                "evidence": [{"citation": "29 CFR 1904.39", "text_span": FAKE}]}
        return {"choices": [{"message": {"content": _json.dumps(body)}}]}

    monkeypatch.setenv("LLM_API_KEY", "test")
    monkeypatch.setattr(ca, "_post_with_retries", fake_post)
    import asyncio
    rows = asyncio.run(run_eval.evaluate([_case(1)], ["plain_llm"]))
    row = rows["plain_llm"][0]
    assert "own knowledge" in seen["system"]
    assert row["predicted"] == "Compliant" and row["n_ungrounded"] == 1
    assert run_eval.score(rows["plain_llm"])["accepted_with_ungrounded_evidence"] == 1


def _write_prev(tmp_path, model: str, error_ids: set[str]) -> Path:
    rows = [{"id": f"t{i}", "expected": "Compliant",
             "predicted": "Needs Review" if f"t{i}" in error_ids else "Compliant",
             "confidence": 0.9, "n_spans": 0, "n_ungrounded": 0, "ungrounded": [],
             "error": f"t{i}" in error_ids, "reason": "x", "latency_s": 1.0}
            for i in range(3)]
    p = tmp_path / "prev.json"
    p.write_text(json.dumps({"meta": {"model": model, "run_at": "earlier"},
                             "rows": {"pipeline": rows}}))
    return p


def test_retry_errors_reruns_only_errored_rows(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(compliance_pipeline, "evaluate_compliance", _fake_llm(REAL))
    monkeypatch.setenv("LLM_MODEL", "m1")
    prev = _write_prev(tmp_path, "m1", {"t1"})
    cases = tmp_path / "cases.jsonl"
    cases.write_text("\n".join(json.dumps(_case(i)) for i in range(3)))
    monkeypatch.setattr(run_eval, "RESULTS", tmp_path / "results")
    assert run_eval.main(["--cases", str(cases), "--retry-errors", str(prev)]) == 0
    out = json.loads(next((tmp_path / "results").glob("*.json")).read_text())
    assert out["meta"]["retried"] == {"pipeline": ["t1"]}
    assert [r["error"] for r in out["rows"]["pipeline"]] == [False, False, False]
    assert out["summary"]["pipeline"]["errors"] == 0


def test_retry_errors_refuses_different_model(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_MODEL", "other")
    prev = _write_prev(tmp_path, "m1", {"t1"})
    cases = tmp_path / "cases.jsonl"
    cases.write_text("\n".join(json.dumps(_case(i)) for i in range(3)))
    assert run_eval.main(["--cases", str(cases), "--retry-errors", str(prev)]) == 2


def test_base_reruns_listed_systems_and_copies_the_rest(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(compliance_pipeline, "evaluate_compliance", _fake_llm(REAL))
    monkeypatch.setenv("LLM_MODEL", "m1")
    prev = _write_prev(tmp_path, "m1", set())
    data = json.loads(prev.read_text())
    data["rows"]["plain_llm"] = [dict(r, reason="kept") for r in data["rows"]["pipeline"]]
    prev.write_text(json.dumps(data))
    cases = tmp_path / "cases.jsonl"
    cases.write_text("\n".join(json.dumps(_case(i)) for i in range(3)))
    monkeypatch.setattr(run_eval, "RESULTS", tmp_path / "results")
    assert run_eval.main(["--cases", str(cases), "--systems", "pipeline",
                          "--base", str(prev)]) == 0
    out = json.loads(next((tmp_path / "results").glob("*.json")).read_text())
    assert out["meta"]["rerun_systems"] == ["pipeline"]
    assert all(r["reason"] == "kept" for r in out["rows"]["plain_llm"])
    assert all("spans" in r for r in out["rows"]["pipeline"])  # freshly run


def test_base_refuses_changed_labels(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_MODEL", "m1")
    prev = _write_prev(tmp_path, "m1", set())
    cases = tmp_path / "cases.jsonl"
    changed = [dict(_case(i), expected="Non-Compliant") for i in range(3)]
    cases.write_text("\n".join(json.dumps(c) for c in changed))
    assert run_eval.main(["--cases", str(cases), "--systems", "pipeline",
                          "--base", str(prev)]) == 2
