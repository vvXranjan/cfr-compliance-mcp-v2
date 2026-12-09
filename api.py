"""FastAPI interface for the cfr-compliance-mcp compliance engineering system.

Exposes REST endpoints for clause compliance evaluation with the full
pipeline: security checks + deterministic rules + LLM agent + verification
+ evidence tracking.

The system is designed to be production-oriented with clear human-review
boundaries and auditable outputs.

Endpoints:
    GET  /health           health/readiness check
    POST /evaluate-clause  evaluate a single clause
    POST /evaluate-bulk    evaluate a batch of clauses

Request/response models reuse the domain models from ``agent.models``
where practical -- ``Clause``, ``ComplianceResult`` and
``EvidencePassage`` are the single source of truth; this module's own
Pydantic models are thin HTTP views over them.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from opentelemetry import trace as trace_api
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

try:
    from opentelemetry.exporter.jaeger.thrift import JaegerSpanExporter
    _JAEGER_AVAILABLE = True
except ImportError:  # pragma: no cover - depends on installed exporter version
    _JAEGER_AVAILABLE = False

import dashboard as dashboard_module
from agent.deterministic_rules import evaluate_deterministic
from agent.models import (
    Clause,
    ComplianceResult,
    EvidencePassage,
    ReviewAudit,
    SupportingSource,
)
from agent.persistence import get_persistence_repository
from agent.persistence.base import (
    AnalysisNotFoundError,
    ConcurrencyError,
    ReviewNotFoundError,
    ReviewNotSupportedError,
    ReviewStateError,
)
from agent.persistence.models import (
    AnalysisSummary,
    ReviewDecisionRequest,
    ReviewDetail,
    ReviewItem,
    ReviewState,
)
from agent.regulation_changes import (
    SectionChange,
    check_section_changes,
    parse_iso_date,
    split_section,
)
from agent.reporting import ReportRecord, build_report
from agent.security import (
    check_clause_security,
    sanitize_cfr_text,
    sanitize_clause_text,
    validate_cfr_title,
)
from agent.supporting_sources import (
    attach_supporting_sources,
    build_query,
    supporting_sources_active,
)
from agent.verification_agent import verify_compliance
from cfr_compliance_mcp.clients.ecfr_client import create_ecfr_client
from cfr_compliance_mcp.logging_config import configure_logging
from cfr_compliance_mcp.parsing.xml_parser import parse_regulation_xml

# Honor LOG_LEVEL / LOG_FORMAT from Settings (shared with the MCP server).
configure_logging()

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: Any) -> AsyncIterator[None]:
    """Startup/shutdown hook.

    When the PostgreSQL backend is configured, fail fast at startup if
    the database is unreachable -- never silently fall back to files.
    """
    if getattr(PERSISTENCE_REPO, "backend", "file") == "postgres":
        try:
            PERSISTENCE_REPO.ping()
        except Exception:
            logger.exception(
                "PostgreSQL persistence backend is configured but unreachable; "
                "refusing to start rather than silently falling back to files"
            )
            raise
    yield


app = FastAPI(
    title="cfr-compliance-mcp API",
    description=(
        "Production-oriented AI compliance engineering platform - "
        "evidence-grounded, auditable CFR compliance checking with an "
        "authoritative retrieval pipeline, an optional advisory "
        "deterministic Compliance Memory, queryable analysis history, "
        "and an explicit human review workflow"
    ),
    version="0.2.0",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    lifespan=lifespan,
)

# CORS middleware - restrict origins in production via CORS_ORIGINS.
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("CORS_ORIGINS", "*").split(","),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Whether the LLM agent is available for the LLM-fallback step. The
# agent itself reads LLM_API_KEY/OPENAI_API_KEY; this flag only controls
# whether the API attempts an LLM call when deterministic rules are
# inconclusive. LLM recommendation is never treated as authorization --
# see the human-review boundary documented on each endpoint.
LLM_AVAILABLE = os.getenv("LLM_API_KEY") is not None or os.getenv("OPENAI_API_KEY") is not None

# When set, /evaluate-bulk persists an auditable report to this directory
# (typically the repository's reports/). Opt-in: unset means no
# persistence. Persistence failures never fail the request.
REPORTS_DIR = os.getenv("CFR_REPORTS_DIR")

# The configured persistence backend (CFR_PERSISTENCE_BACKEND, default
# "file"). Constructed once at startup so an unsupported/not-implemented
# backend fails clearly instead of silently falling back.
PERSISTENCE_REPO = get_persistence_repository()

# Mount the thin, server-rendered human-review dashboard over the same
# repository/backend. It is read-mostly and never changes the authority
# model.
dashboard_module.set_repository(PERSISTENCE_REPO, REPORTS_DIR)
app.include_router(dashboard_module.router)

# Dashboard static assets (CSS).
app.mount(
    "/static",
    StaticFiles(directory=str(Path(__file__).resolve().parent / "static")),
    name="static",
)

# ---------------------------------------------------------------------------
# OpenTelemetry tracing setup
# ---------------------------------------------------------------------------
# Best-effort: if the Jaeger exporter is unavailable or misconfigured,
# the app must still serve requests. No secrets, API keys or full
# contract text are ever attached to spans.
trace_provider = TracerProvider(
    resource=Resource.create({"service.name": "cfr-compliance-mcp"})
)
trace_api.set_tracer_provider(trace_provider)

if _JAEGER_AVAILABLE:
    try:
        jaeger_exporter = JaegerSpanExporter(
            agent_host_name=os.getenv("JAEGER_AGENT_HOST", "localhost"),
            agent_port=int(os.getenv("JAEGER_AGENT_PORT", "6831")),
        )
        trace_provider.add_span_processor(BatchSpanProcessor(jaeger_exporter))
    except Exception:  # pragma: no cover - exporter env/version issues
        logger.warning("Jaeger exporter unavailable; traces will not be exported", exc_info=True)

FastAPIInstrumentor().instrument_app(app)


# ---------------------------------------------------------------------------
# Structured, safe error handling
# ---------------------------------------------------------------------------
# Error responses never expose stack traces, exception strings, secrets or
# contract content. Field-level validation context is returned in a
# structured form; internal details are only logged server-side.


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Any, exc: RequestValidationError
) -> JSONResponse:
    errors = [
        {
            "loc": [str(p) for p in (e.get("loc") or [])],
            "msg": e.get("msg", ""),
            "type": e.get("type", ""),
        }
        for e in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content=APIError(
            error="validation_error",
            message="Request validation failed",
            details=errors,
        ).model_dump(),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Any, exc: Exception) -> JSONResponse:
    logger.error(
        "Unhandled error on %s %s", request.method, request.url.path, exc_info=exc
    )
    return JSONResponse(
        status_code=500,
        content=APIError(
            error="internal_error",
            message="An unexpected internal error occurred",
        ).model_dump(),
    )


@app.exception_handler(AnalysisNotFoundError)
async def analysis_not_found_handler(request: Any, exc: AnalysisNotFoundError) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content=APIError(
            error="analysis_not_found",
            message="Analysis or clause not found",
        ).model_dump(),
    )


@app.exception_handler(ReviewNotFoundError)
async def review_not_found_handler(request: Any, exc: ReviewNotFoundError) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content=APIError(
            error="review_not_found",
            message="No review record for this clause",
        ).model_dump(),
    )


@app.exception_handler(ReviewStateError)
async def review_state_error_handler(request: Any, exc: ReviewStateError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content=APIError(
            error="invalid_transition",
            message="Invalid review transition for the current state",
        ).model_dump(),
    )


@app.exception_handler(ConcurrencyError)
async def concurrency_error_handler(request: Any, exc: ConcurrencyError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content=APIError(
            error="concurrency_conflict",
            message="Review version conflict; refresh the current state and retry",
        ).model_dump(),
    )


@app.exception_handler(ReviewNotSupportedError)
async def review_not_supported_handler(
    request: Any, exc: ReviewNotSupportedError
) -> JSONResponse:
    return JSONResponse(
        status_code=501,
        content=APIError(
            error="review_not_supported",
            message="The review workflow requires the PostgreSQL persistence backend",
        ).model_dump(),
    )


# ---------------------------------------------------------------------------
# Pydantic request/response models
# ---------------------------------------------------------------------------


class ClauseInput(BaseModel):
    """Input contract clause for compliance evaluation.

    ``clause_title``/``clause_text`` are the authoritative contract
    clause fields. ``title``/``text`` are accepted as aliases for
    backward compatibility. ``cfr_title`` (1-50), ``cfr_citation`` and
    ``cfr_text`` optionally scope the evaluation to a specific
    regulation; when ``cfr_text`` is absent the evaluation cannot be
    evidence-grounded and resolves to "Needs Review".
    """

    model_config = ConfigDict(populate_by_name=True)

    clause_title: str = Field(
        ...,
        max_length=500,
        description="Heading/title of the contract clause.",
        validation_alias=AliasChoices("clause_title", "title"),
    )
    clause_text: str = Field(
        ...,
        max_length=500_000,
        description="Full text of the contract clause.",
        validation_alias=AliasChoices("clause_text", "text"),
    )
    cfr_title: int | None = Field(
        default=None, ge=1, le=50, description="Optional CFR title number (1-50)."
    )
    cfr_citation: str | None = Field(
        default=None,
        max_length=200,
        description="Optional CFR citation, e.g. '40 CFR 257.3'.",
    )
    cfr_text: str | None = Field(
        default=None,
        max_length=2_000_000,
        description=(
            "Optional CFR regulation text. If omitted and cfr_title + cfr_section are "
            "given, the API fetches the section from eCFR."
        ),
    )
    cfr_section: str | None = Field(
        default=None,
        max_length=40,
        description="Optional CFR section, e.g. '164.404'. Used to fetch the text from eCFR.",
    )
    cfr_date: str | None = Field(
        default=None,
        description=(
            "As-of date (YYYY-MM-DD) of the regulation text. With cfr_text: the date the "
            "caller's text is from (otherwise the verdict is unpinned). Without cfr_text: "
            "the eCFR version to fetch (default: latest)."
        ),
    )

    @field_validator("cfr_date")
    @classmethod
    def _valid_date(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        d = parse_iso_date(v)
        if d is None:
            raise ValueError("cfr_date must be a real date in YYYY-MM-DD form")
        if d > datetime.now(UTC).date():
            raise ValueError("cfr_date must not be in the future")
        return v

    @field_validator("cfr_section")
    @classmethod
    def _valid_section(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        return split_section(v)[1]

    @field_validator("clause_text")
    @classmethod
    def _text_not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("clause_text must not be empty")
        return v

    @field_validator("clause_title")
    @classmethod
    def _title_not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("clause_title must not be empty")
        return v


class EvidencePassageOut(BaseModel):
    """Output model for an evidence passage (a view over EvidencePassage)."""

    title: int
    citation: str
    text_span: str
    part: str | None = None
    section: str | None = None
    date: str | None = None


class ReviewAuditOut(BaseModel):
    """Output view over the domain ReviewAudit (safe, non-sensitive)."""

    final_status: str = ""
    proposed_status: str = ""
    proposed_confidence: float = 0.0
    review_reason: str = ""
    verifier_recommendation: str = ""
    verifier_notes: str = ""
    deterministic_status: str = ""
    evidence_citations: list[str] = Field(default_factory=list)
    reviewed_at: str = ""


class ComplianceResponse(BaseModel):
    """API response for a single clause compliance evaluation."""

    clause_title: str
    clause_id: str
    status: str = Field(..., description="Compliant / Non-Compliant / Needs Review")
    confidence: float = Field(ge=0.0, le=1.0, description="Confidence score 0-1")
    reason: str
    evidence: list[EvidencePassageOut] = Field(
        default_factory=list,
        description="CFR passages that influenced the decision, with citations.",
    )
    verified: bool = Field(
        default=False,
        description="Whether the result passed verification.",
    )
    verification_notes: str = Field(
        default="",
        description="Verification agent notes or conflict summary.",
    )
    verification_status: str = Field(
        default="not_verified",
        description="verified / needs_review / not_verified.",
    )
    memory_participated: bool = Field(
        default=False,
        description=(
            "True when historical Compliance Memory influenced this "
            "evaluation (exact-match reuse or supplied historical "
            "context). Memory is advisory context only, never a source "
            "of regulatory truth."
        ),
    )
    supporting_sources: list[SupportingSource] = Field(
        default_factory=list,
        description=(
            "Optional statutes and cases shown beside the verdict. Empty "
            "unless SUPPORTING_SOURCES_ENABLED is on and a key is set. "
            "Advisory only: they never change the status."
        ),
    )
    review_audit: ReviewAuditOut | None = Field(
        default=None,
        description="Audit trail explaining the decision, incl. why review is required.",
    )
    cfr_as_of: str | None = Field(
        default=None,
        description=(
            "As-of date of the CFR text this verdict was judged against. Null when the "
            "caller supplied text without a date (the verdict is then unpinned)."
        ),
    )
    cfr_source: str = Field(
        default="none",
        description="ecfr (fetched by the API) / caller_supplied / none (no regulation text).",
    )
    cfr_pinned: bool = Field(
        default=False,
        description="True when the verdict records which dated CFR text it used.",
    )


class BulkClauseInput(BaseModel):
    """Input for bulk compliance evaluation."""

    clauses: list[ClauseInput] = Field(
        default_factory=list,
        max_length=200,
        description="List of contract clauses to evaluate (max 200).",
    )


class APIError(BaseModel):
    """Minimal, structured, safe error representation.

    Never carries stack traces, exception strings, secrets or raw
    contract content. ``details`` is optional structured context
    (e.g. field-level validation errors).
    """

    error: str = Field(..., description="Machine-readable error code.")
    message: str = Field(..., description="Human-readable error summary.")
    details: list[dict[str, Any]] | None = Field(
        default=None, description="Optional structured error context."
    )


class BulkComplianceResponse(BaseModel):
    """API response for bulk compliance evaluation."""

    total_clauses: int
    compliant: int
    non_compliant: int
    needs_review: int
    results: list[ComplianceResponse]


class AnalysisListResponse(BaseModel):
    """Paginated analysis-history listing."""

    items: list[AnalysisSummary]
    total: int
    limit: int
    offset: int


class ReviewListResponse(BaseModel):
    """Paginated review-queue listing."""

    items: list[ReviewItem]
    total: int
    limit: int
    offset: int


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


def _clause_from_input(clause_input: ClauseInput) -> Clause:
    """Build the internal Clause dataclass from a ClauseInput.

    The CFR title hint is derived from ``cfr_title``, falling back to
    ``clause_title`` when that is a plain number (the legacy API shape
    that used ``title`` as the CFR title).
    """
    title = validate_cfr_title(clause_input.cfr_title)
    if title is None and clause_input.clause_title.strip().isdigit():
        title = validate_cfr_title(clause_input.clause_title)
    return Clause(title=clause_input.clause_title, text=clause_input.clause_text)


def _evidence_to_out(ev: EvidencePassage | dict[str, Any]) -> EvidencePassageOut:
    """Convert an EvidencePassage (or dict) to the output model."""
    if isinstance(ev, EvidencePassage):
        return EvidencePassageOut(
            title=ev.title,
            citation=ev.citation,
            text_span=ev.text_span,
            part=ev.part,
            section=ev.section,
            date=ev.date,
        )
    return EvidencePassageOut(
        title=int(ev.get("title", 0)),
        citation=str(ev.get("citation", "")),
        text_span=str(ev.get("text_span", "")),
        part=ev.get("part"),
        section=ev.get("section"),
        date=ev.get("date"),
    )


def _security_scan(  # noqa: E501
    clause: Clause, *, title: int | None = None, cfr_text: str | None = None
) -> tuple[bool, str]:
    """Run the shared security gates on an untrusted clause.

    Uses `check_clause_security` -- the same gate-check function the CLI
    pipeline uses -- so the FastAPI path and the canonical evaluation
    path cannot drift. Returns (safe, details). A suspicious clause is
    rejected before any deterministic/LLM evaluation runs --
    defense-in-depth, fail-safe.
    """
    gate = check_clause_security(clause, title=title, cfr_text=cfr_text)
    if not gate["safe"]:
        return False, gate["reason"]

    sanitized = sanitize_clause_text(clause.text)
    if sanitized != clause.text:
        # Sanitization stripped/truncated content; continue with the
        # sanitized text but flag it in the audit trail.
        clause.text = sanitized

    return True, "Security checks passed"


def _api_needs_review(
    clause: Clause,
    reason: str,
    *,
    proposed: ComplianceResult | None = None,
    verification=None,
    deterministic_status: str = "",
) -> ComplianceResult:
    """Build a Needs Review result for the API path with the full audit trail."""
    citations = [ev.citation for ev in (proposed.evidence if proposed else []) if ev.citation]

    audit = ReviewAudit(
        final_status="Needs Review",
        proposed_status=proposed.status if proposed else "",
        proposed_confidence=proposed.confidence if proposed else 0.0,
        review_reason=reason,
        verifier_recommendation=(
            verification.recommendation if verification is not None else "not_run"
        ),
        verifier_notes=verification.notes if verification is not None else "",
        deterministic_status=deterministic_status,
        evidence_citations=citations,
        reviewed_at=datetime.now(UTC).isoformat(),
    )
    return ComplianceResult(
        clause_title=clause.title,
        clause_id=clause.clause_id,
        status="Needs Review",
        confidence=0.0,
        reason=reason,
        evidence=proposed.evidence if proposed else [],
        verification_status="needs_review",
        review_reason=reason,
        review_audit=audit,
    )


def _api_enrich_evidence(
    evidence: list[EvidencePassage],
    *,
    cfr_citation: str,
    retrieved_at: str,
    as_of: str = "",
    retrieval_method: str = "caller_supplied",
    cfr_section: str | None = None,
) -> list[EvidencePassage]:
    """Attach honest provenance to API-path evidence.

    ``as_of`` is the date of the regulation text: the eCFR version the API
    fetched, or the date the caller stated for text they supplied. When the
    caller gave no date it stays empty -- the system never fabricates it.
    Only empty provenance fields are filled (idempotent).
    """
    part = split_section(cfr_section)[0] if cfr_section else None
    enriched: list[EvidencePassage] = []
    for ev in evidence or []:
        enriched.append(
            ev.model_copy(
                update={
                    "source": ev.source or "eCFR",
                    "retrieved_at": ev.retrieved_at or retrieved_at,
                    "retrieval_method": ev.retrieval_method or retrieval_method,
                    "date": ev.date or as_of,
                    "section": ev.section or cfr_section,
                    "part": ev.part or part,
                }
            )
        )
    return enriched


def _evaluate_clause(
    clause: Clause,
    *,
    cfr_text: str,
    cfr_citation: str,
    cfr_title: int | None,
    memory=None,
    as_of: str = "",
    retrieval_method: str = "caller_supplied",
    cfr_section: str | None = None,
) -> ComplianceResult:
    """Evaluate one clause through the full pipeline.

    Order:
      1. Deterministic rules. By default they are advisory: they record
         signals and return Needs Review, so the LLM always evaluates.
         Only CFR_DETERMINISTIC_MODE=decisive lets a rule verdict stand
         (the labeled eval showed that is wrong on 19 of 35 cases).
      2. Compliance Memory lookup (optional, fail-open): near-duplicate
         historical records are supplied to the LLM as labeled
         HISTORICAL_CONTEXT (DATA) only -- never a verdict reuse. The
         API path has no effective-version metadata, so exact-match
         reuse is conservatively disabled here.
      3. LLM compliance agent evaluation (when the caller supplied
         regulation text and an LLM is configured).
      4. Verification agent cross-check of the LLM decision.
      5. Conflict/uncertainty routes to "Needs Review" (human review).

    Memory indexing (Option A): verified CFR-only results are indexed
    non-blocking; memory-assisted results never are.

    Raises:
        ValueError: if called with no regulation text (caller should
            return a Needs Review result instead of calling this).
    """
    if not cfr_text.strip():
        return _api_needs_review(
            clause,
            (
                "No CFR regulation text was supplied, so no evidence-grounded "
                "verdict is possible. Provide cfr_text or run the full "
                "retrieval pipeline."
            ),
        )

    cfr_text = sanitize_cfr_text(cfr_text)
    retrieved_at = datetime.now(UTC).isoformat()
    title = cfr_title or 0

    # --- Step 1b: Compliance Memory lookup (optional, fail-open) ---
    lookup = None
    historical_context: str | None = None
    memory_assisted = False
    if memory is not None:
        from agent.memory import format_historical_context

        lookup = memory.retrieve(
            clause,
            citation=cfr_citation,
            title=title,
            effective_version="",
            date=as_of,
        )
        memory_assisted = bool(lookup is not None and lookup.participated)
        if lookup is not None and lookup.near:
            historical_context = format_historical_context(
                lookup, clause_title=clause.title, citation=cfr_citation
            )

    # --- Step 1: Deterministic rules (LLM-free) ---
    det_result = evaluate_deterministic(
        clause=clause,
        cfr_text=cfr_text,
        title=title,
    )
    if det_result.status != "Needs Review":
        evidence = _api_enrich_evidence(
            det_result.evidence, cfr_citation=cfr_citation, retrieved_at=retrieved_at,
            as_of=as_of, retrieval_method=retrieval_method, cfr_section=cfr_section,
        )
        result = det_result.model_copy(
            update={
                "verification_status": "verified",
                "evidence": evidence,
                "review_audit": ReviewAudit(
                    final_status=det_result.status,
                    proposed_status=det_result.status,
                    proposed_confidence=det_result.confidence,
                    verifier_recommendation="not_run",
                    deterministic_status=det_result.status,
                    evidence_citations=[
                        ev.citation for ev in evidence if ev.citation
                    ],
                    reviewed_at=retrieved_at,
                ),
            }
        )
        _index_verified_api(
            result,
            memory=memory,
            clause=clause,
            cfr_citation=cfr_citation,
            title=title,
            retrieved_at=retrieved_at,
            memory_assisted=False,
        )
        return result

    # --- Step 2: LLM fallback (if available) ---
    if not LLM_AVAILABLE:
        return _api_needs_review(
            clause,
            (
                "No LLM is configured (set LLM_API_KEY or OPENAI_API_KEY), "
                "and deterministic rules are advisory only, so no verdict "
                "can be issued. Human review required."
            ),
            deterministic_status=det_result.status,
        )

    from agent.compliance_agent import evaluate_compliance

    llm_kwargs = {
        "clause_title": clause.title,
        "clause_text": clause.text,
        "cfr_citation": cfr_citation,
        "cfr_text": cfr_text,
    }
    if historical_context:
        llm_kwargs["historical_context"] = historical_context
    llm_result = evaluate_compliance(**llm_kwargs)

    # --- Step 3: Verification cross-check ---
    verification = verify_compliance(
        result=llm_result,
        clause=clause,
        cfr_text=cfr_text,
        title=title,
        version_payload=None,
    )

    if verification.recommendation in ("reject", "review"):
        return _api_needs_review(
            clause,
            f"{llm_result.reason} | Verification: {verification.notes}",
            proposed=llm_result,
            verification=verification,
            deterministic_status=det_result.status,
        )

    evidence = _api_enrich_evidence(
        llm_result.evidence, cfr_citation=cfr_citation, retrieved_at=retrieved_at,
        as_of=as_of, retrieval_method=retrieval_method, cfr_section=cfr_section,
    )
    result = llm_result.model_copy(
        update={
            "verification_status": "verified",
            "review_reason": "",
            "evidence": evidence,
            "memory_participated": memory_assisted,
            "review_audit": ReviewAudit(
                final_status=llm_result.status,
                proposed_status=llm_result.status,
                proposed_confidence=llm_result.confidence,
                verifier_recommendation=verification.recommendation,
                verifier_notes=verification.notes,
                deterministic_status=det_result.status,
                evidence_citations=[
                    ev.citation for ev in evidence if ev.citation
                ],
                reviewed_at=retrieved_at,
            ),
        }
    )
    _index_verified_api(
        result,
        memory=memory,
        clause=clause,
        cfr_citation=cfr_citation,
        title=title,
        retrieved_at=retrieved_at,
        memory_assisted=memory_assisted,
    )
    return result


def _index_verified_api(
    result: ComplianceResult,
    *,
    memory,
    clause: Clause,
    cfr_citation: str,
    title: int,
    retrieved_at: str,
    memory_assisted: bool,
) -> None:
    """Non-blocking, fail-open index for the API evaluation path."""
    if memory is None or memory_assisted:
        return
    memory.index(
        result,
        clause=clause,
        citation=cfr_citation,
        title=title,
        effective_version="",
        date="",
        version_specific=False,
        source="eCFR",
        retrieval_method="caller_supplied",
        retrieved_at=retrieved_at,
        memory_assisted=False,
    )


def _response_from_result(
    result: ComplianceResult,
    *,
    verified: bool,
    verification_notes: str,
    cfr: _CfrText | None = None,
) -> ComplianceResponse:
    audit_out: ReviewAuditOut | None = None
    if result.review_audit is not None:
        audit = result.review_audit
        audit_out = ReviewAuditOut(
            final_status=audit.final_status,
            proposed_status=audit.proposed_status,
            proposed_confidence=audit.proposed_confidence,
            review_reason=audit.review_reason,
            verifier_recommendation=audit.verifier_recommendation,
            verifier_notes=audit.verifier_notes,
            deterministic_status=audit.deterministic_status,
            evidence_citations=audit.evidence_citations,
            reviewed_at=audit.reviewed_at,
        )
    return ComplianceResponse(
        clause_title=result.clause_title,
        clause_id=result.clause_id,
        status=result.status,
        confidence=result.confidence,
        reason=result.reason,
        evidence=[_evidence_to_out(ev) for ev in result.evidence],
        verified=verified,
        verification_notes=verification_notes or (audit_out.verifier_notes if audit_out else ""),
        verification_status=result.verification_status,
        memory_participated=result.memory_participated,
        supporting_sources=list(result.supporting_sources),
        review_audit=audit_out,
        cfr_as_of=(cfr.as_of or None) if cfr else None,
        cfr_source=cfr.source if cfr else "none",
        cfr_pinned=bool(cfr and cfr.as_of),
    )


class _CfrText(BaseModel):
    """The regulation text a clause is judged against, and where it came from."""

    text: str = ""
    as_of: str = ""
    source: str = "none"  # ecfr / caller_supplied / none
    error: str = ""


def _ecfr_client_pair():
    """(HttpClient, EcfrClient); a seam so tests can use a mocked transport."""
    return create_ecfr_client()


async def _fetch_section(cfr_title: int, cfr_section: str, cfr_date: str | None) -> _CfrText:
    """Fetch one section from eCFR as of ``cfr_date`` (default: latest) and
    record the date actually used."""
    part, section = split_section(cfr_section)
    http, ecfr = _ecfr_client_pair()
    await http.start()
    try:
        as_of = await ecfr.resolve_date(cfr_title, cfr_date)
        raw = await ecfr.retrieve_section(cfr_title, part, section, date=as_of)
        parsed = parse_regulation_xml(raw, title=cfr_title, date=as_of, part=part, section=section)
    finally:
        await http.aclose()
    if not parsed.text.strip():
        return _CfrText(error=f"eCFR returned no text for {cfr_title} CFR {section} as of {as_of}")
    return _CfrText(text=parsed.text, as_of=as_of, source="ecfr")


async def _resolve_cfr_text(clause_input: ClauseInput, cfr_title: int | None) -> _CfrText:
    """Caller text (dated if the caller says so), else eCFR, else nothing."""
    if clause_input.cfr_text and clause_input.cfr_text.strip():
        return _CfrText(
            text=clause_input.cfr_text,
            as_of=clause_input.cfr_date or "",
            source="caller_supplied",
        )
    if cfr_title and clause_input.cfr_section:
        try:
            return await _fetch_section(cfr_title, clause_input.cfr_section, clause_input.cfr_date)
        except Exception:
            logger.exception(
                "eCFR retrieval failed for %s CFR %s", cfr_title, clause_input.cfr_section
            )
            return _CfrText(
                error=(
                    f"Could not retrieve {cfr_title} CFR {clause_input.cfr_section} from eCFR, "
                    "so no evidence-grounded verdict is possible. Human review required."
                )
            )
    return _CfrText()


def _citation_for(clause_input: ClauseInput, cfr_title: int | None) -> str:
    if clause_input.cfr_citation:
        return clause_input.cfr_citation
    if cfr_title and clause_input.cfr_section:
        return f"{cfr_title} CFR {clause_input.cfr_section}"
    return f"{cfr_title or 0} CFR"


async def _with_supporting_sources(
    result: ComplianceResult,
    clause: Clause,
    clause_input: ClauseInput,
    cfr_title: int | None,
) -> ComplianceResult:
    """Attach optional supporting sources; the verdict itself is untouched."""
    if not supporting_sources_active():
        return result
    return await attach_supporting_sources(
        result, build_query(clause.title, _citation_for(clause_input, cfr_title))
    )


def _evaluate_input(
    clause: Clause, clause_input: ClauseInput, cfr_title: int | None, cfr: _CfrText, memory
) -> ComplianceResult:
    if cfr.error:
        return _api_needs_review(clause, cfr.error)
    return _evaluate_clause(
        clause,
        cfr_text=cfr.text,
        cfr_citation=_citation_for(clause_input, cfr_title),
        cfr_title=cfr_title,
        memory=memory,
        as_of=cfr.as_of,
        retrieval_method="ecfr_versioner" if cfr.source == "ecfr" else "caller_supplied",
        cfr_section=clause_input.cfr_section,
    )


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------


@app.get("/health", include_in_schema=False)
async def health_check() -> dict[str, str]:
    """Liveness health check (process is up)."""
    return {
        "status": "healthy",
        "service": "cfr-compliance-mcp",
        "llm_available": str(LLM_AVAILABLE),
    }


@app.get("/health/ready", include_in_schema=False)
async def readiness_check() -> JSONResponse:
    """Readiness check reflecting whether the configured backend is usable.

    The file backend is always ready. When PostgreSQL is configured, the
    check verifies the database is reachable (no DSN or secret is ever
    included in the response).
    """
    backend = getattr(PERSISTENCE_REPO, "backend", "file")
    ready = True
    ping = getattr(PERSISTENCE_REPO, "ping", None)
    if backend == "postgres" and callable(ping):
        try:
            ping()
        except Exception:
            logger.warning("Readiness check failed: PostgreSQL backend unreachable")
            ready = False
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ready" if ready else "not_ready", "backend": backend},
    )


@app.post("/evaluate-clause", response_model=ComplianceResponse)
async def evaluate_single_clause(clause_input: ClauseInput) -> ComplianceResponse:
    """Evaluate a single contract clause against CFR regulations.

    Pipeline: security checks -> deterministic rules (LLM-free) -> LLM
    agent (fallback) -> verification agent -> human-review routing.

    Human-review boundary: an LLM or deterministic verdict is a
    recommendation, never authorization. Any verification conflict or
    insufficient evidence resolves to "Needs Review" (confidence 0.0),
    which callers must route to a human before acting on it.
    """
    clause = _clause_from_input(clause_input)

    cfr_title = validate_cfr_title(clause_input.cfr_title)
    if cfr_title is None and clause_input.clause_title.strip().isdigit():
        cfr_title = validate_cfr_title(clause_input.clause_title)

    safe, security_details = _security_scan(
        clause, title=cfr_title, cfr_text=clause_input.cfr_text
    )
    if not safe:
        raise HTTPException(
            status_code=400,
            detail=f"Clause rejected by security scan: {security_details}",
        )

    from agent.memory import get_compliance_memory

    memory = get_compliance_memory()

    cfr = await _resolve_cfr_text(clause_input, cfr_title)
    try:
        result = _evaluate_input(clause, clause_input, cfr_title, cfr, memory)
    except Exception:
        logger.exception("Failed to evaluate clause via API")
        result = _api_needs_review(
            clause,
            "Evaluation failed due to an internal error; manual review required.",
        )

    result = await _with_supporting_sources(result, clause, clause_input, cfr_title)

    return _response_from_result(
        result,
        verified=result.verification_status == "verified",
        verification_notes="",
        cfr=cfr,
    )


@app.post("/evaluate-bulk", response_model=BulkComplianceResponse)
async def evaluate_bulk_clauses(
    bulk_input: list[ClauseInput] | BulkClauseInput,
) -> BulkComplianceResponse:
    """Evaluate multiple contract clauses against CFR regulations.

    Accepts either a JSON array of clauses or an object of the form
    ``{"clauses": [...]}``. Same per-clause pipeline as
    /evaluate-clause. Returns a summary plus per-clause results with
    evidence and verification status.
    """
    clauses = bulk_input if isinstance(bulk_input, list) else bulk_input.clauses
    if not clauses:
        raise HTTPException(status_code=400, detail="At least one clause must be provided")

    results: list[ComplianceResponse] = []
    domain_results: list[ComplianceResult] = []

    from agent.memory import get_compliance_memory

    memory = get_compliance_memory()

    for clause_input in clauses:
        clause = _clause_from_input(clause_input)

        cfr_title = validate_cfr_title(clause_input.cfr_title)
        if cfr_title is None and clause_input.clause_title.strip().isdigit():
            cfr_title = validate_cfr_title(clause_input.clause_title)

        safe, security_details = _security_scan(
            clause, title=cfr_title, cfr_text=clause_input.cfr_text
        )
        if not safe:
            result = _api_needs_review(
                clause,
                f"Clause rejected by security scan: {security_details}",
            )
            domain_results.append(result)
            results.append(
                _response_from_result(
                    result,
                    verified=False,
                    verification_notes="Security scan failed",
                )
            )
            continue

        cfr = await _resolve_cfr_text(clause_input, cfr_title)
        try:
            result = _evaluate_input(clause, clause_input, cfr_title, cfr, memory)
        except Exception:
            logger.exception("Failed to evaluate clause %r in bulk", clause.title)
            result = _api_needs_review(
                clause,
                "Evaluation failed due to an internal error; manual review required.",
                deterministic_status="evaluation_error",
            )

        result = await _with_supporting_sources(result, clause, clause_input, cfr_title)
        domain_results.append(result)
        results.append(
            _response_from_result(
                result,
                verified=result.verification_status == "verified",
                verification_notes="",
                cfr=cfr,
            )
        )

    compliant = sum(1 for r in results if r.status == "Compliant")
    non_compliant = sum(1 for r in results if r.status == "Non-Compliant")
    needs_review = sum(1 for r in results if r.status == "Needs Review")

    response = BulkComplianceResponse(
        total_clauses=len(results),
        compliant=compliant,
        non_compliant=non_compliant,
        needs_review=needs_review,
        results=results,
    )

    if _persistence_enabled():
        try:
            _persist_bulk_report(clauses, domain_results)
        except Exception:
            logger.exception("Failed to persist bulk compliance report")

    return response


def _persistence_enabled() -> bool:
    """True when the configured backend should persist bulk analyses.

    The filesystem backend persists only when ``CFR_REPORTS_DIR`` is set
    (opt-in, unchanged). The PostgreSQL backend always persists so the
    history/review features are usable. Persistence failures are never
    allowed to fail a successful evaluation.
    """
    return PERSISTENCE_REPO.backend == "postgres" or bool(REPORTS_DIR)


def _persist_bulk_report(
    clauses: list[ClauseInput],
    domain_results: list[ComplianceResult],
) -> None:
    """Persist an auditable report for a bulk evaluation.

    Enabled via ``CFR_REPORTS_DIR``. The report preserves the full
    decision trail (statuses, evidence with retrieval + version
    metadata, review reasons and the complete review audit) -- never the
    full contract body or secrets (see ``agent.reporting``).

    Persistence goes through the `PersistenceRepository` boundary so the
    backend can evolve independently of the API. Non-blocking by design:
    a persistence failure is the caller's to log; the compliance result
    must never fail because persistence failed.
    """
    from agent.reporting import new_analysis_id

    clause_models = [Clause(title=i.clause_title, text=i.clause_text) for i in clauses]
    record = build_report(
        clause_models,
        domain_results,
        analysis_id=new_analysis_id(),
    )
    path = PERSISTENCE_REPO.save_report(record, reports_dir=REPORTS_DIR)
    logger.info("Persisted bulk compliance report to %s", path)


# ---------------------------------------------------------------------------
# Analysis history
# ---------------------------------------------------------------------------


@app.get("/analyses", response_model=AnalysisListResponse)
async def list_analyses(
    status: Annotated[
        str | None,
        Query(
            pattern="^(compliant|non_compliant|needs_review)$",
            description="Filter analyses that produced the given outcome.",
        ),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AnalysisListResponse:
    """List analysis history across runs (paginated)."""
    items = PERSISTENCE_REPO.list_analyses(
        status=status, limit=limit, offset=offset, reports_dir=REPORTS_DIR
    )
    total = PERSISTENCE_REPO.count_analyses(status=status, reports_dir=REPORTS_DIR)
    return AnalysisListResponse(items=items, total=total, limit=limit, offset=offset)


@app.get("/analyses/{analysis_id}", response_model=ReportRecord)
async def get_analysis(analysis_id: str) -> ReportRecord:
    """Return the full, immutable report for one analysis.

    Includes clause results, authoritative evidence + provenance,
    verification status, the existing review audit, and the
    ``memory_participated`` indicator. Never includes secrets, prompts,
    or full contract text.
    """
    try:
        return PERSISTENCE_REPO.get_analysis(analysis_id, reports_dir=REPORTS_DIR)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Analysis not found") from None


# ---------------------------------------------------------------------------
# Regulation changes since a verdict
# ---------------------------------------------------------------------------

_CITATION_SECTION = re.compile(r"(\d+)\s*C\.?F\.?R\.?\s*(?:§+\s*)?(\d+[A-Za-z]?\.\d+[A-Za-z0-9-]*)")


class ClauseChanges(BaseModel):
    clause_id: str
    clause_title: str
    status: str
    checks: list[SectionChange] = Field(default_factory=list)
    unpinned: list[str] = Field(
        default_factory=list,
        description="Evidence citations with no as-of date: cannot be checked.",
    )
    errors: list[str] = Field(default_factory=list)


class AnalysisChanges(BaseModel):
    analysis_id: str
    checked_at: str
    changed: int = Field(
        description="Clauses whose cited sections were amended since the verdict."
    )
    unchanged: int
    unknown: int = Field(
        description="Clauses that could not be checked (no date, no section, or eCFR error)."
    )
    clauses: list[ClauseChanges] = Field(default_factory=list)


def _evidence_target(ev: EvidencePassage) -> tuple[int, str] | None:
    """(title, 'part.section') for a piece of evidence, from its fields or citation."""
    title = ev.title or 0
    section = (ev.section or "").strip()
    if section:
        section = re.split(r"[\s(]", section.lstrip("§").strip(), maxsplit=1)[0]
    if not section or not title:
        m = _CITATION_SECTION.search(ev.citation or "")
        if m:
            title = title or int(m.group(1))
            section = section or m.group(2)
    if not title or not section:
        return None
    try:
        return title, split_section(section)[1]
    except ValueError:
        return None


async def _check_changes(ecfr, cfr_title: int, cfr_section: str, since: str) -> SectionChange:
    return await check_section_changes(
        ecfr, cfr_title=cfr_title, cfr_section=cfr_section, since=since
    )


@app.get("/regulation-changes", response_model=SectionChange)
async def regulation_changes(
    cfr_title: Annotated[int, Query(ge=1, le=50, description="CFR title, e.g. 45")],
    cfr_section: Annotated[str, Query(max_length=40, description="Section, e.g. 164.404")],
    since: Annotated[str, Query(description="As-of date the verdict used, YYYY-MM-DD")],
) -> SectionChange:
    """Has this CFR section been amended since ``since``? Uses the eCFR
    version history. A change means "re-check the verdict", not that it is wrong."""
    try:
        split_section(cfr_section)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    if parse_iso_date(since) is None:
        raise HTTPException(status_code=400, detail="since must be a real date, YYYY-MM-DD")
    http, ecfr = _ecfr_client_pair()
    await http.start()
    try:
        return await _check_changes(ecfr, cfr_title, cfr_section, since)
    except Exception:
        logger.exception("Version history lookup failed for %s CFR %s", cfr_title, cfr_section)
        raise HTTPException(status_code=502, detail="eCFR version history unavailable") from None
    finally:
        await http.aclose()


@app.get("/analyses/{analysis_id}/regulation-changes", response_model=AnalysisChanges)
async def analysis_regulation_changes(analysis_id: str) -> AnalysisChanges:
    """For every clause in a saved analysis: were the sections its evidence
    cites amended after the date the verdict used? Evidence without an
    as-of date is listed as unpinned (it cannot be checked)."""
    try:
        report = PERSISTENCE_REPO.get_analysis(analysis_id, reports_dir=REPORTS_DIR)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Analysis not found") from None

    cache: dict[tuple[int, str, str], SectionChange | str] = {}
    out: list[ClauseChanges] = []
    http, ecfr = _ecfr_client_pair()
    await http.start()
    try:
        for clause in report.clauses:
            row = ClauseChanges(
                clause_id=clause.clause_id, clause_title=clause.clause_title, status=clause.status
            )
            seen: set[tuple[int, str, str]] = set()
            for ev in clause.evidence:
                target = _evidence_target(ev)
                since = ev.date if parse_iso_date(ev.date) else ""
                if target is None or not since:
                    if ev.citation not in row.unpinned:
                        row.unpinned.append(ev.citation or "(no citation)")
                    continue
                key = (target[0], target[1], since)
                if key in seen:
                    continue
                seen.add(key)
                if key not in cache:
                    try:
                        cache[key] = await _check_changes(ecfr, target[0], target[1], since)
                    except Exception:
                        logger.exception("Version history lookup failed for %s", key)
                        cache[key] = (
                            f"{target[0]} CFR {target[1]}: eCFR version history unavailable"
                        )
                found = cache[key]
                if isinstance(found, str):
                    row.errors.append(found)
                else:
                    row.checks.append(found)
            out.append(row)
    finally:
        await http.aclose()

    def bucket(c: ClauseChanges) -> str:
        if any(ch.changed for ch in c.checks):
            return "changed"
        clean = c.checks and not c.unpinned and not c.errors
        if clean and all(ch.status == "unchanged" for ch in c.checks):
            return "unchanged"
        return "unknown"

    buckets = [bucket(c) for c in out]
    return AnalysisChanges(
        analysis_id=analysis_id,
        checked_at=datetime.now(UTC).isoformat(),
        changed=buckets.count("changed"),
        unchanged=buckets.count("unchanged"),
        unknown=buckets.count("unknown"),
        clauses=out,
    )


# ---------------------------------------------------------------------------
# Human review workflow
# ---------------------------------------------------------------------------


@app.get("/reviews", response_model=ReviewListResponse)
async def list_reviews(
    state: Annotated[
        ReviewState | None,
        Query(
            description="Filter by review state; defaults to the actionable needs_review queue."
        ),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ReviewListResponse:
    """List the human review queue (paginated). Defaults to actionable items."""
    state_val = (state.value if state else None) or "needs_review"
    items = PERSISTENCE_REPO.list_review_queue(state=state_val, limit=limit, offset=offset)
    total = PERSISTENCE_REPO.count_review_queue(state=state_val)
    return ReviewListResponse(items=items, total=total, limit=limit, offset=offset)


@app.get("/reviews/{analysis_id}/{clause_id}", response_model=ReviewDetail)
async def get_review(analysis_id: str, clause_id: str) -> ReviewDetail:
    """Return the full review view for a clause.

    Preserves the original automated result, authoritative evidence +
    provenance, verification state, the existing ReviewAudit, the current
    review state, transition history, and the memory-participation
    indicator.
    """
    return PERSISTENCE_REPO.get_review(analysis_id, clause_id)


@app.post("/reviews/{analysis_id}/{clause_id}/decide", response_model=ReviewDetail)
async def decide_review(
    analysis_id: str,
    clause_id: str,
    decision: ReviewDecisionRequest,
) -> ReviewDetail:
    """Apply a validated human review decision.

    A reviewer decision NEVER overwrites the original automated result:
    it only transitions the review record (with optimistic concurrency
    via ``expected_version``) and appends to the immutable event log.
    ``reviewer_identity`` is an UNAUTHENTICATED placeholder -- there is
    no authentication system in this milestone.

    Responses: 404 missing resource, 409 invalid transition or version
    conflict, 422 malformed request.
    """
    return PERSISTENCE_REPO.transition_review(
        analysis_id,
        clause_id,
        target_state=decision.target_state.value,
        reason=decision.reason,
        reviewer_identity=decision.reviewer_identity,
        expected_version=decision.expected_version,
    )