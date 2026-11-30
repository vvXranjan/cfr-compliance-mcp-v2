"""Review and verify eval labels one case at a time in the terminal.

For each unverified case it shows the clause, the draft label and note,
and the regulation paragraphs that share the most words with the clause
(a reading aid only -- always check the full text when unsure).

Keys:
  Enter  accept the draft label        c  Compliant
  n      Non-Compliant                 r  Needs Review
  x      exclude case (unsure)         f  show full regulation text
  s      skip for now                  q  save and quit

Every decision is saved immediately to eval/cases.jsonl, so you can stop
and resume at any time.

Usage:
    uv run python -m eval.review_labels            # unverified cases
    uv run python -m eval.review_labels --all      # re-review everything
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import textwrap
from pathlib import Path

HERE = Path(__file__).resolve().parent
CASES = HERE / "cases.jsonl"
LABELS = {"c": "Compliant", "n": "Non-Compliant", "r": "Needs Review"}
_STOP = set(
    "a an and any are as at be by for from has have if in is it its of on or shall "
    "the this to was were will with must may not all each such that which".split()
)


def load(path: Path) -> tuple[list[str], list[dict]]:
    header, rows = [], []
    for line in path.read_text().splitlines():
        if line.startswith("#"):
            header.append(line)
        elif line.strip():
            rows.append(json.loads(line))
    return header, rows


def save(path: Path, header: list[str], rows: list[dict]) -> None:
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as f:
        for line in header:
            f.write(line + "\n")
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in _STOP}


def relevant_paragraphs(clause: str, cfr_text: str, k: int = 3) -> list[tuple[int, str]]:
    """Return up to k (line_no, paragraph) pairs ranked by word overlap."""
    cw = _words(clause)
    lines = [ln.strip() for ln in cfr_text.splitlines()]
    scored = [
        (len(cw & _words(ln)), i, ln)
        for i, ln in enumerate(lines, 1)
        if len(ln.split()) >= 6
    ]
    scored.sort(key=lambda t: (-t[0], t[1]))
    top = [(i, ln) for score, i, ln in scored[:k] if score > 0]
    return sorted(top)


def show(case: dict, n: int, total: int) -> None:
    w = min(100, shutil.get_terminal_size((100, 20)).columns)
    print("\n" + "=" * w)
    print(f"[{n}/{total}] {case['id']}  {case.get('cfr_citation', '')}  ({case.get('topic', '')})")
    print("-" * w)
    print(f"CLAUSE: {case['clause_title']}")
    print(textwrap.fill(case["clause_text"], w, initial_indent="  ", subsequent_indent="  "))
    print(f"\nDRAFT LABEL: {case['expected']}   ({case.get('label_status')})")
    if case.get("notes"):
        print(textwrap.fill("note: " + case["notes"], w, initial_indent="  ",
                            subsequent_indent="        "))
    print("\nMOST RELEVANT REGULATION LINES (reading aid -- press f for full text):")
    paras = relevant_paragraphs(case["clause_text"], case.get("cfr_text", ""))
    if not paras:
        print("  (no overlapping lines found -- read the full text)")
    for line_no, para in paras:
        body = para if len(para) <= 600 else para[:600] + " ..."
        print(textwrap.fill(f"L{line_no}: {body}", w, initial_indent="  ",
                            subsequent_indent="        "))


def review(path: Path, everything: bool) -> int:
    header, rows = load(path)
    queue = [r for r in rows if everything or r.get("label_status") not in ("verified", "excluded")]
    if not queue:
        print("Nothing to review: every case is verified or excluded.")
        return 0
    for n, case in enumerate(queue, 1):
        show(case, n, len(queue))
        while True:
            key = input("\n[Enter]=accept  c/n/r=set label  x=exclude  f=full  s=skip  q=quit > ")
            key = key.strip().lower()
            if key == "f":
                print("\n" + case.get("cfr_text", "(no text)"))
                continue
            if key == "q":
                save(path, header, rows)
                return 0
            if key == "s":
                break
            if key == "x":
                case["label_status"] = "excluded"
            elif key == "" or key in LABELS:
                new = LABELS.get(key, case["expected"])
                if new != case["expected"]:
                    case["notes"] = f"[changed from {case['expected']}] " + case.get("notes", "")
                case["expected"] = new
                case["label_status"] = "verified"
                extra = input("optional note (Enter to skip) > ").strip()
                if extra:
                    case["notes"] = (case.get("notes", "") + " | " + extra).strip(" |")
            else:
                print("unknown key")
                continue
            save(path, header, rows)
            break
    done = sum(r.get("label_status") == "verified" for r in rows)
    excl = sum(r.get("label_status") == "excluded" for r in rows)
    print(f"\nSaved. {done} verified, {excl} excluded, {len(rows) - done - excl} left.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify eval labels by hand.")
    ap.add_argument("--cases", type=Path, default=CASES)
    ap.add_argument("--all", action="store_true", help="re-review verified cases too")
    args = ap.parse_args(argv)
    return review(args.cases, args.all)


if __name__ == "__main__":
    sys.exit(main())
