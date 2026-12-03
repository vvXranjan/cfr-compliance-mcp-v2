"""Shared pytest setup.

CFR_STUB_LLM=1 replaces the HTTP call to the LLM with a fixed reply, so
the live-LLM test module (which otherwise skips without an API key) still
exercises agent construction, request building and reply parsing. CI sets
it; a local run with a real key leaves it unset and talks to the model.
"""

from __future__ import annotations

import json
import os

import pytest

STUB_ACTIVE = os.getenv("CFR_STUB_LLM") == "1"


@pytest.fixture(autouse=True)
def _stub_llm_http(request, monkeypatch):
    # Only the live-LLM module; other tests patch or test the HTTP layer
    # themselves (retry logic, reply fuzzing) and must see the real one.
    if not STUB_ACTIVE or request.node.path.name != "test_live_llm_integration.py":
        yield
        return
    from agent import compliance_agent

    def fake_post(url, headers, payload, timeout):
        assert url.endswith("/chat/completions")
        assert payload["messages"][0]["role"] == "system"
        body = {"status": "Needs Review", "confidence": 0.2,
                "reason": "stubbed LLM reply (CFR_STUB_LLM=1)", "evidence": []}
        return {"choices": [{"message": {"content": json.dumps(body)}}]}

    monkeypatch.setattr(compliance_agent, "_post_with_retries", fake_post)
    yield
