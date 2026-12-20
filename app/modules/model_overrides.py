"""§17.484 — persistent per-role model overrides.

Makes the §17.483 web "set model per role" durable. The override is held in
the `model_overrides` table (migration 050) AND mirrored onto the live
`settings` singleton so request-path resolution (`config.get_model`) stays a
pure attribute read — no DB hit per model lookup.

Flow:
  - apply_model_changes(...)    → §17.2920 THE write path: validate, lock, read the
                                  before-image, write every role (row + settings),
                                  record one ``model_change_sets`` row (actor, scope,
                                  per-role before/after), commit once
  - set_override(role, model)   → a one-role apply_model_changes (UPSERT + settings.<role>)
  - clear_override(role)        → a one-role apply_model_changes (DELETE + env default)
  - clear_all_overrides()       → every role in ONE change-set (``/model reset``)
  - undo_change_set()           → restore a change-set's before-image while its
                                  after-image still holds (§17.2921)
  - load_overrides_into_settings() → at lifespan startup, replay stored rows
                                     onto settings (so a restart restores them)
  - list_overrides()            → {role: model} for the rows currently set

`set_runtime_model` / `clear_runtime_model` (app.config) own the validation +
the in-process mutation; this module owns persistence. Keeping them split means
the in-process layer is unit-testable without a DB, and the DB layer reuses the
same role/blank guards. Nothing else writes ``model_overrides``
(tests/test_model_change_sets_17_2920.py pins that).
"""
from __future__ import annotations

import json
import logging

from sqlalchemy import text

from app.modules import audit as _audit

from app.config import (
    SWITCHABLE_ROLE_FIELDS,
    clear_runtime_model,
    clear_runtime_provider,
    provider_field_for,
    set_runtime_model,
    set_runtime_provider,
    settings,
    valid_provider_names,
)

logger = logging.getLogger("scaffold.model_overrides")

# §17.900 — the row now carries PROVIDER alongside the model tag. A NULL
# provider means "use the role's configured/default provider", so every row
# written before migration 074 keeps its exact prior behavior.
# §17.2158 — a write WITHOUT a provider keeps the row's existing pin
# (COALESCE), matching the live settings, which ``set_override`` leaves
# untouched in that case. Before, the row lost its pin while settings kept it,
# so the engine routed one provider now and another after the next restart.
# A caller whose tag belongs to a specific backend (an Ollama A/B winner, a
# profile's Ollama-Cloud tag) passes ``provider=`` explicitly.
_UPSERT = text(
    "INSERT INTO model_overrides (role, model, provider, updated_at) "
    "VALUES (:role, :model, :provider, now()) "
    "ON CONFLICT (role) DO UPDATE SET model = EXCLUDED.model, "
    "  provider = COALESCE(EXCLUDED.provider, model_overrides.provider), updated_at = now()"
)
# §17.2920 — the exact write an undo uses: the restored row carries exactly the
# recorded provider (NULL included), where ``_UPSERT`` keeps an existing pin.
_UPSERT_EXACT = text(
    "INSERT INTO model_overrides (role, model, provider, updated_at) "
    "VALUES (:role, :model, :provider, now()) "
    "ON CONFLICT (role) DO UPDATE SET model = EXCLUDED.model, provider = EXCLUDED.provider, "
    "  updated_at = now()"
)
_DELETE = text("DELETE FROM model_overrides WHERE role = :role")
_SELECT_ALL = text("SELECT role, model, provider FROM model_overrides ORDER BY role")

# §17.2920 — one lock for every model-config write: the before-image read, the
# writes and the change-set row are one transaction, and an undo's drift check
# cannot race a concurrent change. Transaction-scoped (released by the commit
# or rollback) and re-entrant within one session.
_LOCK = text("SELECT pg_advisory_xact_lock(hashtext('scaffold.model_overrides'))")
_INSERT_CHANGE_SET = text(
    "INSERT INTO model_change_sets (actor, scope, changes, undo_of) "
    "VALUES (:actor, :scope, CAST(:changes AS jsonb), CAST(:undo_of AS uuid)) "
    "RETURNING id::text AS id, created_at"
)
_CS_COLS = "id::text AS id, created_at, actor, scope, changes, undo_of::text AS undo_of"
_SELECT_CHANGE_SET = text(f"SELECT {_CS_COLS} FROM model_change_sets WHERE id = CAST(:id AS uuid)")  # noqa: S608 — column-list constant
_SELECT_LATEST_BY_ACTOR = text(
    f"SELECT {_CS_COLS} FROM model_change_sets WHERE actor = :actor "  # noqa: S608 — column-list constant
    "ORDER BY created_at DESC, id DESC LIMIT 1"
)
_SELECT_HISTORY = text(
    f"SELECT {_CS_COLS} FROM model_change_sets ORDER BY created_at DESC, id DESC LIMIT :limit"  # noqa: S608 — column-list constant
)

