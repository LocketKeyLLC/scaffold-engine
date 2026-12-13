"""§17.1967 — a test that ran and found faults is done, with its findings; a test whose own commands broke is failed.

Live (panel job 7cc2a7ac, 2026-11-20): T15 "Browser-test page sections" ran its Playwright script, which printed ten
`PASS` lines, two `FAIL … stuck on "Loading"` lines and "=== 10 of 12 sections passed ===", and exited 1 -- because it
found two faults. T17 (use the panel's media and engine controls once) added the movie, then the engine control answered
`curl: (22) … error: 500` -- the fault it was there to find. T9 "Curl API routes direct" (to "isolate Caddy vs backend
faults") printed `200` for eleven routes and `000` for five. All three were recorded `failed`; the job blocked behind
them, and the operator skipped each one by hand so that the steps that compile, diagnose and fix (T18, T19, F1–F4)
could run on what the tests had found.

A test's job is to find out. One that ran and reported faults did its job: it is recorded `done`, its findings in a
`## Findings` section of the record (which `_result_of` hands every step downstream) and in its
`last_verification_reason`, which begins `done with findings` -- the mark §17.1644's "only if T… found failures" reads as
a failure found, so a fix step conditional on this test still runs.

Narrow on purpose, so no real failure passes as a finding:
- the step must DECLARE that it tests (title "test …"/"browser-test …"/"exercise …", after an optional `<place>:`, or
  text that says it finds/isolates/reports faults, or "Report pass/fail") -- never a bare "verify"/"check"/"confirm",
  which gates what comes after;
- the run must show the test WORKING: at least one probe passed AND at least one found a fault. A test whose every probe
  failed (wrong address, dead credential, the tool missing) cannot be told from a broken test, and stays failed;
- the command that stopped the block must itself carry the fault (an HTTP error, a `FAIL` line, a timeout) and exit the
  way a test reports one (1, or curl's 22/28);
- nothing in the run may show the test's own tooling breaking (command not found, a syntax error, a missing module,
  permission denied, a refused credential), and a run the engine already distrusts (a dropped response, a refusal, a cut
  script, a repeated failure, checks that printed nothing, a missing "Done when" print) is never rescued here.

§17.1980 — a probe that ran in a VM through `qm guest exec` is judged like any other. The host exits 0 and answers JSON,
and the guest's exit and output are inside it. Live (same job, ADD6 "exercise the Palworld settings control"): GET, PUT
and GET answered 200, then `qm guest exec 106 -- cmp <settings> <its copy>` answered `"exitcode" : 1`, `cmp: EOF on …
after byte 3636`. The panel's save had dropped the file's last newline, and nothing read that as a fault, so the step
stayed failed. A comparison (`cmp`/`diff`) exiting 1 is a difference found, and 0 is a match. One that differs right
after the step's OWN copy of the same file is the test's tooling failing, and it never counts as a finding.
"""
from __future__ import annotations

import json
import re
from typing import Optional

#: the mark at the head of a done-with-findings record's last_verification_reason (read by conditional_steps)
FINDINGS_MARK = "done with findings"

_PLACE = r"\s*(?:[^:\n]{1,60}:\s*)?"
#: "Test …", "Proxmox host: browser-test …", "Smoke-test …", "Exercise the Palworld start/stop control …",
#: "Use the panel's controls once and confirm each effect"
_TEST_TITLE_RE = re.compile(
    _PLACE + r"(?:(?:browser|smoke|load|stress|e2e|end-to-end|api|ui|route)[- ])?tests?\b(?!\s+(?:file|data|user|account)s?\b)"
    r"|" + _PLACE + r"exercise\b"
    r"|" + _PLACE + r"use\b[^\n]{0,120}\bconfirm\s+(?:each|the|its)\s+effects?\b", re.I)
#: the step's own words say its purpose is to find faults: "to isolate Caddy vs backend faults", "report what fails"
_FINDS_FAULTS_RE = re.compile(
    r"\b(?:find|finds|isolate|locate|surface|report|record|list)\b(?:\s+[\w/.'-]+){0,4}?\s+"
    r"(?:faults?|failures?|what\s+(?:fails|failed|breaks|is\s+broken)|which\s+(?:\w+\s+){0,2}fail(?:ed)?|"
    r"pass/fail|PASS/FAIL)\b", re.I)


