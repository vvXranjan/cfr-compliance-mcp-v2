"""Offline tests for eval/review_labels.py (scripted keyboard input)."""

from __future__ import annotations

import json
from pathlib import Path

from eval import review_labels

CFR = (
    "§ 1904.39 Reporting.\n"
    "(a) Basic requirement. (1) Within eight (8) hours after the death of any employee "
    "as a result of a work-related incident, you must report the fatality to OSHA.\n"
    "(b) Unrelated paragraph about something else entirely here."
)


def _write(path: Path, n: int = 3) -> None:
    rows = [
        {"id": f"c{i}", "clause_title": "Fatality", "clause_text":
         "Employer shall report each work-related fatality to OSHA within eight hours.",
         "cfr_citation": "29 CFR 1904.39", "cfr_text": CFR, "expected": "Compliant",
         "label_status": "unverified", "notes": "draft"}
        for i in range(n)
    ]
    path.write_text("# header\n" + "\n".join(json.dumps(r) for r in rows) + "\n")


def _run(monkeypatch, path: Path, keys: list[str]) -> list[dict]:
    it = iter(keys)
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(it))
    review_labels.main(["--cases", str(path)])
    header, rows = review_labels.load(path)
    assert header == ["# header"]
    return rows


def test_accept_change_exclude_and_notes(tmp_path: Path, monkeypatch) -> None:
    p = tmp_path / "cases.jsonl"
    _write(p)
    rows = _run(monkeypatch, p, ["", "", "n", "too short", "x"])
    assert [r["label_status"] for r in rows] == ["verified", "verified", "excluded"]
    assert rows[0]["expected"] == "Compliant"
    assert rows[1]["expected"] == "Non-Compliant"
    assert rows[1]["notes"].startswith("[changed from Compliant]")
    assert rows[1]["notes"].endswith("too short")


def test_quit_saves_progress_and_resume_skips_done(tmp_path: Path, monkeypatch) -> None:
    p = tmp_path / "cases.jsonl"
    _write(p)
    rows = _run(monkeypatch, p, ["r", "", "q"])
    assert [r["label_status"] for r in rows] == ["verified", "unverified", "unverified"]
    rows = _run(monkeypatch, p, ["", "", "s"])
    assert [r["label_status"] for r in rows] == ["verified", "verified", "unverified"]


def test_relevant_paragraphs_ranks_matching_line_first() -> None:
    paras = review_labels.relevant_paragraphs(
        "report each work-related fatality to OSHA within eight hours", CFR, k=1)
    assert paras and "eight (8) hours" in paras[0][1]


def test_excluded_cases_are_not_evaluated(tmp_path: Path) -> None:
    from eval import run_eval
    p = tmp_path / "cases.jsonl"
    _write(p, n=2)
    _, rows = review_labels.load(p)
    rows[0]["label_status"] = "excluded"
    rows[1]["label_status"] = "unverified"
    review_labels.save(p, ["# h"], rows)
    # One unverified, one excluded: the gate counts only the unverified one.
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert run_eval.main(["--cases", str(p)]) == 2
    assert "1 of 1 labels are unverified" in buf.getvalue()
