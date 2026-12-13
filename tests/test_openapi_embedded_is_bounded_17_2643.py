"""§17.2643 / §17.2644 — the embedded-OpenAPI reader does bounded, linear work on a hostile page (rag-14, rag-15).

rag-14: nested allOf/oneOf/anyOf over shared `$ref`s expanded exponentially (each level doubled the walk); a
self-referential array schema raised RecursionError and blanked the page. rag-15: the `<script…>(.*?)</script>`
regex was quadratic over unclosed `<script>` tags. Both ran on a research fetch's worker thread with no deadline.
The assertions are on step counts (and a generous timeout marker), never a wall-clock threshold."""
from __future__ import annotations

import json

import pytest

from app.utils import openapi_embedded as oe


def _doubling_doc(levels: int) -> dict:
    schemas = {f"S{i}": {"allOf": [{"$ref": f"#/components/schemas/S{i + 1}"},
                                   {"$ref": f"#/components/schemas/S{i + 1}"}]} for i in range(levels)}
    schemas[f"S{levels}"] = {"type": "object", "properties": {"leaf": {"type": "string"}}}
    return {"openapi": "3.0.0",
            "paths": {"/a": {"post": {"requestBody": {"content": {"application/json": {
                "schema": {"$ref": "#/components/schemas/S0"}}}}}},
                      "/b": {"get": {"summary": "second op", "responses": {"200": {"content": {
                          "application/json": {"schema": {"type": "object", "properties": {
                              "ok": {"type": "boolean"}}}}}}}}}},
            "components": {"schemas": schemas}}


@pytest.mark.timeout(60)
def test_a_doubling_allof_chain_stops_at_the_shared_budget():
    for levels in (10, 40):  # 2**40 expansions without the budget
        budget = oe.Budget()
        text = oe.render(_doubling_doc(levels), budget)
        assert budget.nodes <= budget.max_nodes and budget.spent == (levels == 40)
        assert text.startswith("POST /a")
    small = oe.Budget()
    assert "`leaf` string" in oe.render(_doubling_doc(3), small)
    assert small.nodes < 200


def test_a_self_referential_schema_renders_instead_of_raising():
    doc = {"openapi": "3.0.0",
           "paths": {"/t": {"get": {
               "parameters": [{"name": "q", "in": "query", "schema": {"$ref": "#/components/schemas/Arr"}}],
               "responses": {"200": {"content": {"application/json": {
                   "schema": {"$ref": "#/components/schemas/Node"}}}}}}}},
           "components": {"schemas": {
               "Arr": {"type": "array", "items": {"$ref": "#/components/schemas/Arr"}},
               "Node": {"type": "object", "properties": {
                   "name": {"type": "string"},
                   "child": {"$ref": "#/components/schemas/Node"},
                   "kids": {"type": "array", "items": {"$ref": "#/components/schemas/Node"}}}}}}}
    text = oe.render(doc)
    assert "`q` in query array of" in text
    assert "`name` string" in text
    assert text.count("`child.child.child.child.child") == 0


def test_unclosed_script_tags_are_scanned_once(monkeypatch):
    calls = {"close": 0}
    real = oe._SCRIPT_CLOSE_RE

    class Counting:
        def search(self, s, pos=0):
            calls["close"] += 1
            return real.search(s, pos)
    monkeypatch.setattr(oe, "_SCRIPT_CLOSE_RE", Counting())
    page = '<p>"openapi"</p>' + "<script>" * 20000
    assert oe.embedded_openapi_text(page) == ""
    assert calls["close"] == 1


@pytest.mark.timeout(60)
def test_a_megabyte_of_unclosed_tags_finishes_and_real_blocks_still_read():
    page = '"openapi"' + '<script type="application/json">x' * 40000
    assert len(page) > 1_000_000
    assert oe.embedded_openapi_text(page) == ""
    doc = {"openapi": "3.0.0", "paths": {"/z": {"get": {"summary": "zed"}}}}
    good = ('<script>var a=1;</script><SCRIPT type="application/json">' + json.dumps(doc)
            + "</script ><script>unclosed")
    assert oe.embedded_openapi_text(good) == "GET /z -- zed"
    assert [a for a, _ in oe._script_blocks(good)] == ["", ' type="application/json"']
