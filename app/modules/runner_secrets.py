"""§17.1193 — named values the engine holds on the operator's behalf.

§17.1191 refused to hold a password at all: the operator had to write it into
a file on the target machine by hand. That was stricter than the tools this
engine is measured against — Ansible Vault, GitHub Actions secrets, Jenkins
credentials, Vault — every one of which stores the value centrally, encrypted,
and injects it at run time. It also pushed a manual file edit onto the operator
for something a form does everywhere else.

The property §17.1191 actually bought is separable from where the value lives:

    the value must never enter the command string, the approval it is signed
    with, the runner's log line, or the target's process table.

That is delivered by sending it OUT OF BAND to the runner, which binds it to a
`$NAME` reference in the approved command and injects it as an environment
variable — exactly GitHub Actions' model. So the engine may hold it, and the
operator may simply be asked.

At rest: Fernet, the same derivation as `provider_connections` (see
`app/utils/secrets.py`). The plaintext leaves this module only on the path to
a runner — never into an API response, a transcript, a prompt or a log line —
§17.1463: except a value marked `for_operator` (the operator's own login), which
`reveal` returns to the operator who asks, recorded each time.
"""
from __future__ import annotations

import logging
import re
from typing import Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules import audit as _audit

logger = logging.getLogger("scaffold")

NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


def valid_name(name: str) -> bool:
    return bool(NAME_RE.match(str(name or "")))


#: §17.2118 — the only NAME shape a login has (the same one `machine_values.logins_from_held` presents):
#: an API key, a token or a secret is a service's, never the operator's, whatever its hint says.
_LOGIN_NAME_RE = re.compile(r"(?:^|_)(?:PASSWORD|PASSWD|PASS)$")


def implied_for_operator(name: str, hint: str) -> bool:
    """§17.1463/§17.2118 — a value the ENGINE stores (no explicit choice) is the operator's login only when its
    NAME is a password's and its hint calls it a login. Before, the word "login" anywhere in a hint did it: an
    LLM-drafted hint "the key Sonarr uses to log in to Prowlarr"-style made an API key revealable."""
    return bool(_LOGIN_NAME_RE.search(str(name or ""))) and bool(re.search(r"\blogin\b", hint or "", re.I))


async def set_secret(db: AsyncSession, name: str, value: str, *,
                     runner: Optional[str] = None, hint: str = "", owner: Optional[str] = None,
                     for_operator: Optional[bool] = None) -> dict:
    """Store (or replace) one value. Returns the row WITHOUT the value. §17.1463 — `for_operator` marks the
    operator's own login (shown to them on request); anything else never comes back out.

    §17.2118 — `for_operator` is the operator's EXPLICIT choice (True/False) or None. None (every engine-side
    store) decides a NEW row by `implied_for_operator` and never changes an EXISTING row's mark: a re-store by
    the engine used to overwrite it from the hint's wording, promoting or demoting a value the operator had set."""
    from app.utils.secrets import encrypt
    explicit = for_operator is not None
    mark = bool(for_operator) if explicit else implied_for_operator(name, hint)
    if not valid_name(name):
        raise ValueError("a secret name is A-Z, 0-9 and _ , starting with a letter")
    if not str(value or "").strip():
        raise ValueError("a secret needs a value")
    res = await db.execute(text("""
        INSERT INTO runner_secrets (name, value_enc, runner, hint, owner, for_operator)
        VALUES (:n, :v, :r, :h, :o, :f)
        ON CONFLICT (name) DO UPDATE
           SET value_enc = EXCLUDED.value_enc, runner = EXCLUDED.runner, hint = EXCLUDED.hint,
               for_operator = CASE WHEN :x THEN EXCLUDED.for_operator ELSE runner_secrets.for_operator END,
               updated_at = NOW()
        RETURNING for_operator
    """), {"n": name, "v": encrypt(str(value)), "r": runner, "h": (hint or "")[:200], "o": owner,
           "f": mark, "x": explicit})
    try:
        stored = res.scalar()
        mark = bool(stored) if isinstance(stored, bool) else mark
    except Exception as exc:  # noqa: BLE001 - a driver without RETURNING support: report what was asked
        from app.utils.best_effort import note_swallowed
        note_swallowed("runner_secret_returning_unread", exc, log=logger)
    await db.commit()
    logger.warning("runner_secret_set name=%s runner=%s for_operator=%s", name, runner, mark)
    await _audit.record("secret.set", target_type="secret", target_id=name,
                        detail={"runner": runner, "for_operator": mark})
    return {"name": name, "runner": runner, "hint": hint, "for_operator": mark}


