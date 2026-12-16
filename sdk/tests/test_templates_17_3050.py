"""§17.3050 — ``client.templates.*`` (sync + async) call the engine's workflow-template API with the right verbs,
paths and bodies, and the two clients expose the same methods with the same signatures."""
from __future__ import annotations

import inspect
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scaffold_client import AsyncClient, Client
from scaffold_client._async_resources import AsyncTemplatesResource
from scaffold_client._resources import TemplatesResource

TID = "0b7c4e2a-6f1d-4c3e-9a8b-5d2e1f0a9c87"


@pytest.fixture
def client():
    with Client("http://engine-under-test:8000", api_key="k") as c:
        yield c


@pytest.fixture
async def aclient():
    async with AsyncClient("http://engine-under-test:8000", api_key="k") as c:
        yield c


CALLS = [
    (lambda t: t.list(scope="mine", q="jelly"), ("GET", "/templates"), {"params": {"scope": "mine", "q": "jelly"}}),
    (lambda t: t.get(TID), ("GET", f"/templates/{TID}"), {}),
    (lambda t: t.create("job-1", name="Jellyfin", shared=True), ("POST", "/templates"),
     {"json": {"job_id": "job-1", "name": "Jellyfin", "description": "", "shared": True}}),
    (lambda t: t.update(TID, shared=False), ("PATCH", f"/templates/{TID}"), {"json": {"shared": False}}),
    (lambda t: t.delete(TID), ("DELETE", f"/templates/{TID}"), {}),
    (lambda t: t.version(TID, 2), ("GET", f"/templates/{TID}/versions/2"), {}),
    (lambda t: t.add_version(TID, job_id="job-2"), ("POST", f"/templates/{TID}/versions"),
     {"json": {"job_id": "job-2", "note": ""}}),
    (lambda t: t.diff(TID, 1, 2), ("GET", f"/templates/{TID}/diff"), {"params": {"from": 1, "to": 2}}),
    (lambda t: t.run(TID, params={"JELLYFIN_IP": "10.73.9.40"}, version=1),
     ("POST", f"/templates/{TID}/instantiate"), {"json": {"params": {"JELLYFIN_IP": "10.73.9.40"}, "version": 1}}),
    (lambda t: t.runs(TID, version=1), ("GET", f"/templates/{TID}/runs"), {"params": {"version": 1, "limit": 50}}),
]


@pytest.mark.parametrize("call,args,kwargs", CALLS)
def test_each_sync_method_sends_its_request(client, call, args, kwargs):
    with patch.object(client, "request", MagicMock(return_value={"ok": 1})) as m:
        assert call(client.templates) == {"ok": 1}
    assert m.call_args.args == args and m.call_args.kwargs == kwargs


@pytest.mark.parametrize("call,args,kwargs", CALLS)
async def test_each_async_method_sends_the_same_request(aclient, call, args, kwargs):
    with patch.object(aclient, "request", AsyncMock(return_value={"ok": 1})) as m:
        assert await call(aclient.templates) == {"ok": 1}
    assert m.call_args.args == args and m.call_args.kwargs == kwargs


def test_the_sync_and_async_resources_have_the_same_methods_and_signatures():
    def methods(cls):
        return {n: str(inspect.signature(f)) for n, f in vars(cls).items() if not n.startswith("_") and callable(f)}
    sync, aio = methods(TemplatesResource), methods(AsyncTemplatesResource)
    assert sync == aio and len(sync) == 10
