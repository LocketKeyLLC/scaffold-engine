"""MCP server registry — the set of external MCP servers the engine may call
as DAG nodes (tool='MCP'), §17.772.

Two sources, merged by name:

  1. **Config seed** — ``settings.mcp_servers_config`` (a JSON array). Read-only,
     survives nothing but a redeploy; good for baking in a fixed fleet.
  2. **DB table** — ``mcp_servers`` (migration 060). Runtime-managed via
     ``app/routers/mcp.py``; a DB row **overrides** a config entry with the
     same ``name``.

The merge policy (DB-over-config) mirrors the valve/env fallback pattern used
elsewhere: a durable, operator-set value wins over the shipped default.

This module owns only *specs and persistence*. Actually talking to a server
(list/call tools) lives in ``app/modules/mcp_client.py``.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.utils.savepoint import savepoint

logger = logging.getLogger("scaffold.mcp")

Transport = Literal["streamable_http", "stdio"]

_SELECT_COLS = (
    "name, transport, endpoint, command, args, env, headers, enabled, description"
)
#: §17.2900 — the runner's pinned certificate fingerprint (alembic 0017). Read in a savepoint with a fallback, so a
#: database the migration has not reached yet still lists its servers (unpinned -- an https runner is then refused).
_SELECT_COLS_TLS = _SELECT_COLS + ", tls_fingerprint"


@dataclass
class McpServerSpec:
    """A single consumable MCP server, normalized across both sources."""

    name: str
    transport: Transport
    endpoint: str | None = None            # streamable_http URL
    command: str | None = None             # stdio launcher
    args: list[str] = field(default_factory=list)   # stdio argv tail
    env: dict[str, str] | None = None      # stdio subprocess env overrides
    headers: dict[str, str] | None = None  # streamable_http request headers
    enabled: bool = True
    description: str | None = None
    source: Literal["config", "db"] = "db"
    #: §17.2900 — SHA-256 of the server's TLS certificate (64 lower-case hex), pinned for an https:// runner.
    tls_fingerprint: str | None = None

    def validate(self) -> None:
        if self.transport not in ("streamable_http", "stdio"):
            raise ValueError(
                f"mcp server {self.name!r}: unknown transport {self.transport!r}"
            )
        if self.transport == "stdio":
            if not self.command:
                raise ValueError(f"mcp server {self.name!r}: stdio requires 'command'")
            # §17.1172 — a stdio row is a command the orchestrator execs in its
            # OWN container. Refuse it unless the operator opted in, whatever
            # the caller's role.
            if not settings.mcp_allow_stdio:
                raise ValueError(
                    f"mcp server {self.name!r}: stdio transport is disabled "
                    "(it runs a command inside the orchestrator container). "
                    "Set MCP_ALLOW_STDIO=true to enable it."
                )
        if self.transport == "streamable_http" and not self.endpoint:
            raise ValueError(
                f"mcp server {self.name!r}: streamable_http requires 'endpoint'"
            )
        # §17.2900 — the pin in its one stored form, and the scheme/pin rules (an https runner needs a pin; a pin
        # needs https). Checked here, so registration AND every connection (`_open_session` validates) enforce it.
        from app.modules import runner_tls
        if self.tls_fingerprint is not None:
            fp = str(self.tls_fingerprint).strip()
            self.tls_fingerprint = runner_tls.normalize_fingerprint(fp) if fp else None
        runner_tls.check_endpoint(self)

    def public_dict(self) -> dict[str, Any]:
        """Serialize for API responses. Redacts header/env *values* — they may
        carry bearer tokens — while keeping the key names visible."""
        return {
            "name": self.name,
            "transport": self.transport,
            "endpoint": self.endpoint,
            "command": self.command,
            "args": list(self.args or []),
            "env_keys": sorted((self.env or {}).keys()),
            "header_keys": sorted((self.headers or {}).keys()),
            "enabled": self.enabled,
            "description": self.description,
            "source": self.source,
            # §17.2900 — not a secret: the operator compares it with what the runner's install printed.
            "tls_fingerprint": self.tls_fingerprint and _tls_display(self.tls_fingerprint),
            "unencrypted": _tls_unencrypted(self),
        }


def _tls_display(fp: str) -> str:
    from app.modules.runner_tls import display
    return display(fp)


def _tls_unencrypted(spec: "McpServerSpec") -> bool:
    from app.modules.runner_tls import is_unencrypted
    return is_unencrypted(spec)


# §17.1177 — header values are CREDENTIALS. `mcp_servers.headers` was written
# as plain jsonb, so the runner's `X-Runner-Token` — the only thing standing
# between the LAN and command execution on the operator's Proxmox host — sat in
# the clear in Postgres, in every `pg_dump` and in every backup tarball. The
# §17.900 provider keys are Fernet-encrypted and this was not.
#
# No schema migration: the ciphertext carries a marker prefix, so a row written
# before this reads back unchanged and is encrypted on its next upsert. A value
# that cannot be decrypted (rotated `SCAFFOLD_SECRET_KEY`) returns as-is rather
# than as None — a header the engine cannot read is better surfaced as a 401
# from the target than as a silently header-less request.
_ENC_PREFIX = "enc:v1:"


def _encrypt_values(headers: dict | None) -> dict | None:
    if not headers:
        return headers
    from app.utils.secrets import encrypt
    out = {}
    for k, v in headers.items():
        sv = str(v)
        if sv.startswith(_ENC_PREFIX):
            out[k] = sv
            continue
        try:
            out[k] = _ENC_PREFIX + encrypt(sv)
        except Exception as exc:      # no derivation secret — do not silently downgrade
            logger.error("mcp header encryption failed for %r: %s (storing plaintext)", k, exc)
            out[k] = sv
    return out


def _decrypt_values(headers: dict | None) -> dict | None:
    if not headers:
        return headers
    from app.utils.secrets import decrypt
    out = {}
    for k, v in headers.items():
        sv = str(v)
        if not sv.startswith(_ENC_PREFIX):
            out[k] = sv                        # written before §17.1177
            continue
        plain = decrypt(sv[len(_ENC_PREFIX):])
        out[k] = plain if plain is not None else sv
    return out


def _coerce_json(value: Any, default: Any) -> Any:
    """asyncpg may hand back a JSONB column as a str or as decoded Python.
    Normalize either into a Python object."""
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return default


def _spec_from_dict(entry: dict[str, Any], *, source: Literal["config", "db"]) -> McpServerSpec:
    if not isinstance(entry, dict):
        raise ValueError(f"mcp server entry must be an object, got {type(entry).__name__}")
    name = entry.get("name")
    if not name or not isinstance(name, str):
        raise ValueError("mcp server entry missing a string 'name'")
    return McpServerSpec(
        name=name,
        transport=entry.get("transport"),  # validated below
        endpoint=entry.get("endpoint"),
        command=entry.get("command"),
        args=list(_coerce_json(entry.get("args"), []) or []),
        env=_coerce_json(entry.get("env"), None),
        headers=_coerce_json(entry.get("headers"), None),
        enabled=bool(entry.get("enabled", True)),
        description=entry.get("description"),
        source=source,
        tls_fingerprint=entry.get("tls_fingerprint"),
    )


def parse_config_seed() -> dict[str, McpServerSpec]:
    """Parse ``settings.mcp_servers_config`` into name→spec. Never raises —
    a malformed seed logs and yields the valid subset (a bad env var must not
    brick the orchestrator at import)."""
    raw = (settings.mcp_servers_config or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.error("mcp_servers_config is not valid JSON: %s", exc)
        return {}
    if not isinstance(data, list):
        logger.error("mcp_servers_config must be a JSON array, got %s", type(data).__name__)
        return {}
    out: dict[str, McpServerSpec] = {}
    for entry in data:
        try:
            spec = _spec_from_dict(entry, source="config")
            spec.validate()
            out[spec.name] = spec
        except Exception as exc:
            logger.error("skipping invalid mcp_servers_config entry: %s", exc)
    return out


async def _db_rows(db: AsyncSession) -> list:
    """The registry rows, with ``tls_fingerprint`` when the column exists (§17.2900)."""
    from sqlalchemy.exc import DBAPIError
    try:
        async with savepoint(db):   # §17.3410 — the shared helper, as its siblings use
            return list((await db.execute(text(f"SELECT {_SELECT_COLS_TLS} FROM mcp_servers"))).mappings().all())  # noqa: S608 — column-list constant
    except DBAPIError as exc:
        if "tls_fingerprint" not in str(exc):
            raise
        logger.warning("mcp_servers.tls_fingerprint missing (alembic 0017 not applied): reading without pins")
    return list((await db.execute(text(f"SELECT {_SELECT_COLS} FROM mcp_servers"))).mappings().all())  # noqa: S608 — column-list constant


def _row_fingerprint(r: Any) -> str | None:
    try:
        v = r["tls_fingerprint"]
    except (KeyError, IndexError):
        return None
    return str(v) if v else None


async def _db_servers(db: AsyncSession) -> dict[str, McpServerSpec]:
    rows = await _db_rows(db)
    out: dict[str, McpServerSpec] = {}
    for r in rows:
        out[r["name"]] = McpServerSpec(
            name=r["name"],
            transport=r["transport"],
            endpoint=r["endpoint"],
            command=r["command"],
            args=list(_coerce_json(r["args"], []) or []),
            env=_decrypt_values(_coerce_json(r["env"], None)),          # §17.2575
            headers=_decrypt_values(_coerce_json(r["headers"], None)),
            enabled=bool(r["enabled"]),
            description=r["description"],
            source="db",
            tls_fingerprint=_row_fingerprint(r),
        )
    return out


async def list_servers(db: AsyncSession, *, include_disabled: bool = False) -> list[McpServerSpec]:
    """Merged view (config seed under DB override), sorted by name."""
    merged: dict[str, McpServerSpec] = dict(parse_config_seed())
    merged.update(await _db_servers(db))  # DB wins by name
    specs = list(merged.values())
    if not include_disabled:
        specs = [s for s in specs if s.enabled]
    return sorted(specs, key=lambda s: s.name)


async def get_server(db: AsyncSession, name: str) -> McpServerSpec | None:
    """Resolve a single server by name (DB overrides config). Returns even
    disabled servers — the caller decides whether 'disabled' is an error."""
    db_rows = await _db_servers(db)
    if name in db_rows:
        return db_rows[name]
    return parse_config_seed().get(name)


async def upsert_server(db: AsyncSession, spec: McpServerSpec) -> McpServerSpec:
    """Create or update a DB-backed server. Config-seed servers cannot be
    edited here — a DB row with the same name simply overrides them."""
    spec.source = "db"
    spec.validate()
    await db.execute(
        text(
            """
            INSERT INTO mcp_servers
                (name, transport, endpoint, command, args, env, headers, enabled, description,
                 tls_fingerprint)
            VALUES
                (:name, :transport, :endpoint, :command,
                 CAST(:args AS jsonb), CAST(:env AS jsonb), CAST(:headers AS jsonb),
                 :enabled, :description, :tls_fingerprint)
            ON CONFLICT (name) DO UPDATE SET
                transport   = EXCLUDED.transport,
                endpoint    = EXCLUDED.endpoint,
                command     = EXCLUDED.command,
                args        = EXCLUDED.args,
                env         = EXCLUDED.env,
                headers     = EXCLUDED.headers,
                enabled     = EXCLUDED.enabled,
                description = EXCLUDED.description,
                tls_fingerprint = EXCLUDED.tls_fingerprint
            """
        ),
        {
            "name": spec.name,
            "transport": spec.transport,
            "endpoint": spec.endpoint,
            "command": spec.command,
            "args": json.dumps(list(spec.args or [])),
            # §17.2575 — a stdio server's env carries the same tokens a header does (public_dict already hides
            # its values): encrypted at rest like the headers (§17.1177); a row written before reads back as-is
            # and is encrypted on its next upsert.
            "env": json.dumps(_encrypt_values(spec.env)) if spec.env is not None else None,
            "headers": (json.dumps(_encrypt_values(spec.headers))
                        if spec.headers is not None else None),
            "enabled": spec.enabled,
            "description": spec.description,
            "tls_fingerprint": spec.tls_fingerprint,
        },
    )
    return spec


async def delete_server(db: AsyncSession, name: str) -> bool:
    """Delete a DB-backed server. Returns False if no DB row existed (a
    config-seed entry of the same name is untouched and re-emerges)."""
    result = await db.execute(
        text("DELETE FROM mcp_servers WHERE name = :name"), {"name": name}
    )
    return bool(result.rowcount)