#: §17.2921 — the change-set scopes an undo may restore (an allow-list). A
#: profile's change-sets are recorded but not undoable here: the profile also set
#: non-model knobs and keeps its own pre-image (§17.2567), so turning it off
#: (``DELETE /config/profile``) is the way back — an undo would restore the
#: models and leave the knobs and the active-profile row behind.
UNDOABLE_SCOPES = frozenset({"role", "roles-reset", "proposal", "undo"})
SCOPES = UNDOABLE_SCOPES | {"profile", "profile-off"}


class UndoError(Exception):
    """An undo that cannot run. ``status`` is the HTTP status the route answers with."""

    def __init__(self, status: int, message: str, *, drifted: dict | None = None,
                 change_set: dict | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.drifted = drifted or {}
        self.change_set = change_set


async def _rows(db) -> dict[str, dict]:
    """``{role: {"model", "provider"}}`` — the stored overrides (a missing role = no override)."""
    rows = (await db.execute(_SELECT_ALL)).mappings().all()
    return {r["role"]: {"model": r["model"], "provider": r.get("provider") or None} for r in rows}


def _snapshot_settings(roles) -> dict[str, tuple]:
    return {r: (getattr(settings, r, None), getattr(settings, provider_field_for(r), None)) for r in roles}


def _restore_settings(snap: dict[str, tuple]) -> None:
    for role, (model, provider) in snap.items():
        setattr(settings, role, model)
        if hasattr(settings, provider_field_for(role)):
            setattr(settings, provider_field_for(role), provider)


def _change_set_dict(row) -> dict:
    changes = row["changes"]
    if isinstance(changes, str):
        changes = json.loads(changes)
    created = row["created_at"]
    return {
        "id": row["id"],
        "created_at": created.isoformat() if hasattr(created, "isoformat") else created,
        "actor": row["actor"],
        "scope": row["scope"],
        "changes": changes or {},
        "undo_of": row.get("undo_of"),
        "undoable": row["scope"] in UNDOABLE_SCOPES,
    }


def _validate(changes: dict) -> None:
    for role, value in changes.items():
        if role not in SWITCHABLE_ROLE_FIELDS:
            set_runtime_model(role, "-")           # checks the role first: raises its config-only / unknown message
            raise ValueError(f"role {role!r} is not switchable")   # unreachable while set_runtime_model checks
        if value is None:
            continue
        if not isinstance(value, dict) or not isinstance(value.get("model"), str) or not value["model"].strip():
            raise ValueError("model tag must be a non-empty string")
        p = (value.get("provider") or "").strip()
        if p and p not in valid_provider_names():
            raise ValueError(f"unknown provider {p!r}; must be one of {list(valid_provider_names())}")


async def apply_model_changes(db, changes: dict, *, actor: str, scope: str, exact: bool = False,
                              undo_of: str | None = None) -> dict | None:
    """§17.2920 — THE write path for per-role model overrides (model + provider pin).

    ``changes`` maps a switchable role to ``{"model": tag, "provider": name | None}``
    (set) or ``None`` (clear: back to the env default). Under one
    transaction-scoped lock it reads the before-image, applies every change (row +
    live settings), re-reads the rows and records ONE ``model_change_sets`` row
    naming ``actor``, ``scope`` and, for each role whose row changed,
    ``{"before", "after"}``; then commits once. A failure rolls the rows back and
    restores the live settings, so a multi-role change lands whole or not at all.
    ``exact`` writes the provider as given (NULL included); otherwise a set without
    a provider keeps the row's pin (§17.2158). Returns the recorded change-set, or
    ``None`` when no row changed (nothing is recorded). Raises ``ValueError`` on a
    missing actor, an unknown scope, a non-switchable role, a blank tag or an
    unknown provider — before anything is written.
    """
    actor = (actor or "").strip()
    if not actor:
        raise ValueError("a model change needs an actor")
    if scope not in SCOPES:
        raise ValueError(f"unknown change scope {scope!r}")
    if not changes:
        return None
    _validate(changes)
    snap = _snapshot_settings(changes)
    diff: dict = {}
    recorded = None
    try:
        await db.execute(_LOCK)
        before = await _rows(db)
        for role, value in changes.items():
            if value is None:
                clear_runtime_model(role)
                try:
                    clear_runtime_provider(role)   # §17.900 — revert the provider too
                except ValueError:
                    pass                           # role has no provider field: nothing to revert
                await db.execute(_DELETE, {"role": role})
                continue
            model = value["model"].strip()
            p = (value.get("provider") or "").strip() or None
            set_runtime_model(role, model)
            if p:
                set_runtime_provider(role, p)
            elif exact:
                try:
                    clear_runtime_provider(role)   # the restored row has no pin: neither do the settings
                except ValueError:
                    pass
            await db.execute(_UPSERT_EXACT if exact else _UPSERT,
                             {"role": role, "model": model, "provider": p})
        after = await _rows(db)
        diff = {role: {"before": before.get(role), "after": after.get(role)}
                for role in changes if before.get(role) != after.get(role)}
        if diff:
            res = (await db.execute(_INSERT_CHANGE_SET, {
                "actor": actor[:200], "scope": scope,
                "changes": json.dumps(diff, sort_keys=True), "undo_of": undo_of,
            })).mappings().first()
            recorded = _change_set_dict({"id": res["id"], "created_at": res["created_at"],
                                         "actor": actor[:200], "scope": scope, "changes": diff,
                                         "undo_of": undo_of})
        await db.commit()
    except BaseException:
        _restore_settings(snap)
        try:
            await db.rollback()
        except Exception:                          # the original error is the one to report
            logger.warning("model_change_rollback_failed scope=%s", scope)
        raise
    logger.info('event="model_change_set" actor=%s scope=%s id=%s roles=%s', actor, scope,
                recorded["id"] if recorded else "-", ",".join(sorted(diff)) or "-")
    # §17.3031 — every role change and every undo (a learning swap, a profile, a route, the chat) lands here
    if recorded:
        await _audit.record("model.undo" if undo_of else "model.change", actor=actor[:200],
                            target_type="model_change_set", target_id=recorded["id"],
                            detail={"scope": scope, "roles": sorted(diff), "undo_of": undo_of})
    return recorded


async def set_override(role: str, model: str, db, provider: str | None = None, *, actor: str,
                       scope: str = "role") -> dict | None:
    """Persist a switchable role's override and apply it in-process (one recorded change-set).

    Validates FIRST (raises ValueError on a non-switchable role / blank tag /
    unknown provider) so we never write an unusable row.
    """
    return await apply_model_changes(db, {role: {"model": model, "provider": provider}},
                                     actor=actor, scope=scope)


async def clear_override(role: str, db, *, actor: str, scope: str = "role") -> dict | None:
    """Remove a role's persisted override and revert it to the env default (one recorded change-set)."""
    return await apply_model_changes(db, {role: None}, actor=actor, scope=scope)


async def clear_all_overrides(db, *, actor: str) -> dict | None:
    """§17.2920 — clear every persisted override in ONE change-set (``/model reset``), so one undo restores all."""
    current = await _rows(db)
    return await apply_model_changes(db, {r: None for r in current if r in SWITCHABLE_ROLE_FIELDS},
                                     actor=actor, scope="roles-reset")


async def list_change_sets(db, limit: int = 20) -> list[dict]:
    """§17.2922 — the most recent change-sets, newest first."""
    rows = (await db.execute(_SELECT_HISTORY, {"limit": max(1, min(int(limit), 200))})).mappings().all()
    return [_change_set_dict(r) for r in rows]


async def undo_change_set(db, *, actor: str, change_set_id: str | None = None, dry_run: bool = False) -> dict:
    """§17.2921 — restore a change-set's "before" values: ``change_set_id``, or ``actor``'s latest change-set.

    Refused with ``UndoError`` when there is none (404), when its scope is not
    undoable (409), or when any role it changed no longer holds the value it set
    (409, naming each drifted role with the expected and current value): a later
    change is never silently overwritten. The undo is itself a change-set (scope
    ``undo``, ``undo_of`` set), so undoing it re-applies the original change.
    Returns ``{"undone": <the change-set restored>, "restore": {role: value}, "change_set": <the undo>}``;
    ``dry_run`` runs every check and returns the same shape with ``change_set: None``, writing nothing (the
    preview a confirm card shows; confirming then names that change-set by id).
    """
    try:
        await db.execute(_LOCK)                    # held until apply_model_changes commits (re-entrant)
        if change_set_id:
            row = (await db.execute(_SELECT_CHANGE_SET, {"id": change_set_id})).mappings().first()
        else:
            row = (await db.execute(_SELECT_LATEST_BY_ACTOR, {"actor": actor})).mappings().first()
        if row is None:
            raise UndoError(404, f"model change-set {change_set_id} not found" if change_set_id
                            else "no model change of yours to undo")
        target = _change_set_dict(row)
        if not target["undoable"]:
            hint = (" — turn the profile off with `/model profile off` (DELETE /config/profile), which also "
                    "restores its knobs") if target["scope"].startswith("profile") else ""
            raise UndoError(409, f"change-set {target['id']} ({target['scope']}) cannot be undone{hint}",
                            change_set=target)
        current = await _rows(db)
        drifted = {role: {"expected": ch.get("after"), "current": current.get(role)}
                   for role, ch in sorted(target["changes"].items()) if current.get(role) != ch.get("after")}
        if drifted:
            raise UndoError(409, "the model roles changed after that change-set; undo refused for: "
                            + ", ".join(drifted), drifted=drifted, change_set=target)
    except UndoError:
        await db.rollback()                        # release the lock
        raise
    restore = {role: ch.get("before") for role, ch in target["changes"].items()}
    if dry_run:
        await db.rollback()                        # release the lock; nothing was written
        return {"undone": target, "restore": restore, "change_set": None, "dry_run": True}
    done = await apply_model_changes(db, restore, actor=actor, scope="undo", exact=True, undo_of=target["id"])
    return {"undone": target, "restore": restore, "change_set": done, "dry_run": False}


async def list_overrides(db) -> dict[str, str]:
    """Return ``{role: model}`` for the rows currently overridden."""
    rows = (await db.execute(_SELECT_ALL)).mappings().all()
    return {r["role"]: r["model"] for r in rows}


async def list_provider_overrides(db) -> dict[str, str]:
    """§17.900 — ``{role: provider}`` for rows that pin a provider."""
    rows = (await db.execute(_SELECT_ALL)).mappings().all()
    return {r["role"]: r["provider"] for r in rows if r.get("provider")}


async def load_overrides_into_settings(db) -> int:
    """Replay every stored override onto the live settings singleton.

    Called once at lifespan startup, AFTER migrations create the table. Returns
    the count applied. Fail-soft per row: a stored role that is no longer
    switchable (config drift) is skipped + logged rather than crashing startup —
    the row stays so the operator can see/clear it.
    """
    applied = 0
    rows = (await db.execute(_SELECT_ALL)).mappings().all()
    for r in rows:
        role, model, provider = r["role"], r["model"], r.get("provider")
        if role not in SWITCHABLE_ROLE_FIELDS:
            logger.warning(
                "model_override_load_skip role=%s (no longer switchable)", role
            )
            continue
        try:
            set_runtime_model(role, model)
            applied += 1
        except ValueError as exc:
            logger.warning("model_override_load_skip role=%s err=%s", role, exc)
            continue
        # §17.900 — replay the provider pin too. Independently fail-soft: a
        # provider that has since been de-registered must not cost the role its
        # (valid) model override.
        if provider:
            try:
                set_runtime_provider(role, provider)
            except ValueError as exc:
                logger.warning("model_override_provider_load_skip role=%s err=%s",
                               role, exc)
    if applied:
        logger.info("model_overrides_loaded count=%d", applied)
    return applied
