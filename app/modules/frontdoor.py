"""§17.3180 — Open WebUI per-user workspaces, switched on from the console (no key to paste anywhere).

Before, giving each Open WebUI (OWUI) account its own engine identity took three expert steps: mint a service key
(``make key-add … SERVICE=1``), paste it as ``api_key`` into every pipeline's valves in OWUI's admin panel, and map
the operator's own OWUI account back to admin (``make key-delegate-map``). Now one console action does it:

* **On** mints an engine-MANAGED service key (``api_keys.managed = 'owui-frontdoor'``, owner ``owui``, role ``user``,
  ``acts_for_users``) and keeps its raw value encrypted with the engine's secret (``secret_enc``,
  app/utils/secrets.py) — the one key the engine can hand out again. Every other key still keeps only its hash.
* **The pipelines collect it** from ``GET /frontdoor/owui/credential`` (app/routers/frontdoor.py), authenticated with
  the pipelines server's OWN key (OPENWEBUI_PIPELINES_KEY, which compose already gives the pipelines container as
  PIPELINES_API_KEY). Nothing is pasted, nothing is written to valves.json — a plain file on disk that every Open
  WebUI admin can read through the valves API (which itself needs the pipelines key since §17.3200) — and a wiped
  valves.json cannot lose it. The pipelines re-check every 30 s (pipelines/_vendor/_valves.py ``frontdoor_key``).
* **Fail closed.** While per-user workspaces are on, a request that names an OWUI user (``X-Scaffold-On-Behalf-Of``)
  but carries any key that may not act for users — the master key the pipelines fall back to when they could not
  collect the managed one — is REFUSED (403, plain words), never served as the admin (app/auth.py). The managed key
  is also accepted when MULTI_USER_ENABLED is off: it is the one scoped key the operator turned on from the console.
* **Off** revokes the managed key: the pipelines go back to the shared, single-operator behaviour. Users' rows are
  kept, so switching on again gives everyone the same identity (``owui/<OWUI user id>``) and the operator's "This is
  me" mapping back.
* **Rotate** (On while on) mints a new key and revokes the old one in one transaction.

§17.3230 — **shared mode has its own key too.** Before, while per-person workspaces were off, the pipelines reached
the engine with the MASTER key (SCAFFOLD_API_KEY in their container env and in every valves.json): a compromise of
the pipelines container or of any Open WebUI admin account was full engine admin with no way to revoke it short of
rotating the master key everywhere. Now the same route hands the pipelines a second engine-managed key while off:
``{"mode": "shared", "key": <raw>}`` (``api_keys.managed = 'owui-shared'``, owner ``admin``, role ``admin``, never
``acts_for_users`` — the database refuses it). It is minted on the first collection (concurrency-safe: the partial
unique index ``uq_api_keys_live_managed``; a loser of the race reads the winner's key), kept only as ``secret_enc``,
replaced by itself when the engine can no longer decrypt it, revoked when per-person workspaces go on (the per-user
key replaces it; it is minted again on the next collection after they go off) and rotatable from the console. The
role is admin because shared mode IS "every Open WebUI user is you": the pipelines' ``/model set``, ``/config
profile`` and ``/gt`` admin commands reach admin-only routes (app/routers/models.py, profiles.py, gt.py), exactly as
they did with the master key; what changes is that this key can be revoked on its own and is never the master key.
It does not act for Open WebUI users: a request naming one with it while per-person workspaces are on is refused like
the master key's (app/auth.py).

Every change is an audit event (``frontdoor.on`` / ``frontdoor.rotate`` / ``frontdoor.off`` /
``frontdoor.shared_mint`` / ``frontdoor.shared_rotate``) with the key ids, never a key. A raw key is never logged.
"""
from __future__ import annotations

import logging
import secrets as _stdlib_secrets
import time
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.modules import api_keys as ak
from app.modules import audit as _audit
from app.utils import secrets as _secrets

logger = logging.getLogger("scaffold")

