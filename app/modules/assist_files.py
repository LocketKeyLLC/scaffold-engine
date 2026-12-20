"""§17.965 — the engine wrote the file, so the engine knows how big it should be.

Operator: *"the engine should be able to figure it out on its own. Based on the
facts presented and recorded. As well as the research compiled it should be
simple."*

They are right, and §17.962/963 did not go far enough. Those detect a clipped
paste in the moment and split future writes into safe pieces — but both still
depend on the operator noticing something is wrong and saying so. Live (T34,
2026-09-06), nobody said so: `App.jsx` was written at roughly 1000 of its 2287
bytes, the page came up blank, and the engine debugged React for two turns
against a source file missing its last thirty lines, including
`export default App;`.

Everything needed to catch that was already on hand. The engine COMPOSED the
file, so it knows the byte count exactly. The operator pastes command output
every turn. The only missing piece was a place to write the number down and a
deterministic comparison — the same shape as the §17.914 `system_state` ledger
next door: parse the engine's own output, parse the operator's output, compare
in code, render the result into every prompt.

Nothing here calls a model. A file is the right size or it is not.
"""
from __future__ import annotations

import hashlib
import logging
import re
from typing import Any

logger = logging.getLogger("scaffold")

# `cat > /path <<'EOF'` and `cat >> /path <<EOF`, wrapped in anything
# (`pct exec 111 -- bash -c "…"`, `sudo`, `docker exec`). The redirect and the
# heredoc are the two halves that matter; the wrapper is not our business.
_WRITE_OPEN_RE = re.compile(
    r"""\b(?:cat|tee)\s*(?P<append>>>?)\s*(?P<path>(?:/|\./|~/)[^\s"'`;|&)]+)"""
    r"""[^\n]*?<<-?\s*(?P<q>['"]?)(?P<delim>[A-Za-z_][A-Za-z0-9_]*)(?P=q)""",
    re.VERBOSE,
)
# §17.1091 — the OTHER write form the engine prescribes: `tee [-a] PATH [>
# /dev/null] <<'EOF'` (the §17.963 chunked rewrite is exactly this, seven
# times per reply). It matched nothing above, so a rewrite was invisible to
# the ledger: `expected` stayed at a 149-byte write from two days earlier,
# the file measured 266, every turn read "clipped", and every fix prescribed
# another invisible rewrite. Live: three truncate-and-rewrite rounds.
_TEE_OPEN_RE = re.compile(
    r"""\btee\s+(?P<append>(?:-a|--append)\s+)?(?P<path>(?:/|\./|~/)[^\s"'`;|&)]+)"""
    r"""[^\n]*?<<-?\s*(?P<q>['"]?)(?P<delim>[A-Za-z_][A-Za-z0-9_]*)(?P=q)""",
    re.VERBOSE,
)
# `truncate -s 0 PATH`, `: > PATH`, `> PATH` — the file is emptied: the write
# series starts over at zero (a chunked rewrite begins with one of these).
_TRUNCATE_RE = re.compile(
    r"""(?:\btruncate\s+(?:-s\s*0|--size[= ]0)\s+|(?:^|[;&|]\s*|--\s+)(?::\s*)?>\s*)(?P<path>(?:/|\./|~/)[^\s"'`;|&)]+)""",
    re.MULTILINE)
# `wc -c` output: "2287 /opt/app/App.jsx". Also matches `wc -c <` forms.
_WC_LINE_RE = re.compile(r"^\s*(?P<bytes>\d{1,12})\s+(?P<path>(?:/|\./|~/)\S+)\s*$")
# `ls -l` output: "-rw-r--r-- 1 root root 2287 Sep  6 19:20 /opt/app/App.jsx"
_LS_LINE_RE = re.compile(
    r"^\s*[-bcdlps][rwxsStT-]{9}[.+]?\s+\d+\s+\S+\s+\S+\s+(?P<bytes>\d{1,12})\s+"
    r"\S+\s+\S+\s+\S+\s+(?P<path>\S+)\s*$")
# `stat -c %s /path` echoed with its answer on the next line.
_STAT_ECHO_RE = re.compile(
    r"stat\s+(?:-c\s*'?%s'?\s+)(?P<path>(?:/|\./|~/)\S+)(?:[^\S\n][^\n]*)?\n\s*(?P<bytes>\d{1,12})\s*$",
    re.MULTILINE)

