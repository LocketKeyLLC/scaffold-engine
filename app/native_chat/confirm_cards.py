"""Confirm-card lifecycle for native NL commands (§17.790).

Expensive/destructive intents don't fire on classification — they emit a confirm
card and commit only on an explicit affirmative follow-up. State is carried in
the chat transcript itself (stateless, like the OWUI pipeline): the assistant
message embeds a marker

    [nlc]: NL_CONFIRM:<base64url(json({intent, slots}))>

which reconstructs the pending action from the incoming ``messages[]`` on the
next turn. The marker reuses the pipeline's ``§17.660`` format (a markdown
reference-link definition — renders as nothing, survives history replay). The
OpenAI surface has no rendering quirk, but keeping one format means one mental
model across both entry points.

§17.2809 — the token is SIGNED. It was bare base64 JSON, so any assistant text
in the replayed transcript that carried ``[nlc]: NL_CONFIRM:…`` (a model answer
steered by injected research/RAG content) became a pending delete or research
run on the next "yes". The token now carries an expiry and the card's visible
text, under an HMAC-SHA256 (RFC 2104) keyed by a per-install secret derived
from the engine's admin key; ``extract_pending`` checks the MAC with
``hmac.compare_digest``, the expiry, and that the message still shows the
card's own text. The legacy HTML-comment form is no longer read.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any

_MARKER_PREFIX = "NL_CONFIRM:"
# The reference-link form the card emits (§17.2809: the legacy HTML-comment form
# is no longer read — it carried unsigned JSON).
_MARKER_RE = re.compile(r"\[nlc\]:\s*NL_CONFIRM:([A-Za-z0-9_.-]+)")
#: §17.2809 — how long a card stays answerable.
CARD_TTL_SECONDS = 900
_FALLBACK_KEY = secrets.token_bytes(32)    # only when the engine has no admin key (dev)


def _key() -> bytes:
    """Per-install MAC key: derived from the admin key, never the key itself."""
    from app.config import settings
    admin = settings.scaffold_api_key.get_secret_value() if settings.scaffold_api_key else ""
    if not admin:
        return _FALLBACK_KEY
    return hashlib.sha256(b"scaffold-nl-confirm-v1|" + admin.encode("utf-8")).digest()


def _norm(text: str) -> str:
    return " ".join(str(text or "").split())


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))

# §17.854 (audit G3) — a pending confirm commits only when the ENTIRE reply is
# an affirmative, not just its first word. First-word matching on a broad verb
# set ("go", "correct", "run", …) meant "go check the logs first" committed a
# pending delete. Negatives stay first-word: cancelling is the safe direction,
# so "no, actually…" should still cancel.
_AFFIRMATIVE = frozenset({
    "yes", "y", "yeah", "yep", "yup", "sure", "ok", "okay", "confirm", "confirmed",
    "proceed", "affirmative",
})
# Short multi-word replies that read as a whole-message yes.
_AFFIRMATIVE_PHRASES = frozenset({
    "yes please", "go ahead", "do it", "yes do it", "ok go ahead", "sure go ahead",
    "yes go ahead", "yes confirm",
})
_NEGATIVE = frozenset({
    "no", "n", "nope", "nah", "cancel", "stop", "abort", "don't", "dont", "never",
    "negative", "no.",
})


def encode(intent: str, slots: dict[str, Any], human_text: str = "") -> str:
    """Encode a pending action into the signed marker token ``<payload>.<mac>``:
    payload = base64url(json({intent, slots, exp, text})), mac = HMAC-SHA256."""
    payload = json.dumps({"intent": intent, "slots": slots, "exp": int(time.time()) + CARD_TTL_SECONDS,
                          "text": _norm(human_text)}, separators=(",", ":")).encode("utf-8")
    mac = hmac.new(_key(), payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(mac)}"


def render_card(intent: str, slots: dict[str, Any], human_text: str) -> str:
    """A confirm card: the human prompt plus the hidden marker line."""
    token = encode(intent, slots, human_text)
    return f"{human_text}\n\n[nlc]: {_MARKER_PREFIX}{token}"


def _verify(token: str, content: str) -> dict[str, Any] | None:
    try:
        body, _, mac = token.partition(".")
        payload = _unb64(body)
        if not mac or not hmac.compare_digest(_unb64(mac), hmac.new(_key(), payload, hashlib.sha256).digest()):
            return None
        data = json.loads(payload.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("intent"):
        return None
    if int(data.get("exp") or 0) < time.time():
        return None
    if data.get("text") and data["text"] not in _norm(_MARKER_RE.sub("", content)):
        return None                 # the card's own text is not in this message
    return data


def extract_pending(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Reconstruct a pending action from the most recent assistant message.

    Only the immediately-preceding assistant turn counts (a stale card earlier
    in the history must not re-arm). Returns ``{"intent", "slots"}`` or None.
    """
    last_assistant = None
    for m in reversed(messages):
        if m.get("role") == "assistant":
            last_assistant = m
            break
        if m.get("role") == "user":
            # a user message sits between us and any assistant card → the card,
            # if any, is the one just before this user turn; keep scanning back
            # for the assistant that produced it.
            continue
    if not last_assistant:
        return None
    content = str(last_assistant.get("content") or "")
    matches = _MARKER_RE.findall(content)
    if len(matches) != 1:           # §17.2809 — one card per message; more is not ours
        return None
    payload = _verify(matches[0], content)
    if payload is None:
        return None
    return {"intent": payload["intent"], "slots": payload.get("slots") or {}}


def _first_word(text: str) -> str:
    stripped = (text or "").strip().lower()
    if not stripped:
        return ""
    return re.split(r"[\s,.!?]+", stripped, maxsplit=1)[0]


def _normalize_reply(text: str) -> str:
    """Whole-reply normalization: lowercase, trailing punctuation off, commas
    and runs of whitespace collapsed to single spaces."""
    stripped = (text or "").strip().lower()
    stripped = re.sub(r"[\s,.!]+$", "", stripped)
    return re.sub(r"[\s,]+", " ", stripped)


def is_affirmative(text: str) -> bool:
    norm = _normalize_reply(text)
    return norm in _AFFIRMATIVE or norm in _AFFIRMATIVE_PHRASES


def is_negative(text: str) -> bool:
    return _first_word(text) in _NEGATIVE


def strip_marker(text: str) -> str:
    """Remove any confirm marker line from text (for display/echo)."""
    return _MARKER_RE.sub("", text).rstrip()
