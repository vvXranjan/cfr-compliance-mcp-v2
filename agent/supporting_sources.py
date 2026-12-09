"""agent/supporting_sources.py

Optional, advisory "further reading" for a finished verdict: a few related
statutes and court opinions from the Vaquill AI API (https://www.vaquill.ai).

Rules this module keeps:

* Off by default. It runs only when ``SUPPORTING_SOURCES_ENABLED=true`` AND
  ``VAQUILL_API_KEY`` is set. With either missing, nothing is called and the
  pipeline behaves exactly as before.
* Advisory only. Sources are attached AFTER the verdict is final, through
  ``attach_supporting_sources``, which only fills ``supporting_sources``. It
  never reads or writes ``status``, ``confidence``, ``verification_status``,
  ``evidence`` or the audit trail.
* Quotes are checked word for word. A quote is shown only if
  ``span_is_grounded`` finds it in the full text fetched for that source;
  otherwise the source is dropped, like an ungrounded CFR quote.
* Fail open. Any HTTP error, timeout, bad payload or missing text yields no
  sources for that clause and a log line. It never raises into the pipeline.
* Privacy. Only the clause title and the matched CFR citation are sent, never
  the contract text.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any

import httpx

from cfr_compliance_mcp.config import Settings, get_settings

from .models import ComplianceResult, SupportingSource
from .verification_agent import span_is_grounded

logger = logging.getLogger(__name__)

SOURCE_NAME = "Vaquill AI"
_TAGS = re.compile(r"<[^>]+>")
_MAX_QUOTE_CHARS = 500
_MIN_QUERY_CHARS = 2
_MAX_QUERY_CHARS = 500


def supporting_sources_active(settings: Settings | None = None) -> bool:
    """True only when the feature flag is on and a key is configured."""
    s = settings or get_settings()
    return bool(s.supporting_sources_enabled and s.vaquill_api_key.get_secret_value())


def build_query(clause_title: str, citation: str | None = None) -> str:
    """Query from the clause title and matched CFR citation only."""
    parts = [clause_title.strip(), (citation or "").strip()]
    query = " ".join(p for p in parts if p)
    query = " ".join(query.split())[:_MAX_QUERY_CHARS]
    return query if len(query) >= _MIN_QUERY_CHARS else ""


def _clean(text: Any) -> str:
    """Drop markup and collapse whitespace in a string from the API."""
    if not isinstance(text, str):
        return ""
    return " ".join(_TAGS.sub(" ", text).split())


class VaquillClient:
    """Small async client for the three read calls this feature needs."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        timeout: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        resp = await self._client.request(method, path, **kwargs)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError(f"unexpected payload from {path}")
        return data

    async def search_statutes(self, query: str, limit: int) -> list[dict[str, Any]]:
        data = await self._json(
            "POST",
            "/api/v1/us/statutes/search",
            json={"query": query, "limit": limit, "excerptChars": 300},
        )
        return [r for r in data.get("results", []) if isinstance(r, dict)]

    async def statute_text(self, act_id: str) -> str:
        data = await self._json(
            "GET",
            f"/api/v1/us/statutes/section/{act_id}/body",
            params={"format": "plain"},
        )
        return _clean(data.get("plain") or data.get("content") or "")

    async def search_cases(self, query: str, limit: int) -> list[dict[str, Any]]:
        data = await self._json(
            "POST",
            "/api/v1/us/cases/search",
            json={"query": query, "limit": limit, "passages": 1},
        )
        return [r for r in data.get("results", []) if isinstance(r, dict)]

    async def opinion_text(self, opinion_id: str) -> str:
        data = await self._json("GET", f"/api/v1/us/opinions/{opinion_id}")
        return _clean(data.get("body") or "")


def _grounded_quote(candidate: str, full_text: str) -> str:
    """The candidate quote if it is verbatim in ``full_text``, else ''."""
    quote = _clean(candidate)[:_MAX_QUOTE_CHARS]
    return quote if quote and span_is_grounded(quote, full_text) else ""


async def _statute_sources(
    client: VaquillClient, query: str, limit: int, retrieved_at: str
) -> list[SupportingSource]:
    out: list[SupportingSource] = []
    for hit in await client.search_statutes(query, limit):
        act_id = hit.get("actId")
        citation = hit.get("citation")
        if not isinstance(act_id, str) or not isinstance(citation, str):
            continue
        try:
            full_text = await client.statute_text(act_id)
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("supporting source skipped (text fetch failed) %s: %s", act_id, exc)
            continue
        quote = _grounded_quote(hit.get("excerpt", ""), full_text)
        if not quote:
            logger.info("supporting source dropped (quote not verbatim) %s", citation)
            continue
        out.append(
            SupportingSource(
                kind="statute",
                citation=citation,
                title=_clean(hit.get("title") or hit.get("sectionTitle") or ""),
                text_span=quote,
                url=str(hit.get("sourceUrl") or hit.get("htmlUrl") or ""),
                source=SOURCE_NAME,
                retrieved_at=retrieved_at,
            )
        )
    return out


async def _case_sources(
    client: VaquillClient, query: str, limit: int, retrieved_at: str
) -> list[SupportingSource]:
    out: list[SupportingSource] = []
    for hit in await client.search_cases(query, limit):
        citation = hit.get("citation") or hit.get("title")
        passages = hit.get("passages") or []
        if not isinstance(citation, str) or not passages or not isinstance(passages[0], dict):
            continue
        opinion_id = passages[0].get("opinionId") or hit.get("opinionId")
        if not isinstance(opinion_id, str):
            continue
        try:
            full_text = await client.opinion_text(opinion_id)
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("supporting source skipped (opinion fetch failed) %s: %s", opinion_id, exc)
            continue
        quote = _grounded_quote(passages[0].get("text", ""), full_text)
        if not quote:
            logger.info("supporting source dropped (quote not verbatim) %s", citation)
            continue
        out.append(
            SupportingSource(
                kind="case",
                citation=citation,
                title=_clean(hit.get("title") or ""),
                text_span=quote,
                url=str(hit.get("url") or ""),
                source=SOURCE_NAME,
                retrieved_at=retrieved_at,
            )
        )
    return out


async def find_supporting_sources(
    query: str,
    *,
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[SupportingSource]:
    """Related statutes and cases for ``query``; [] when off or on any failure."""
    s = settings or get_settings()
    if not supporting_sources_active(s) or not query:
        return []
    client = VaquillClient(
        api_key=s.vaquill_api_key.get_secret_value(),
        base_url=s.vaquill_base_url,
        timeout=s.vaquill_request_timeout_seconds,
        transport=transport,
    )
    retrieved_at = datetime.now(UTC).isoformat()
    sources: list[SupportingSource] = []
    try:
        if s.vaquill_max_statutes:
            sources += await _statute_sources(client, query, s.vaquill_max_statutes, retrieved_at)
        if s.vaquill_max_cases:
            sources += await _case_sources(client, query, s.vaquill_max_cases, retrieved_at)
    except Exception as exc:  # fail open: advisory feature must never break a verdict
        logger.warning("supporting sources unavailable: %s", exc)
        return []
    finally:
        await client.aclose()
    return sources


async def attach_supporting_sources(
    result: ComplianceResult,
    query: str,
    *,
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ComplianceResult:
    """Copy of ``result`` with ``supporting_sources`` filled; verdict untouched."""
    sources = await find_supporting_sources(query, settings=settings, transport=transport)
    if not sources:
        return result
    return result.model_copy(update={"supporting_sources": sources})
