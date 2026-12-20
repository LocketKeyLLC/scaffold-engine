"""§17.1064 — secret redaction at the capture funnel.

Every operator paste is stored verbatim in ``assist_turns``, distilled into
the facts ledger and re-injected into later prompts — including cloud
models. Nothing masked anything, so a pasted key became a durable "fact".
This runs ONCE, at ``ingest_turn`` (the §17.751 chokepoint), on operator
turns only, and replaces credential VALUES with ``[REDACTED:<kind>]`` while
keeping the paste's shape so verification and the recap still read it.

Detection is detect-secrets' keyword and known-format plugins, line by
line — the entropy plugins are deliberately OFF: on terminal output they
flag container ids, image digests and every base64-looking token, which is
the noise that would make an operator switch the whole thing off. House
regexes cover shapes those plugins miss on this engine's surfaces
(OpenAI-style ``sk-…`` keys, header values, shell assignments, WireGuard
key lines, URL query credentials, ``mysql -p…``, ``echo pw | sudo -S``).
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger("scaffold")

_PLUGINS = [{"name": n} for n in (
    "AWSKeyDetector", "GitHubTokenDetector", "GitLabTokenDetector", "SlackDetector",
    "PrivateKeyDetector", "JwtTokenDetector", "BasicAuthDetector", "KeywordDetector",
    "StripeDetector", "OpenAIDetector", "TwilioKeyDetector", "SendGridDetector",
    "DiscordBotTokenDetector", "TelegramBotTokenDetector", "AzureStorageKeyDetector",
    "MailchimpDetector", "NpmDetector", "PypiTokenDetector", "SoftlayerDetector",
    "SquareOAuthDetector", "IbmCloudIamDetector", "IbmCosHmacDetector", "ArtifactoryDetector",
    "CloudantDetector",
)]
# Each house pattern names the secret VALUE as the group ``v`` (or ``v2``);
# everything around it (the header name, the ``export NAME=`` prefix, the pipe
# into ``sudo -S``) is kept so the paste still reads.
#
# §17.2113 — a value that is itself a placeholder or a shell read
# (``<API_KEY>``, ``$SONARR_API_KEY``, ``${X}``, ``$(cat …)``, ``***``, an
# earlier redaction, a boolean) is not a secret: leaving it keeps the engine's
# own drafts readable.
_NOT_A_VALUE = (r"(?![$<{*\[(%]|REDACTED|(?:true|false|null|none|yes|no|required|"
                r"optional|hidden)(?![A-Za-z0-9]))")
_CRED_NAME = (r"[A-Za-z0-9_]*?(?:password|passwd|passphrase|secret|token|api[_-]?key|apikey|"
              r"access[_-]?key|private[_-]?key|auth[_-]?key|_pass|_pw)")
_HOUSE = [
    ("OpenAI-style key", re.compile(r"\b(?P<v>sk-(?:proj-)?[A-Za-z0-9_-]{20,})")),
    ("API key header", re.compile(r"(?i)x-api-key\s*[:=]\s*(?P<v>[A-Za-z0-9._~+/=-]{16,})")),
    ("Bearer token", re.compile(r"(?i)authorization\s*:\s*bearer\s+(?P<v>[A-Za-z0-9._~+/=-]{16,})")),
    # §17.2113 — `Authorization: Basic <b64 user:pass>` / `Token <t>`.
    ("Authorization header", re.compile(
        r"(?i)authorization\s*:\s*(?:basic|token|digest)\s+(?P<v>[A-Za-z0-9._~+/=-]{8,})")),
    # §17.1281 — a verify check `cat`'d Prowlarr's config.xml into the node's
    # record: the key the engine stores by reference reached the record in clear.
    ("*arr API key", re.compile(r"(?i)<apikey>\s*(?P<v>[A-Za-z0-9]{16,64})")),
    ("XML password", re.compile(r"(?i)<password>\s*(?P<v>[^<\s]{4,})")),
    ("JSON api key", re.compile(r"(?i)\"api[_-]?key\"\s*:\s*\"(?P<v>[A-Za-z0-9._~+/=-]{16,})")),
    # §17.2113 — shapes detect-secrets' keyword plugin does not read on a shell
    # line (it wants quotes): a WireGuard key line, `PGPASSWORD=…`,
    # `export SONARR_API_KEY=<hex>`, `aws_secret_access_key = …`, `--password=…`.
    ("WireGuard key", re.compile(
        r"(?i)\b(?:private|preshared)\s*key\s*[:=]\s*(?P<v>[A-Za-z0-9+/]{42,43}=)")),
    ("Credential assignment", re.compile(
        r"(?i)(?<![A-Za-z0-9])" + _CRED_NAME + r"(?![A-Za-z0-9])[\"']?"
        r"(?:\s*[:=]\s*(?P<q>[\"'])" + _NOT_A_VALUE + r"(?P<v>[^\"'\s][^\"']{2,}?)(?P=q)"
        # unquoted: `=` only — `passwd:  files systemd` (nsswitch.conf) is not one
        r"|\s*=\s*" + _NOT_A_VALUE + r"(?P<v2>[^\s\"'`;&|,}<>]{3,}))")),
    # `curl '…/api/v3/series?apikey=<hex>'` — §17.1391 masked this only on the
    # run-output path; an operator paste reached the ledger in clear.
    ("URL credential", re.compile(
        r"(?i)[?&](?:api[_-]?key|apikey|access[_-]?token|token|password|passwd|secret|"
        r"X-Plex-Token|auth)=" + _NOT_A_VALUE + r"(?P<v>[^&\s'\"#]{4,})")),
    # `mysql -uroot -pS3cret` — the password is glued to -p.
    ("mysql password", re.compile(
        r"(?i)\bmysql(?:dump|admin|import)?\b[^\n|;&]*?\s-p(?P<v>'(?![$<])[^']+'|\"(?![$<])[^\"]+\"|[^\s'\"$<]\S*)")),
    # `echo 'pw' | sudo -S …` / `sudo -S … <<< 'pw'`.
    ("sudo password", re.compile(
        r"(?i)\b(?:echo|printf)\s+(?:-[ne]\s+)?(?:'%s(?:\\n)?'\s+)?"
        r"(?P<v>'(?![$<])[^']+'|\"(?![$<])[^\"]+\"|[^\s|$<'\"]+)(?=\s*\|\s*sudo\b[^|\n]*?\s-S\b)")),
    ("sudo password", re.compile(
        r"(?i)\bsudo\b[^|\n]*?\s-S\b[^\n]*?<<<\s*(?P<v>'(?![$<])[^']+'|\"(?![$<])[^\"]+\"|[^\s$<'\"]+)")),
]
#: detect-secrets' regexes are line-oriented and slow on a megabyte line, so
#: it reads a long line in overlapping windows; the house regexes always read
#: the whole line (§17.2113 — a line over the old 4000-char cap passed
#: through with NO redaction at all).
_WINDOW = 4000
_OVERLAP = 512
#: §17.2113 — detect-secrets returns only the plugin's capture group (`ghp`
#: of `ghp_…`, `glpat` of `glpat-…`, a JWT without its signature), so the
#: replace left the token body in clear. The value is grown to the whole token
#: it sits in before it is replaced.
_TOKEN_LEFT = r"[A-Za-z0-9_-]*"  # noqa: S105 — a regex fragment, not a credential
_TOKEN_RIGHT = r"[A-Za-z0-9._~+/=-]*"  # noqa: S105 — a regex fragment, not a credential


def _windows(line: str) -> list[str]:
    if len(line) <= _WINDOW:
        return [line]
    step = _WINDOW - _OVERLAP
    return [line[i:i + _WINDOW] for i in range(0, len(line) - _OVERLAP, step)]


def _scan_line(line: str) -> list[tuple[str, str]]:
    """``[(kind, secret_value)]`` for one line, via detect-secrets. Fail-soft
    to [] if the library is unavailable (the house regexes still run). A line
    longer than ``_WINDOW`` is read in overlapping windows."""
    try:
        from detect_secrets.core import scan
        from detect_secrets.settings import transient_settings
    except Exception:
        return []
    out: list[tuple[str, str]] = []
    with transient_settings({"plugins_used": _PLUGINS}):
        for w in _windows(line):
            for hit in scan.scan_line(w):
                if hit.secret_value and (hit.type, hit.secret_value) not in out:
                    out.append((hit.type, hit.secret_value))
    return out


def _house_sub(kind: str, kinds: list[str]):
    def _sub(m: re.Match) -> str:
        g = "v" if m.group("v") is not None else "v2"
        if m.groupdict().get(g) is None:            # pragma: no cover - every pattern names v
            return m.group(0)
        kinds.append(kind)
        base = m.start(0)
        s, e = m.span(g)
        whole = m.group(0)
        return whole[:s - base] + f"[REDACTED:{kind}]" + whole[e - base:]
    return _sub


def redact_secrets(text: str) -> tuple[str, list[str]]:
    """Return ``(redacted_text, kinds)``. ``kinds`` lists the detector names
    that fired (never the values) for the log line and the turn's metadata."""
    if not text:
        return text, []
    kinds: list[str] = []
    out_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        tail = line[len(body):]
        new = body
        for kind, value in _scan_line(body):
            if not value or value not in new:
                continue
            rx = re.compile(_TOKEN_LEFT + re.escape(value) + _TOKEN_RIGHT)
            new, n = rx.subn(f"[REDACTED:{kind}]", new)
            if n:
                kinds.append(kind)
        for kind, rx in _HOUSE:
            new = rx.sub(_house_sub(kind, kinds), new)
        out_lines.append(new + tail)
    return "".join(out_lines), kinds