#: the ``api_keys.managed`` kind of the Open WebUI front-door key
MANAGED = "owui-frontdoor"
#: §17.3230 — the ``api_keys.managed`` kind of the pipelines' own key while per-person workspaces are off
SHARED = "owui-shared"
#: the shared key acts as the operator (shared mode means every Open WebUI user is the admin), see the module doc
SHARED_OWNER = "admin"
SHARED_ROLE = "admin"
SHARED_LABEL = "Open WebUI (one shared workspace; managed by the engine)"
#: the managed key's owner tag = the service its users are derived under (``owui/<OWUI user id>``)
SERVICE = "owui"
LABEL = "Open WebUI (each person their own workspace; managed by the engine)"
#: the pipelines' bootstrap token must be at least this long to be accepted (install.sh makes 48 hex characters)
MIN_TOKEN_LEN = 16
#: how often the pipelines re-check (pipelines/_vendor/_valves.py FRONTDOOR_TTL_S), shown in the console
PIPELINES_RECHECK_S = 30

#: refused requests while on: the plain words an Open WebUI user sees
REFUSAL = ("Open WebUI is set to give each person their own private workspace, but it reached the engine without its "
           "per-person key. Ask the person who runs this engine to open the engine console, Settings, Access, "
           "Open WebUI, and check the status there (it usually fixes itself within a minute).")

_ON_TTL_S = 15.0
_on_cache: dict[str, Any] = {"at": 0.0, "on": False, "shared": False}
#: when the pipelines last collected each key (this process); the console shows it
_collected: dict[str, Optional[datetime]] = {"at": None, "shared": None}


def _set_on(on: bool, *, shared: Optional[bool] = None) -> None:
    _on_cache.update(at=time.monotonic(), on=on)
    if shared is not None:
        _on_cache["shared"] = shared


async def _refresh(force: bool) -> None:
    """Which managed Open WebUI keys are live, cached for ``_ON_TTL_S`` (auth asks). A failed read keeps the
    previous answer."""
    if not force and time.monotonic() - _on_cache["at"] < _ON_TTL_S:
        return
    from app.database import async_session
    try:
        async with async_session() as db:
            kinds = {r[0] for r in (await db.execute(text(
                "SELECT DISTINCT managed FROM api_keys WHERE managed IN (:m, :s) AND revoked_at IS NULL"),
                {"m": MANAGED, "s": SHARED})).all()}
    except Exception as exc:   # the DB being down fails every request anyway; keep the last answer
        logger.warning('event="frontdoor_state_unreadable" error=%s', str(exc)[:200])
        _on_cache["at"] = time.monotonic()
        return
    _set_on(MANAGED in kinds, shared=SHARED in kinds)


async def per_user_on(*, force: bool = False) -> bool:
    """Are per-user workspaces on? Cached for ``_ON_TTL_S`` (auth asks on requests that name an OWUI user)."""
    await _refresh(force)
    return bool(_on_cache["on"])


async def managed_live(*, force: bool = False) -> bool:
    """§17.3230 — is any engine-managed Open WebUI key live (per-user or shared)? With multi-user off, auth looks a
    non-master key up only then, so an install without Open WebUI keeps its in-memory key check."""
    await _refresh(force)
    return bool(_on_cache["on"] or _on_cache["shared"])


def is_managed(row: dict | None) -> bool:
    """The per-user front-door key (acts for Open WebUI users)."""
    return bool(row) and row.get("managed") == MANAGED and bool(row.get("acts_for_users"))


def is_shared(row: dict | None) -> bool:
    """§17.3230 — the pipelines' own key in shared mode. Never acts for users (the database refuses it too)."""
    return bool(row) and row.get("managed") == SHARED and not row.get("acts_for_users")


def accepted_without_multi_user(row: dict | None) -> bool:
    """The scoped keys auth accepts while MULTI_USER_ENABLED is off: the two engine-managed Open WebUI keys."""
    return is_managed(row) or is_shared(row)


_refusal_logged_at = 0.0


