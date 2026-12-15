"""§17.2923 — ``client.models.changes()`` / ``client.models.undo()`` (sync + async) call the engine's change-set API."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from scaffold_client import AsyncClient, Client
from scaffold_client.errors import ConflictError


def _resp(status: int = 200, payload: dict | None = None) -> MagicMock:
    r = MagicMock(spec=httpx.Response)
    r.status_code = status
    r.text = ""
    r.headers = {}
    r.json = MagicMock(return_value=payload if payload is not None else {})
    return r


@pytest.fixture
def client():
    with Client("http://engine-under-test:8000", api_key="k") as c:
        yield c


@pytest.fixture
async def aclient():
    async with AsyncClient("http://engine-under-test:8000", api_key="k") as c:
        yield c


def test_changes_reads_the_history_with_a_limit(client):
    with patch.object(client, "request", MagicMock(return_value={"changes": []})) as m:
        assert client.models.changes(limit=5) == {"changes": []}
    assert m.call_args.args == ("GET", "/models/changes")
    assert m.call_args.kwargs["params"] == {"limit": 5}


@pytest.mark.parametrize("kwargs, body", [
    ({}, {}),                                                               # the caller's latest change
    ({"dry_run": True}, {"dry_run": True}),                                 # preview only
    ({"change_set_id": "8d1e6c1e-0000-4000-8000-000000000001"},
     {"change_set_id": "8d1e6c1e-0000-4000-8000-000000000001"}),            # a named change-set
])
def test_undo_posts_only_the_fields_given(client, kwargs, body):
    with patch.object(client, "request", MagicMock(return_value={"undone": {}})) as m:
        client.models.undo(**kwargs)
    assert m.call_args.args == ("POST", "/models/undo")
    assert m.call_args.kwargs["json"] == body


def test_a_drifted_undo_raises_with_the_engines_detail(client):
    detail = {"detail": {"message": "undo refused for: model_coder", "drifted": {"model_coder": {}}}}
    with patch.object(client._http, "request", return_value=_resp(409, detail)):
        with pytest.raises(ConflictError) as ei:
            client.models.undo()
    assert "undo refused for: model_coder" in str(ei.value)


async def test_async_changes_and_undo(aclient):
    with patch.object(aclient, "request", AsyncMock(return_value={"changes": []})) as m:
        await aclient.models.changes()
    assert m.call_args.args == ("GET", "/models/changes") and m.call_args.kwargs["params"] == {"limit": 20}
    with patch.object(aclient, "request", AsyncMock(return_value={})) as m:
        await aclient.models.undo(change_set_id="cs-1", dry_run=True)
    assert m.call_args.args == ("POST", "/models/undo")
    assert m.call_args.kwargs["json"] == {"change_set_id": "cs-1", "dry_run": True}
