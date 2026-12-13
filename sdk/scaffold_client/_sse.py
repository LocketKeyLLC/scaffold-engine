"""SSE frame parser for streamed orchestrator endpoints.

The orchestrator emits text/event-stream where each frame looks like::

    id: <epoch>-<seq>
    event: <event_name>
    data: <json_payload>

with frames separated by an empty line. ``_sse_with_disconnect_watch``
also interleaves SSE comment lines (``: keepalive``) every ~2s while the
generator is idle so client disconnect is detected promptly.

``parse_sse_lines`` consumes an async iterator of lines (typically
``httpx.Response.aiter_lines``) and yields events as dicts:

    {"event": "search_complete", "data": {...}}

Heartbeat comment lines surface as ``{"event": "heartbeat", "data": None}``
when ``include_heartbeats=True``; otherwise they are filtered.

§17.2797 — ``id:`` and ``retry:`` are parsed per the WHATWG SSE spec. Once a
stream has sent an ``id:`` (every run-broker frame does since §17.2134), each
event dict carries ``"id"`` = the stream's last event id, which a caller sends
back as ``Last-Event-ID`` to resume after it (the ``last_event_id=`` argument
of the ``AsyncClient.aiter_*`` helpers). A ``retry:`` of digits only adds
``"retry"`` (ms) to the event it arrived with. Streams that never send ``id:``
yield the same two-key dicts as before.

The parser intentionally does **not** raise on malformed JSON — payloads
that fail ``json.loads`` are passed through as raw strings so the caller
can decide how to recover.
"""
from __future__ import annotations

import json
from typing import Any, AsyncIterator


def _make_event(event_type: str | None, data_lines: list[str], last_id: str | None = None,
                retry: int | None = None) -> dict[str, Any]:
    """Stitch a captured event_type + data line buffer into a frame dict."""
    raw = "\n".join(data_lines)
    if not raw:
        payload: Any = None
    else:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = raw
    ev: dict[str, Any] = {"event": event_type or "message", "data": payload}
    if last_id is not None:
        ev["id"] = last_id
    if retry is not None:
        ev["retry"] = retry
    return ev


def _field_value(line: str, name: str) -> str:
    """The value of ``name:`` with the one optional leading space removed
    (SSE allows ``data:x`` and ``data: x``; intentional extra whitespace stays)."""
    value = line[len(name) + 1:]
    return value[1:] if value.startswith(" ") else value


async def parse_sse_lines(
    lines: AsyncIterator[str],
    *,
    include_heartbeats: bool = False,
) -> AsyncIterator[dict[str, Any]]:
    """Parse an SSE byte/line stream into event dicts."""
    event_type: str | None = None
    data_lines: list[str] = []
    last_id: str | None = None      # the stream's last event id — persists across events (spec)
    retry: int | None = None

    async for line in lines:
        if line == "":
            # Empty line = frame boundary; emit if we've buffered anything.
            if event_type is not None or data_lines:
                yield _make_event(event_type, data_lines, last_id, retry)
            event_type = None
            data_lines = []
            retry = None
            continue

        if line.startswith(":"):
            # SSE comment — keepalive heartbeats use this form.
            if include_heartbeats:
                yield {"event": "heartbeat", "data": None}
            continue

        if line.startswith("event:"):
            event_type = line[len("event:"):].strip()
        elif line.startswith("data:"):
            data_lines.append(_field_value(line, "data"))
        elif line.startswith("id:"):
            value = _field_value(line, "id")
            if "\0" not in value:          # spec: an id containing NUL is ignored
                last_id = value
        elif line.startswith("retry:"):
            value = _field_value(line, "retry")
            if value.isdigit():              # spec: digits only, otherwise ignored
                retry = int(value)

    # Some streams terminate without a trailing blank line — flush.
    if event_type is not None or data_lines:
        yield _make_event(event_type, data_lines, last_id, retry)
