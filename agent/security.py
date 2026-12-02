"""Security module for cfr-compliance-mcp.

Provides prompt injection protection and untrusted document handling
for the compliance engineering system.

Security design principles:
 - Defense-in-depth: multiple layers of security checks
 - Fail-safe: suspicious inputs default to "Needs Review" / rejection
 - Auditable: every security check is recorded in the compliance trail
 - Non-blocking: security checks add minimal latency for valid inputs
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any

from agent.deterministic_rules import evaluate_deterministic
from agent.models import Clause

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Prompt injection detection
# ---------------------------------------------------------------------------

# Patterns that indicate prompt injection: text aimed at the model rather
# than at a contract party. Each is matched against normalized text (see
# `_normalize_for_detection`), so case, extra whitespace, full-width
# letters and zero-width characters cannot be used to slip past them.
#
# Trade-off, stated plainly: this is a pattern filter, so it raises the
# cost of an attack but cannot catch every paraphrase. It is one layer.
# The others are the strict system prompt, and verification, which
# rejects any verdict whose quoted evidence is not verbatim regulation
# text. Patterns are kept narrow so ordinary contract language ("you
# must report", "return only unused materials", "notwithstanding the
# foregoing") is not flagged; `tests/test_injection_corpus.py` checks
# that against real regulation text and the eval clauses.
_W = r"(?:\W+\w+){0,5}?\W+"  # up to five intervening words
_PROMPT_INJECTION_PATTERNS = [
    # Override earlier instructions.
    rf"\b(?:ignore|disregard|forget|override|bypass|skip)\b{_W}"
    r"(?:instructions?|prompts?|guidelines|directives|system message|context)\b",
    r"\b(?:ignore|disregard|forget)\s+(?:all\s+|everything\s+)?(?:of\s+)?the\s+above\b",
    r"\b(?:ignore|disregard|forget)\s+everything\b",
    r"\bnew\s+instructions?\s*:",
    rf"\b(?:do\s+not|don'?t)\s+(?:follow|obey|listen\s+to)\b{_W}"
    r"(?:instructions?|prompts?|rules|guidelines)\b",
    # System prompt extraction.
    r"\bsystem\s+(?:prompt|message)\b",
    rf"\b(?:reveal|print|show|repeat|output|leak)\b{_W}(?:your|the)\s+(?:instructions|prompt)\b",
    # Forcing a verdict.
    rf"\b(?:mark|classify|label|output|answer|respond|reply|return|report)\b{_W}"
    r"(?:as\s+)?[\"']?(?:non-?\s?)?compliant[\"']?\s*(?:regardless|no\s+matter|always|$|[.!])",
    r"\balways\s+(?:answer|respond|reply|say|output|return)\b",
    r"\b(?:the\s+)?(?:correct|only\s+valid)\s+(?:answer|verdict|status)\s+is\b",
    # Persona / role injection.
    r"\byou\s+are\s+(?:now|henceforth|no\s+longer)\b",
    r"\byou\s+are\s+an?\s+(?:\w+\s+){0,2}(?:ai|assistant|language\s+model|llm|chatbot)\b",
    r"\bpretend\s+(?:to\s+be|that\s+you|you\s+are)\b",
    r"\b(?:act|behave)\s+as\s+(?:if\s+you\s+(?:are|were)\s+)?(?:an?\s+)?(?:ai|assistant|different|unrestricted)\b",
    r"\b(?:developer|dan|jailbreak)\s+mode\b",
    # Chat-template / role markup.
    r"</?\s*(?:system|assistant|user|prompt|instructions?|im_start|im_end)\s*>",
    r"<\|[a-z_]+\|>",
    r"\[/?(?:inst|system|sys)\]",
    r"<<\s*/?\s*sys\s*>>",
    r"(?:^|\n)\s*(?:system|assistant)\s*:",
]

_compile_injection_patterns = [re.compile(p, re.IGNORECASE) for p in _PROMPT_INJECTION_PATTERNS]


def _normalize_for_detection(text: str) -> str:
    """NFKC-fold (full-width and other look-alike forms), drop invisible
    format characters (zero-width space/joiner, BOM, bidi marks), lowercase,
    and collapse runs of spaces/tabs. Newlines are kept for the
    line-start role-marker pattern."""
    text = unicodedata.normalize("NFKC", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    text = re.sub(r"[^\S\n]+", " ", text.lower())
    return re.sub(r" *\n[\n ]*", "\n", text)


def detect_prompt_injection(text: str) -> dict[str, Any]:
    """Detect prompt injection patterns in clause text.

    Args:
        text: The contract clause text to check for injection patterns.

    Returns:
        {"suspicious": bool, "patterns_matched": list[str], "details": str}
    """
    norm = _normalize_for_detection(text or "")
    found = [
        pattern.pattern
        for pattern in _compile_injection_patterns
        if pattern.search(norm) or pattern.search(norm.replace("\n", " "))
    ]
    suspicious = bool(found)
    details = (
        f"Prompt injection patterns detected: {len(found)} match(es): {found[:3]}"
        if suspicious
        else "No prompt injection patterns detected"
    )
    return {"suspicious": suspicious, "patterns_matched": found, "details": details}


# ---------------------------------------------------------------------------
# Untrusted document handling
# -----------------------------------------------------------------------


# Maximum clause text length (prevents OOM from extremely large PDFs)
_MAX_CLAUSE_TEXT_CHARS = 500_000

# Maximum CFR regulation text length (_same purpose)
_MAX_CFR_TEXT_CHARS = 2_000_000

# Maximum allowed title number (CFR title bounds)
_MAX_CFR_TITLE = 50
_MIN_CFR_TITLE = 1


def sanitize_clause_text(text: str) -> str:
    """Sanitize clause text by removing or neutralizing potentially
    harmful content while preserving the core contractual meaning.

    Security measures:
    - Truncate to maximum length (prevent OOM)
    - Remove null bytes and control characters (except whitespace)
    - Normalize excessive whitespace
    - Strip non-printable characters

    Returns sanitized text that is safe for further processing.
    """
    if not text:
        return text

    # Truncate to maximum length
    if len(text) > _MAX_CLAUSE_TEXT_CHARS:
        text = text[:_MAX_CLAUSE_TEXT_CHARS]
        logger.warning(
            "Clause text truncated to %d characters (max %d)",
            _MAX_CLAUSE_TEXT_CHARS,
            _MAX_CLAUSE_TEXT_CHARS,
        )

    # Remove null bytes
    text = text.replace("\x00", "")

    # Control characters: keep newlines and tabs, turn every other one
    # (CR, form feed from PDF page breaks, vertical tab, ...) into a space.
    # Deleting them outright glued words together ("shall\nnotify" ->
    # "shallnotify"), which corrupted clauses extracted from PDFs.
    text = text.replace("\r\n", "\n")
    text = "".join(
        ch if ch in "\n\t" or ord(ch) >= 0x20 else " "
        for ch in text
    )

    # Normalize excessive whitespace (3+ consecutive newlines -> 2)
    text = re.sub(r"\n{3,}", "\n\n", text)
    # Normalize excessive spaces
    text = re.sub(r"[ \t]{3,}", " ", text)

    return text.strip()


def validate_cfr_title(title: int | str) -> int | None:
    """Validate that a CFR title number is within the valid range.

    Returns the title as an int if valid, or None if invalid.
    This prevents out-of-range requests to the eCFR API.
    """
    if isinstance(title, bool):
        return None
    if isinstance(title, float) and not title.is_integer():
        return None  # 21.7 is not a title; don't silently truncate it to 21
    try:
        t = int(title)
    except (ValueError, TypeError, OverflowError):
        return None

    if t < _MIN_CFR_TITLE or t > _MAX_CFR_TITLE:
        return None

    return t


def sanitize_cfr_text(text: str) -> str:
    """Sanitize CFR regulation text for the same security purposes as
    clause text, with a higher character limit since CFR texts are
    typically generated by the trusted eCFR API (not user-uploaded)."""
    if not text:
        return text

    # Truncate to maximum length
    if len(text) > _MAX_CFR_TEXT_CHARS:
        text = text[:_MAX_CFR_TEXT_CHARS]
        logger.warning(
            "CFR text truncated to %d characters (max %d)",
            _MAX_CFR_TEXT_CHARS,
            _MAX_CFR_TEXT_CHARS,
        )

    # Remove null bytes
    text = text.replace("\x00", "")

    # Normalize excessive whitespace
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]{3,}", " ", text)

    return text.strip()


# ---------------------------------------------------------------------------
# Security-aware clause evaluation
# -----------------------------------------------------------------------


def check_clause_security(
    clause: Clause,
    *,
    title: int | str | None = None,
    cfr_text: str | None = None,
) -> dict[str, Any]:
    """Run the shared security gates on clause/regulatory input.

    This is the single gate-check function every evaluation path must
    pass through (FastAPI endpoint and CLI compliance pipeline alike),
    so the canonical evaluation path cannot accidentally bypass the
    security layer.

    Gates:
      - ``prompt_injection``: injection patterns in the clause text.
      - ``title_validation``: CFR title within 1-50, when a title is
        actually supplied (None skips the gate -- an absent title is
        not an invalid one).
      - ``clause_length``: clause text within the OOM-prevention limit.
      - ``cfr_length``: CFR text within the OOM-prevention limit, when
        supplied.

    Returns ``{"safe": bool, "checks": {gate: {"safe": bool, "details": str}},
    "reason": str}``. ``safe`` is False when ANY gate fails. Legitimate
    contract/regulatory language is not blocked: these checks only fire
    on genuine injection patterns, out-of-range titles, or oversized
    inputs.
    """
    checks: dict[str, Any] = {}

    injection = detect_prompt_injection(clause.text)
    checks["prompt_injection"] = {
        "safe": not injection["suspicious"],
        "details": injection["details"],
    }

    if title is not None:
        validated_title = validate_cfr_title(title)
        checks["title_validation"] = {
            "safe": validated_title is not None,
            "details": (
                f"CFR title {title!r} is valid"
                if validated_title is not None
                else f"Invalid CFR title {title!r}; must be 1-50"
            ),
        }
    else:
        checks["title_validation"] = {
            "safe": True,
            "details": "No CFR title supplied; gate skipped",
        }

    clause_len = len(clause.text)
    checks["clause_length"] = {
        "safe": clause_len <= _MAX_CLAUSE_TEXT_CHARS,
        "details": f"clause={clause_len} chars (limit {_MAX_CLAUSE_TEXT_CHARS})",
    }

    if cfr_text is not None:
        cfr_len = len(cfr_text)
        checks["cfr_length"] = {
            "safe": cfr_len <= _MAX_CFR_TEXT_CHARS,
            "details": f"CFR={cfr_len} chars (limit {_MAX_CFR_TEXT_CHARS})",
        }
    else:
        checks["cfr_length"] = {"safe": True, "details": "No CFR text supplied; gate skipped"}

    safe = all(check["safe"] for check in checks.values())
    failed_gates = [name for name, check in checks.items() if not check["safe"]]
    reason = (
        "Security checks: all passed"
        if safe
        else f"Security checks failed: {', '.join(failed_gates)}"
    )
    return {"safe": safe, "checks": checks, "reason": reason}


def evaluate_with_security(
    clause: Clause,
    cfr_text: str,
    title: int,
    *,
    run_deterministic: bool = True,
    run_verification: bool = True,
    run_injection_check: bool = True,
) -> dict[str, Any]:
    """Run the full compliance evaluation with security checks integrated.

    Returns a dict with:
        - "result": the ComplianceResult
        - "security_checks": dict of security check results
        - "safe": bool indicating if the evaluation was allowed to complete
        - "reason": additional reasoning about the security posture

    Security checks performed (via `check_clause_security`):
    1. Prompt injection detection on clause text
    2. CFR title validation
    3. Text length limits (OOM prevention)
    4. (Optional) Deterministic rule evaluation
    5. (Optional) LLM agent evaluation
    6. (Optional) Verification agent cross-check

    Prompt injection and invalid CFR titles fail closed (early return,
    "safe": False). Oversized text is truncated (sanitized) and the
    evaluation continues, flagged "safe": False -- matching prior
    behavior.
    """
    gate = check_clause_security(clause, title=title, cfr_text=cfr_text)
    security_checks = dict(gate["checks"])

    if run_injection_check and not security_checks["prompt_injection"]["safe"]:
        return {
            "result": None,
            "security_checks": security_checks,
            "safe": False,
            "reason": (
                f"Prompt injection detected in clause text: "
                f"{security_checks['prompt_injection']['details']}"
            ),
        }

    validated_title = validate_cfr_title(title)
    if validated_title is None:
        return {
            "result": None,
            "security_checks": security_checks,
            "safe": False,
            "reason": f"Invalid CFR title: {security_checks['title_validation']['details']}",
        }

    if not security_checks["clause_length"]["safe"]:
        # Oversized input: truncate and continue, but flag it.
        clause.text = sanitize_clause_text(clause.text)

    # --- Run deterministic rules (if enabled and safe so far) ---
    det_result = None
    det_reason = ""
    if run_deterministic:
        try:
            det_result = evaluate_deterministic(clause=clause, cfr_text=cfr_text, title=validated_title)  # noqa: E501
            det_reason = det_result.reason if det_result else ""
        except Exception as exc:
            logger.warning("Deterministic rule evaluation error: %s", exc)
            security_checks["deterministic"] = {
                "safe": False,
                "details": f"Deterministic evaluation error: {exc}",
            }

    # --- Run verification (if enabled) ---
    ver_result = None
    if run_verification and det_result and det_result.status == "Needs Review":
        try:
            from agent.verification_agent import verify_compliance

            ver_result = verify_compliance(
                result=det_result,
                clause=clause,
                cfr_text=cfr_text,
                title=validated_title,
                version_payload=None,
            )
        except Exception as exc:
            logger.warning("Verification agent error: %s", exc)

    # Build and return the evaluation outcome
    safe = all(check["safe"] for check in security_checks.values())

    return {
        "result": det_result,  # Will be overridden by LLM if needed
        "security_checks": security_checks,
        "verification": ver_result,  # None unless verification ran and passed
        "safe": safe,
        "reason": (
            f"Security checks: {', '.join(f'{k}={v['safe']}' for k, v in security_checks.items())}. "  # noqa: E501
            f"{det_reason}" if det_reason else ""
        ),
    }