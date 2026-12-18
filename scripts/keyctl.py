#!/usr/bin/env python3
"""§17.807 — scoped API-key CLI (install-time multi-user option).

Mints, lists, and revokes the named keys that ``MULTI_USER_ENABLED`` auth
consults (api_keys, mig 066). Runs INSIDE the orchestrator container so it
shares the app's DATABASE_URL and session plumbing — the Makefile wraps each
subcommand with ``docker exec``:

    make key-add LABEL="alice laptop" [OWNER=alice] [ROLE=user|admin]
    make key-list [ALL=1]
    make key-revoke ID=3        # or:  make key-revoke LABEL="alice laptop"
    make key-add LABEL="owui pipelines" OWNER=owui SERVICE=1      # §17.2960 service key
    make key-delegates                                             # front-door users seen
    make key-delegate-map SERVICE=owui USER_ID=<owui user id> ROLE=admin [IDENTITY=admin]

§17.810 — OWNER is the user identity: several keys with the same OWNER are the
same user (they share job visibility). ROLE is the RBAC tier — 'user' (default,
sees only its own jobs) or 'admin' (sees/manages everything, like the master
key). Ownership + RBAC only take effect when MULTI_USER_ENABLED=true.

A freshly minted raw key is printed ONCE and never recoverable — only its
SHA-256 digest is stored. Distribute it as the X-API-Key value for that user.

§17.2960 — SERVICE=1 mints a service key: a front door (the OWUI pipelines) that sends
``X-Scaffold-On-Behalf-Of: <its user id>`` acts as that user, not as the key. Each user
is a ``user``-role principal ``<OWNER>/<user id>`` until ``key-delegate-map`` says
otherwise (another identity, or the admin role). Front-door roles are never trusted.

§17.3020 — single sign-on (OIDC_ENABLED): each provider subject that has signed in is listed by
``make sso-users``; a first login is a ``user``. ``make sso-map SUB=<sub> ROLE=admin [IDENTITY=…]``
is the operator's explicit mapping (it always wins over the optional OIDC_ADMIN_* allow-list and
applies to live sessions at once); ``make sso-revoke SUB=<sub>`` ends every session of a subject.

§17.3033 — per-principal quotas over the QUOTA_* defaults (0 = unlimited):

    make quotas                                                    # defaults + every override
    make quota-set WHO=alice JOBS_PER_DAY=20 CONCURRENT=2 USD_DAY=5 USD_MONTH=50 RESEARCH_PER_DAY=10
    make quota-set WHO=alice USD_DAY=none                          # drop one limit (back to the default)
    make quota-clear WHO=alice                                     # drop every override of alice

WHO is the principal identity: a key's OWNER tag (or key:<id>), an SSO identity (sso:… or its mapped
identity), a front-door user (<service>/<user id>), or ``admin``. Every change lands in the audit log.

§17.3140 — the console's Settings → Access (app/routers/access.py) does all of this over HTTP. Both call the SAME
module functions (api_keys / on_behalf_of / sso / quotas), which hold the validation and write the audit events;
this file only parses arguments and prints.
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from app.database import async_session
from app.modules import api_keys as ak
from app.modules import on_behalf_of as obo
from app.modules import quotas
from app.modules import sso


async def _add(label: str, owner: str | None, role: str, service: bool = False) -> int:
    try:
        label, owner = ak.validate_mint(label=label, owner=owner, role=role)
    except ValueError as exc:
        print(f"! {exc}")
        return 2
    async with async_session() as session:
        key_id, raw = await ak.add_key(session, label=label, owner=owner, role=role, acts_for_users=service)
    print(
        f"✓ minted key #{key_id}  label={label!r}  role={role}"
        + (f"  owner={owner!r}" if owner else "")
        + ("  SERVICE (acts for its front door's users)" if service else "")
    )
    print()
    print("  Raw key (shown once — store it now, it is not recoverable):")
    print(f"    {raw}")
    print()
    if service:
        print("  Put it in the front door's key (OWUI: Admin → Pipelines → api_key, every pipeline).")
        print(f"  Its users act as '{(owner or f'key:{key_id}')}/<user id>' (role user) until key-delegate-map.")
    else:
        print("  Use it as the X-API-Key header value for this user.")
    return 0


async def _delegates() -> int:
    async with async_session() as session:
        rows = await obo.list_principals(session)
    if not rows:
        print("(no front-door users yet — they appear on their first call through a service key)")
        return 0
    print(f"{'SERVICE':<16} {'USER ID':<38} {'ACTS AS':<30} {'ROLE':<6} FIRST SEEN")
    for r in rows:
        print(f"{r['service']:<16} {r['external_id']:<38} {r['acts_as']:<30} {r['role']:<6} {str(r['created_at'])[:19]}")
    return 0


async def _delegate_map(service: str, user: str, role: str, identity: str | None) -> int:
    try:
        async with async_session() as session:
            await obo.map_principal(session, service=service, external_id=user, identity=identity, role=role)
    except ValueError as exc:
        print(f"! {exc}")
        return 2
    acts_as = identity or obo.derived_identity(service, user)
    print(f"✓ {service} user {user!r} now acts as {acts_as!r} with role {role}")
    return 0


async def _sso_users() -> int:
    rows = await sso.list_principals()
    if not rows:
        print("(no single sign-on users yet — they appear on their first login)")
        return 0
    print(f"{'SUBJECT':<38} {'NAME':<24} {'ACTS AS':<34} {'ROLE':<14} {'SESSIONS':>8}  LAST LOGIN")
    for r in rows:
        role = r["role"] if r["mapped"] else "user (unmapped; allow-list may raise it)"
        print(f"{r['subject']:<38} {(r['display_name'] or ''):<24} {r['acts_as']:<34} {role:<14} "
              f"{r['live_sessions']:>8}  {str(r['last_login_at'] or '')[:19]}")
    return 0


async def _sso_map(subject: str, role: str, identity: str | None, issuer: str | None) -> int:
    try:
        await sso.map_principal(subject=subject, role=role, identity=identity, issuer=issuer)
    except ValueError as exc:
        print(f"! {exc}")
        return 2
    print(f"✓ SSO subject {subject!r} is now role {role}"
          + (f" acting as {identity!r}" if identity else "") + " (live sessions included)")
    return 0


async def _sso_revoke(subject: str, issuer: str | None) -> int:
    try:
        n = await sso.revoke_subject(subject=subject, issuer=issuer)
    except ValueError as exc:
        print(f"! {exc}")
        return 2
    print(f"✓ revoked {n} live session(s) of SSO subject {subject!r}" if n else f"! no live session for {subject!r}")
    return 0 if n else 1


async def _quotas() -> int:
    print("defaults (QUOTA_*; 0 = unlimited):")
    for name, v in quotas.defaults().items():
        print(f"  {name:<20} {v:g}")
    rows = await quotas.list_overrides()
    if not rows:
        print("(no per-principal overrides)")
        return 0
    print(f"{'IDENTITY':<34} {'UPDATED':<20} LIMITS")
    for r in rows:
        lim = ", ".join(f"{k}={v:g}" for k, v in sorted((r["limits"] or {}).items())) or "(none)"
        print(f"{r['identity']:<34} {str(r['updated_at'])[:19]:<20} {lim}")
    return 0


_QUOTA_FLAGS = {"concurrent": "concurrent_jobs", "jobs_per_day": "jobs_per_day", "usd_day": "llm_usd_per_day",
                "usd_month": "llm_usd_per_month", "research_per_day": "research_per_day"}


async def _quota_set(identity: str, given: dict[str, str | None]) -> int:
    limits: dict[str, float | None] = {}
    for flag, name in _QUOTA_FLAGS.items():
        raw = given.get(flag)
        if raw is None:
            continue
        if raw.strip().lower() in ("none", "default", "unset"):
            limits[name] = None
            continue
        try:
            limits[name] = float(raw)
        except ValueError:
            print(f"! {flag} must be a number (0 = unlimited) or 'none', got {raw!r}")
            return 2
    try:
        merged = await quotas.set_override(identity, limits, actor="operator:keyctl")
    except ValueError as exc:
        print(f"! {exc}")
        return 2
    shown = ", ".join(f"{k}={v:g}" for k, v in sorted(merged.items())) or "(none — back to the defaults)"
    print(f"✓ quotas for {identity!r}: {shown}")
    return 0


async def _quota_clear(identity: str) -> int:
    if await quotas.clear_override(identity, actor="operator:keyctl"):
        print(f"✓ {identity!r} is back on the default quotas")
        return 0
    print(f"! no override for {identity!r}")
    return 1


async def _list(include_revoked: bool) -> int:
    async with async_session() as session:
        rows = await ak.list_keys(session, include_revoked=include_revoked)
    if not rows:
        print("(no keys)" if include_revoked else "(no live keys — try ALL=1 to include revoked)")
        return 0
    print(f"{'ID':>4}  {'LABEL':<24} {'OWNER':<16} {'ROLE':<6} {'CREATED':<20} STATUS")
    for r in rows:
        status = "revoked" if r["revoked_at"] else "live"
        created = str(r["created_at"])[:19]
        role = r.get("role") or "user"
        print(
            f"{r['id']:>4}  {(r['label'] or ''):<24} {(r['owner'] or ''):<16} "
            f"{role:<6} {created:<20} {status}"
        )
    return 0


async def _revoke(key_id: int | None, label: str | None) -> int:
    async with async_session() as session:
        n = await ak.revoke_key(session, key_id=key_id, label=label)
    target = f"#{key_id}" if key_id is not None else f"label={label!r}"
    if n:
        print(f"✓ revoked {n} key(s) matching {target}")
        return 0
    print(f"! no live key matching {target} (already revoked, or not found)")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="keyctl", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="mint a new scoped key")
    p_add.add_argument("--label", required=True, help="human label, e.g. 'alice laptop'")
    p_add.add_argument("--owner", default=None, help="owner tag = the user identity (multiple keys can share one owner → one user)")
    p_add.add_argument(
        "--role", default="user", choices=("user", "admin"),
        help="RBAC role (§17.810): 'user' (own jobs only, default) or 'admin' (all jobs)",
    )
    p_add.add_argument(
        "--service", action="store_true",
        help="§17.2960 service key: honour X-Scaffold-On-Behalf-Of (a front door acting for its users)",
    )

    p_list = sub.add_parser("list", help="list keys")
    p_list.add_argument("--all", action="store_true", help="include revoked keys")

    p_rev = sub.add_parser("revoke", help="revoke a key by id or label")
    g = p_rev.add_mutually_exclusive_group(required=True)
    g.add_argument("--id", type=int, help="key id from `list`")
    g.add_argument("--label", help="key label (revokes all live keys with this label)")

    sub.add_parser("delegates", help="list the front-door users service keys have acted for (§17.2960)")
    p_map = sub.add_parser("delegate-map", help="give a front-door user an identity / role (§17.2960)")
    p_map.add_argument("--service", required=True, help="the service key's owner tag (see `delegates`)")
    p_map.add_argument("--user", required=True, help="the front door's user id (see `delegates`)")
    p_map.add_argument("--role", default="user", choices=("user", "admin"))
    p_map.add_argument("--identity", default=None, help="act as this identity (default: <service>/<user id>)")

    sub.add_parser("sso-users", help="list the single sign-on subjects that have logged in (§17.3020)")
    p_smap = sub.add_parser("sso-map", help="give an SSO subject a role / identity (§17.3020)")
    p_smap.add_argument("--subject", required=True, help="the provider's 'sub' (see `sso-users`)")
    p_smap.add_argument("--role", default="user", choices=("user", "admin"))
    p_smap.add_argument("--identity", default=None, help="act as this identity (default: the derived sso:… one)")
    p_smap.add_argument("--issuer", default=None, help="default: the configured OIDC_ISSUER")
    p_srev = sub.add_parser("sso-revoke", help="end every live session of an SSO subject (§17.3020)")
    p_srev.add_argument("--subject", required=True)
    p_srev.add_argument("--issuer", default=None)

    sub.add_parser("quotas", help="show the default quotas and every per-principal override (§17.3033)")
    p_qset = sub.add_parser("quota-set", help="set one principal's quota overrides (§17.3033); 'none' drops one")
    p_qset.add_argument("--identity", required=True)
    for flag in _QUOTA_FLAGS:
        p_qset.add_argument(f"--{flag.replace('_', '-')}", dest=flag, default=None)
    p_qclr = sub.add_parser("quota-clear", help="drop every quota override of a principal (§17.3033)")
    p_qclr.add_argument("--identity", required=True)

    args = parser.parse_args(argv)

    if args.cmd == "add":
        return asyncio.run(_add(args.label, args.owner, args.role, args.service))
    if args.cmd == "delegates":
        return asyncio.run(_delegates())
    if args.cmd == "delegate-map":
        return asyncio.run(_delegate_map(args.service, args.user, args.role, args.identity))
    if args.cmd == "sso-users":
        return asyncio.run(_sso_users())
    if args.cmd == "sso-map":
        return asyncio.run(_sso_map(args.subject, args.role, args.identity, args.issuer))
    if args.cmd == "sso-revoke":
        return asyncio.run(_sso_revoke(args.subject, args.issuer))
    if args.cmd == "quotas":
        return asyncio.run(_quotas())
    if args.cmd == "quota-set":
        return asyncio.run(_quota_set(args.identity, {f: getattr(args, f) for f in _QUOTA_FLAGS}))
    if args.cmd == "quota-clear":
        return asyncio.run(_quota_clear(args.identity))
    if args.cmd == "list":
        return asyncio.run(_list(args.all))
    if args.cmd == "revoke":
        return asyncio.run(_revoke(args.id, args.label))
    parser.error(f"unknown command {args.cmd!r}")  # unreachable (required subparser)
    return 2


if __name__ == "__main__":
    sys.exit(main())