_MAX_TRACKED = 25
# §17.968 — retained bodies are the expensive part of this ledger: they ride in
# `assist_sessions.metadata` and are read every turn. Bounded on both axes, and
# only the most recent files keep their text (older ones keep hash + size,
# which is all §17.965/967 ever needed).
_MAX_BODY_CHARS = 8000
_MAX_BODIES = 6


def parse_file_writes(assistant_text: str) -> dict[str, dict[str, Any]]:
    """Files this reply tells the operator to write, and their exact size.

    A `>` write starts the count over; `>>` adds to it. That is exactly how the
    §17.963 chunked form works, so a three-paste write records one total rather
    than three separate truths.
    """
    out: dict[str, dict[str, Any]] = {}
    text = assistant_text or ""
    # §17.1091 — every write opener in reply order: redirect forms, tee forms,
    # and truncations (which reset a path's series to zero).
    openers: list[tuple[int, str, Any]] = []
    for m in _WRITE_OPEN_RE.finditer(text):
        openers.append((m.start(), "write", m))
    for m in _TEE_OPEN_RE.finditer(text):
        if any(k == "write" and o.start() <= m.start() < o.end() for _, k, o in openers):
            continue
        openers.append((m.start(), "tee", m))
    for m in _TRUNCATE_RE.finditer(text):
        openers.append((m.start(), "truncate", m))
    openers.sort(key=lambda t: t[0])
    truncated: set[str] = set()
    for _, kind, m in openers:
        path = m.group("path")
        if kind == "truncate":
            truncated.add(path)
            out[path] = {"expected": 0, "lines": 0, "body": "", "sha": content_fingerprint("")}
            continue
        append = (m.group("append") == ">>") if kind == "write" else bool(m.group("append"))
        delim = m.group("delim")
        rest = text[m.end():]
        body_lines: list[str] = []
        for line in rest.splitlines()[1:] if rest.startswith("\n") else rest.splitlines():
            if line.strip().rstrip("\"'`);") == delim:
                break
            body_lines.append(line)
        else:
            continue                       # unterminated — do not record a guess
        nbytes = sum(len(ln.encode("utf-8")) + 1 for ln in body_lines)
        if not nbytes:
            continue
        # §17.967 — what the DISK will hold, past the shell's escaping.
        open_line = text[text.rfind("\n", 0, m.start()) + 1:m.end()]
        disk_body = _as_written_to_disk(open_line, "\n".join(body_lines))
        rec = out.get(path)
        if rec and append:
            rec["expected"] += nbytes
            rec["lines"] += len(body_lines)
            rec["body"] = (rec.get("body", "") + "\n" + disk_body) if rec.get("body") else disk_body
            rec["sha"] = content_fingerprint(rec["body"])
        elif rec and path in truncated and rec["expected"] == 0:
            # the first chunk after a truncate in this reply starts the series
            out[path] = {"expected": nbytes, "lines": len(body_lines), "body": disk_body,
                         "sha": content_fingerprint(disk_body)}
        elif rec:
            # A SECOND `>` to the same path in one reply is the engine printing
            # the file twice, not writing it twice. Live (turn 1746): the same
            # 72 lines appeared flattened in the 👉 block and indented again
            # below it — 2287 bytes and 2711 bytes for one file. The operator
            # pastes the leading block (§17.741 mandates it leads), so that is
            # the one to hold ourselves to.
            logger.info("assist_file_write_duplicated path=%s first=%d second=%d",
                        path, rec["expected"], nbytes)
        else:
            out[path] = {"expected": nbytes, "lines": len(body_lines),
                         "body": disk_body,
                         "sha": content_fingerprint(disk_body)}
    # §17.968 — KEEP the text. §17.967 hashed it and threw it away, which made
    # the hash the only thing the engine could ever say about a file it wrote —
    # and the live defect was not inside any one file, it was between two of
    # them. Bounded, because this rides in the session metadata blob.
    for rec in out.values():
        if isinstance(rec.get("body"), str):
            rec["body"] = rec["body"][:_MAX_BODY_CHARS]
    return out