def finds_faults(node: Optional[dict]) -> bool:
    """§17.1967 — does the step declare that its purpose is to test, i.e. to find faults? Its title leads with a test
    verb (after an optional `<place>:`), or its own words -- before its "Done when" -- say it finds or reports faults."""
    title = str((node or {}).get("title") or "")
    if _TEST_TITLE_RE.match(title):
        return True
    text = " ".join(str((node or {}).get(k) or "") for k in ("title", "description", "prompt_template"))
    work = re.split(r"\bDone when\b", text, maxsplit=1, flags=re.I)[0]
    return bool(_FINDS_FAULTS_RE.search(work))


#: the test's OWN tooling broke: what it printed is not a finding about the thing under test
_BROKE_RE = re.compile(
    r"command not found|syntax error|unexpected (?:token|EOF|end of file)|unbound variable|bad substitution|"
    r"No such file or directory|Cannot find module|ERR_MODULE_NOT_FOUND|ModuleNotFoundError|ImportError|"
    r"Executable doesn't exist|browserType\.launch|Traceback \(most recent call last\)|"
    r"\b[Pp]ermission denied\b|Operation not permitted|Could not resolve host|"
    r"returned error: 40[137]\b|\bUsage: |\b(?:TypeError|ReferenceError|SyntaxError|Uncaught)\b|"
    r"^\s+at .+:\d+:\d+\)?$|"
    r"QEMU guest agent is not running|guest-exec\b[^\n]{0,80}\bfailed|\bAgent error\b|\bVM \d+ (?:is )?not running", re.I | re.M)
_FAIL_LINE_RE = re.compile(r"^\s*(?:FAIL(?:ED)?|✗|❌)\b.*$", re.M)
_PASS_LINE_RE = re.compile(r"^\s*(?:PASS(?:ED)?|OK|✓|✅)\b", re.M)
#: "=== 10 of 12 sections passed ===", "3/5 passed"
_OF_PASSED_RE = re.compile(r"\b(\d+)\s*(?:of|/)\s*(\d+)\b[^\n]{0,40}\bpass(?:ed)?\b", re.I)
#: pytest's "2 failed, 9 passed"
_PYTEST_RE = re.compile(r"\b(\d+) failed\b[^\n]*?\b(\d+) passed\b|\b(\d+) passed\b[^\n]*?\b(\d+) failed\b")
_CURL_ERR_RE = re.compile(r"curl: \(22\)[^\n]*?error:?\s*(\d{3})")
#: §17.2443 — a response's own status line (`curl -i`/`-I`/`-v` print it; `< ` is -v's prefix)
_STATUS_LINE_RE = re.compile(r"^\s*(?:<\s*)?HTTP/\d(?:\.\d)?\s+(\d{3})\b")
#: a code a `-w '%{http_code}'` printed: a token on its own (`health 503 0.004s`, `label: HTTP 200`, `200`)
_WRITTEN_CODE_RE = re.compile(r"(?:^|\s)(000|[1-5]\d\d)(?=\s|$)")
#: ... and, when the output also carries headers (`-i` with `-w`), only a line that is the code alone
_BARE_CODE_LINE_RE = re.compile(r"^\s*(000|[1-5]\d\d)\s*$")
#: the command prints response headers: their numbers (`Content-Length: 245`) are not statuses
_SHOWS_HEADERS_RE = re.compile(r"\s-[a-zA-Z]*[iIv]\b|--include\b|--head\b|--verbose\b")
_WRITES_OUT_RE = re.compile(r"http_code|--write-out|\s-w\s|\s-[a-zA-Z]*w\b")
_HTTP_PROBE_RE = re.compile(r"\b(?:curl|wget|http)\b")
_WRITES_CODE_RE = re.compile(r"http_code|--write-out|\s-w\s|\s-[a-zA-Z]*[iI]\b")
_FAILS_ON_HTTP_RE = re.compile(r"--fail(?:-with-body)?\b|\s-[a-zA-Z]*f[a-zA-Z]*\b")
#: how a test reports a fault: 1 (a test runner's "some failed"), curl's 22 (HTTP error) and 28 (timed out)
_REPORTING_EXITS = {1, 22, 28}


