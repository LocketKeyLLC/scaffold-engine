"""§17.2960 — a service key acts on behalf of its front door's users (On-Behalf-Of).

Open WebUI reaches the engine through the pipelines with ONE key, so every OWUI account used to act as that key's
owner: jobs, sessions and decisions all carried one identity and the §17.810 ownership/RBAC layer could not tell
OWUI users apart. Now the pipelines send the OWUI user's stable id in ``X-Scaffold-On-Behalf-Of`` with every engine
call, and ``app/auth.py`` hands the request here:

* The header is honoured ONLY for a live scoped key flagged ``acts_for_users`` (a service key, minted with
  ``make key-add ... SERVICE=1``). Any other key presenting it — the master key, an ordinary scoped key — keeps
  acting as itself and the header is ignored with a warning (logged once per key per process). Ignoring cannot
  widen access (the caller gets exactly what its key already had) and keeps the pipelines working against an
  engine whose operator has not switched them to a service key yet; a 403 would break every OWUI call during that
  roll-out for no security gain.
* A flagged key with a malformed value is refused (400), never downgraded to the service key's own principal —
  that principal may be broader than the user's.
* The user maps to a principal through ``on_behalf_of_principals`` (service, external_id). An unseen user gets a
  row with role ``user`` and the derived identity ``<service>/<external_id>`` — least privilege: it sees only its
  own rows. Only an operator's explicit mapping (``make key-delegate-map``) gives a user another identity (e.g. the
  operator's own OWUI account → ``admin``) or the admin role; the front door's role claim is never read.
* The resulting Principal carries the user's identity/role for ownership and RBAC, ``key_id`` = the service key and
  ``via_service`` = the service key's identity; every delegated request logs one ``event="on_behalf_of"`` line
  naming both, and the user's row records the key that first presented it.
"""
from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import unquote

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.authz import ROLE_USER, VALID_ROLES, Principal
from app.modules import audit as _audit

logger = logging.getLogger("scaffold")

HEADER = "X-Scaffold-On-Behalf-Of"
#: §17.3182 — the front door's display name for the user (percent-encoded UTF-8): shown in the console's People list
#: so the operator can tell accounts apart; never used to decide who someone is or what they may do
NAME_HEADER = "X-Scaffold-On-Behalf-Of-Name"
MAX_NAME = 200
#: a user's last-seen time is written at most this often (seconds), not on every request
SEEN_EVERY_S = 3600

#: the front door's stable user id (OWUI ids are UUIDs); an allow-list keeps it a safe, bounded identity fragment
_EXTERNAL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@:+-]{0,127}")

_SELECT = text(
    "SELECT identity, role, display_name, "
    "(last_seen_at IS NULL OR last_seen_at < now() - CAST(:seen_every AS integer) * interval '1 second') AS stale "
    "FROM on_behalf_of_principals WHERE service = :service AND external_id = :external_id"
)
_INSERT = text(
    "INSERT INTO on_behalf_of_principals (service, external_id, first_key_id, display_name, last_seen_at) "
    "VALUES (:service, :external_id, :key_id, :name, now()) ON CONFLICT (service, external_id) DO NOTHING"
)
_SEEN = text(
    "UPDATE on_behalf_of_principals SET last_seen_at = now(), display_name = COALESCE(:name, display_name) "
    "WHERE service = :service AND external_id = :external_id"
)

#: key ids (None = the master key) already warned about presenting the header without the flag
_warned_keys: set[int | None] = set()


def presented(headers: Any) -> str | None:
    """The header's value when one was sent (stripped), else None. A non-str (a test double's headers) is absent."""
    raw = headers.get(HEADER) if headers is not None else None
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    return raw or None


def presented_name(headers: Any) -> str | None:
    """§17.3182 — the front door's display name for the user: percent-decoded, control characters dropped, at most
    ``MAX_NAME`` characters; None when absent or empty. Display only."""
    raw = headers.get(NAME_HEADER) if headers is not None else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    value = unquote(raw.strip(), errors="replace")
    value = "".join(ch for ch in value if ch.isprintable()).strip()
    return value[:MAX_NAME] or None


def parse_external_id(raw: str) -> str:
    """The front-door user id, or ValueError when it is not one (empty, too long, outside the allow-list)."""
    value = (raw or "").strip()
    if not _EXTERNAL_ID.fullmatch(value):
        raise ValueError("not a front-door user id")
    return value