# §17.967 — comparing the file's CONTENT, not just its length.
#
# Operator: *"It needs to review the users pasted response and compare what is
# recorded to work."*
#
# Live (T34, 22:41-23:01): the operator pasted the whole of `App.jsx` back from
# `cat`. It was complete, it ended in `export default App;`, and it was
# character-for-character what the engine had composed. The engine rewrote it
# anyway — three times (turns 1754, 1756, 1760) — because a byte count alone
# never arrived, and nothing else compared the paste to the record. Every one of
# those turns was spent re-fixing a file that was already right, while the real
# cause sat untouched in two files the engine had itself written: the backend
# returns an object keyed by name, the frontend calls `services.find(...)` on it,
# and `.find` is not a function on an object.
#
# THE ESCAPING LAYER IS THE WHOLE DIFFICULTY. What the engine emits is not what
# lands on disk. For a heredoc nested inside `bash -c "…"` the outer double
# quote consumes one level of backslashes first (§17.960 puts them there on
# purpose), so the reply says
#
#     fetch(\`\${API_BASE}/status\`)
#
# and the file correctly contains
#
#     fetch(`${API_BASE}/status`)
#
# Comparing those raw reports a difference on every single write that contains a
# template literal — which is worse than not comparing at all, because it would
# send the engine off rewriting correct files with total confidence. Resolving
# the escaping first, on the live pair, turns 2 spurious differences into 0.

_DQUOTE_ESCAPE_RE = re.compile(r'\\([$`"\\])')


def _heredoc_is_quote_nested(open_line: str) -> bool:
    """Is the heredoc inside an open double-quoted string on its own line?

    `bash -c "cat > f <<'EOF'`  -> one unescaped quote before `<<`  -> nested
    `bash -c "cat > f" <<'EOF'` -> two                              -> not
    """
    head = open_line.split("<<", 1)[0]
    quotes = 0
    j = 0
    while j < len(head):
        if head[j] == "\\":
            j += 2
            continue
        if head[j] == '"':
            quotes += 1
        j += 1
    return quotes % 2 == 1


def _as_written_to_disk(open_line: str, body: str) -> str:
    """The bytes the file will actually hold, after the shell has had its turn."""
    return _DQUOTE_ESCAPE_RE.sub(r"\1", body) if _heredoc_is_quote_nested(open_line) else body


def normalize_content(text: str) -> str:
    """Trailing whitespace and blank lines are not content differences."""
    return "\n".join(ln.rstrip() for ln in (text or "").splitlines() if ln.strip())


def content_fingerprint(text: str) -> str:
    return hashlib.sha256(normalize_content(text).encode("utf-8")).hexdigest()[:16]


# §17.2476 — a line that is a COMMAND, not output: a `user@host:…$ ` / `# `
# prompt, a bare `$ ` prompt (runner and transcript pastes), PowerShell, or a
# `[local-runner]` marker. A body ends at the next one of these.
_CMD_PROMPT_RE = re.compile(
    r"^\s*(?:\[?[A-Za-z_][\w.-]*@[\w.-][^$#>\n]*(?:\n\s*)?[$#]|\$|PS\s+[A-Z]:\\[^>\n]*>)(?:\s|$)")
_RUNNER_MARK_RE = re.compile(r"^\s*\[local-runner\]")
_READ_VERB = r"(?:cat|less|more|head|tail)(?:\s+-n\s*\d+|\s+-\d+|\s+-[A-Za-z]+)*"


def _is_command_line(line: str) -> bool:
    return bool(_CMD_PROMPT_RE.match(line) or _RUNNER_MARK_RE.match(line))


def _reads_path(line: str, path: str) -> bool:
    """Is this line (with or without its prompt) a read command whose LAST
    argument is exactly ``path`` — `cat PATH`, `sudo head -n 50 PATH`,
    `pct exec 111 -- bash -c "cat PATH"`? A pipe/redirect after the path, or
    a different command (`wc -c PATH`, `ls -l PATH`), is not a read-back."""
    cmd = _CMD_PROMPT_RE.sub("", line, count=1)
    return bool(re.search(
        r"(?:^|[\s\"'(])(?:sudo\s+)?" + _READ_VERB + r"\s+[\"']?" + re.escape(path)
        + r"[\"')]*\s*$", cmd))


