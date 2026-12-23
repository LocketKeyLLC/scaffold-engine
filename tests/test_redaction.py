"""§17.1064 — secret redaction at the capture funnel."""
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.modules.redaction import redact_secrets

PASTE = """root@pve:~# pct exec 111 -- cat /etc/app.env
AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE
password = 'hunter2secret'
token: ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab
OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJ
curl -H "X-API-Key: 8f3a9c2d4e5b6a7f8091a2b3c4d5e6f7" localhost:8000/health
-----BEGIN RSA PRIVATE KEY-----
lrwxrwxrwx 1 root root 6 Sep 13 23:02 /opt/control-panel-backend/index.js -> server
ssh aedefruscio@192.168.50.127 nvidia-smi
CONTAINER ID 2e5a54a3623c369a582c5224769604ab66d13e05be2369efae5183215cabbb1c
"""


def test_credentials_are_masked_and_shell_lines_untouched():
    out, kinds = redact_secrets(PASTE)
    for gone in ("AKIAIOSFODNN7EXAMPLE", "hunter2secret", "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab",
                 "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJ", "8f3a9c2d4e5b6a7f8091a2b3c4d5e6f7"):
        assert gone not in out, gone
    assert "[REDACTED:" in out and out.count("[REDACTED:") >= 5
    # shape and the ordinary lines survive verbatim
    assert "root@pve:~# pct exec 111 -- cat /etc/app.env" in out
    assert "ssh aedefruscio@192.168.50.127 nvidia-smi" in out
    assert "2e5a54a3623c369a582c5224769604ab66d13e05be2369efae5183215cabbb1c" in out  # a container id is not a secret
    assert "AWS Access Key" in kinds and "GitHub Token" in kinds and "OpenAI-style key" in kinds and "API key header" in kinds


def test_empty_and_clean_text_pass_through():
    assert redact_secrets("") == ("", [])
    clean = "root@pve:~# pct list\n101 running jellyfin\n"
    assert redact_secrets(clean) == (clean, [])


@pytest.mark.asyncio
async def test_ingest_turn_redacts_operator_turns_only():
    from app.modules import assist_turns
    db = mock_session()
    res = MagicMock(); res.first.return_value = {"id": 1}; res.mappings.return_value.first.return_value = {"id": 1}
    db.execute = AsyncMock(return_value=res)
    db.commit = AsyncMock()
    from app.config import settings
    with patch.object(settings, "assist_unified_memory_enabled", True), \
         patch.object(settings, "assist_umem_capture", True, create=True), \
         patch.object(settings, "assist_redact_secrets_enabled", True, create=True), \
         patch("app.modules.assist_agent.schedule_derive_turn_memory", new=MagicMock(), create=True):
        await assist_turns.ingest_turn(session_id="s1", role="operator", kind="message",
                                       content="token: ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab", node_key="T1", db=db)
        stored = [c.args[1].get("content") for c in db.execute.await_args_list if isinstance(c.args[1], dict) and "content" in c.args[1]]
        assert stored and all("ghp_ABCDEF" not in s and "[REDACTED:GitHub Token]" in s for s in stored)
        db.execute.reset_mock()
        await assist_turns.ingest_turn(session_id="s1", role="assistant", kind="fix",
                                       content="token: ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab", node_key="T1", db=db)
        stored = [c.args[1].get("content") for c in db.execute.await_args_list if isinstance(c.args[1], dict) and "content" in c.args[1]]
        assert stored and all("ghp_ABCDEF" in s for s in stored)  # the engine's own words are not rewritten


# §17.2113 — detect-secrets returns only the plugin's capture group; the replace
# used to leave the token BODY in clear. Assert on the body, not the whole string.
@pytest.mark.parametrize("line,body", [
    ("token: ghp_16C7e42F292c6912E7710c838347Ae178B4a", "16C7e42F292c6912E7710c838347Ae178B4a"),
    ("GL=glpat" + "-Zx9yW8vU7tS6rQ5pO4nM", "Zx9yW8vU7tS6rQ5pO4nM"),   # split: a made-up token, not one to scan
    ("jwt eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
     "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U", "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"),
])
def test_known_format_token_body_is_gone(line, body):
    out, kinds = redact_secrets(line + "\nroot@pve:~# pct list\n")
    assert body not in out, out
    assert kinds and "root@pve:~# pct list" in out


def test_a_long_line_is_still_redacted():
    """§17.2114 — a line over 4000 chars used to pass through with NO redaction."""
    key = "0123456789abcdef0123456789abcdef"
    gh = "16C7e42F292c6912E7710c838347Ae178B4a"
    for pad in (10, 4000, 9000):
        line = '{"x":"' + "a" * pad + '","apiKey":"' + key + '","token":"ghp_' + gh + '"}'
        out, _ = redact_secrets(line)
        assert key not in out and gh not in out, pad
        assert out.startswith('{"x":"aaaa')


SHAPES = {
    "PrivateKey = yAnz5TF+lXXJte14tji3zlMNq+hd2rYUIgJBgB3fBmk=": "yAnz5TF+lXXJte14tji3zlMNq+hd2rYUIgJBgB3fBmk=",
    "PGPASSWORD=s3cr3tpw psql -h db -U app": "s3cr3tpw",
    "export SONARR_API_KEY=0123456789abcdef0123456789abcdef": "0123456789abcdef0123456789abcdef",
    "curl -H 'Authorization: Basic dXNlcjpwYXNzd29yZDEyMw==' http://h/": "dXNlcjpwYXNzd29yZDEyMw==",
    "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "mysql -uroot -pS3cretPass mydb": "S3cretPass",
    "echo 'hunter2pw' | sudo -S apt update": "hunter2pw",
    "sudo -S true <<< 'hunter3pw'": "hunter3pw",
    "curl 'http://h:8989/api/v3/series?apikey=fedcba9876543210fedcba9876543210'": "fedcba9876543210fedcba9876543210",
    "wget 'http://h:32400/library?X-Plex-Token=AbCdEfGhIjKlMnOpQrSt'": "AbCdEfGhIjKlMnOpQrSt",
    "mysqldump --password=Sup3rS3cr3t db": "Sup3rS3cr3t",
}


def test_house_shapes_are_masked_in_one_paste():
    """§17.2115 — shapes detect-secrets misses on a shell line; one multi-line paste."""
    paste = "\n".join(SHAPES) + "\n"
    out, _kinds = redact_secrets(paste)
    for line, secret in SHAPES.items():
        assert secret not in out, line
    assert len(out.splitlines()) == len(SHAPES)
    assert "psql -h db -U app" in out and "| sudo -S apt update" in out and "mysql -uroot -p" in out


def test_placeholders_and_shell_reads_are_not_secrets():
    """§17.2115 — the engine's own drafts carry placeholders and `$VAR` reads; none is masked."""
    clean = (
        "passwd:         files systemd\n"
        "max_tokens=4096\nBYPASS=true\nTOKEN_TTL=3600\n"
        'export SONARR_API_KEY="$(cat /root/.sonarr_key)"\n'
        'curl -H "X-Api-Key: $SONARR_API_KEY" http://h:8989/api/v3/system/status\n'
        "PrivateKey = <WG_PRIVATE_KEY>\npassword = ${DB_PASSWORD}\n"
        'echo "$PW" | sudo -S true\nmysql -u root -p mydb\n'
        "docker run -e POSTGRES_PASSWORD_FILE=/run/secrets/pg image\n"
        "http://h/api?apikey=<KEY>&x=1\nexport SONARR_API_KEY=$SONARR_API_KEY\n"
    )
    assert redact_secrets(clean) == (clean, [])