async def list_secrets(db: AsyncSession) -> list[dict]:
    """Names and metadata only — this never returns a value."""
    rows = (await db.execute(text(
        "SELECT name, runner, hint, created_at, updated_at, last_used_at, for_operator, revealed_at, reveal_count "
        "FROM runner_secrets ORDER BY name"))).mappings().all()
    return [dict(r) for r in rows]


class NotForOperator(Exception):
    """A value that is not the operator's own login: it never comes back out."""


async def reveal(db: AsyncSession, name: str) -> Optional[dict]:
    """§17.1463 — the operator's own login, shown to them. None when there is no such value; NotForOperator
    when it exists but is a service's (an API key, a token): those stay write-only. Every reveal is recorded."""
    from app.utils.secrets import decrypt
    row = (await db.execute(text(
        "SELECT name, value_enc, hint, for_operator FROM runner_secrets WHERE name = :n"), {"n": name})
    ).mappings().first()
    if row is None:
        return None
    if not row["for_operator"]:
        raise NotForOperator(name)
    value = decrypt(row["value_enc"])
    await db.execute(text(
        "UPDATE runner_secrets SET revealed_at = NOW(), reveal_count = reveal_count + 1 WHERE name = :n"), {"n": name})
    await db.commit()
    logger.warning("runner_secret_revealed name=%s", name)   # the NAME, never the value
    await _audit.record("secret.reveal", target_type="secret", target_id=name)
    return {"name": row["name"], "hint": row["hint"] or "", "value": value or ""}


async def names(db: AsyncSession) -> list[str]:
    return [r["name"] for r in await list_secrets(db)]


async def stored_names(db: AsyncSession, wanted: list[str]) -> set[str]:
    """§17.2083 — which of `wanted` are stored, by NAME only: no value is selected, decrypted or touched (and
    `last_used_at` is not stamped -- nothing was used). What a "are the keys stored?" step is answered by."""
    if not wanted:
        return set()
    rows = (await db.execute(text("SELECT name FROM runner_secrets WHERE name = ANY(:ns)"),
                             {"ns": list(wanted)})).all()
    return {str(r[0]) for r in rows}


async def delete_secret(db: AsyncSession, name: str) -> bool:
    res = await db.execute(text("DELETE FROM runner_secrets WHERE name = :n"), {"n": name})
    await db.commit()
    logger.warning("runner_secret_deleted name=%s rows=%s", name, res.rowcount)
    await _audit.record("secret.delete", outcome="ok" if res.rowcount else "refused", target_type="secret",
                        target_id=name)
    return bool(res.rowcount)


async def values_for(db: AsyncSession, wanted: list[str]) -> dict[str, str]:
    """``{NAME: value}`` for the names asked for — the ONLY path plaintext takes.

    Callers hand this straight to the runner's ``env`` argument; it must not be
    logged, returned to a client, put in a prompt, or written to a node's
    output. A name whose ciphertext cannot be decrypted (the derivation secret
    was rotated) is omitted, so the run refuses on a missing value rather than
    running with an empty one.
    """
    from app.utils.secrets import decrypt
    if not wanted:
        return {}
    rows = (await db.execute(
        text("SELECT name, value_enc FROM runner_secrets WHERE name = ANY(:ns)"),
        {"ns": list(wanted)})).mappings().all()
    out: dict[str, str] = {}
    for r in rows:
        v = decrypt(r["value_enc"])
        if v:
            out[r["name"]] = v
        else:
            logger.error("runner_secret_undecryptable name=%s — the derivation secret changed; re-enter it", r["name"])
    if out:
        await db.execute(text("UPDATE runner_secrets SET last_used_at = NOW() WHERE name = ANY(:ns)"),
                         {"ns": list(out)})
        await db.commit()
    # §17.3031 — read for use (handed to a run): the NAMES read and the job they were read for, never a value
    from app.utils.cost_tracking import current_job_id
    await _audit.record("secret.read_for_use", target_type="secret", target_id=",".join(sorted(out))[:200] or None,
                        outcome="ok" if len(out) == len(set(wanted)) else "refused",
                        detail={"names": sorted(out), "missing": sorted(set(wanted) - set(out)),
                                "job_id": current_job_id.get()})
    return out
