"""§17.2217 — a github.com page read through the GitHub API, not scraped.

Research fetched github.com issue / README / file pages as HTML and ran
trafilatura over them. What it kept was the page chrome: measured 2026-12-06,
30 of the 175 Jellyfin rows in toon_v2 sourced from github.com open with
"You signed in with another tab or window. Reload to refresh your session…"
or "Repository navigation". The API returns the content itself: an issue's
title, body and comments; a repository's README; a file's text; a release's
notes.

``github_route(url)`` is the pure URL → API-route mapping; ``fetch_github_page``
runs it on the shared GitHub client (token, rate-limit check). Any URL it does
not map, and any API failure (404, rate limit, oversize, network), returns None
so the caller fetches the page the old way: never worse than before.
"""
from __future__ import annotations

import base64
import logging
import re
from urllib.parse import urlsplit

from app.utils.api_path import (
    FILE_SEGMENT,
    UnsafePathError,
    checked,
    multi_segment,
    safe_segments,
    segment,
)

logger = logging.getLogger("scaffold.research.github_page")

#: First path segments of github.com that are site pages, not an owner.
_RESERVED = frozenset({
    "about", "apps", "collections", "customer-stories", "enterprise", "events",
    "explore", "features", "login", "marketplace", "new", "notifications",
    "orgs", "organizations", "pricing", "pulls", "issues", "search", "settings",
    "signup", "sponsors", "topics", "trending", "users", "site", "security",
})
_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
#: Comments read per issue / pull request (one API page).
_MAX_COMMENTS = 30


