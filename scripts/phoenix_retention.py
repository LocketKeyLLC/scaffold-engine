#!/usr/bin/env python3
"""§17.2177 — keep Phoenix's traces for 14 days (the llm_traces window), on an instance that already exists.

The Phoenix trace store had no retention: scaffold-engine_phoenix-data reached 27 GB (phoenix.db). The pinned image
(17.2.0) reads PHOENIX_DEFAULT_RETENTION_POLICY_DAYS (set in docker-compose.yml) -- but ONLY when it creates its
default retention policy, i.e. on a fresh volume (`phoenix/db/facilitator.py: _ensure_default_project_trace_
retention_policy`: "If the default policy already exists, this function makes no changes"). An existing volume keeps
the "retain forever" policy it was born with. This script patches that policy (id 0, the default for every project
without its own) through Phoenix's GraphQL API.

    python scripts/phoenix_retention.py                 # read: print the default policy, change nothing
    python scripts/phoenix_retention.py --apply         # set max 14 days, enforced daily at 03:00 UTC

Phoenix deletes the old traces on the policy's own schedule; SQLite does not give the space back by itself --
after the first prune, `VACUUM` the database with Phoenix stopped to shrink phoenix.db.

§17.3072 — with Phoenix's authentication on (PHOENIX_SECRET set), every call sends PHOENIX_API_KEY (environment or
.env, read by scripts/phoenix_api.py) as ``Authorization: Bearer``; a refusal names `make phoenix-key`. The
``--apply`` patch is admin-only (a SYSTEM key is refused), so it logs in with PHOENIX_ADMIN_PASSWORD when that is set.
"""
from __future__ import annotations

import argparse
import base64
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import phoenix_api  # noqa: E402

DEFAULT_URL = "http://127.0.0.1:6006/graphql"
POLICY_ID = base64.b64encode(b"ProjectTraceRetentionPolicy:0").decode()
DAYS = 14
CRON = "0 3 * * *"

QUERY = """query($id: ID!) { node(id: $id) { ... on ProjectTraceRetentionPolicy { id name cronExpression
  rule { __typename ... on TraceRetentionRuleMaxDays { maxDays } ... on TraceRetentionRuleMaxCount { maxCount }
         ... on TraceRetentionRuleMaxDaysOrCount { maxDays maxCount } } } } }"""
PATCH = """mutation($input: PatchProjectTraceRetentionPolicyInput!) { patchProjectTraceRetentionPolicy(input: $input) {
  node { id name cronExpression rule { __typename ... on TraceRetentionRuleMaxDays { maxDays } } } } }"""


def gql(url: str, query: str, variables: dict, key: str | None = None, opener=None) -> dict:
    """One GraphQL call. ``opener`` (an admin login session) replaces the key; otherwise PHOENIX_API_KEY is sent."""
    if opener is not None:
        key = ""
    body = phoenix_api.request_json(url, {"query": query, "variables": variables}, opener=opener,
                                    key=phoenix_api.api_key() if key is None else key) or {}
    if body.get("errors"):
        raise SystemExit(f"Phoenix answered errors: {body['errors']}")
    return body.get("data") or {}


def patch_input(days: int = DAYS, cron: str = CRON) -> dict:
    return {"id": POLICY_ID, "cronExpression": cron, "rule": {"maxDays": {"maxDays": float(days)}}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--days", type=int, default=DAYS)
    ap.add_argument("--apply", action="store_true", help="patch the policy (default: only read it)")
    a = ap.parse_args(argv)
    if a.days <= 0:
        raise SystemExit("--days must be positive (0 means keep forever, which is the problem)")
    now = gql(a.url, QUERY, {"id": POLICY_ID}).get("node")
    print("default retention policy now:", json.dumps(now))
    if not a.apply:
        print(f"(read only; --apply sets max {a.days} days, cron {CRON!r})")
        return 0
    # §17.3072 — the patch is admin-only: a SYSTEM key is refused ("Only admin can perform this action"). With an
    # admin bootstrap password configured (auth on), log in as the admin; with none, Phoenix runs with auth off.
    session = (phoenix_api.admin_session(phoenix_api.base_of(a.url))
               if phoenix_api.env_value("PHOENIX_ADMIN_PASSWORD") else None)
    done = gql(a.url, PATCH, {"input": patch_input(a.days)}, opener=session)
    print("default retention policy set:", json.dumps(done["patchProjectTraceRetentionPolicy"]["node"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
