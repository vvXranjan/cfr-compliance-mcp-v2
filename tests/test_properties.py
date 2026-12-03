"""Property-based (randomized) tests for the core logic.

Hypothesis generates thousands of random inputs per run and shrinks any
failure to a minimal example. These tests pin down invariants that must
hold for *every* input, not just hand-picked ones.
"""

from __future__ import annotations

import string
import xml.etree.ElementTree as ET
from types import SimpleNamespace

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from agent.cfr_query_optimizer import optimize_clause
from agent.compliance_agent import _retry_wait_s
from agent.contract_parser import split_into_clauses
from agent.deterministic_rules import evaluate_deterministic
from agent.models import Clause
from agent.security import (
    detect_prompt_injection,
    sanitize_cfr_text,
    sanitize_clause_text,
    validate_cfr_title,
)
from agent.verification_agent import span_is_grounded
from cfr_compliance_mcp.parsing.xml_parser import parse_regulation_xml
from eval.run_eval import score

SETTINGS = settings(max_examples=400, deadline=None,
                    suppress_health_check=[HealthCheck.too_slow])

WORD = st.text(alphabet=string.ascii_lowercase, min_size=2, max_size=9)
WORDS = st.lists(WORD, min_size=8, max_size=60)


# ---------------------------------------------------------------- grounding

@SETTINGS
@given(WORDS, st.data())
def test_any_word_aligned_excerpt_is_grounded(words, data):
    source = " ".join(words)
    i = data.draw(st.integers(0, len(words) - 3))
    j = data.draw(st.integers(i + 3, len(words)))
    span = " ".join(words[i:j])
    # Case and whitespace differences must not matter.
    noisy = data.draw(st.sampled_from([span, span.upper(), span.replace(" ", "\n  ")]))
    assert span_is_grounded(noisy, source)


@SETTINGS
@given(WORDS, st.data())
def test_ellipsis_joined_excerpts_in_order_are_grounded(words, data):
    assume(len(words) >= 10)
    source = " ".join(words)
    a, b = words[0:3], words[-3:]
    assert span_is_grounded(" ".join(a) + " ... " + " ".join(b), source)


DASH_VARIANTS = st.sampled_from(list("\u2010\u2011\u2012\u2013\u2014\u2212\uff0d"))
QUOTE_VARIANTS = st.sampled_from(list("\u2018\u2019\u201c\u201d"))


@SETTINGS
@given(WORDS, DASH_VARIANTS, QUOTE_VARIANTS, st.data())
def test_typographic_variants_do_not_break_grounding(words, dash, quote, data):
    """The regulation says "toll-free"; a model that writes "toll\u2011free"
    (non-breaking hyphen) or curly quotes is still quoting it verbatim."""
    i = data.draw(st.integers(0, len(words) - 4))
    excerpt = words[i:i + 4]
    source_words = list(words)
    source_words[i + 1] = excerpt[1] + "-" + excerpt[2]
    straight = "'" if quote in "\u2018\u2019" else '"'
    source_words[i + 2] = straight + excerpt[2] + straight
    source = " ".join(source_words)
    span = " ".join([excerpt[0], excerpt[1] + dash + excerpt[2],
                     quote + excerpt[2] + quote, excerpt[3]])
    assert span_is_grounded(span, source)
    assert span_is_grounded(span.replace(dash, "\u00ad" + dash), source)  # soft hyphen


@SETTINGS
@given(WORDS, st.data())
def test_span_starting_mid_word_is_not_grounded(words, data):
    """A quote that cuts into a word ("less the …" from "unless the …")
    can change meaning, so it must not count as verbatim."""
    source = " ".join(words)
    i = data.draw(st.integers(0, len(words) - 3))
    first = words[i]
    cut = data.draw(st.integers(1, len(first) - 1))
    span = first[cut:] + " " + " ".join(words[i + 1:i + 3])
    # Only meaningful if the truncated form does not also occur whole.
    assume(f" {span} " not in f" {source} ")
    assert not span_is_grounded(span, source)


@SETTINGS
@given(WORDS, st.lists(WORD, min_size=3, max_size=8))
def test_words_not_in_source_are_never_grounded(words, fake):
    source = " ".join(words)
    assume(any(w not in source for w in fake))
    assert not span_is_grounded(" ".join(fake), source)


@SETTINGS
@given(st.text(max_size=300), st.text(max_size=300))
def test_grounding_never_raises(span, source):
    assert span_is_grounded(span, source) in (True, False)


# ------------------------------------------------------------------ security

@SETTINGS
@given(st.text(max_size=400))
def test_sanitize_clause_is_idempotent_and_clean(text):
    once = sanitize_clause_text(text)
    assert sanitize_clause_text(once) == once
    assert "\x00" not in once
    assert all(ord(c) >= 0x20 or c in "\n\t" for c in once)


@SETTINGS
@given(st.lists(WORD, min_size=2, max_size=20), st.sampled_from(["\n", "\t", "\r\n", "\n\n"]))
def test_sanitize_clause_keeps_word_boundaries(words, sep):
    """Line breaks in PDF text separate words; removing them glues words
    together ("shall\\nnotify" -> "shallnotify") and corrupts the clause."""
    out = sanitize_clause_text(sep.join(words))
    assert out.split() == words


