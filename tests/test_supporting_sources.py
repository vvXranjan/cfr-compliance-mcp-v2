"""Supporting sources: optional, advisory, off by default. No real network."""

from __future__ import annotations

import httpx
from pydantic import SecretStr

from agent.models import ComplianceResult
from agent.supporting_sources import (
    attach_supporting_sources,
    build_query,
    find_supporting_sources,
    supporting_sources_active,
)
from cfr_compliance_mcp.config import Settings

STATUTE_FULL = (
    "An employer shall pay each employee at least the minimum wage for every hour worked."
)
CASE_FULL = "We hold that overtime must be paid for hours beyond forty in a workweek."


def _settings(**kw) -> Settings:
    base = {
        "supporting_sources_enabled": True,
        "vaquill_api_key": SecretStr("vq_key_test"),
    }
    base.update(kw)
    return Settings(**base)


def _result() -> ComplianceResult:
    return ComplianceResult(
        clause_title="Wages",
        clause_id="c1",
        status="Compliant",
        confidence=0.9,
        reason="ok",
        evidence=[],
    )


def _transport(
    statute_excerpt="An employer shall pay each employee",
    case_text="overtime must be paid for hours",
    calls=None,
):
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        path = request.url.path
        if path == "/api/v1/us/statutes/search":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "actId": "a1",
                            "citation": "29 U.S.C. § 206",
                            "title": "Minimum wage",
                            "excerpt": statute_excerpt,
                            "sourceUrl": "https://example.test/s",
                        }
                    ]
                },
            )
        if path.startswith("/api/v1/us/statutes/section/"):
            return httpx.Response(200, json={"plain": STATUTE_FULL})
        if path == "/api/v1/us/cases/search":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "citation": "1 U.S. 1",
                            "title": "A v. B",
                            "url": "https://example.test/c",
                            "passages": [{"opinionId": "o1", "text": case_text}],
                        }
                    ]
                },
            )
        if path == "/api/v1/us/opinions/o1":
            return httpx.Response(200, json={"body": CASE_FULL})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_off_by_default_without_key_or_flag():
    assert not supporting_sources_active(Settings())
    assert not supporting_sources_active(_settings(vaquill_api_key=SecretStr("")))
    assert not supporting_sources_active(_settings(supporting_sources_enabled=False))
    assert supporting_sources_active(_settings())


async def test_disabled_makes_no_http_calls():
    calls: list = []
    out = await find_supporting_sources(
        "wages",
        settings=_settings(supporting_sources_enabled=False),
        transport=_transport(calls=calls),
    )
    assert out == [] and calls == []


async def test_grounded_sources_returned():
    out = await find_supporting_sources("wages", settings=_settings(), transport=_transport())
    assert [s.kind for s in out] == ["statute", "case"]
    assert out[0].citation == "29 U.S.C. § 206" and out[0].source == "Vaquill AI"


async def test_ungrounded_quote_is_dropped():
    out = await find_supporting_sources(
        "wages",
        settings=_settings(),
        transport=_transport(
            statute_excerpt="invented words not in the statute", case_text="made up quote here"
        ),
    )
    assert out == []


async def test_api_error_returns_empty():
    t = httpx.MockTransport(lambda r: httpx.Response(500))
    assert await find_supporting_sources("wages", settings=_settings(), transport=t) == []


async def test_attach_leaves_verdict_untouched():
    before = _result()
    after = await attach_supporting_sources(
        before, "wages", settings=_settings(), transport=_transport()
    )
    assert after.supporting_sources
    a = after.model_dump(exclude={"supporting_sources"})
    b = before.model_dump(exclude={"supporting_sources"})
    assert a == b


def test_query_has_only_title_and_citation():
    assert build_query("  Wages  ", "29 CFR 778.101") == "Wages 29 CFR 778.101"
    assert build_query("", None) == ""
