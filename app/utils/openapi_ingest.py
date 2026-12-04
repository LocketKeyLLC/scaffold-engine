"""OpenAPI/Swagger ingestion for /research openapi:<url>.

Fetches an OpenAPI 3.0 or Swagger 2.0 spec, validates it, then emits one
entry per endpoint with path + method + description + params.
"""
import asyncio
import json
import logging
from typing import Any, Literal

import httpx
import yaml
from jsonschema_path import SchemaPath
from openapi_spec_validator import (
    OpenAPIV2SpecValidator,
    OpenAPIV30SpecValidator,
    OpenAPIV31SpecValidator,
)
from openapi_spec_validator.validation.exceptions import (
    OpenAPIValidationError as _OSVValidationError,
)

try:
    from prance import ResolvingParser
    _PRANCE_AVAILABLE = True
except ImportError:  # pragma: no cover
    ResolvingParser = None  # type: ignore[assignment]
    _PRANCE_AVAILABLE = False

from app.config import settings

logger = logging.getLogger(__name__)

_HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}

# --- Content-truncation caps (#74) ------------------------------------------
# Per-field character caps keep each endpoint entry bounded so a single verbose
# spec doesn't blow the Milvus canonical_text field (65535 chars) or dominate
# RAG retrieval. Increase with care — larger caps mean fewer endpoints fit.
_DESC_CAP = 800        # operation description
_REQ_BODY_CAP = 300    # requestBody description
_PARAM_DESC_CAP = 200  # per-parameter description
_RESPONSE_CAP = 200    # per-response description
_TITLE_CAP = 200       # entry title


class OpenAPIFetchError(Exception):
    """Spec URL unreachable or returned non-2xx."""


class OpenAPIParseError(Exception):
    """Spec is not valid JSON/YAML or not a recognizable OpenAPI/Swagger doc."""


class OpenAPIValidationError(Exception):
    """Spec parsed but failed schema validation."""


async def _fetch_spec(url: str) -> dict[str, Any]:
    """Fetch spec URL and decode as JSON or YAML.

    Assumes the response body is UTF-8 (or httpx.Response.text-decodable) text.
    Binary spec encodings (e.g. Protobuf, MessagePack) are NOT supported —
    they would surface as ``OpenAPIParseError`` after failing both JSON and
    YAML parsing. If such encodings become relevant, add a dedicated decoder
    branch before the JSON/YAML attempts (#152).

    §17.812 (audit C1) — SSRF guard on the spec URL.
    §17.2150 — through ``safe_fetch.bounded_fetch`` (each redirect hop checked
    before it is requested, ``openapi_max_spec_bytes`` streamed cap, total
    deadline — ``client.get`` buffered any size), and parsed OFF the event loop
    with the expanded-size bound (``_parse_spec_text``).
    """
    # #76 — use shared pooled client (was ephemeral AsyncClient per call)
    from app.utils.http_clients import get_generic_http_client
    from app.utils.safe_fetch import FetchRefused, bounded_fetch

    try:
        client = get_generic_http_client()
        r = await bounded_fetch(
            client, url, max_bytes=settings.openapi_max_spec_bytes,
            timeout=float(settings.openapi_timeout),
        )
    except FetchRefused as e:
        if e.reason == "ssrf_rejected":
            raise OpenAPIFetchError(f"Refused to fetch {url}: SSRF guard ({e.detail})") from e
        if e.reason == "ssrf_redirect_rejected":
            raise OpenAPIFetchError(
                f"Refused after redirect from {url}: SSRF guard ({e.detail})") from e
        raise OpenAPIFetchError(f"Failed to fetch {url}: {e}") from e
    except httpx.HTTPError as e:
        raise OpenAPIFetchError(f"Failed to fetch {url}: {e}") from e
    if not 200 <= r.status < 300:
        raise OpenAPIFetchError(f"Failed to fetch {url}: HTTP {r.status}")
    return await asyncio.to_thread(_parse_spec_text, r.text())


def _parse_spec_text(text: str) -> Any:
    """JSON first (faster), YAML second; then refuse a tree whose expanded size
    (aliases + internal $refs inlined) exceeds ``openapi_max_spec_nodes``.
    Blocking — the caller runs it in a thread."""
    try:
        spec = json.loads(text)
    except json.JSONDecodeError:
        try:
            spec = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise OpenAPIParseError(f"Spec is neither JSON nor YAML: {e}") from e
    except RecursionError as e:
        raise OpenAPIParseError("Spec nesting is too deep") from e
    _check_expanded_size(spec, settings.openapi_max_spec_nodes)
    return spec