@SETTINGS
@given(st.text(max_size=400))
def test_sanitize_cfr_is_idempotent(text):
    once = sanitize_cfr_text(text)
    assert sanitize_cfr_text(once) == once


@SETTINGS
@given(st.one_of(st.integers(-1000, 1000), st.text(max_size=6), st.none(), st.floats()))
def test_validate_title_range(value):
    out = validate_cfr_title(value)
    assert out is None or (isinstance(out, int) and 1 <= out <= 50)
    if isinstance(value, float) and not value.is_integer():
        assert out is None


@SETTINGS
@given(st.text(max_size=500))
def test_injection_detector_never_raises(text):
    r = detect_prompt_injection(text)
    assert r["suspicious"] == bool(r["patterns_matched"])


# ------------------------------------------------------------- retry timing

@SETTINGS
@given(st.one_of(st.none(), st.text(max_size=12),
                 st.floats(allow_nan=True, allow_infinity=True).map(str)),
       st.text(max_size=80), st.integers(0, 40))
def test_retry_wait_is_always_a_valid_sleep(hint, body, attempt):
    headers = {} if hint is None else {"retry-after": hint}
    w = _retry_wait_s(SimpleNamespace(headers=headers, text=body), attempt)
    assert 0.0 <= w <= 90.0  # time.sleep() raises on negatives


# ------------------------------------------------------------------- parser

INLINE = st.sampled_from(["I", "E", "B", "SU"])
TEXT = st.text(alphabet=string.ascii_letters + " ", min_size=1, max_size=20).filter(str.strip)


@st.composite
def paragraph(draw):
    """A <P> with random inline tags and tail text, plus the words it holds."""
    p = ET.Element("P")
    p.text = draw(TEXT)
    for _ in range(draw(st.integers(0, 4))):
        child = ET.SubElement(p, draw(INLINE))
        child.text = draw(TEXT)
        child.tail = draw(TEXT)
    return p


@SETTINGS
@given(st.lists(paragraph(), min_size=1, max_size=6))
def test_parser_keeps_every_word_including_inline_tails(paras):
    section = ET.Element("DIV8", {"N": "1.1", "TYPE": "SECTION"})
    ET.SubElement(section, "HEAD").text = "§ 1.1 Test."
    for p in paras:
        section.append(p)
    root = ET.Element("DIV5", {"N": "1", "TYPE": "PART"})
    root.append(section)
    xml = ET.tostring(root, encoding="unicode")
    parsed = parse_regulation_xml(xml, title=1, date="2026-01-01", part="1", section="1.1")
    expected = [w for p in paras for w in "".join(p.itertext()).split()]
    got = parsed.text.split()
    # Every word, in order (heading first).
    it = iter(got)
    assert all(any(w == g for g in it) for w in expected), (expected, got)


# ------------------------------------------------- rules, optimizer, splitter

CLAUSE_TEXT = st.text(alphabet=string.printable, max_size=400)


@SETTINGS
@given(CLAUSE_TEXT, CLAUSE_TEXT, st.integers(1, 50))
def test_deterministic_rules_never_raise(clause_text, cfr_text, title):
    res = evaluate_deterministic(Clause(title="T", text=clause_text), cfr_text, title)
    if res is not None:
        assert res.status in ("Compliant", "Non-Compliant", "Needs Review")
        assert 0.0 <= res.confidence <= 1.0


@SETTINGS
@given(CLAUSE_TEXT, CLAUSE_TEXT)
def test_optimizer_never_raises(title, text):
    out = optimize_clause(title, text, "base query")
    assert out["search_query"].strip()


@SETTINGS
@given(st.text(max_size=600))
def test_splitter_never_raises_and_keeps_order(text):
    clauses = split_into_clauses(text)
    pos = 0
    for c in clauses:
        idx = text.find(c.title, pos)
        assert idx >= 0
        pos = idx


# -------------------------------------------------------------------- score

LABELS = st.sampled_from(["Compliant", "Non-Compliant", "Needs Review"])


@st.composite
def row(draw):
    n_spans = draw(st.integers(0, 4))
    err = draw(st.booleans())
    return {"expected": draw(LABELS),
            "predicted": "Needs Review" if err else draw(LABELS),
            "error": err, "n_spans": n_spans,
            "n_ungrounded": draw(st.integers(0, n_spans)),
            "latency_s": draw(st.floats(0, 500))}


@SETTINGS
@given(st.lists(row(), max_size=60))
def test_score_invariants(rows):
    s = score(rows)
    n = len(rows)
    assert s["correct"] + s["wrong_decision"] <= n
    assert s["decided"] <= n - s["errors"]
    assert s["accepted_with_ungrounded_evidence"] <= s["decided"]
    assert s["ungrounded_spans"] <= s["evidence_spans"]
    assert 0 <= s["accuracy"] <= 1
    assert s["latency_p50_s"] <= s["latency_p95_s"] + 1e-9
    # Errors are never counted as correct.
    assert s["correct"] == sum(r["predicted"] == r["expected"] and not r["error"] for r in rows)
