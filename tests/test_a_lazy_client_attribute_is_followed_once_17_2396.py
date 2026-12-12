"""§17.2396 — what a module does with `self._client` is followed through the methods that return it once: a lazily
built client (`_ensure()` returns `self._client`, `reset()` assigns `self._client = self._ensure()`) re-entered the same
expansion without end, and the RecursionError skipped every engine gate of the attempt."""
from __future__ import annotations

from app.modules.engine_contracts import _target_uses

MODULE = '''
import httpx


class Client:
    def __init__(self):
        self._client = None

    def _ensure(self):
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=5)
        return self._client

    def reset(self):
        self._client = self._ensure()

    async def fetch(self, url):
        c = self._ensure()
        r = await c.get(url)
        r.raise_for_status()
        return r.json()
'''


def test_a_lazy_client_is_read_without_a_recursion_error():
    got = _target_uses(MODULE, "httpx", "AsyncClient")
    assert got is not None and got["called"] is not None
    calls = got["called"]["then"]["calls"]
    assert "get" in calls and calls["get"]["await"] is True, calls          # still followed into `fetch`
    assert _target_uses(MODULE, "Client", "_ensure") is not None