def service_identity(key_row: dict) -> str:
    """The service key's own identity — its owner tag, else ``key:<id>`` (the ``principal_for_key_row`` rule), so
    rotating the key under the same owner tag keeps every user's principal."""
    owner = (key_row.get("owner") or "").strip()
    return owner or f"key:{key_row.get('id')}"


def derived_identity(service: str, external_id: str) -> str:
    return f"{service}/{external_id}"


def ignored(key_id: int | None, path: str) -> None:
    """A key that may not act for others sent the header: it stays itself; say so once per key."""
    if key_id in _warned_keys:
        return
    _warned_keys.add(key_id)
    logger.warning(
        'event="on_behalf_of_ignored" key_id=%s path=%s reason="not a service key: the request acts as the key '
        'itself (per-person Open WebUI workspaces: console Settings › Access › Open WebUI; other front doors: '
        'make key-add ... SERVICE=1)"',
        "master" if key_id is None else key_id, path,
    )


async def delegate(session: AsyncSession, key_row: dict, raw: str, *, method: str = "", path: str = "",
                   name: str | None = None) -> Principal:
    """The Principal a flagged service key acts as for front-door user ``raw``. 400 on a malformed id. ``name`` is the
    front door's display name (§17.3182): stored for the console when first seen, when it changes, and refreshed
    with the last-seen time at most once an hour."""
    try:
        external_id = parse_external_id(raw)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"{HEADER} is not a valid user id") from None
    service = service_identity(key_row)
    params = {"service": service, "external_id": external_id}
    sel = {**params, "seen_every": SEEN_EVERY_S}
    row = (await session.execute(_SELECT, sel)).mappings().first()
    if row is None:
        await session.execute(_INSERT, {**params, "key_id": key_row.get("id"), "name": name})
        await session.commit()
        row = (await session.execute(_SELECT, sel)).mappings().first()
    elif row.get("stale") or (name and name != row.get("display_name")):
        await session.execute(_SEEN, {**params, "name": name})
        await session.commit()
    mapped = dict(row) if row is not None else {}
    identity = (mapped.get("identity") or "").strip() or derived_identity(service, external_id)
    role = mapped.get("role") or ROLE_USER
    if role not in VALID_ROLES:   # the table's CHECK holds this; a stray value still never widens access
        role = ROLE_USER
    logger.info('event="on_behalf_of" identity=%s role=%s service=%s key_id=%s method=%s path=%s',
                identity, role, service, key_row.get("id"), method, path)
    return Principal(identity=identity, role=role, key_id=key_row.get("id"), via_service=service)


async def list_principals(session: AsyncSession) -> list[dict[str, Any]]:
    """Every front-door user seen or mapped (``make key-delegates`` and ``GET /admin/delegates``), each with
    ``acts_as``: the identity its requests carry (the mapped one, else the derived ``<service>/<user id>``)."""
    rows = (await session.execute(text(
        "SELECT service, external_id, identity, role, first_key_id, created_at, mapped_at, display_name, last_seen_at "
        "FROM on_behalf_of_principals ORDER BY service, created_at"
    ))).mappings().all()
    return [{**dict(r), "acts_as": r["identity"] or derived_identity(r["service"], r["external_id"])} for r in rows]


async def map_principal(session: AsyncSession, *, service: str, external_id: str, identity: str | None,
                        role: str) -> None:
    """The operator's explicit mapping: give a front-door user an identity (None = the derived one) and a role."""
    if role not in VALID_ROLES:
        raise ValueError(f"role must be 'admin' or 'user', got {role!r}")
    external_id = parse_external_id(external_id)
    service = (service or "").strip()
    if not service:
        raise ValueError("service is required (the service key's owner tag, or key:<id>)")
    identity = (identity or "").strip() or None
    await session.execute(text(
        "INSERT INTO on_behalf_of_principals (service, external_id, identity, role, mapped_at) "
        "VALUES (:service, :external_id, :identity, :role, now()) "
        "ON CONFLICT (service, external_id) DO UPDATE SET identity = EXCLUDED.identity, role = EXCLUDED.role, "
        "mapped_at = now()"
    ), {"service": service, "external_id": external_id, "identity": identity, "role": role})
    await session.commit()
    await _audit.record("delegate.map", actor=(_audit.caller().identity if _audit.caller() else "operator:keyctl"),
                        target_type="delegate", target_id=f"{service}/{external_id}",
                        detail={"service": service, "external_id": external_id, "identity": identity, "role": role})
