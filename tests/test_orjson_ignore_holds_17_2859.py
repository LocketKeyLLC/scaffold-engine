"""§17.2859 — the orjson pip-audit ignore (ci.yml ORJSON_IGNORE_UNTIL) holds only while no engine data reaches orjson.

orjson 3.13.0 (pulled in by pymilvus, which needs >=3.10.15) has four advisories with no fixed release:
PYSEC-2026-4403/-4405 in loads(), -4404/-4406 in dumps(). pymilvus runs orjson on JSON-type fields and the
dynamic field (entity_helper: dumps on insert, loads on read) and on the index/search params the engine builds
itself. So the toon_v2 collection must have no JSON field and no dynamic field: adding either routes stored
text -- some of it fetched from the web -- through the vulnerable code, and the ignore must then go.
"""
import pytest
from pymilvus import DataType

from app.utils import milvus_utils


@pytest.mark.smoke
@pytest.mark.parametrize("bm25", [False, True])
@pytest.mark.parametrize("search_text", [False, True])
def test_toon_v2_has_no_field_orjson_would_serialize(bm25, search_text):
    schema = milvus_utils.build_toon_v2_schema(bm25=bm25, search_text=search_text)
    assert schema.enable_dynamic_field is False, "a dynamic field is JSON: re-check the orjson ignore (§17.2859)"
    json_fields = [f.name for f in schema.fields if f.dtype == DataType.JSON]
    assert not json_fields, f"JSON fields {json_fields} go through orjson: re-check the orjson ignore (§17.2859)"
