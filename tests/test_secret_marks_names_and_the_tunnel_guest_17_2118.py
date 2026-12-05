"""§17.2118/§17.2119 — who may see a stored value, which names a keys question waits on, and which guest a tunnel is in.

- `set_secret`: the word "login" in ANY hint marked a value revealable (an API key too), and the upsert overwrote an
  existing row's `for_operator` from the hint.
- `secret_questions.names_in_text`: every UPPER_SNAKE word was a secret to wait on ("see FILL_INTERVAL_SEC").
- `wireguard_up.tunnel`: the guest was the FIRST `CT N` in the text ("Mirror CT 105: … in CT 109" -> 105).
"""
import asyncio

import pytest

from app.modules import runner_secrets as rs
from app.modules import secret_questions as sq
from app.modules import wireguard_up as wu


class _DB:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, stmt, params=None):
        self.calls.append((str(stmt), dict(params or {})))

    async def commit(self):
        pass


@pytest.fixture(autouse=True)
def _enc(monkeypatch):
    import app.utils.secrets as us
    monkeypatch.setattr(us, "encrypt", lambda v: "enc")


@pytest.mark.parametrize("name,hint,explicit,want", [
    ("PANEL_PASSWORD", "the control panel's login password (user `panel`)", None, True),   # §17.1463's live case
    ("SONARR_API_KEY", "the key Sonarr uses to login to Prowlarr", None, False),           # a key is never a login
    ("PROWLARR_TOKEN", "login token", None, False),
    ("DB_PASSWORD", "postgres password for the app", None, False),                        # no login in the hint
    ("SONARR_API_KEY", "", True, True),                                                     # the operator chose
    ("PANEL_PASSWORD", "login", False, False),
])
def test_the_mark_comes_from_the_name_or_the_operator(name, hint, explicit, want):
    db = _DB()
    out = asyncio.run(rs.set_secret(db, name, "v", hint=hint, for_operator=explicit))
    sql, p = db.calls[0]
    assert out["for_operator"] is want and p["f"] is want
    assert p["x"] is (explicit is not None)
    # the engine's re-store never rewrites an existing row's mark: only an explicit choice does
    assert "CASE WHEN :x THEN EXCLUDED.for_operator ELSE runner_secrets.for_operator END" in sql


def test_the_router_passes_none_when_the_request_made_no_choice():
    from app.routers.machines import SecretInput
    assert "for_operator" not in SecretInput(value="v").model_fields_set
    assert "for_operator" in SecretInput(value="v", for_operator=False).model_fields_set


_Q = {"node_key": "T9", "title": "Are the trading keys stored in the engine's secrets?",
      "description": ("Store ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY (see FILL_INTERVAL_SEC and MAX_POSITION_USD "
                      "for the tracker; DISCORD_WEBHOOK_URL is optional).")}


def test_a_keys_question_waits_only_on_credential_names():
    assert sq.names_in_text(_Q) == ["ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"]
    assert sq.names_for(_Q, []) == ["ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"]
    # a name of another shape still counts when the job's code reads it as a secret
    assert sq.names_for(_Q, ["DISCORD_WEBHOOK_URL"]) == ["ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY",
                                                         "DISCORD_WEBHOOK_URL"]


@pytest.mark.parametrize("name", ["REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET", "REDDIT_USERNAME", "REDDIT_PASSWORD",
                                  "PAPERDESK_KEY_ID", "PAPERDESK_SECRET_KEY", "JELLYFIN_API_KEY", "GH_TOKEN"])
def test_credential_shapes_are_names(name):
    assert sq.names_in_text({"title": f"Is {name} stored?"}) == [name]


@pytest.mark.parametrize("name", ["FILL_INTERVAL_SEC", "MAX_POSITION_USD", "LOG_LEVEL", "JOB_ID"])
def test_settings_are_not_names(name):
    assert sq.names_in_text({"title": f"Is {name} stored?"}) == []


def test_the_tunnel_guest_is_the_target_not_the_mirror():
    node = {"title": "Set up wg0 from /root/airvpn-bitmagnet.conf in CT 109",
            "description": "Mirror CT 105: set up wg0 from /root/airvpn-bitmagnet.conf in CT 109."}
    drafts = ["pct exec 109 -- apt-get install -y wireguard-tools", "pct exec 109 -- systemctl start wg-quick@wg0"]
    assert wu.tunnel(node, drafts)[0] == "109"
    # the text names no guest but the mirrored one: the drafts' majority decides
    node2 = {"title": "Configure WireGuard wg0", "description": "Like CT 105, set up wg0 from /root/a.conf."}
    assert wu.tunnel(node2, drafts + ["pct exec 105 -- cat /etc/wireguard/wg0.conf"])[0] == "109"
    # a tie names no guest
    assert wu.tunnel(node2, ["pct exec 109 -- x", "pct exec 105 -- y"])[0] == ""