#: §17.1980 — `qm guest exec <vmid> -- <cmd>` exits 0 on the host and answers JSON; the guest's own exit and output are
#: inside it (`"exitcode" : 1`, `"out-data"`, `"err-data"`)
_GUEST_EXEC_RE = re.compile(r"(?<![\w./-])qm\s+guest\s+exec\s+\d+\s+(?:--\s+)?")
#: a comparison: exit 1 says the two differ (a finding), 0 says they match; anything else is the tool's own trouble
_COMPARE_RE = re.compile(r"^\s*(?:sudo\s+)?(?:cmp|diff)\b")


def _in_the_guest(e: dict) -> dict:
    """§17.1980 — the guest's own command, exit and output when ``e`` is a `qm guest exec` that ran to the end, so the
    probe inside is judged like any other; anything else (not that envelope, the agent down, still running) is
    returned as it is."""
    cmd = str(e.get("command") or "")
    m = _GUEST_EXEC_RE.search(cmd)
    if not m:
        return e
    try:
        d = json.loads(str(e.get("output") or ""))
    except (ValueError, TypeError):
        return e
    if not isinstance(d, dict) or not isinstance(d.get("exitcode"), int) or d.get("exited") in (0, False):
        return e
    out = str(d.get("out-data") or "")
    err = str(d.get("err-data") or "")
    inner = cmd[m.end():].strip().rstrip("'\"")
    return {**e, "command": inner, "exit": d["exitcode"],
            "output": (out.rstrip("\n") + "\n" + err) if out and err else (out or err)}


_COPY_RE = re.compile(r"^\s*(?:sudo\s+)?(?:cp|install|rsync|mv|dd|tee)\b")
_PATH_RE = re.compile(r"(?<![\w:])/[\w./@+-]+")


def _checks_its_own_copy(executed: list[dict]) -> bool:
    """§17.1980 — a comparison that differs right after the step's OWN copy of the same file checks the step's own
    work: that difference is the test's tooling failing (a copy that did not land), never a finding about the thing
    under test."""
    inner = [_in_the_guest(e) for e in executed]
    for prev, cur in zip(inner, inner[1:], strict=False):
        c = str(cur.get("command") or "")
        if _COMPARE_RE.match(c) and cur.get("exit") == 1 and _COPY_RE.match(str(prev.get("command") or "")):
            if set(_PATH_RE.findall(c)) & set(_PATH_RE.findall(str(prev.get("command") or ""))):
                return True
    return False


def _judge_code(code: str) -> Optional[bool]:
    """True = the probe passed, False = it found a fault, None = says nothing (401/403 are the test's own access)."""
    c = int(code)
    if c == 0 or c >= 500 or c in (404, 405, 408):
        return False
    if 200 <= c < 400:
        return True
    return None


