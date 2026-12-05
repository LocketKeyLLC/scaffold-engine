"""§17.2083 — "are the keys stored?" is read from the secret store, never asked.

Live (job 5b4880c0, 2026-11-29): the paper-trading lab parked at `awaiting_decision` on "Are the end-to-end paper trade
keys stored in the engine's secrets?", and the framed options had the operator vouch that `ALPACA_API_KEY_ID` and
`ALPACA_API_SECRET_KEY` exist under exactly those names. The engine holds that answer: `runner_secrets` is its own
table, and the lab's fill tracker re-reads those names on a timer. A value the engine holds is read, not asked
(§17.2080's precedent: missing keys BLOCK, they do not ask).

One rule for every question of that shape (no service, no job special-cased):

  - the question: a decision step whose title asks whether secrets / keys / tokens / credentials are stored;
  - the names it is about: the UPPER_SNAKE names its own text carries (§17.2093: those ARE the set -- the job's other
    secrets are not added); only a step naming none falls back to the secrets the job's code reads through
    `values_for` (`engine_plan.secrets_the_code_reads`), narrowed to the services the step's words name
    (`about_the_step`) -- none of them named -> no names, and the step is asked as before;
  - the reading: which of those names `runner_secrets` holds, by NAME -- no value is read, decrypted, logged or
    returned, here or in anything this module writes.

All stored -> the step is met on the engine's own reading (`met_record` names the names). Some missing -> the job
parks on a block naming exactly the missing names and where they go (`block_frame`); storing a secret re-reads every
such block (`decision_pause.recheck_secret_waits`), and the step clears the moment the last name is stored. A step
the engine cannot name any secret for is asked as before: an empty reading is not "met".

§17.2093 — live (5b4880c0 T10, 2026-11-30): the step's own text names `ALPACA_API_KEY_ID`, `ALPACA_API_SECRET_KEY`;
the old rule added every secret the JOB's code reads, so the paper trade waited on `REDDIT_CLIENT_ID`,
`REDDIT_CLIENT_SECRET`, `REDDIT_USERNAME` (read by the Reddit ingestion, which the trade is not) and listed
`SEC_CONTACT_EMAIL` too. A step waits on the names it is about. A parked frame's stored `names` is never trusted: the
names are re-derived from the step's text the frame carries (`names_asked` on the frame, the engine's own block text
excluded), so a frame parked over-wide is narrowed on the next recheck or boot.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("scaffold")

KIND = "secrets"
WHERE = "the Machines page → Secrets"
CHECK_AGAIN = "Check again"

_CRED = r"(?:secrets?|keys?|tokens?|credentials?|passwords?|api[ -]?keys?)"
_STORED = r"(?:stored|saved|set(?:\s+up)?|present|in\s+place|configured|added|entered|available)"
_NAME = r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+"
#: a question about whether named values are already held: "Are the … keys stored in the engine's secrets?", "Has the
#: operator stored the Reddit credentials?", "Is ALPACA_API_KEY_ID set?", "Confirm the API keys are saved"
_ASKS_STORED_RE = re.compile(
    rf"^\s*(?:are|is|have|has|were|was|confirm|verify|check)\b[^?]{{0,160}}?"
    rf"(?:\b{_CRED}\b[^?]{{0,100}}?\b{_STORED}\b|\b(?:stored|saved|added|entered)\b[^?]{{0,80}}?\b{_CRED}\b"
    rf"|\b{_NAME}\b[^?]{{0,60}}?\b{_STORED}\b)", re.I)
#: a CHOICE about secrets is the operator's to make ("Should the key be stored in Vault or the engine?")
_CHOICE_RE = re.compile(r"\b(?:which|where|how|should|whether|or)\b", re.I)
_NAME_RE = re.compile(rf"(?<![<\w])({_NAME})\b(?!>)")
#: words of the engine's own notes that look like a name and are not one (`_KEYS_NOTE`: "the UPPER_SNAKE names …")
_NOT_NAMES = frozenset({"UPPER_SNAKE", "UPPER_SNAKE_CASE", "SNAKE_CASE"})


def asks_if_stored(node: dict | None) -> bool:
    """Does this step ask the operator whether secrets are stored (not which, where or how to store them)?"""
    from app.modules import operator_ask
    if operator_ask.fixed_options(node):            # §17.1764 — engine code's own question keeps its own options
        return False
    title = str((node or {}).get("title") or "")
    return bool(_ASKS_STORED_RE.search(title)) and not _CHOICE_RE.search(title)


#: first segments that name no service ("API_KEY", "SECRET_TOKEN"): a step saying "API keys" is not about them
_GENERIC_PREFIXES = frozenset({"API", "KEY", "KEYS", "SECRET", "SECRETS", "TOKEN", "AUTH", "APP", "USER", "PASSWORD",
                               "ACCESS", "CLIENT", "PRIVATE", "PUBLIC", "DEFAULT", "THE"})


def _step_text(node: dict | None) -> str:
    """The step's own words. A parked secrets block's `question`/`detail` are the engine's text, not the step's --
    reading names from them would cite the engine's last (possibly over-wide) answer back to itself (§17.2093)."""
    n = node or {}
    keys = ("title", "description", "prompt_template") + (() if n.get("kind") == KIND else ("detail",))
    return " ".join(str(n.get(k) or "") for k in keys)