def refused() -> HTTPException:
    """The 403 a front-door request gets while on without the managed key: a plain-words ``detail`` (the pipelines
    show an error's ``detail`` text in the chat)."""
    global _refusal_logged_at
    if time.monotonic() - _refusal_logged_at > 60:     # at most once a minute: it is a state, not an event per call
        _refusal_logged_at = time.monotonic()
        logger.warning('event="frontdoor_fallback_refused" reason="per-person Open WebUI workspaces are on and a '
                       'front-door request came without the managed key (the pipelines could not collect it)"')
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=REFUSAL)


def token_configured() -> bool:
    return len(settings.openwebui_pipelines_key.get_secret_value().strip()) >= MIN_TOKEN_LEN


def token_matches(presented: str | None) -> bool:
    """Constant-time check of the pipelines' bootstrap token; False when none is configured (closed)."""
    want = settings.openwebui_pipelines_key.get_secret_value().strip()
    if len(want) < MIN_TOKEN_LEN or not presented:
        return False
    try:
        return _stdlib_secrets.compare_digest(presented.strip(), want)
    except TypeError:          # a non-ASCII header byte
        return False


async def _live(db: AsyncSession, kind: str = MANAGED) -> Optional[dict]:
    row = (await db.execute(text(
        "SELECT id, created_at, secret_enc FROM api_keys WHERE managed = :m AND revoked_at IS NULL "
        "ORDER BY id DESC LIMIT 1"), {"m": kind})).mappings().first()
    return dict(row) if row is not None else None


def _readable(live: Optional[dict]) -> Optional[str]:
    if not live or not live.get("secret_enc"):
        return None
    return _secrets.decrypt(live["secret_enc"]) or None


async def status_of(db: AsyncSession) -> dict:
    """What the console and ``make doctor`` show: on/off, since when, whether the pipelines picked the key up, the
    OWUI users seen so far (and how many act as an admin)."""
    live = await _live(db)
    people = (await db.execute(text(
        "SELECT count(*) AS n, count(*) FILTER (WHERE role = 'admin') AS admins FROM on_behalf_of_principals "
        "WHERE service = :s"), {"s": SERVICE})).mappings().first() or {"n": 0, "admins": 0}
    on = live is not None
    shared = await _live(db, SHARED)
    _set_on(on, shared=shared is not None)
    readable = bool(on and _readable(live))
    collected = _fresh(_collected["at"], live)
    shared_collected = _fresh(_collected["shared"], shared)
    summary = _summary(on=on, readable=readable, collected=collected is not None, token=token_configured(),
                       people=int(people["n"] or 0), admins=int(people["admins"] or 0),
                       shared_collected=shared_collected is not None)
    return {
        "mode": "per_user" if on else "shared",
        "on": on,
        "since": live["created_at"] if on else None,
        "key_id": live["id"] if on else None,
        "key_readable": readable,
        "pipelines_token_configured": token_configured(),
        "collected_at": collected,
        "recheck_seconds": PIPELINES_RECHECK_S,
        "people": int(people["n"] or 0),
        "admins": int(people["admins"] or 0),
        "service": SERVICE,
        "summary": summary,
        # §17.3230 — the pipelines' own key while shared (never the master key)
        "shared_key_id": shared["id"] if shared else None,
        "shared_key_since": shared["created_at"] if shared else None,
        "shared_key_readable": bool(shared and _readable(shared)),
        "shared_key_collected_at": shared_collected,
    }


def _fresh(collected: Optional[datetime], live: Optional[dict]) -> Optional[datetime]:
    """When the pipelines collected the CURRENT key, else None (no key, or they hold an older one)."""
    if live is None or collected is None:
        return None
    if live.get("created_at") and collected < live["created_at"]:
        return None
    return collected