def parse_file_contents(operator_text: str, known_paths) -> dict[str, str]:
    """File bodies the operator pasted back, by path.

    Reads `cat <path>` echoes — the shape the engine itself asks for. Bounded to
    paths already in the ledger, so an unrelated `cat` cannot invent an entry.

    §17.2476 — a body starts only after a line that IS a read command of that
    exact path (`cat|less|more|head|tail … PATH`, prompt optional) and stops at
    the next command line (a `user@host` / `$ ` prompt or a `[local-runner]`
    marker). Before, ANY line ending in the path opened a body and only a
    `user@host` prompt closed it, so `$ wc -c PATH` / `2287 PATH` / `$ systemctl
    …` became the file's "content" and a verified-intact file was reported as
    "does NOT match what you wrote — rewrite it". A body whose first line is
    `wc`/`ls -l` size output is discarded. A bare `# ` is NOT a terminator:
    config files are full of `# comment` lines.
    """
    out: dict[str, str] = {}
    lines = (operator_text or "").splitlines()
    for path in sorted(known_paths or (), key=len, reverse=True):
        for i, line in enumerate(lines):
            if not _reads_path(line, path):
                continue
            body: list[str] = []
            for nxt in lines[i + 1:]:
                if _is_command_line(nxt):
                    break
                body.append(nxt)
            while body and not body[-1].strip():
                body.pop()
            if body and (_WC_LINE_RE.match(body[0]) or _LS_LINE_RE.match(body[0])):
                continue
            if len(body) >= 2:
                out[path] = "\n".join(body)
                break
    return out


def parse_file_sizes(operator_text: str) -> dict[str, int]:
    """Sizes the operator's own pasted output reports, by path."""
    out: dict[str, int] = {}
    for line in (operator_text or "").splitlines():
        for rx in (_WC_LINE_RE, _LS_LINE_RE):
            m = rx.match(line)
            if m and m.group("path").startswith(("/", "./", "~/")):
                out[m.group("path")] = int(m.group("bytes"))
                break
    for m in _STAT_ECHO_RE.finditer(operator_text or ""):
        out[m.group("path")] = int(m.group("bytes"))
    return out


def merge_file_writes(current: dict | None,
                      written: dict | None = None,
                      observed: dict | None = None,
                      contents: dict | None = None,
                      node_key: str | None = None) -> dict:
    """Fold a new write, a new size, and/or pasted-back content into the ledger.

    §17.2048 — ``node_key`` is the step the reply/paste belongs to. A write
    records it as ``node_key`` (the step that WROTE the file); a size or
    content observation records it as ``observed_node_key`` (the step whose
    output MEASURED it). The ledger is keyed by path across the whole session,
    so without this a mismatch from one step was indistinguishable from one in
    the step being diagnosed — see ``step_file_state``.
    """
    merged: dict[str, dict[str, Any]] = {
        k: dict(v) for k, v in (current or {}).items() if isinstance(v, dict)
    }
    for path, rec in (written or {}).items():
        # A fresh write supersedes the previous expectation AND everything
        # observed about the old one: the file being checked has changed.
        # §17.2477 — and it is the NEWEST entry: pop before re-inserting, or a
        # rewritten early file keeps its old dict position and loses its fresh
        # body to the `_MAX_BODIES` trim in this same merge.
        merged.pop(path, None)
        merged[path] = {"expected": rec.get("expected"),
                        "lines": rec.get("lines"),
                        "sha": rec.get("sha"),
                        "body": (rec.get("body") or "")[:_MAX_BODY_CHARS] or None,
                        "observed": None,
                        "observed_sha": None,
                        "node_key": node_key,            # §17.2048
                        "observed_node_key": None}
    for path, size in (observed or {}).items():
        merged[path] = merged.pop(path, None) or {"expected": None, "lines": None, "sha": None}
        merged[path]["observed"] = int(size)
        merged[path]["observed_node_key"] = node_key     # §17.2048
    for path, body in (contents or {}).items():
        merged[path] = merged.pop(path, None) or {"expected": None, "lines": None, "sha": None}
        merged[path]["observed_sha"] = content_fingerprint(body)
        merged[path]["observed_lines"] = len(normalize_content(body).splitlines())
        merged[path]["observed_node_key"] = node_key     # §17.2048
    trimmed = dict(list(merged.items())[-_MAX_TRACKED:])
    # Only the newest few keep their text; the rest stay as hash + size.
    for path in list(trimmed)[:-_MAX_BODIES]:
        if isinstance(trimmed[path], dict):
            trimmed[path].pop("body", None)
    return trimmed


def _file_is_this_steps(rec: dict, node_key: str) -> bool:
    """§17.2048 — the step WROTE it, or the step's own output MEASURED it."""
    return node_key in (rec.get("node_key"), rec.get("observed_node_key"))


