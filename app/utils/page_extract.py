"""§17.2930 — page text extraction with a wall-clock limit that can actually stop it (rag-14).

Research extracted every fetched page with `asyncio.to_thread(_extract_text_and_date, html)`. The embedded-OpenAPI
walk is bounded by nodes (§17.2643), but nothing bounded the extraction by time, and a thread cannot be killed.
Measured at HEAD (2026-12-14, dev image), each on a research fetch's worker thread and, for the trafilatura cases,
holding the one process-wide extraction lock (§17.1442) so every other page waited behind it:

  - 5 MB of plain `<p>` paragraphs: 182 s in trafilatura; 4.4 MB of small tables: 26 s (both inside the fetch cap)
  - a 3,000-hop `$ref` chain in a 180 KB OpenAPI page: 44 s (each lookup re-copied the followed set; §17.2931)
  - an XML body with 20,000 distinct child tags, 170 KB: 17 s (`list.count` per tag; §17.2931)

Here the extraction runs in long-lived child processes (`python -I` this file): one request at a time each, at most
`_CHILDREN_MAX` at once, killed and reaped at `settings.research_page_extract_timeout` or when the caller is
cancelled; the next request starts a fresh child. A child stays alive between requests, so trafilatura's ~1 s import
is paid once, not once per page. `PageExtractTimeout` is what the caller counts and logs: a timed-out page is a
counted skip (`extract_timeout`), never silence.

Wire format (both directions): an 8-byte big-endian length, then that many bytes of UTF-8 JSON. Request
`{"op": "page"|"title"|"text", "html": …}`; reply `{"ok": <result>}` or `{"error": "<Type>: <message>"}`.
"""
from __future__ import annotations

import asyncio
import json
import struct
import sys
from pathlib import Path
from typing import Literal, overload

_CHILDREN_MAX = 3
_HEADER = struct.Struct(">Q")
_WORKER = str(Path(__file__).resolve())
_ROOT = str(Path(__file__).resolve().parents[2])                       # the directory holding `app/`
OPS = ("page", "title", "text")


class PageExtractTimeout(RuntimeError):
    """The extraction ran past its deadline; its child was killed."""


class PageExtractFailed(RuntimeError):
    """The child raised, or died, while extracting."""


# ---------------------------------------------------------------- the child

def _run_op(op: str, html: str):
    from app.utils import page_text
    if op == "page":
        return list(page_text.extract_text_and_date(html))
    if op == "title":
        return page_text.title_of(html)
    if op == "text":
        return page_text.plain_text(html)
    raise ValueError(f"unknown op {op!r}")


def _read_frame(stream) -> bytes | None:
    head = stream.read(_HEADER.size)
    if len(head) < _HEADER.size:
        return None                                                     # the parent closed the pipe: exit
    (n,) = _HEADER.unpack(head)
    return stream.read(n)


def _write_frame(stream, payload: dict) -> None:
    data = json.dumps(payload).encode("utf-8")
    stream.write(_HEADER.pack(len(data)) + data)
    stream.flush()


def _serve() -> int:
    sys.path.insert(0, _ROOT)
    inp, out = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr                                             # a stray print must not corrupt the frames
    while (raw := _read_frame(inp)) is not None:
        try:
            req = json.loads(raw)
            reply = {"ok": _run_op(str(req.get("op")), str(req.get("html") or ""))}
        except Exception as e:                                          # one bad page is that page's error
            reply = {"error": f"{type(e).__name__}: {str(e)[:300]}"}
        _write_frame(out, reply)
    return 0


# ---------------------------------------------------------------- the parent

class _Pool:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.sem = asyncio.Semaphore(_CHILDREN_MAX)
        self.idle: list[asyncio.subprocess.Process] = []


_pool: _Pool | None = None


def _get_pool() -> _Pool:
    """One pool per running loop (a child's pipes belong to the loop that started it). The children of a pool
    whose loop is gone are killed here; one that cannot be signalled exits on its own when its stdin closes."""
    global _pool
    loop = asyncio.get_running_loop()
    if _pool is None or _pool.loop is not loop:
        for proc in _pool.idle if _pool is not None else []:
            from app.utils.best_effort import best_effort
            with best_effort("page_extract_child_kill_failed"):   # §17.3290 — it exits when its stdin closes
                proc.kill()
        _pool = _Pool(loop)
    return _pool


async def _spawn() -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable, "-I", _WORKER,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)


async def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        proc.kill()
    await proc.wait()


async def _ask(proc: asyncio.subprocess.Process, op: str, html: str):
    if proc.stdin is None or proc.stdout is None:       # §17.3327 — spawned with PIPE for both
        raise RuntimeError("the extractor process has no stdin/stdout pipe")
    data = json.dumps({"op": op, "html": html}).encode("utf-8")
    proc.stdin.write(_HEADER.pack(len(data)) + data)
    await proc.stdin.drain()
    (n,) = _HEADER.unpack(await proc.stdout.readexactly(_HEADER.size))
    return json.loads(await proc.stdout.readexactly(n))


@overload
async def run_extract(op: Literal["page"], html: str, timeout: float | None = None) -> tuple[str, str]: ...
@overload
async def run_extract(op: Literal["title", "text"], html: str, timeout: float | None = None) -> str: ...


async def run_extract(op: str, html: str, timeout: float | None = None) -> tuple[str, str] | str:
    """`op` on `html` in an extraction child, killed at `timeout` seconds
    (default `settings.research_page_extract_timeout`).

    "page" → `(text, date)`; "title" → str; "text" → str. Raises `PageExtractTimeout` at the deadline and
    `PageExtractFailed` when the extraction raised or the child died. A cancelled caller kills its child too."""
    if op not in OPS:
        raise ValueError(f"unknown op {op!r}")
    if timeout is None:
        from app.config import settings
        timeout = float(settings.research_page_extract_timeout)
    pool = _get_pool()
    async with pool.sem:
        proc = None
        while pool.idle and proc is None:
            cand = pool.idle.pop()
            proc = cand if cand.returncode is None else None
        if proc is None:
            proc = await _spawn()
        try:
            reply = await asyncio.wait_for(_ask(proc, op, html), timeout=timeout)
        except asyncio.TimeoutError as exc:
            await _kill(proc)
            raise PageExtractTimeout(f"page text extraction exceeded {timeout:g}s ({len(html)} chars)") from exc
        except (asyncio.IncompleteReadError, ConnectionError, ValueError) as exc:
            await _kill(proc)
            raise PageExtractFailed(f"page extraction child died ({type(exc).__name__})") from exc
        except BaseException:
            await _kill(proc)                                           # cancelled: the parse must not outlive us
            raise
        pool.idle.append(proc)
    if "error" in reply:
        raise PageExtractFailed(f"page extraction failed: {reply['error']}")
    result = reply.get("ok")
    if op == "page":
        text, date = result
        return str(text or ""), str(date or "")
    return str(result or "")


if __name__ == "__main__":
    sys.exit(_serve())