def github_route(url: str) -> dict | None:
    """Map a github.com URL to the API read that returns its content.

    ``{"kind": "readme"|"issue"|"blob"|"release", "owner", "repo", ...}`` or
    None for anything else (discussions, commits, wikis, site pages)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    if (parts.hostname or "").lower() not in ("github.com", "www.github.com"):
        return None
    segs = [s for s in parts.path.split("/") if s]
    if len(segs) < 2:
        return None
    owner, repo = segs[0], segs[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if owner.lower() in _RESERVED or not _NAME.match(owner) or not _NAME.match(repo):
        return None
    # §17.2634 — every value that reaches the token-authenticated API path is
    # checked by the shared segment validator (no '.'/'..', literal or
    # percent-encoded); a URL that fails maps to nothing (plain fetch).
    try:
        segment(owner)
        segment(repo)
        rest = segs[2:]
        if not rest:
            return {"owner": owner, "repo": repo, "kind": "readme"}
        base = {"owner": owner, "repo": repo}
        if rest[0] in ("issues", "pull") and len(rest) >= 2 and rest[1].isdigit():
            return {**base, "kind": "issue", "number": int(rest[1])}
        if rest[0] == "blob" and len(rest) >= 3:
            path = "/".join(rest[2:])
            segment(rest[1])
            safe_segments(path, pattern=FILE_SEGMENT)
            return {**base, "kind": "blob", "ref": rest[1], "path": path}
        if rest[0] == "releases" and len(rest) >= 3 and rest[1] == "tag":
            tag = "/".join(rest[2:])
            safe_segments(tag)
            return {**base, "kind": "release", "tag": tag}
        if rest[0] == "tree" and len(rest) == 2:
            segment(rest[1])
            return {**base, "kind": "readme", "ref": rest[1]}
    except UnsafePathError as e:
        logger.warning("github_route_refused: url=%s reason=%s", url[:160], e)
        return None
    return None


def _issue_text(issue: dict, comments: list) -> str:
    kind = "Pull request" if issue.get("pull_request") else "Issue"
    labels = ", ".join(lb.get("name", "") for lb in issue.get("labels") or [] if isinstance(lb, dict))
    head = (f"# {issue.get('title', '').strip()}\n\n"
            f"{kind} #{issue.get('number')} ({issue.get('state', '?')})"
            + (f", labels: {labels}" if labels else "")
            + f", opened {str(issue.get('created_at') or '')[:10]}\n\n")
    body = (issue.get("body") or "").strip()
    out = [head + body]
    for c in comments[:_MAX_COMMENTS]:
        if not isinstance(c, dict):
            continue
        text = (c.get("body") or "").strip()
        if not text:
            continue
        who = (c.get("user") or {}).get("login", "?")
        out.append(f"Comment by {who} ({str(c.get('created_at') or '')[:10]}):\n{text}")
    return "\n\n".join(out)


async def fetch_github_page(url: str, *, max_chars: int | None = None) -> dict | None:
    """``{"text", "title", "date"}`` for a github.com URL ``github_route`` maps,
    read through the API; None when it does not map or the read fails."""
    route = github_route(url)
    if route is None:
        return None
    from app.config import settings
    from app.utils.github_ingest import GitHubRateLimitError, check_github_rate_limit
    from app.utils.http_clients import get_github_client

    cap = max_chars or settings.research_max_url_bytes
    try:
        o, r = segment(route["owner"]), segment(route["repo"])
        prefix = f"/repos/{o}/{r}/"
        client = get_github_client()
        kind = route["kind"]
        if kind == "issue":
            n = route["number"]
            resp = await client.get(checked(f"/repos/{o}/{r}/issues/{n}", prefix))
            check_github_rate_limit(resp)
            if resp.status_code != 200:
                raise _Miss(f"http_{resp.status_code}")
            issue = resp.json()
            comments: list = []
            if issue.get("comments"):
                cr = await client.get(checked(f"/repos/{o}/{r}/issues/{n}/comments", prefix),
                                      params={"per_page": _MAX_COMMENTS})
                check_github_rate_limit(cr)
                if cr.status_code == 200 and isinstance(cr.json(), list):
                    comments = cr.json()
            text = _issue_text(issue, comments)
            title = f"{issue.get('title', '').strip()} · {route['owner']}/{route['repo']}#{n}"
            date = str(issue.get("updated_at") or issue.get("created_at") or "")[:10]
        elif kind == "release":
            tag = "%2F".join(multi_segment(route["tag"]).split("/"))
            resp = await client.get(checked(f"/repos/{o}/{r}/releases/tags/{tag}", prefix))
            check_github_rate_limit(resp)
            if resp.status_code != 200:
                raise _Miss(f"http_{resp.status_code}")
            rel = resp.json()
            name = (rel.get("name") or rel.get("tag_name") or route["tag"]).strip()
            text = f"# {route['owner']}/{route['repo']} {name}\n\n{(rel.get('body') or '').strip()}"
            title = f"{route['owner']}/{route['repo']} {name}"
            date = str(rel.get("published_at") or rel.get("created_at") or "")[:10]
        else:
            if kind == "readme":
                path = f"/repos/{o}/{r}/readme"
                params = {"ref": route["ref"]} if route.get("ref") else None
            else:
                fpath = multi_segment(route["path"], pattern=FILE_SEGMENT)
                path = f"/repos/{o}/{r}/contents/{fpath}"
                params = {"ref": safe_segments(route["ref"])[0]}
            resp = await client.get(checked(path, prefix), params=params)
            check_github_rate_limit(resp)
            if resp.status_code != 200:
                raise _Miss(f"http_{resp.status_code}")
            data = resp.json()
            if not isinstance(data, dict) or data.get("type", "file") != "file":
                raise _Miss("not_a_file")
            size = data.get("size")
            if isinstance(size, int) and size > settings.github_max_blob_bytes:
                raise _Miss("oversize")
            raw = base64.b64decode(data.get("content") or "")
            if not raw or b"\x00" in raw[:8000]:
                raise _Miss("empty_or_binary")
            text = raw.decode("utf-8", errors="replace")
            title = f"{route['owner']}/{route['repo']}: {data.get('path') or 'README'}"
            date = ""
    except UnsafePathError as e:
        logger.warning("github_page_refused_path: url=%s reason=%s", url[:160], e)
        return None
    except _Miss as m:
        logger.info("github_page_api_miss: url=%s reason=%s", url[:160], m)
        return None
    except GitHubRateLimitError as e:
        logger.warning("github_page_rate_limited: url=%s %s", url[:160], e)
        return None
    except Exception as e:  # network, JSON, client not initialized
        logger.info("github_page_api_failed: url=%s err=%s: %s", url[:160], type(e).__name__, e)
        return None
    text = text.strip()
    if len(text) < 100:
        return None
    logger.info("github_page_api: url=%s kind=%s chars=%d", url[:160], route["kind"], len(text))
    return {"text": text[:cap], "title": title[:200], "date": date}


class _Miss(Exception):
    """The API had no usable content for this URL (the caller falls back)."""
