"""Has a regulation changed since a verdict was made?

Every verdict records the as-of date of the CFR text it was judged against
(``EvidencePassage.date``). A later amendment can make an old verdict look
wrong when it is read against today's text. This module answers one
question for a section: which amendments, if any, happened after that date,
using the eCFR versioner's version history.

It never re-judges a verdict. A change means "a person should re-check
this", not "the verdict is now wrong".
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Any

from pydantic import BaseModel, Field

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_iso_date(value: str | None) -> date | None:
    """A real calendar date in YYYY-MM-DD form, else None."""
    if not value or not _DATE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def split_section(section: str) -> tuple[str, str]:
    """'164.404' -> ('164', '164.404'). Raises ValueError if not part.section."""
    s = (section or "").strip().lstrip("§").strip()
    if not re.fullmatch(r"\d+[A-Za-z]?\.\d+[A-Za-z0-9-]*", s):
        raise ValueError(f"expected a section like '164.404', got {section!r}")
    return s.split(".", 1)[0], s


class Amendment(BaseModel):
    date: str
    substantive: bool | None = None
    removed: bool = False


class SectionChange(BaseModel):
    """Result of checking one section against the date a verdict used."""

    cfr_title: int
    cfr_section: str
    since: str = Field(description="The as-of date the verdict was judged against.")
    status: str = Field(description="changed / unchanged / unknown")
    changed: bool
    amendments: list[Amendment] = Field(
        default_factory=list, description="Amendments dated after `since`, oldest first."
    )
    latest_amendment: str | None = Field(
        default=None, description="Most recent amendment date eCFR lists for the section."
    )
    note: str = ""
    checked_at: str = ""


def _entry_date(entry: dict[str, Any]) -> str | None:
    for key in ("amendment_date", "date", "issue_date"):
        value = entry.get(key)
        if isinstance(value, str) and parse_iso_date(value):
            return value
    return None


def amendments_after(
    version_payload: dict[str, Any], *, section: str, since: str
) -> tuple[list[Amendment], str | None]:
    """Amendments to ``section`` dated strictly after ``since``, plus the
    latest amendment date for the section. Entries for other sections, or
    without a usable date, are ignored."""
    since_d = parse_iso_date(since)
    if since_d is None:
        raise ValueError(f"since must be YYYY-MM-DD, got {since!r}")
    entries = version_payload.get("content_versions") or version_payload.get("versions") or []
    by_date: dict[str, Amendment] = {}
    latest: str | None = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        ident = str(entry.get("identifier") or "").lstrip("§").strip()
        if ident and ident != section:
            continue
        d = _entry_date(entry)
        if d is None:
            continue
        if latest is None or d > latest:
            latest = d
        if date.fromisoformat(d) > since_d:
            prev = by_date.get(d)
            substantive = entry.get("substantive")
            by_date[d] = Amendment(
                date=d,
                substantive=(bool(substantive) if substantive is not None else None)
                if prev is None
                else (prev.substantive or bool(substantive)),
                removed=bool(entry.get("removed")) or (prev.removed if prev else False),
            )
    return [by_date[d] for d in sorted(by_date)], latest


async def check_section_changes(
    ecfr: Any, *, cfr_title: int, cfr_section: str, since: str
) -> SectionChange:
    """Ask eCFR for the section's version history and report amendments
    after ``since``. ``ecfr`` is an ``EcfrClient`` (or anything with the
    same ``get_version_history`` coroutine)."""
    part, section = split_section(cfr_section)
    if parse_iso_date(since) is None:
        raise ValueError(f"since must be YYYY-MM-DD, got {since!r}")
    payload = await ecfr.get_version_history(cfr_title, part=part, section=section)
    found, latest = amendments_after(payload or {}, section=section, since=since)
    if found:
        note = (
            f"{len(found)} amendment(s) after {since}; re-check verdicts made against "
            "the earlier text."
        )
    elif latest is None:
        note = "eCFR returned no dated versions for this section; change status unknown."
    else:
        note = f"No amendments after {since}."
    status = "changed" if found else ("unknown" if latest is None else "unchanged")
    return SectionChange(
        cfr_title=cfr_title,
        cfr_section=section,
        since=since,
        status=status,
        changed=bool(found),
        amendments=found,
        latest_amendment=latest,
        note=note,
        checked_at=datetime.now(UTC).isoformat(),
    )
