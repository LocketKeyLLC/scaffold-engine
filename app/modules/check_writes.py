r"""§17.1659 — a CHECK step does not change what it checks.

Live (job 5db1b088 T18 "Verify qBittorrent's network interface is wg0", 2026-10-18): the draft logged in and POSTed
`/api/v2/app/setPreferences` with `{"outgoing_interface":"wg0"}` -- a verify that would have WRITTEN the setting it was
asked to confirm (and with a key qBittorrent does not have), so a pass would prove nothing and a wrong value would have
been written to the download client behind the VPN kill-switch.

A step whose title leads with verify / check / confirm / test / validate is refused when a command sends a changing
request (POST/PUT/PATCH/DELETE, a request body). Requests that only ask the service to test itself or open a session
are not changes: `…/test`, `…/testall`, `…/auth/login`, `…/login`.
"""
from __future__ import annotations

import re
from typing import Optional

# §17.1739 — Jellyfin's `/Users/AuthenticateByName` opens a session like `/login`: a login test POSTs it and changes
# no setting (live, job 7d30fe4f T7 "Verify mark authentication").
_EXEMPT_URL_RE = re.compile(r"/(?:test|testall|auth/login|login|Users/AuthenticateByName)\b", re.I)
#: §17.2334 — an *arr `/api/vN/command` POST RUNS a job (RenameSeries, Backup, DeleteSeries …): exempt only a command
#: that checks and changes nothing
_ARR_COMMAND_RE = re.compile(r"/api/v\d+/command\b", re.I)
_READ_ONLY_ARR_COMMANDS = frozenset({"checkhealth"})
_COMMAND_NAME_RE = re.compile(r"""\\?["']name\\?["']\s*:\s*\\?["'](\w+)""")


def a_check_that_writes(commands: list[str], node: Optional[dict]) -> list[dict]:
    from app.modules.step_classify import _LEADING_OBSERVE_RE
    from app.modules.supervised_runs import _SENDS_A_CHANGE_RE, _strip_comment_shell
    title = str((node or {}).get("title") or "")
    if not _LEADING_OBSERVE_RE.match(title):
        return []
    from app.modules.assist_supervised import split_segments
    for c in commands or []:
        for ln in re.sub(r"\\\r?\n[ \t]*", " ", str(c)).splitlines():
            # §17.2334 — each command of the line on its own: the LAST URL of the whole line exempted an earlier write
            # (`curl -X POST …/setPreferences -d … && curl …/auth/login`, the T18 shape this module exists for)
            for code in split_segments(_strip_comment_shell(ln)):
                m = _SENDS_A_CHANGE_RE.search(code)
                if not m:
                    continue
                urls = re.findall(r"https?://[^\s'\"]+", code)      # the TARGET is the last URL (a Referer header comes first)
                # §17.1672b — a program that calls its API by PATH (`api('/api/v1/indexer/test','POST',ix)`) names its
                # target as the quoted path in the call itself (live, T16's Prowlarr test was refused as a write)
                urls = urls or re.findall(r"[\"'](/[\w./-]+)[\"']", m.group(0))
                if urls and _EXEMPT_URL_RE.search(urls[-1]):
                    continue
                if urls and _ARR_COMMAND_RE.search(urls[-1]) and all(
                        n.lower() in _READ_ONLY_ARR_COMMANDS for n in (_COMMAND_NAME_RE.findall(code) or ["?"])):
                    continue
                return [{"command": str(c)[:200], "why": (
                    f"\"{title}\" is a CHECK, and this command CHANGES what it checks (it sends "
                    f"{(m.group(0) or 'a request body').strip()[:40]}): a pass would only prove the step's own write, and "
                    "a wrong value would land on the machine (live, T18's verify POSTed qBittorrent's setPreferences). "
                    "Read the setting back instead -- the config file, or the API's GET (§17.1659).")}]
    return []
