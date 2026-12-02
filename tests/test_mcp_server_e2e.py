"""End-to-end tests for the MCP server (the 8 eCFR tools).

A real FastMCP client talks to the real server app: tool registration,
lifespan, request validation, eCFR client, retries, cache and XML parser
all run for real. Only the network is replaced, by an httpx
MockTransport that plays the eCFR API, so the tests are offline and
deterministic and can inject 404s, 500s and malformed XML.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

import httpx
import pytest
from fastmcp import Client

import cfr_compliance_mcp.clients.http_client as http_client_mod
from cfr_compliance_mcp.config import get_settings

LATEST = "2026-11-20"

SECTION_XML = """<DIV5 N="164" TYPE="PART"><HEAD>PART 164—SECURITY AND PRIVACY</HEAD>
<DIV8 N="164.404" TYPE="SECTION"><HEAD>§ 164.404 Notification to individuals.</HEAD>
<P>(a) <I>Standard</I>—(1) <I>General rule.</I> A covered entity shall, following the
discovery of a breach of unsecured protected health information, notify each individual.</P>
<P>(b) <I>Implementation specification: Timeliness of notification.</I> Except as provided
in § 164.412, a covered entity shall provide the notification required by paragraph (a)
of this section without unreasonable delay and in no case later than 60 calendar days
after discovery of a breach.</P>
</DIV8></DIV5>"""


class FakeEcfr:
    """Plays the eCFR API. `fail` maps a path fragment to a status code
    (or "badxml") to inject failures; `calls` counts requests per path."""

    def __init__(self) -> None:
        self.calls: Counter[str] = Counter()
        self.fail: dict[str, Any] = {}
        self.last_params: dict[str, Any] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls[path] += 1
        self.last_params = dict(request.url.params.multi_items())
        for frag, how in self.fail.items():
            if frag in path:
                if how == "badxml":
                    return httpx.Response(200, text="<DIV5><P>unclosed")
                return httpx.Response(how, text="upstream says no")
        if path.endswith("/titles.json"):
            return httpx.Response(200, json={"titles": [
                {"number": 45, "name": "Public Welfare", "up_to_date_as_of": LATEST},
                {"number": 29, "name": "Labor", "up_to_date_as_of": LATEST}]})
        if "/full/" in path:
            return httpx.Response(200, text=SECTION_XML)
        if "/structure/" in path:
            return httpx.Response(200, json={"identifier": "45", "type": "title",
                                             "label": "Title 45", "children": []})
        if "/versions/" in path:
            return httpx.Response(200, json={"content_versions": [
                {"date": "2013-01-25", "identifier": "164.404", "name": "§ 164.404",
                 "part": "164", "type": "section", "substantive": True}]})
        if path.endswith("/agencies.json"):
            return httpx.Response(200, json={"agencies": [
                {"name": "Health and Human Services Department", "slug": "hhs"}]})
        if path.endswith("/search/v1/results"):
            return httpx.Response(200, json={"results": [{
                "hierarchy": {"title": "45", "part": "164", "section": "164.404"},
                "headings": {"section": "Notification to individuals."},
                "full_text_excerpt": "notify each individual", "score": 1.0}],
                "meta": {"total_count": 1, "current_page": 1, "total_pages": 1}})
        return httpx.Response(404, text="no route")


@pytest.fixture
def fake(monkeypatch) -> FakeEcfr:
    fake = FakeEcfr()
    real = httpx.AsyncClient

    def patched(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        return real(*args, transport=httpx.MockTransport(fake), **kwargs)

    monkeypatch.setattr(http_client_mod.httpx, "AsyncClient", patched)
    monkeypatch.setenv("ECFR_RETRY_BACKOFF_BASE_SECONDS", "0.001")
    monkeypatch.setenv("ECFR_MAX_RETRIES", "2")
    monkeypatch.setenv("CACHE_BACKEND", "memory")
    get_settings.cache_clear()
    yield fake
    get_settings.cache_clear()


async def _call(fake: FakeEcfr, tool: str, **args: Any) -> dict[str, Any]:
    from cfr_compliance_mcp.server import create_fastmcp

    async with Client(create_fastmcp()) as client:
        res = await client.call_tool(tool, args, raise_on_error=False)
    return res.structured_content if res.structured_content is not None else json.loads(
        res.content[0].text)


async def _call_twice(fake: FakeEcfr, tool: str, **args: Any) -> list[dict[str, Any]]:
    from cfr_compliance_mcp.server import create_fastmcp

    async with Client(create_fastmcp()) as client:
        out = []
        for _ in range(2):
            res = await client.call_tool(tool, args, raise_on_error=False)
            out.append(res.structured_content)
    return out


async def test_server_exposes_exactly_the_8_documented_tools(fake: FakeEcfr) -> None:
    from cfr_compliance_mcp.server import create_fastmcp

    async with Client(create_fastmcp()) as client:
        names = sorted(t.name for t in await client.list_tools())
    assert names == sorted([
        "search_regulations", "search_by_keyword", "retrieve_section", "retrieve_part",
        "retrieve_title", "get_title_structure", "get_version_history", "list_agencies"])


async def test_retrieve_section_end_to_end(fake: FakeEcfr) -> None:
    out = await _call(fake, "retrieve_section", title=45, part="164", section="404")
    assert "error" not in out, out
    # Text after inline <I> tags must survive parsing (the tail-text bug).
    assert "notify each individual" in out["text"]
    assert "no case later than 60 calendar days" in out["text"]
    assert out["citation"]["title"] == 45 and out["citation"]["section"] == "164.404"
    # No date given -> resolved from the titles index (eCFR lags real time).
    assert out["citation"]["date"] == LATEST
    assert fake.last_params.get("section") == "164.404"
    assert any(LATEST in p for p in fake.calls)


@pytest.mark.parametrize("tool,args", [
    ("retrieve_part", {"title": 45, "part": "164"}),
    ("retrieve_title", {"title": 45}),
    ("get_title_structure", {"title": 45}),
    ("get_version_history", {"title": 45, "part": "164", "section": "404"}),
    ("list_agencies", {}),
    ("search_regulations", {"query": "breach notification"}),
    ("search_by_keyword", {"keywords": ["breach", "notification"]}),
])
async def test_every_tool_succeeds(fake: FakeEcfr, tool: str, args: dict) -> None:
    out = await _call(fake, tool, **args)
    assert "error" not in out, out


@pytest.mark.parametrize("tool,args", [
    ("retrieve_section", {"title": 99, "part": "1", "section": "1"}),
    ("retrieve_section", {"title": 0, "part": "1", "section": "1"}),
    ("retrieve_section", {"title": 45, "part": "164", "section": "404", "date": "yesterday"}),
    ("search_regulations", {"query": "   "}),
    ("search_regulations", {"query": "x", "per_page": 0}),
    ("search_regulations", {"query": "x", "per_page": 1000}),
    ("search_by_keyword", {"keywords": []}),
])
async def test_bad_input_is_rejected_before_any_network_call(
        fake: FakeEcfr, tool: str, args: dict) -> None:
    out = await _call(fake, tool, **args)
    assert out.get("error") is True and out["retryable"] is False, out
    assert sum(fake.calls.values()) == 0


async def test_404_is_a_clean_non_retryable_error(fake: FakeEcfr) -> None:
    fake.fail["/full/"] = 404
    out = await _call(fake, "retrieve_section", title=45, part="164", section="999")
    assert out == {**out, "error": True, "error_type": "EcfrNotFoundError", "retryable": False}
    assert sum(n for p, n in fake.calls.items() if "/full/" in p) == 1  # no retry on 404


@pytest.mark.parametrize("status,etype", [(500, "EcfrServerError"), (503, "EcfrServerError"),
                                          (429, "EcfrRateLimitedError")])
async def test_transient_errors_are_retried_then_reported_retryable(
        fake: FakeEcfr, status: int, etype: str) -> None:
    fake.fail["/full/"] = status
    out = await _call(fake, "retrieve_section", title=45, part="164", section="404")
    assert out["error"] is True and out["error_type"] == etype and out["retryable"] is True
    assert sum(n for p, n in fake.calls.items() if "/full/" in p) == 3  # 1 + ECFR_MAX_RETRIES


async def test_malformed_xml_is_a_parse_error_not_a_crash(fake: FakeEcfr) -> None:
    fake.fail["/full/"] = "badxml"
    out = await _call(fake, "retrieve_section", title=45, part="164", section="404")
    assert out["error"] is True and out["error_type"] == "XmlParsingError"


async def test_unknown_title_in_index_is_not_found(fake: FakeEcfr) -> None:
    out = await _call(fake, "retrieve_section", title=40, part="261", section="10")
    assert out["error"] is True and out["error_type"] == "EcfrNotFoundError"


async def test_repeat_call_is_served_from_cache(fake: FakeEcfr) -> None:
    first, second = await _call_twice(fake, "retrieve_section",
                                      title=45, part="164", section="404")
    assert first == second and "error" not in first
    assert sum(n for p, n in fake.calls.items() if "/full/" in p) == 1


async def test_errors_never_leak_internals(fake: FakeEcfr, monkeypatch) -> None:
    import cfr_compliance_mcp.tools.retrieve_section as mod

    def boom(*a: Any, **k: Any) -> Any:
        raise KeyError("secret internal detail")

    monkeypatch.setattr(mod, "parse_regulation_xml", boom)
    out = await _call(fake, "retrieve_section", title=45, part="164", section="404")
    assert out["error_type"] == "InternalError"
    assert "secret" not in json.dumps(out)
