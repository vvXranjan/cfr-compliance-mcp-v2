"""Retry policy of the LLM HTTP call (no network: httpx is faked)."""

from __future__ import annotations

import httpx
import pytest

from agent import compliance_agent as ca


class _Resp:
    def __init__(self, status: int, text: str = "", payload: dict | None = None,
                 headers: dict | None = None) -> None:
        self.status_code, self.text, self._payload = status, text, payload or {}
        self.headers = headers or {}

    def json(self) -> dict:
        return self._payload


def _fake_client(responses: list, calls: list):
    class C:
        def __init__(self, *a, **k) -> None: ...
        def __enter__(self): return self
        def __exit__(self, *a) -> None: ...
        def post(self, *a, **k):
            calls.append(1)
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
    return C


SLEEPS: list[float] = []


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    SLEEPS.clear()
    monkeypatch.setattr(ca.time, "sleep", SLEEPS.append)
    monkeypatch.setenv("LLM_MAX_RETRIES", "3")


def test_retries_overload_then_succeeds(monkeypatch) -> None:
    calls: list = []
    resps = [_Resp(503, "busy"), httpx.ReadTimeout("t"), _Resp(200, payload={"ok": 1})]
    monkeypatch.setattr(ca.httpx, "Client", _fake_client(resps, calls))
    assert ca._post_with_retries("u", {}, {}, 1.0) == {"ok": 1}
    assert len(calls) == 3


def test_quota_exhausted_fails_fast(monkeypatch) -> None:
    calls: list = []
    resps = [_Resp(429, "You exceeded your current quota")]
    monkeypatch.setattr(ca.httpx, "Client", _fake_client(resps, calls))
    with pytest.raises(RuntimeError, match="429"):
        ca._post_with_retries("u", {}, {}, 1.0)
    assert len(calls) == 1


def test_gives_up_after_max_retries(monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(ca.httpx, "Client", _fake_client([_Resp(503, "busy")] * 4, calls))
    with pytest.raises(RuntimeError, match="503"):
        ca._post_with_retries("u", {}, {}, 1.0)
    assert len(calls) == 4


def test_client_error_is_not_retried(monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(ca.httpx, "Client", _fake_client([_Resp(401, "bad key")], calls))
    with pytest.raises(RuntimeError, match="401"):
        ca._post_with_retries("u", {}, {}, 1.0)
    assert len(calls) == 1


def test_rate_limit_waits_as_long_as_server_asks(monkeypatch) -> None:
    calls: list = []
    resps = [
        _Resp(429, "Rate limit reached ... Please try again in 1m2.5s."),
        _Resp(429, "slow down", headers={"retry-after": "7"}),
        _Resp(200, payload={"ok": 1}),
    ]
    monkeypatch.setattr(ca.httpx, "Client", _fake_client(resps, calls))
    assert ca._post_with_retries("u", {}, {}, 1.0) == {"ok": 1}
    assert SLEEPS == [63.0, 7.5]


def test_rate_limit_wait_is_capped() -> None:
    assert ca._retry_wait_s(_Resp(429, "try again in 9m0s"), 1) == 90.0