def _json_pointer(root: Any, ref: str) -> Any:
    """Resolve an internal ``#/a/b`` reference; ``None`` when it does not resolve."""
    node = root
    for raw in ref[2:].split("/") if ref.startswith("#/") else []:
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return None
    return node if ref.startswith("#/") else None


def _check_expanded_size(spec: Any, limit: int) -> int:
    """§17.2150 — count the nodes ``spec`` has once every shared subtree is
    expanded: a YAML alias (``yaml.safe_load`` returns ONE shared object per
    anchor) and an internal ``$ref`` (prance inlines a copy per use) both
    count their target once per reference. Memoized per object, so a
    billion-laughs document is measured in time linear in its SOURCE size and
    refused before anything walks, serializes or resolves it — pre-§17.2150 a
    318-byte 7-level alias YAML became 58 MB in ``json.dumps`` on the event loop
    (9 levels ≈ 58 GB). A reference cycle counts once (prance stops recursion).
    Raises ``OpenAPIParseError`` over ``limit``; returns the count."""
    memo: dict[int, int] = {}
    active: set[int] = set()

    def children(node: Any) -> list[Any]:
        if isinstance(node, dict):
            kids = list(node.values())
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/"):
                target = _json_pointer(spec, ref)
                if target is not None:
                    kids.append(target)
            return kids
        return list(node)

    # Iterative post-order: a deep (but small) spec must not hit the recursion limit.
    stack: list[tuple[Any, bool]] = [(spec, False)]
    while stack:
        node, done = stack.pop()
        if not isinstance(node, (dict, list)):
            continue
        key = id(node)
        if not done:
            if key in memo or key in active:
                continue
            active.add(key)
            stack.append((node, True))
            stack.extend((c, False) for c in children(node) if isinstance(c, (dict, list)))
            continue
        total = 1 + sum(memo.get(id(c), 1) if isinstance(c, (dict, list)) else 1
                        for c in children(node))
        active.discard(key)
        memo[key] = total
        if total > limit:
            raise OpenAPIParseError(
                f"Spec expands to more than {limit} nodes (YAML aliases / $refs inlined) — refused")
    return memo.get(id(spec), 1)


def _validate_spec(spec: dict) -> Literal["openapi-3.0", "openapi-3.1", "swagger-2"]:
    """Detect spec version and validate with the matching backend.

    Returns one of: 'openapi-3.0', 'openapi-3.1', 'swagger-2'. Raises
    OpenAPIParseError if the spec has no recognizable version field, or
    OpenAPIValidationError if validation fails.
    """
    oa = str(spec.get("openapi", ""))
    sw = str(spec.get("swagger", ""))

    if oa.startswith("3.1"):
        version: Literal["openapi-3.0", "openapi-3.1", "swagger-2"] = "openapi-3.1"
        validator_cls = OpenAPIV31SpecValidator
    elif oa.startswith("3.0"):
        version = "openapi-3.0"
        validator_cls = OpenAPIV30SpecValidator
    elif sw.startswith("2."):
        version = "swagger-2"
        validator_cls = OpenAPIV2SpecValidator
    else:
        raise OpenAPIParseError(
            "Spec missing recognizable 'openapi: 3.x' or 'swagger: 2.0' top-level field"
        )

    try:
        # §17.2150 — openapi-spec-validator resolves a non-internal $ref by
        # FETCHING it (http/https via urllib, a relative or file: ref from the
        # local disk) with no guard, cap or deadline — and it ran on the spec
        # _resolve_refs had just refused to resolve over a private-host ref.
        # It now validates a copy whose external refs are inert placeholders,
        # with resolver handlers that refuse every scheme as a backstop.
        sp = SchemaPath.from_dict(
            _neutralize_external_refs(spec), base_uri="", handlers=_REFUSING_HANDLERS)
        validator_cls(sp).validate()
    except _OSVValidationError as e:
        raise OpenAPIValidationError(f"Spec validation failed ({version}): {e}") from e
    except (TypeError, KeyError, ValueError) as e:
        # #72 — narrowed from bare Exception. Malformed specs commonly raise
        # these on mis-shaped dicts; anything else is a real bug we want surfaced.
        raise OpenAPIValidationError(f"Spec validation error ({version}): {e}") from e

    return version