def _probe(e: dict) -> tuple[list[str], list[str]]:
    """What one command shows: ``(passes, faults)``, each a short line."""
    e = _in_the_guest(e)
    cmd, out = str(e.get("command") or ""), str(e.get("output") or "")
    passes, faults = [], []
    if _COMPARE_RE.match(cmd) and e.get("exit") in (0, 1):
        if e["exit"] == 1:
            faults.append(f"`{cmd[:100]}` found a difference: {out.strip()[-160:]}")
        else:
            passes.append(f"`{cmd[:100]}` matched")
    for m in _FAIL_LINE_RE.finditer(out):
        faults.append(m.group(0).strip()[:200])
    passes += [m.group(0).strip() for m in _PASS_LINE_RE.finditer(out)]
    for m in _OF_PASSED_RE.finditer(out):
        n, total = int(m.group(1)), int(m.group(2))
        if 0 < n < total:
            passes.append(m.group(0).strip())
            faults.append(m.group(0).strip()[:200])
    for m in _PYTEST_RE.finditer(out):
        failed, passed = (m.group(1), m.group(2)) if m.group(1) else (m.group(4), m.group(3))
        if int(failed) and int(passed):
            passes.append(m.group(0).strip())
            faults.append(m.group(0).strip()[:200])
    if _HTTP_PROBE_RE.search(cmd):
        exit_ = e.get("exit")
        err = _CURL_ERR_RE.search(out)
        if err and _judge_code(err.group(1)) is False:
            faults.append(f"`{cmd[:100]}` answered HTTP {err.group(1)}: {out.strip()[-160:]}")
        elif exit_ == 28 and not _WRITES_CODE_RE.search(cmd):            # a written-out code line says it already
            faults.append(f"`{cmd[:100]}` timed out: {out.strip()[-160:]}")
        elif exit_ == 0 and _FAILS_ON_HTTP_RE.search(cmd) and not _WRITES_CODE_RE.search(cmd):
            passes.append(f"`{cmd[:100]}` answered")
        if _WRITES_CODE_RE.search(cmd):
            # §17.2443 — with headers in the output only a status line is a status; a written-out code is read as a
            # token only when no header can be on the line (`Content-Length: 245` was read as a passing probe)
            headers, written = bool(_SHOWS_HEADERS_RE.search(cmd)), bool(_WRITES_OUT_RE.search(cmd))
            for ln in out.splitlines():
                if len(ln) > 200:
                    continue
                m = (_STATUS_LINE_RE.search(ln)
                     or (written and (_BARE_CODE_LINE_RE if headers else _WRITTEN_CODE_RE).search(ln)))
                if not m:
                    continue
                verdict = _judge_code(m.group(1))
                if verdict is True:
                    passes.append(ln.strip())
                elif verdict is False:
                    faults.append(ln.strip())
    return passes, faults


def findings_of_a_run(node: Optional[dict], executed: list[dict], refuted: Optional[list[dict]] = None,
                      not_run: Optional[list[str]] = None) -> tuple[str, str]:
    """§17.1967 — for a run the engine would record failed: ``(findings section, reason)`` when it is a test that ran
    and found faults, else ``("", "")`` and the failure stands. See the module docstring for every condition."""
    if not finds_faults(node) or not executed:
        return "", ""
    if any(e.get("refused") or e.get("unreachable") for e in executed):
        return "", ""
    if any(_BROKE_RE.search(str(e.get("output") or "")) or _BROKE_RE.search(str(_in_the_guest(e).get("output") or ""))
           for e in executed):
        return "", ""
    if _checks_its_own_copy(executed):
        return "", ""
    # a check that printed nothing (§17.1738) or a "Done when" print that never came (§17.1630) is not a finding:
    # nothing was read, so nothing was found (§17.2106: nor is a read that printed nothing)
    if any((v or {}).get("kind") in ("blank", "done_when_print", "empty_read") for v in refuted or []):
        return "", ""
    stop = [e for e in executed if not e.get("ok") and not e.get("informational")]
    passes: list[str] = []
    faults: list[str] = []
    for e in executed:
        p, f = _probe(e)
        passes += p
        faults += f
    if stop:
        last = stop[-1]
        if last is not executed[-1] or last.get("exit") not in _REPORTING_EXITS or not _probe(last)[1]:
            return "", ""
    elif not refuted:
        return "", ""                        # nothing said the run failed: not this rule's to settle
    if not passes or not faults:
        return "", ""
    faults = list(dict.fromkeys(faults))
    lines = [f"- {f}" for f in faults[:20]] + ([f"- … and {len(faults) - 20} more"] if len(faults) > 20 else [])
    lines += [f"- the step's own check: {str(v.get('reason') or v.get('claim') or '')[:240]}" for v in (refuted or [])[:3]]
    if not_run:
        lines.append("- not run, because the block stopped on the fault above: "
                     + "; ".join(f"`{c[:80]}`" for c in not_run[:5]))
    section = ("## Findings — the test ran and found faults (§17.1967)\n\n"
               f"This step tests, and it worked: {len(passes)} probe(s) passed and {len(faults)} found a fault. It is "
               "recorded done WITH these findings -- they are what the steps after it fix:\n" + "\n".join(lines))
    reason = (f"{FINDINGS_MARK} — the test ran ({len(passes)} passed) and found {len(faults)} fault(s): "
              + "; ".join(faults[:3]))[:1000]
    return section, reason