#: §17.2119 — the shape of a credential's NAME. Every UPPER_SNAKE word used to count as a secret to wait on, so a
#: keys question whose text also said "see FILL_INTERVAL_SEC" waited forever on a value nobody stores.
_CRED_NAME_RE = re.compile(
    r"(?:^|_)(?:KEY|KEYS|TOKEN|SECRET|PASSWORD|PASSWD|PASS|PW|PASSPHRASE|CREDENTIALS?|USERNAME|USER|DSN|PAT)$"
    r"|_(?:KEY|CLIENT|ACCOUNT|APP|API)_ID$|(?:^|_)(?:API_KEY|SECRET|TOKEN|PASSWORD)_")


def _all_names(node: dict | None) -> list[str]:
    from app.modules.runner_secrets import valid_name
    return [n for n in dict.fromkeys(_NAME_RE.findall(_step_text(node))) if valid_name(n) and n not in _NOT_NAMES]


def names_in_text(node: dict | None, code_names: list[str] | None = None) -> list[str]:
    """The secret names the step's own words carry, in order (placeholders like `<JELLYFIN_API_KEY>` are not names).
    §17.2119 — a name counts when it is credential-shaped (`…_API_KEY`, `…_SECRET`, `…_KEY_ID`) or the job's code
    reads it as a secret (`code_names`); any other UPPER_SNAKE word (a setting, a constant) is not waited on."""
    code = set(code_names or [])
    return [n for n in _all_names(node) if _CRED_NAME_RE.search(n) or n in code]


async def names_the_code_reads(db: AsyncSession, job_id: str) -> list[str]:
    """Every secret the job's code reads through `values_for` -- the names §17.1907's answer check refuses on."""
    from app.modules import engine_plan, engine_source
    return engine_plan.secrets_the_code_reads(engine_source.job_files(await engine_source.code_rows(db, job_id)))


def about_the_step(node: dict | None, code_names: list[str]) -> list[str]:
    """§17.2093 — of the secrets the job's code reads, the ones a step that names none is about: those whose service
    (the name's first segment, `REDDIT` of `REDDIT_CLIENT_ID`) the step's words name ("Has the operator stored the
    Reddit credentials?"). A generic first segment (`API_KEY`) names no service. Nothing matched -> [] (asked).
    Not the code of the steps it depends on or gates: a keys question sits after the delivery step, which depends on
    every step of the job, so that set is the whole job again."""
    words = set(re.findall(r"[a-z0-9]+", _step_text(node).lower()))
    out: list[str] = []
    for n in code_names:
        svc = n.split("_", 1)[0]
        if svc not in _GENERIC_PREFIXES and svc.lower() in words and n not in out:
            out.append(n)
    return out