def _refuse_external_ref(uri: str) -> Any:
    raise OpenAPIValidationError(f"external $ref not fetched: {uri}")


_REFUSING_HANDLERS = {"http": _refuse_external_ref, "https": _refuse_external_ref,
                      "file": _refuse_external_ref, "": _refuse_external_ref}


def _neutralize_external_refs(spec: Any) -> Any:
    """§17.2150 — a copy of ``spec`` whose non-internal ``$ref`` objects (absolute
    URLs, relative files) are replaced with an inert placeholder, so nothing
    downstream (prance, openapi-spec-validator) fetches or reads them. Internal
    ``#/…`` refs are kept. Shared subtrees stay shared (memoized by object), so
    an alias-heavy spec is not expanded by the copy."""
    memo: dict[int, Any] = {}

    def walk(node: Any) -> Any:
        if not isinstance(node, (dict, list)):
            return node
        key = id(node)
        if key in memo:
            return memo[key]
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and not ref.strip().startswith("#"):
                out: Any = {"description": f"unresolved external $ref: {ref.strip()[:200]}"}
                memo[key] = out
                return out
            out = {}
            memo[key] = out
            for k, v in node.items():
                out[k] = walk(v)
            return out
        out = []
        memo[key] = out
        out.extend(walk(v) for v in node)
        return out

    return walk(spec)


def _format_parameters(params: list[dict]) -> str:
    """Format parameter list as readable text."""
    if not params:
        return ""
    lines = ["Parameters:"]
    for p in params:
        name = p.get("name", "?")
        loc = p.get("in", "?")
        required = " (required)" if p.get("required") else ""
        desc = p.get("description", "").strip().replace("\n", " ")
        schema = p.get("schema", {}) or {}
        type_ = schema.get("type") or p.get("type", "")
        type_str = f" [{type_}]" if type_ else ""
        line = f"  - {name} (in: {loc}){type_str}{required}"
        if desc:
            line += f" — {desc[:_PARAM_DESC_CAP]}"
        lines.append(line)
    return "\n".join(lines)


def _format_responses(responses: dict) -> str:
    """Format responses dict as readable text."""
    if not responses:
        return ""
    lines = ["Responses:"]
    for code, resp in responses.items():
        if not isinstance(resp, dict):
            continue
        desc = resp.get("description", "").strip().replace("\n", " ")
        lines.append(f"  - {code}: {desc[:_RESPONSE_CAP]}" if desc else f"  - {code}")
    return "\n".join(lines)


def _build_entry(
    path: str,
    method: str,
    operation: dict,
    path_level_params: list[dict],
) -> dict[str, Any]:
    """Build one {title, content, tags, source_suffix} dict for an endpoint."""
    summary = (operation.get("summary") or "").strip()
    description = (operation.get("description") or "").strip()
    op_id = operation.get("operationId", "")
    tags = operation.get("tags") or []

    # Merge path-level + operation-level parameters
    op_params = operation.get("parameters") or []
    all_params = list(path_level_params) + list(op_params)
    # Per-endpoint param cap (#74) — keeps a single huge endpoint from blowing
    # the canonical_text budget. Overflow surfaced as a footer line.
    _param_cap = settings.openapi_max_params_per_endpoint
    _params_overflow = max(0, len(all_params) - _param_cap)
    if _params_overflow:
        all_params = all_params[:_param_cap]

    # Request body (OpenAPI 3.x only)
    req_body = operation.get("requestBody") or {}
    req_body_desc = ""
    if isinstance(req_body, dict):
        rb_desc = (req_body.get("description") or "").strip()
        content_types = list((req_body.get("content") or {}).keys())
        if rb_desc or content_types:
            parts = ["Request body:"]
            if rb_desc:
                parts.append(f"  {rb_desc[:_REQ_BODY_CAP]}")
            if content_types:
                parts.append(f"  Content-Type(s): {', '.join(content_types)}")
            req_body_desc = "\n".join(parts)

    content_parts = [f"{method.upper()} {path}"]
    if op_id:
        content_parts.append(f"operationId: {op_id}")
    if summary:
        content_parts.append(f"Summary: {summary}")
    if description:
        content_parts.append(f"Description: {description[:_DESC_CAP]}")
    if tags:
        content_parts.append(f"Tags: {', '.join(tags)}")

    params_text = _format_parameters(all_params)
    if params_text:
        if _params_overflow:
            params_text = params_text + "\n  ... (" + str(_params_overflow) + " more)"
        content_parts.append(params_text)

    if req_body_desc:
        content_parts.append(req_body_desc)

    resp_text = _format_responses(operation.get("responses") or {})
    if resp_text:
        content_parts.append(resp_text)

    # #73 — prefer summary/operationId, else fall back to just the METHOD+path.
    route = f"{method.upper()} {path}"
    label = summary or op_id
    title = f"{route} — {label}" if label else route

    return {
        "title": title[:_TITLE_CAP],
        "content": "\n\n".join(content_parts),
        "tags": tags,
        "path": path,
        "method": method.upper(),
    }