def step_file_state(state: dict | None, node_key: str | None) -> dict:
    """§17.2048 — the part of the session-wide file ledger that is THIS step's.

    Live (job 0fb4ea7f, 2026-11-26 21:47:54 UTC): step RDV80 — a read-only
    read-back that writes no files — failed, and the fix prompt was handed
    `/etc/pve/firewall/cluster.fw` (45 bytes written, 872 measured) and
    `/tmp/Caddyfile` (17 lines written, 3 pasted back) as the dominant fact of
    the turn: files other, much older steps wrote and measured. The ledger is
    keyed by path for the whole session, and every reader treated it as the
    failing step's evidence, so a diagnosis could be steered at another step's
    file.

    A file is this step's when the step wrote it (``node_key``) or when the
    step's own pasted output measured it (``observed_node_key``) — the second
    keeps §17.965's case: a later step whose `wc -c` shows an earlier step's
    file is clipped is looking at its own evidence. An entry with NO recorded
    step (written before §17.2048) is attributed to no step: there is no
    honest way to say which step it belongs to, and attributing it to whichever
    step happens to fail is exactly the defect. With no ``node_key`` (a
    session-level turn, not a step) there is nothing to scope to, and the
    whole ledger is returned.
    """
    if not node_key:
        return {k: v for k, v in (state or {}).items() if isinstance(v, dict)}
    return {k: v for k, v in (state or {}).items()
            if isinstance(v, dict) and _file_is_this_steps(v, str(node_key))}


def conflicts_for_step(conflicts: list[dict] | None, state: dict | None,
                       node_key: str | None) -> list[dict]:
    """§17.2048 — a §17.968 contradiction concerns this step only when one of
    its two files is this step's (``step_file_state``). The cross-check itself
    still runs over EVERY retained body — a step's client file can contradict
    a server file an earlier step wrote — but a pair of files neither of which
    this step wrote or measured is another step's business, not this
    diagnosis's directive."""
    if not node_key:
        return list(conflicts or [])
    mine = set(step_file_state(state, node_key))
    return [c for c in (conflicts or [])
            if isinstance(c, dict)
            and (c.get("client") in mine or c.get("server") in mine)]


def verified_files(state: dict | None) -> list[str]:
    """Paths whose pasted-back content matches what the engine wrote.

    This is the answer to "is the file the problem?" and it is a hash compare,
    not an opinion. A file on this list must not be rewritten again.
    """
    out = []
    for path, rec in (state or {}).items():
        if not isinstance(rec, dict):
            continue
        if rec.get("sha") and rec.get("sha") == rec.get("observed_sha"):
            out.append(path)
    return out


def find_content_mismatches(state: dict | None) -> list[dict]:
    """Files whose pasted-back content is NOT what the engine wrote."""
    hits = []
    for path, rec in (state or {}).items():
        if not isinstance(rec, dict):
            continue
        sha, obs = rec.get("sha"), rec.get("observed_sha")
        if sha and obs and sha != obs:
            exp_l, obs_l = rec.get("lines"), rec.get("observed_lines")
            hits.append({
                "path": path,
                "expected_lines": exp_l,
                "observed_lines": obs_l,
                # §17.978 — a directive-ready sentence. Without it this function
                # was dead in production: the render block inlined its own sha
                # comparison, and only the TESTS called this, which made it look
                # wired when nothing but the suite ever ran it.
                "detail": (
                    f"`{path}` was pasted back and does NOT match what you "
                    f"wrote"
                    + (f" ({obs_l} lines on disk vs {exp_l} written)"
                       if isinstance(exp_l, int) and isinstance(obs_l, int) else "")
                    + "."),
            })
    return hits


def find_size_mismatches(state: dict | None) -> list[dict]:
    """Files whose measured size is not the size the engine wrote.

    A SHORT file is the §17.962 signature — a clipped paste. A file that is
    merely different is still wrong, and either way the contents cannot be
    trusted by anything downstream.
    """
    hits: list[dict] = []
    for path, rec in (state or {}).items():
        if not isinstance(rec, dict):
            continue
        exp, obs = rec.get("expected"), rec.get("observed")
        if isinstance(exp, int) and isinstance(obs, int) and exp != obs:
            hits.append({
                "path": path, "expected": exp, "observed": obs,
                "short": obs < exp,
                "missing": exp - obs,
            })
    return hits


