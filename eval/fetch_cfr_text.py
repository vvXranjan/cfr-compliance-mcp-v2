"""Fill each draft case with the exact, current eCFR text of its section.

Reads eval/cases_draft.jsonl, fetches each distinct (title, part,
section) once from the official eCFR API using this project's own
client and parser, and writes eval/cases.jsonl with `cfr_text`,
`cfr_date` and `cfr_citation` added.

Labels are carried over untouched. If eval/cases.jsonl already exists,
any case you have already verified or excluded (see review_labels.py)
keeps your decision and notes -- only the regulation text is refreshed.

Usage (needs normal internet access to www.ecfr.gov):
    uv run python -m eval.fetch_cfr_text
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from cfr_compliance_mcp.clients.ecfr_client import create_ecfr_client
from cfr_compliance_mcp.parsing.xml_parser import parse_regulation_xml

HERE = Path(__file__).resolve().parent
DRAFT = HERE / "cases_draft.jsonl"
OUT = HERE / "cases.jsonl"


def load_jsonl(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            rows.append(json.loads(line))
    return rows


async def fetch_all(keys: set[tuple[int, str, str]]) -> dict[tuple[int, str, str], dict]:
    http, ecfr = create_ecfr_client()
    await http.start()
    out: dict[tuple[int, str, str], dict] = {}
    try:
        for title, part, section in sorted(keys):
            date = await ecfr.resolve_date(title, None)
            raw = await ecfr.retrieve_section(title, part, section, date=None)
            parsed = parse_regulation_xml(raw, title=title, date=date, part=part, section=section)
            out[(title, part, section)] = {
                "cfr_text": parsed.text,
                "cfr_date": date,
                "cfr_citation": f"{title} CFR {section}",
            }
            print(f"fetched {title} CFR {section} ({len(parsed.text):,} chars, as of {date})")
    finally:
        await http.aclose()
    return out


def main() -> int:
    drafts = load_jsonl(DRAFT)
    existing = {r["id"]: r for r in load_jsonl(OUT)} if OUT.exists() else {}
    keys = {(r["cfr_title"], r["cfr_part"], r["cfr_section"]) for r in drafts}
    texts = asyncio.run(fetch_all(keys))

    with OUT.open("w") as f:
        f.write("# Labels: set label_status to \"verified\" only after "
                "reading cfr_text yourself.\n")
        for row in drafts:
            prev = existing.get(row["id"])
            if prev and prev.get("label_status") in ("verified", "excluded"):
                for k in ("expected", "notes", "label_status", "clause_text", "clause_title"):
                    row[k] = prev[k]
            row.update(texts[(row["cfr_title"], row["cfr_part"], row["cfr_section"])])
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"wrote {len(drafts)} cases to {OUT.relative_to(HERE.parent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