def redact_operator_text(content: str, *, where: str, session_id: str | None = None,
                         node_key: str | None = None) -> str:
    """§17.1064/§17.2114 — the ONE operator-paste funnel: ``ingest_turn`` and
    every path that stores or forwards an operator's pasted evidence without
    passing through it (``/submit`` → ``submit_step``, which wrote the paste to
    ``assist_steps.evidence`` / ``dag_nodes.output_text`` and handed it raw to
    facts capture, the success verifier and the reconcile). Gated by
    ``assist_redact_secrets_enabled``; fail-soft (returns the input)."""
    from app.config import settings

    if not content or not settings.assist_redact_secrets_enabled:
        return content
    try:
        out, kinds = redact_secrets(content)
    except Exception as exc:  # noqa: BLE001 - redaction never stops the turn
        logger.warning("assist_secret_redaction_failed where=%s session_id=%s err=%r",
                       where, session_id, exc)
        return content
    if kinds:
        logger.warning("assist_secret_redacted where=%s session_id=%s node_key=%s kinds=%s",
                       where, session_id, node_key, sorted(set(kinds)))
    return out


# ── §17.2557 — the model-request chokepoint ──────────────────────────────────
#
# `redact_operator_text` masks what an operator PASTED, where it is stored. The turn loop then sent the raw paste on
# to the decide/fix/research models, to llm_traces and into web-search queries. Every model request now passes
# `mask_secret_formats` in `model_router` (and the search query before it leaves). It is not `redact_secrets`:
# measured over the engine's own source (8.9 MB, the text CodeGen prompts carry) that took 2.7 s per 100 KB and
# rewrote 38 ordinary code lines (`token = m.group(2)`, `api_key=api_key`) -- a corrupted prompt for every code
# step. This reads only shapes that are a credential wherever they appear (a vendor key prefix, a key block, an
# auth header or URL credential with a literal value), regex-only, and leaves code identifiers alone.
_FORMATS: list[tuple[str, re.Pattern[str]]] = [
    ("Private key", re.compile(
        r"-----BEGIN (?P<h>[A-Z0-9 ]*PRIVATE KEY)-----(?P<v>[\s\S]+?)-----END (?P=h)-----")),
    ("Anthropic key", re.compile(r"\b(?P<v>sk-ant-[A-Za-z0-9_-]{20,})")),
    ("OpenAI-style key", re.compile(r"\b(?P<v>sk-(?:proj-|live-|test-|svcacct-)?[A-Za-z0-9_-]{20,})")),
    ("Stripe key", re.compile(r"\b(?P<v>[rsp]k_(?:live|test)_[A-Za-z0-9]{16,})")),
    ("GitHub token", re.compile(r"\b(?P<v>gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("GitLab token", re.compile(r"\b(?P<v>glpat-[A-Za-z0-9_-]{20,})")),
    ("AWS access key", re.compile(r"\b(?P<v>(?:AKIA|ASIA)[A-Z0-9]{16})\b")),
    ("Slack token", re.compile(r"\b(?P<v>xox[abposr]-[A-Za-z0-9-]{10,})")),
    ("Google API key", re.compile(r"\b(?P<v>AIza[0-9A-Za-z_-]{35})")),
    ("Hugging Face token", re.compile(r"\b(?P<v>hf_[A-Za-z0-9]{30,})")),
    ("JWT", re.compile(r"\b(?P<v>eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})")),
] + [(k, rx) for k, rx in _HOUSE if k in (
    "API key header", "Bearer token", "Authorization header", "*arr API key", "WireGuard key", "URL credential",
)]


def mask_secret_formats(text: str) -> tuple[str, list[str]]:
    """``(masked_text, kinds)`` — every credential-shaped VALUE replaced by ``[REDACTED:<kind>]`` (§17.2557).
    Idempotent (a mask is never re-masked); never raises on str input."""
    if not text or not isinstance(text, str):
        return text, []
    kinds: list[str] = []
    out = text
    for kind, rx in _FORMATS:
        out = rx.sub(_house_sub(kind, kinds), out)
    return out, kinds