def _walk_paths(spec: dict) -> tuple[list[dict[str, Any]], int]:
    """Extract one entry per (path, method) in spec['paths'].

    Returns (entries, skipped_param_refs). Parameter dicts that still contain
    a raw ``$ref`` (i.e. unresolved) are filtered out and counted, since
    downstream formatters cannot render them and including them would emit
    misleading "name=?  in=?" lines.
    """
    entries: list[dict[str, Any]] = []
    skipped_refs = 0
    paths = spec.get("paths") or {}

    def _filter_param_refs(params: list) -> list[dict]:
        nonlocal skipped_refs
        out: list[dict] = []
        for p in params:
            if isinstance(p, dict) and "$ref" in p:
                skipped_refs += 1
                continue
            if isinstance(p, dict):
                out.append(p)
        return out

    for path, path_item in paths.items():
        if not isinstance(path_item, dict):
            continue
        path_level_params = _filter_param_refs(path_item.get("parameters") or [])

        for method, operation in path_item.items():
            if method.lower() not in _HTTP_METHODS:
                continue
            if not isinstance(operation, dict):
                continue
            op_clean = dict(operation)
            op_clean["parameters"] = _filter_param_refs(operation.get("parameters") or [])
            entries.append(_build_entry(path, method.lower(), op_clean, path_level_params))

    if skipped_refs:
        logger.warning(
            "_walk_paths: skipped %d parameter entries containing unresolved $ref",
            skipped_refs,
        )
    return entries, skipped_refs


def _collect_absolute_ref_urls(node: Any) -> set[str]:
    """Walk a spec and return every ``$ref`` value that is an absolute http(s) URL.

    §17.812 (audit C1 companion) — prance's ResolvingParser resolves absolute
    ``$ref: "http://…"`` entries via its own fetcher, outside every Scaffold
    SSRF guard, byte cap, and timeout. We collect them here so the caller can
    validate each host before handing the spec to prance.
    """
    found: set[str] = set()

    def _walk(n: Any) -> None:
        if isinstance(n, dict):
            for k, v in n.items():
                if k == "$ref" and isinstance(v, str):
                    low = v.strip().lower()
                    if low.startswith("http://") or low.startswith("https://"):
                        found.add(v.strip())
                else:
                    _walk(v)
        elif isinstance(n, list):
            for item in n:
                _walk(item)

    _walk(node)
    return found


# The base URL prance's resolver anchors internal ``#/…`` refs to; its cache is
# seeded with the spec, so nothing is ever read from it.
_INLINE_SPEC_URL = "file:///__inline_openapi_spec__.json"