def _summary(*, on: bool, readable: bool, collected: bool, token: bool, people: int, admins: int,
             shared_collected: bool = False) -> str:
    if not on:
        head = ("Shared: everyone who signs in to Open WebUI uses the engine as you (the admin) and can see and change "
                "everything.")
        if not token:
            return head + (" Open WebUI cannot collect its own engine key: the engine has no OPENWEBUI_PIPELINES_KEY "
                           "(run make deploy).")
        if shared_collected:
            return head + " Open WebUI connects with its own key, which you can replace here; never your master key."
        return head + (" Open WebUI collects its own key (never your master key) with its next message; you can "
                       "replace that key here.")
    if not token:
        return ("Per-person workspaces are on, but Open WebUI cannot collect its key: the engine has no "
                "OPENWEBUI_PIPELINES_KEY. Run the deploy again (make deploy) so the engine gets it; until then Open "
                "WebUI requests are refused.")
    if not readable:
        return ("Per-person workspaces are on, but the engine can no longer read its Open WebUI key (its secret "
                "changed). Press Replace the key; until then Open WebUI requests are refused.")
    head = "Per-person workspaces: each Open WebUI user sees only their own work."
    if not collected:
        head += f" Waiting for Open WebUI to pick up its key (it checks every {PIPELINES_RECHECK_S} seconds)."
    if people and not admins:
        head += " Nobody is marked as you yet: use This is me on your own Open WebUI account to keep your admin view."
    return head


async def turn_on(db: AsyncSession) -> dict:
    """Mint (or rotate) the managed key. ValueError names what blocks it, in plain words."""
    if not token_configured():
        raise ValueError("Open WebUI cannot collect a key from this engine yet: the engine has no "
                         "OPENWEBUI_PIPELINES_KEY (Open WebUI is not installed, or the engine was started before "
                         "this version). Run make deploy, then try again.")
    raw = ak.generate_raw_key()
    try:
        enc = _secrets.encrypt(raw)
    except Exception as exc:
        raise ValueError("the engine has no secret to protect the key with (SCAFFOLD_SECRET_KEY and SCAFFOLD_API_KEY "
                         "are both empty)") from exc
    old = await _live(db)
    shared_old = await _live(db, SHARED)
    try:
        if old is not None:
            await db.execute(text("UPDATE api_keys SET revoked_at = now() WHERE managed = :m AND revoked_at IS NULL"),
                             {"m": MANAGED})
        # §17.3230 — the per-user key replaces the shared one (minted again on the next collection after off)
        if shared_old is not None:
            await db.execute(text("UPDATE api_keys SET revoked_at = now() WHERE managed = :m AND revoked_at IS NULL"),
                             {"m": SHARED})
        row = (await db.execute(text(
            "INSERT INTO api_keys (key_hash, label, owner, role, acts_for_users, managed, secret_enc) "
            "VALUES (:h, :label, :owner, 'user', true, :m, :enc) RETURNING id"),
            {"h": ak.hash_key(raw), "label": LABEL, "owner": SERVICE, "m": MANAGED, "enc": enc})).one()
        await db.commit()
    except IntegrityError:   # a second click raced this one: one live managed key at a time (the unique index)
        await db.rollback()
        raise ValueError("another change to Open WebUI was being made at the same moment; refresh and try again") \
            from None
    del raw
    _set_on(True, shared=False)
    action = "frontdoor.rotate" if old is not None else "frontdoor.on"
    await _audit.record(action, actor=_actor(), target_type="frontdoor", target_id=SERVICE,
                        detail={"key_id": int(row.id), "revoked_key_id": (int(old["id"]) if old else None),
                                "revoked_shared_key_id": (int(shared_old["id"]) if shared_old else None)})
    logger.info('event="%s" key_id=%s revoked_key_id=%s revoked_shared_key_id=%s', action.replace(".", "_"), row.id,
                old["id"] if old else None, shared_old["id"] if shared_old else None)
    return await status_of(db)


async def turn_off(db: AsyncSession) -> dict:
    """Revoke the managed key: Open WebUI goes back to the shared, single-operator behaviour. Users' rows are kept."""
    res = await db.execute(text(
        "UPDATE api_keys SET revoked_at = now() WHERE managed = :m AND revoked_at IS NULL RETURNING id"),
        {"m": MANAGED})
    ids = [int(r[0]) for r in res.all()]
    await db.commit()
    _set_on(False)
    await _audit.record("frontdoor.off", actor=_actor(), outcome="ok" if ids else "refused", target_type="frontdoor",
                        target_id=SERVICE, detail={"revoked_key_ids": ids})
    logger.info('event="frontdoor_off" revoked_key_ids=%s', ids)
    return await status_of(db)


