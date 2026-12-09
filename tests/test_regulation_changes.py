"""Date-pinned verdicts and the "has this regulation changed since?" check.

Issue #1: a later amendment can make an old verdict look wrong when it is
read against today's text. Every API verdict now records the as-of date of
the CFR text it used (or says plainly that it is unpinned), and the change
check reports amendments after that date from the eCFR version history.

eCFR is played by an httpx MockTransport (same approach as
test_mcp_server_e2e.py), so the real client, retries and XML parser run.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import api as api_module
import cfr_compliance_mcp.clients.http_client as http_client_mod
from agent import compliance_agent
from agent.models import ComplianceResult, EvidencePassage
from agent.regulation_changes import amendments_after, check_section_changes, split_section
from agent.reporting import ClauseReport, ReportRecord
from cfr_compliance_mcp.config import get_settings

LATEST = "2026-11-20"
SECTION_XML = """<DIV5 N="164" TYPE="PART"><HEAD>PART 164—SECURITY AND PRIVACY</HEAD>
<DIV8 N="164.404" TYPE="SECTION"><HEAD>§ 164.404 Notification to individuals.</HEAD>
<P>(b) Except as provided in § 164.412, a covered entity shall provide the notification
required by paragraph (a) of this section without unreasonable delay and in no case later
than 60 calendar days after discovery of a breach.</P>
</DIV8></DIV5>"""
REAL_QUOTE = "in no case later than 60 calendar days after discovery of a breach"

VERSIONS = {"content_versions": [
    {"date": "2009-09-23", "amendment_date": "2009-09-23", "identifier": "164.404",
     "part": "164", "type": "section", "substantive": True, "removed": False},
    {"date": "2013-01-25", "amendment_date": "2013-01-25", "identifier": "164.404",
     "part": "164", "type": "section", "substantive": True, "removed": False},
    {"date": "2027-03-01", "amendment_date": "2027-03-01", "identifier": "164.404",
     "part": "164", "type": "section", "substantive": False, "removed": False},
    {"date": "2027-06-01", "amendment_date": "2027-06-01", "identifier": "164.406",
     "part": "164", "type": "section", "substantive": True, "removed": False},
]}


class FakeEcfr:
    def __init__(self) -> None:
        self.calls: Counter[str] = Counter()
        self.params: list[dict[str, Any]] = []
        self.versions: dict[str, Any] = VERSIONS
        self.fail: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls[path] += 1
        self.params.append({"path": path, **dict(request.url.params.multi_items())})
        if any(f in path for f in self.fail):
            return httpx.Response(503, text="down")
        if path.endswith("/titles.json"):
            return httpx.Response(200, json={"titles": [
                {"number": 45, "name": "Public Welfare", "up_to_date_as_of": LATEST}]})
        if "/full/" in path:
            return httpx.Response(200, text=SECTION_XML)
        if "/versions/" in path:
            return httpx.Response(200, json=self.versions)
        return httpx.Response(404, text="no route")


@pytest.fixture
def ecfr(monkeypatch) -> FakeEcfr:
    fake = FakeEcfr()
    real = httpx.AsyncClient

    def patched(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        return real(*args, transport=httpx.MockTransport(fake), **kwargs)

    monkeypatch.setattr(http_client_mod.httpx, "AsyncClient", patched)
    monkeypatch.setenv("ECFR_RETRY_BACKOFF_BASE_SECONDS", "0.001")
    monkeypatch.setenv("ECFR_MAX_RETRIES", "1")
    monkeypatch.setenv("CACHE_BACKEND", "memory")
    get_settings.cache_clear()
    yield fake
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(api_module.app)


@pytest.fixture
def llm(monkeypatch):
    """A confident LLM verdict that quotes the regulation verbatim."""
    monkeypatch.setattr(api_module, "LLM_AVAILABLE", True)
    monkeypatch.delenv("CFR_DETERMINISTIC_MODE", raising=False)

    def fake_llm(**kw) -> ComplianceResult:
        return ComplianceResult(
            clause_title=kw["clause_title"], clause_id="x", status="Compliant", confidence=0.95,
            reason="matches the 60-day limit",
            evidence=[EvidencePassage(title=45, part="164", section="164.404",
                                      text_span=REAL_QUOTE, citation="45 CFR 164.404")],
        )

    monkeypatch.setattr(compliance_agent, "evaluate_compliance", fake_llm)


CLAUSE = {
    "clause_title": "Breach notice timing",
    "clause_text": "Covered Entity shall notify affected individuals without unreasonable "
                   "delay and in no case later than 60 calendar days after discovery.",
    "cfr_title": 45,
}


# --- pure logic ---------------------------------------------------------------

def test_amendments_after_only_counts_this_section_and_later_dates():
    found, latest = amendments_after(VERSIONS, section="164.404", since="2013-01-25")
    assert [a.date for a in found] == ["2027-03-01"]
    assert found[0].substantive is False
    assert latest == "2027-03-01"


def test_amendments_after_on_the_amendment_day_is_not_a_change():
    found, _ = amendments_after(VERSIONS, section="164.404", since="2027-03-01")
    assert found == []


def test_amendments_after_merges_same_day_and_keeps_removed_flag():
    payload = {"content_versions": [
        {"date": "2027-01-01", "identifier": "164.404", "substantive": False},
        {"date": "2027-01-01", "identifier": "164.404", "substantive": True, "removed": True},
        {"identifier": "164.404"},  # no date: ignored
        "junk",
    ]}
    found, latest = amendments_after(payload, section="164.404", since="2026-01-01")
    assert len(found) == 1 and found[0].substantive is True and found[0].removed is True
    assert latest == "2027-01-01"


@pytest.mark.parametrize("bad", ["", "2026-13-01", "2026/01/01", "yesterday", "2026-02-30"])
def test_amendments_after_rejects_bad_dates(bad):
    with pytest.raises(ValueError):
        amendments_after(VERSIONS, section="164.404", since=bad)


@pytest.mark.parametrize("value,expected", [
    ("164.404", ("164", "164.404")), ("§ 164.404", ("164", "164.404")),
    ("11.10", ("11", "11.10")), ("1910.1200", ("1910", "1910.1200")),
])
def test_split_section(value, expected):
    assert split_section(value) == expected


@pytest.mark.parametrize("bad", ["164", "", "164.", "abc", "164.404; drop table"])
def test_split_section_rejects(bad):
    with pytest.raises(ValueError):
        split_section(bad)


async def test_check_section_changes_statuses():
    class Stub:
        def __init__(self, payload):
            self.payload, self.seen = payload, None

        async def get_version_history(self, title, *, part=None, section=None):
            self.seen = (title, part, section)
            return self.payload

    s = Stub(VERSIONS)
    r = await check_section_changes(s, cfr_title=45, cfr_section="164.404", since="2026-11-20")
    assert s.seen == (45, "164", "164.404")
    assert (r.status, r.changed) == ("changed", True)
    r = await check_section_changes(s, cfr_title=45, cfr_section="164.404", since="2027-12-01")
    assert (r.status, r.changed) == ("unchanged", False)
    r = await check_section_changes(Stub({}), cfr_title=45, cfr_section="164.404",
                                    since="2026-11-20")
    assert (r.status, r.changed) == ("unknown", False)


# --- every API verdict is pinned or says it is not ---------------------------------

def test_api_fetches_from_ecfr_and_pins_the_latest_date(client, ecfr, llm):
    r = client.post("/evaluate-clause", json={**CLAUSE, "cfr_section": "164.404"}).json()
    assert r["status"] == "Compliant"
    assert (r["cfr_source"], r["cfr_as_of"], r["cfr_pinned"]) == ("ecfr", LATEST, True)
    assert all(ev["date"] == LATEST and ev["section"] == "164.404" for ev in r["evidence"])
    full = [p for p in ecfr.params if "/full/" in p["path"]]
    assert full and LATEST in full[0]["path"] and full[0]["section"] == "164.404"


def test_api_fetches_the_requested_date(client, ecfr, llm):
    r = client.post("/evaluate-clause",
                    json={**CLAUSE, "cfr_section": "164.404", "cfr_date": "2020-01-01"}).json()
    assert r["cfr_as_of"] == "2020-01-01"
    assert any("/full/2020-01-01/" in p["path"] for p in ecfr.params)
    assert not any(p["path"].endswith("/titles.json") for p in ecfr.params)


def test_caller_text_with_date_is_pinned(client, llm):
    r = client.post("/evaluate-clause", json={**CLAUSE, "cfr_text": SECTION_XML,
                                              "cfr_date": "2026-11-25"}).json()
    assert (r["cfr_source"], r["cfr_as_of"], r["cfr_pinned"]) == ("caller_supplied", "2026-11-25",
                                                                  True)


def test_caller_text_without_date_is_marked_unpinned_never_invented(client, llm):
    r = client.post("/evaluate-clause", json={**CLAUSE, "cfr_text": SECTION_XML}).json()
    assert r["cfr_source"] == "caller_supplied"
    assert r["cfr_as_of"] is None and r["cfr_pinned"] is False
    assert all(not ev["date"] for ev in r["evidence"])


def test_no_text_no_section_needs_review(client):
    r = client.post("/evaluate-clause", json=CLAUSE).json()
    assert r["status"] == "Needs Review"
    assert (r["cfr_source"], r["cfr_pinned"]) == ("none", False)


def test_ecfr_down_needs_review_not_500(client, ecfr, llm):
    ecfr.fail = {"/full/"}
    resp = client.post("/evaluate-clause", json={**CLAUSE, "cfr_section": "164.404"})
    assert resp.status_code == 200
    r = resp.json()
    assert r["status"] == "Needs Review" and "Could not retrieve" in r["reason"]
    assert r["cfr_pinned"] is False


@pytest.mark.parametrize("body", [
    {"cfr_date": "2026-02-30"}, {"cfr_date": "20260101"}, {"cfr_date": "2999-01-01"},
    {"cfr_section": "164"}, {"cfr_section": "x" * 50},
])
def test_api_rejects_bad_date_or_section(client, body):
    assert client.post("/evaluate-clause", json={**CLAUSE, **body}).status_code in (400, 422)


def test_bulk_pins_each_clause(client, ecfr, llm):
    body = {"clauses": [
        {**CLAUSE, "cfr_section": "164.404"},
        {**CLAUSE, "cfr_text": SECTION_XML},
    ]}
    r = client.post("/evaluate-bulk", json=body).json()["results"]
    assert [x["cfr_pinned"] for x in r] == [True, False]


# --- change check endpoints ---------------------------------------------------------

def test_regulation_changes_endpoint(client, ecfr):
    r = client.get("/regulation-changes",
                   params={"cfr_title": 45, "cfr_section": "164.404", "since": "2026-11-25"})
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "changed" and [a["date"] for a in d["amendments"]] == ["2027-03-01"]
    v = [p for p in ecfr.params if "/versions/" in p["path"]][0]
    assert v["section"] == "164.404" and v["part"] == "164"


@pytest.mark.parametrize("params", [
    {"cfr_title": 45, "cfr_section": "164", "since": "2026-11-25"},
    {"cfr_title": 45, "cfr_section": "164.404", "since": "nope"},
    {"cfr_title": 99, "cfr_section": "164.404", "since": "2026-11-25"},
])
def test_regulation_changes_bad_input(client, params):
    assert client.get("/regulation-changes", params=params).status_code in (400, 422)


def test_regulation_changes_ecfr_down_is_502(client, ecfr):
    ecfr.fail = {"/versions/"}
    r = client.get("/regulation-changes",
                   params={"cfr_title": 45, "cfr_section": "164.404", "since": "2026-11-25"})
    assert r.status_code == 502


def _report(*clauses: ClauseReport) -> ReportRecord:
    return ReportRecord(analysis_id="a1", total_clauses=len(clauses), clauses=list(clauses))


def _clause(cid: str, *evidence: EvidencePassage) -> ClauseReport:
    return ClauseReport(clause_id=cid, clause_title=cid, status="Compliant", confidence=0.9,
                        reason="r", evidence=list(evidence))


def _ev(date: str, section: str | None = "164.404", citation: str = "45 CFR 164.404"):
    return EvidencePassage(title=45, section=section, date=date, text_span="x", citation=citation)


def test_analysis_changes_buckets_and_caches(client, ecfr, monkeypatch):
    report = _report(
        _clause("old", _ev("2026-11-25"), _ev("2026-11-25")),          # changed (2027-03-01)
        _clause("new", _ev("2027-12-01")),                              # unchanged
        _clause("undated", _ev("")),                                    # unpinned -> unknown
        _clause("from-citation", _ev("2026-11-25", section=None,
                                     citation="45 CFR § 164.404(b)")),  # section from citation
    )

    class Repo:
        def get_analysis(self, analysis_id, reports_dir=None):
            if analysis_id != "a1":
                raise FileNotFoundError
            return report

    monkeypatch.setattr(api_module, "PERSISTENCE_REPO", Repo())
    d = client.get("/analyses/a1/regulation-changes").json()
    by = {c["clause_id"]: c for c in d["clauses"]}
    assert (d["changed"], d["unchanged"], d["unknown"]) == (2, 1, 1)
    assert len(by["old"]["checks"]) == 1  # duplicate evidence checked once
    assert by["undated"]["unpinned"] == ["45 CFR 164.404"] and by["undated"]["checks"] == []
    assert by["from-citation"]["checks"][0]["cfr_section"] == "164.404"
    # one eCFR call per (section, date), not per clause
    versions_calls = sum(n for p, n in ecfr.calls.items() if "/versions/" in p)
    assert versions_calls == 2
    assert client.get("/analyses/nope/regulation-changes").status_code == 404