async def _resolve_refs(spec: dict, url: str) -> tuple[dict, bool]:
    """Resolve $refs via prance. Returns (spec, refs_resolved).

    Passes the already-fetched spec to prance via ``spec_string`` so we don't
    re-fetch the URL. On any failure, returns the unresolved spec with
    refs_resolved=False (#75).

    §17.2150 — prance resolves INTERNAL refs only (``RESOLVE_INTERNAL``): its
    own fetcher for absolute-URL refs had no byte cap, no deadline and no
    connection pin. A spec with absolute-URL refs keeps them unresolved and is
    reported refs_resolved=False. The walk + dumps run in a thread (the spec is
    already size-bounded by ``_check_expanded_size``).
    """
    if not _PRANCE_AVAILABLE:
        logger.warning("prance not installed — skipping $ref resolution")
        return spec, False

    abs_refs = await asyncio.to_thread(_collect_absolute_ref_urls, spec)
    # §17.812 (audit C1 companion) — a private-host absolute ref is named in the
    # log and resolution is skipped entirely (safer than partial).
    from app.utils.net_guard import _is_public_host
    for ref_url in abs_refs:
        ok, reason = await asyncio.to_thread(_is_public_host, ref_url)
        if not ok:
            logger.warning(
                "openapi_ref_blocked_ssrf: ref=%s reason=%s — skipping $ref resolution",
                ref_url, reason,
            )
            return spec, False

    def _do_resolve() -> dict:
        # §17.2150 — prance's RefResolver directly, INTERNAL refs only, over a
        # copy whose external refs are inert: ResolvingParser also ran
        # openapi-spec-validator, which fetched any external ref it met.
        if ResolvingParser is None:  # §17.1060 — the import above is guarded; fail with the reason, not NoneType
            raise RuntimeError("prance is not installed — OpenAPI ingest needs it")
        from prance.util.resolver import RESOLVE_INTERNAL, RefResolver
        from prance.util.url import absurl, urlresource
        inert = _neutralize_external_refs(spec)
        base = absurl(_INLINE_SPEC_URL)
        # prance reads an internal ref's target through fetch_url(base): seed its
        # cache with the spec so nothing is ever read from disk or network.
        resolver = RefResolver(
            inert, base, resolve_types=RESOLVE_INTERNAL, strict=False,
            reference_cache={(urlresource(base), False): inert},
        )
        resolver.resolve_references()
        return resolver.specs

    loop = asyncio.get_running_loop()
    try:
        resolved = await loop.run_in_executor(None, _do_resolve)
        if abs_refs:
            logger.info("openapi_absolute_refs_unresolved: count=%d (remote refs are not fetched)",
                        len(abs_refs))
        return resolved, not abs_refs
    except Exception as e:
        logger.warning(
            "prance $ref resolution failed: %s — falling back to unresolved spec", e
        )
        return spec, False


async def fetch_and_parse_spec(url: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch, validate, and parse an OpenAPI/Swagger spec.

    Returns (entries, metadata) where:
        entries: list of endpoint dicts, capped at settings.openapi_max_endpoints
        metadata: {version, title, spec_version, total_endpoints, truncated}

    Raises:
        OpenAPIFetchError: URL unreachable
        OpenAPIParseError: not JSON/YAML or missing version field
        OpenAPIValidationError: failed schema validation
    """
    spec = await _fetch_spec(url)
    if not isinstance(spec, dict):
        raise OpenAPIParseError("Spec root is not an object")

    # #75 — resolve $refs FIRST so validation runs against the inlined spec.
    # Validating before resolution can reject legitimate specs whose $refs
    # only resolve at runtime, and lets unresolved-ref bugs slip past validation.
    spec, refs_resolved = await _resolve_refs(spec, url)

    # §17.2150 — validation and the path walk are CPU-bound over a spec of up to
    # openapi_max_spec_nodes nodes: off the event loop.
    version = await asyncio.to_thread(_validate_spec, spec)

    info = spec.get("info") or {}
    entries, skipped_param_refs = await asyncio.to_thread(_walk_paths, spec)

    total = len(entries)
    cap = settings.openapi_max_endpoints
    truncated = False
    if total > cap:
        logger.warning("OpenAPI spec has %d endpoints, capping at %d", total, cap)
        entries = entries[:cap]
        truncated = True

    # Tag every entry with refs_resolved so downstream consumers can flag
    # endpoints whose schemas may still contain raw $ref objects.
    for e in entries:
        e["refs_resolved"] = refs_resolved

    metadata = {
        "version": version,
        "title": (info.get("title") or url)[:200],
        "spec_version": str(info.get("version", "")),
        "total_endpoints": total,
        "ingested_endpoints": len(entries),
        "truncated": truncated,
        "refs_resolved": refs_resolved,
        "skipped_param_refs": skipped_param_refs,
    }
    logger.info(
        "OpenAPI fetch: url=%s version=%s endpoints=%d (total=%d truncated=%s refs_resolved=%s)",
        url, version, len(entries), total, truncated, refs_resolved,
    )
    return entries, metadata
