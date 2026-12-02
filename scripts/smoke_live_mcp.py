"""Live smoke test: call all 8 MCP tools against the real eCFR API.

The offline suite simulates eCFR at the HTTP layer; this script checks the
real API still answers the way the tools expect (paths, JSON shapes, XML).
Needs network access to www.ecfr.gov. Exit code 0 only if every tool works.

    uv run python scripts/smoke_live_mcp.py
"""

from __future__ import annotations

import asyncio
import sys

from fastmcp import Client

from cfr_compliance_mcp.server import create_fastmcp

CALLS = [
    ("retrieve_section", {"title": 45, "part": "164", "section": "404"},
     lambda r: "60 calendar days" in r["text"]),
    ("retrieve_part", {"title": 29, "part": "1904"},
     lambda r: "1904.39" in r["text"]),
    ("get_title_structure", {"title": 16}, lambda r: bool(r)),
    ("get_version_history", {"title": 45, "part": "164", "section": "404"}, lambda r: bool(r)),
    ("list_agencies", {}, lambda r: len(r["agencies"]) > 50),
    ("search_regulations", {"query": "breach notification individuals", "per_page": 5},
     lambda r: bool(r["results"])),
    ("search_by_keyword", {"keywords": ["fatality", "eight hours"], "per_page": 5},
     lambda r: bool(r["results"])),
    # Title 2 is the smallest full title; retrieve_title on larger ones is slow.
    ("retrieve_title", {"title": 2}, lambda r: "200.334" in r["text"]),
]


async def main() -> int:
    failures = 0
    async with Client(create_fastmcp()) as client:
        for tool, args, check in CALLS:
            res = await client.call_tool(tool, args, raise_on_error=False)
            out = res.structured_content or {}
            try:
                ok = not out.get("error") and check(out)
            except (KeyError, TypeError):
                ok = False
            failures += not ok
            detail = "" if ok else f"  -> {str(out)[:200]}"
            print(f"{'OK  ' if ok else 'FAIL'} {tool}{detail}")
    print(f"\n{len(CALLS) - failures}/{len(CALLS)} tools passed against live eCFR")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
