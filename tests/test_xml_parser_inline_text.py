"""Regression tests: text after inline tags must not be dropped.

eCFR paragraphs often start with an italic heading, e.g.
``<P>(a) <I>Basic requirement.</I> (1) Within eight (8) hours ...</P>``.
The parser used to read only each element's leading ``.text``, so the
requirement after ``</I>`` (ElementTree ``.tail``) vanished. The eval
caught it: 29 CFR 1904.39 came back without its 8-hour fatality rule.
"""

from __future__ import annotations

from cfr_compliance_mcp.parsing.xml_parser import parse_regulation_xml

SECTION_XML = """<?xml version="1.0"?>
<DIV8 N="1904.39" TYPE="SECTION">
  <HEAD>§ 1904.39 Reporting fatalities to OSHA.</HEAD>
  <P>(a) <I>Basic requirement.</I> (1) Within eight (8) hours after the death
     of any employee as a result of a work-related incident, you must report
     the fatality to OSHA.</P>
  <P>(2) Within twenty-four (24) hours <E T="03">after</E> the in-patient
     hospitalization of one or more employees, you must report it.</P>
  <P>(b) See footnote<SU>1</SU> for details; values in <B>bold</B> apply.</P>
</DIV8>
"""


def _text(**kw) -> str:
    return parse_regulation_xml(SECTION_XML, title=29, date="2026-11-25", **kw).text


def test_text_after_italic_heading_is_kept() -> None:
    text = _text(part="1904", section="1904.39")
    assert "(a) Basic requirement. (1) Within eight (8) hours after the death" in text
    assert "you must report the fatality to OSHA." in text


def test_text_after_emphasis_is_kept_in_order() -> None:
    text = _text(part="1904", section="1904.39")
    assert "(2) Within twenty-four (24) hours after the in-patient hospitalization" in text


def test_superscript_and_bold_stay_inline() -> None:
    text = _text(part="1904", section="1904.39")
    assert "(b) See footnote1 for details; values in bold apply." in text


def test_whole_document_path_keeps_tail_text_too() -> None:
    # No part/section -> the streaming whole-document extractor is used.
    text = _text()
    assert "(1) Within eight (8) hours after the death" in text
    assert "hours after the in-patient hospitalization" in text