async def credential(db: AsyncSession) -> dict:
    """What the pipelines collect: ``{"mode": "shared", "key": <raw>}`` (§17.3230: their own engine-managed key, never
    the master key) or ``{"mode": "per_user", "key": <raw>}``. LookupError when a key cannot be read or made (the route
    answers 503; the pipelines then send no key and the engine refuses them — fail closed)."""
    live = await _live(db)
    if live is None:
        _set_on(False)
        raw = await _shared_key(db)
        _collected["shared"] = datetime.now(timezone.utc)
        return {"mode": "shared", "key": raw}
    _set_on(True)
    raw = _readable(live)
    if not raw:
        raise LookupError("the managed Open WebUI key cannot be decrypted (the engine's secret changed)")
    _collected["at"] = datetime.now(timezone.utc)
    return {"mode": "per_user", "key": raw}


async def _shared_key(db: AsyncSession) -> str:
    """§17.3230 — the pipelines' own key while shared: the live one, else a new one (also when the engine can no
    longer decrypt the old one). Idempotent under concurrency: the partial unique index lets one insert win; a loser
    rolls back and reads the winner's key."""
    for _attempt in range(3):
        live = await _live(db, SHARED)
        raw = _readable(live)
        if raw:
            _set_on(False, shared=True)
            return raw
        try:
            return await _mint_shared(db, replacing=live, action="frontdoor.shared_mint")
        except IntegrityError:          # another collection minted it at the same moment: use theirs
            await db.rollback()
    raise LookupError("the engine could not make Open WebUI's key (another change kept racing it)")


async def _mint_shared(db: AsyncSession, *, replacing: Optional[dict], action: str) -> str:
    raw = ak.generate_raw_key()
    try:
        enc = _secrets.encrypt(raw)
    except Exception as exc:
        raise LookupError("the engine has no secret to protect Open WebUI's key with (SCAFFOLD_SECRET_KEY and "
                          "SCAFFOLD_API_KEY are both empty)") from exc
    if replacing is not None:
        await db.execute(text("UPDATE api_keys SET revoked_at = now() WHERE managed = :m AND revoked_at IS NULL"),
                         {"m": SHARED})
    row = (await db.execute(text(
        "INSERT INTO api_keys (key_hash, label, owner, role, acts_for_users, managed, secret_enc) "
        "VALUES (:h, :label, :owner, :role, false, :m, :enc) RETURNING id"),
        {"h": ak.hash_key(raw), "label": SHARED_LABEL, "owner": SHARED_OWNER, "role": SHARED_ROLE, "m": SHARED,
         "enc": enc})).one()
    await db.commit()
    _set_on(False, shared=True)
    old_id = int(replacing["id"]) if replacing else None
    await _audit.record(action, actor=_actor(), target_type="frontdoor", target_id=SERVICE,
                        detail={"key_id": int(row.id), "revoked_key_id": old_id})
    logger.info('event="%s" key_id=%s revoked_key_id=%s', action.replace(".", "_"), row.id, old_id)
    return raw


async def rotate_shared(db: AsyncSession) -> dict:
    """§17.3230 — replace the pipelines' shared key: the old one stops at once, the pipelines collect the new one on
    their next message. ValueError (plain words) while per-person workspaces are on or no key can be made."""
    if await _live(db) is not None:
        raise ValueError("Open WebUI is using per-person workspaces; use Replace the connection key instead.")
    if not token_configured():
        raise ValueError("Open WebUI cannot collect a key from this engine yet: the engine has no "
                         "OPENWEBUI_PIPELINES_KEY. Run make deploy, then try again.")
    old = await _live(db, SHARED)
    try:
        raw = await _mint_shared(db, replacing=old, action="frontdoor.shared_rotate" if old else "frontdoor.shared_mint")
    except IntegrityError:
        await db.rollback()
        raise ValueError("another change to Open WebUI was being made at the same moment; refresh and try again") \
            from None
    except LookupError as exc:
        raise ValueError(str(exc)) from None
    del raw
    return await status_of(db)


def _actor() -> str:
    p = _audit.caller()
    return p.identity if p is not None else "operator"