def render_file_writes(state: dict | None, *, node_key: str | None = None) -> str:
    """The prompt block. A record the model cannot see is not a record (§17.913).

    §17.2048 — with ``node_key`` (a prompt about one step), a file that is not
    this step's (``step_file_state``) is listed as context — which step wrote
    it, what was measured — WITHOUT the rewrite imperative. Live, RDV80's fix
    prompt carried "rewrite it in pieces before drawing any conclusion" for
    `/etc/pve/firewall/cluster.fw`, a file another step wrote days earlier.
    Without ``node_key`` the block is unchanged.
    """
    rows = [(p, r) for p, r in (state or {}).items()
            if isinstance(r, dict) and isinstance(r.get("expected"), int)]
    if not rows:
        return ""
    lines = ["### FILES THIS SESSION WROTE (byte counts are exact — the engine "
             "composed these files, so a different size on disk means the write "
             "did not land whole):"]
    for path, rec in rows[-10:]:
        exp, obs = rec["expected"], rec.get("observed")
        if node_key and not _file_is_this_steps(rec, str(node_key)):
            _by = (f"written by step {rec['node_key']}" if rec.get("node_key")
                   else "written by an earlier step (not recorded which)")
            if rec.get("sha") and rec.get("sha") == rec.get("observed_sha"):
                _meas = "; VERIFIED CORRECT on disk — do not rewrite it"
            else:
                _meas = (f"; measured {obs} bytes when last checked"
                         if isinstance(obs, int) and obs != exp else "")
            lines.append(
                f"- `{path}` — {_by}, not this step ({exp} bytes{_meas}). "
                "Context only: this step neither wrote nor measured it, so do "
                "not rewrite it or name it as this step's cause unless this "
                "step's own output points at it.")
            continue
        # §17.967 — a content match is stronger evidence than any byte count and
        # is stated first, because it is the fact that ends the rewrite loop.
        if rec.get("sha") and rec.get("sha") == rec.get("observed_sha"):
            lines.append(
                f"- `{path}` — **VERIFIED CORRECT on disk.** The operator pasted "
                "this file back and it matches what you wrote, exactly. Do NOT "
                "rewrite it, do not re-send it in pieces, and do not treat it as "
                "a suspect. Whatever symptom remains has a different cause — "
                "look at the OTHER files and services this session set up, and "
                "at how they agree with each other.")
            continue
        if rec.get("sha") and rec.get("observed_sha"):
            lines.append(
                f"- `{path}` — pasted back and it does NOT match what you wrote "
                f"({rec.get('observed_lines')} lines on disk vs {rec.get('lines')} "
                "written). Rewrite it in pieces.")
            continue
        if not isinstance(obs, int):
            lines.append(f"- `{path}` — should be {exp} bytes (not yet checked)")
        elif obs == exp:
            lines.append(f"- `{path}` — {exp} bytes, VERIFIED intact")
        else:
            lines.append(
                f"- `{path}` — should be {exp} bytes, measured **{obs}**. "
                f"{'TRUNCATED, missing ' + str(exp - obs) + ' bytes' if obs < exp else 'WRONG SIZE'}. "
                "Its contents are not what you wrote; rewrite it in pieces "
                "before drawing any conclusion from how the program behaves.")
    return "\n".join(lines)


def find_verified_file_rewrites(text_out: str, verified: list[str] | None) -> list[dict]:
    """§17.967 — a draft that rewrites a file already proven correct.

    Live, three turns in a row (1754, 1756, 1760) re-sent `App.jsx` after the
    operator had pasted it back intact. Each rewrite cost a full turn, taught
    the operator nothing, and left the real cause — a backend returning an
    object where the frontend calls `.find` — untouched in two files the engine
    had itself written.

    Rewriting a verified file is not a judgement call the model gets to make:
    the content matched by hash. This is the deterministic backstop behind the
    ledger's prose, in the §17.882 tradition — prompt rules get ignored.
    """
    hits: list[dict] = []
    if not verified or not (text_out or "").strip():
        return hits
    for path in verified:
        # Only a WRITE counts. `cat <path>` to inspect it is entirely fine.
        if re.search(r"\b(?:cat|tee)\s*>>?\s*\"?" + re.escape(path), text_out or ""):
            hits.append({"path": path})
    return hits