def names_for(node: dict | None, code_names: list[str]) -> list[str]:
    """§17.2093 — the names a stored-question waits on, pure: the step's own names when it names any (the code-read
    names are not added), else the code-read names narrowed to the step (`about_the_step`); [] for any other step."""
    if not asks_if_stored(node):
        return []
    return names_in_text(node, code_names) or about_the_step(node, code_names)


async def names_asked(db: AsyncSession, job_id: str, node: dict | None) -> list[str]:
    """The secret names a stored-question is about (`names_for`), or [] for any other step (or one no name can be
    found for). The job's code is read only for a step whose own text names no secret (§17.2093)."""
    if not asks_if_stored(node):
        return []
    own = names_in_text(node)
    if own and len(own) == len(_all_names(node)):   # every name it carries is credential-shaped: no code read needed
        return names_for(node, [])
    try:                                            # §17.2119 — a name of another shape counts if the code reads it
        return names_for(node, await names_the_code_reads(db, job_id))
    except Exception as exc:                        # no name -> the step is asked as before; the miss is logged
        logger.error("secret_question_code_names_failed job=%s node=%s err=%r", job_id,
                     (node or {}).get("node_key"), exc)
        return names_for(node, []) if own else []


async def names_waited_on(db: AsyncSession, job_id: str, asked: dict | None) -> list[str]:
    """§17.2093 — the names a PARKED frame waits on, re-derived from the step's text it carries (`names_asked`), never
    its stored `names`: a frame parked when every secret the job's code reads was added keeps that over-wide list
    until this re-derives it. Only a frame that does not carry the step's body (no description, no prompt -- nothing
    to re-derive from) and whose title names none keeps its stored `names`."""
    a = asked or {}
    names = await names_asked(db, job_id, a)
    if names or any(str(a.get(k) or "").strip() for k in ("description", "prompt_template")):
        return names
    return [str(n) for n in (a.get("names") or []) if n]


async def reading(db: AsyncSession, names: list[str]) -> dict[str, list[str]]:
    """``{"names", "stored", "missing"}`` -- by name only."""
    from app.modules.runner_secrets import stored_names
    have = await stored_names(db, names)
    return {"names": list(names), "stored": [n for n in names if n in have], "missing": [n for n in names if n not in have]}


def met_record(names: list[str]) -> str:
    """The step's output when every name is stored -- the names, never a value."""
    return (f"Met on the engine's own reading (§17.2083): the secrets {', '.join(names)} are stored in the engine's "
            f"secrets ({WHERE}). Read by name only; no value was read.")


def block_frame(node: dict, read: dict[str, Any]) -> dict:
    """The frame of a stored-question with names missing: what to store and where; nothing to vouch for."""
    missing, stored = list(read.get("missing") or []), list(read.get("stored") or [])
    detail = (f"The engine reads this from its own secret store, by name only. Not stored yet: {', '.join(missing)}. "
              f"Store {'each' if len(missing) > 1 else 'it'} on {WHERE}, under exactly that name"
              + (f" (already stored: {', '.join(stored)})" if stored else "")
              + ". The step clears by itself when the last one is stored; nothing here asks you to confirm it.")
    return {
        "question": f"Store {', '.join(missing)} on {WHERE} -- the run waits on {'them' if len(missing) > 1 else 'it'}.",
        "detail": detail,
        "options": [{"label": CHECK_AGAIN, "fit": "after storing them", "tradeoff": "re-reads the secret store"}],
        "suggested": "",
        "why": "",
        "framed": False,                 # the UI shows the detail
        "kind": KIND,
        "names": list(read.get("names") or []),
        "missing": missing,
    }


#: the keys of a parked frame a redraw replaces -- every key `block_frame` sets, so nothing of a vouch frame drawn before
#: §17.2083 (its options, its `suggested` "Both are stored now", its `why`) survives under the block (§17.2090)
FRAME_KEYS = ("question", "detail", "options", "suggested", "why", "framed", "kind", "names", "missing")


def is_secrets_wait(asked: dict | None) -> bool:
    """A parked frame that is (or, parked before §17.2083, should have been) a secrets block."""
    a = asked or {}
    if a.get("kind") == KIND:
        return True
    return a.get("kind") not in ("run", "yours") and not a.get("fixed") and asks_if_stored(a)
