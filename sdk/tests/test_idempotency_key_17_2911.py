"""§17.2911 — the SDK sends ONE Idempotency-Key per logical action and reuses it on every retry.

httpx.MockTransport plays the orchestrator: a dropped connection, then a 409 + Retry-After (first attempt still
running), then the stored answer. Without a key nothing is retried (a blind retry of a POST could duplicate it).
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from scaffold_client import AsyncClient, Client, ConflictError, ConnectionError, new_idempotency_key
from scaffold_client import _transport


class _Server:
    """Answers in order: each item is an exception to raise or a (status, headers, json) triple."""

    def __init__(self, script):
        self.script = list(script)
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        status, headers, body = step
        return httpx.Response(status, headers=headers, json=body)

    def keys(self):
        return [r.headers.get("Idempotency-Key") for r in self.seen]


def _sync(server) -> Client:
    c = Client("http://engine-under-test", api_key="k")
    c._http = httpx.Client(base_url=c.base_url, transport=httpx.MockTransport(server), headers=c._http.headers)
    return c


def _async(server) -> AsyncClient:
    c = AsyncClient("http://engine-under-test", api_key="k")
    c._http = httpx.AsyncClient(base_url=c.base_url, transport=httpx.MockTransport(server),
                                headers=c._http.headers)
    return c


_FLAKY = [
    httpx.ConnectError("connection reset"),
    (409, {"Retry-After": "0"}, {"detail": "still being processed"}),
    (200, {"Idempotent-Replayed": "true"}, {"job_id": "j-1", "status": "refining"}),
]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("scaffold_client.client.time.sleep", lambda s: None)

    async def _instant(s):
        return None

    monkeypatch.setattr("scaffold_client.async_client.asyncio.sleep", _instant)


def test_a_retry_reuses_the_key_and_returns_the_stored_answer():
    server = _Server(_FLAKY)
    out = _sync(server).ideate_start("an idea")
    assert out == {"job_id": "j-1", "status": "refining"}
    keys = server.keys()
    assert len(keys) == 3 and keys[0] and len(set(keys)) == 1


def test_each_logical_action_gets_its_own_key():
    server = _Server([(200, {}, {"job_id": "a"}), (200, {}, {"job_id": "b"}), (200, {}, {}), (200, {}, {})])
    c = _sync(server)
    c.ideate_start("one")
    c.ideate("two")
    c.assist.submit("sess-1", "T2", output="done")
    c.assist.skip("sess-1", "T3")
    keys = server.keys()
    assert all(keys) and len(set(keys)) == 4
    assert [r.url.path for r in server.seen] == ["/ideate/start", "/ideate", "/assist/sess-1/submit",
                                                 "/assist/sess-1/submit"]


def test_a_caller_key_is_used_as_given():
    server = _Server([(200, {}, {})])
    _sync(server).assist.submit("sess-1", "T2", output="x", idempotency_key="my-key-1")
    assert server.keys() == ["my-key-1"]


def test_without_a_key_nothing_is_retried():
    server = _Server([httpx.ConnectError("down"), (200, {}, {})])
    with pytest.raises(ConnectionError):
        _sync(server).request("POST", "/ideate/confirm", json={"job_id": "j"})
    assert server.keys() == [None]


def test_the_attempts_are_bounded_and_a_plain_409_is_not_retried():
    server = _Server([(409, {"Retry-After": "0"}, {"detail": "busy"})] * _transport.IDEMPOTENT_ATTEMPTS)
    with pytest.raises(ConflictError):
        _sync(server).ideate_start("x")
    assert len(server.seen) == _transport.IDEMPOTENT_ATTEMPTS

    server = _Server([(409, {}, {"detail": "a state conflict, not an in-flight key"}), (200, {}, {})])
    with pytest.raises(ConflictError):
        _sync(server).ideate_start("x")
    assert len(server.seen) == 1


def test_async_client_reuses_the_key_too():
    server = _Server(_FLAKY)

    async def go():
        c = _async(server)
        a = await c.ideate_start("an idea")
        server.script = [(200, {}, {"status": "committed"})]
        b = await c.assist.submit("sess-1", "T2", output="done")
        return a, b

    a, b = asyncio.run(go())
    assert a == {"job_id": "j-1", "status": "refining"} and b == {"status": "committed"}
    keys = server.keys()
    assert len(set(keys[:3])) == 1 and keys[3] not in keys[:3]


def test_new_idempotency_key_is_unique():
    assert len({new_idempotency_key() for _ in range(50)}) == 50
