"""§17.2319 / §17.2324–2326 (review 2026-12-12: scripts-3, scripts-4, scripts-12, scripts-13).

The runner token was readable through the read channel (`printenv`, `cat /etc/scaffold-runner.env`) AND was the key
every write approval derived from — so one leaked read minted signed root writes. Now the token rides a root-only
LoadCredential=, approvals are Ed25519-signed by the engine and the runner holds only the PUBLIC key, used nonces
survive a restart, the file-write tool exists only when writes are on, and TLS is available.
"""
import asyncio
import importlib.util
import os
import pathlib
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("local_runner_mcp_2324", ROOT / "scripts" / "local_runner_mcp.py")
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)

TOKEN = "made-up-runner-token"


def _engine_signer():
    from app.modules import assist_supervised as sw
    return sw


def test_a_runner_with_the_engines_public_key_refuses_a_token_minted_approval():
    sw = _engine_signer()
    with patch("app.utils.secrets._derivation_secret", return_value="made-up-engine-secret"):
        pub = sw.approval_public_key(TOKEN)
        good = sw.mint_approval("pct set 101 --memory 2048", TOKEN, now=1000)
    assert len(pub) == 64 and "sig2" in good
    # the engine's approval verifies
    assert R.verify_approval("pct set 101 --memory 2048", good, TOKEN, now=1001, seen={}, pubkey=pub) == (True, "")
    # one minted by whoever READ the token (the HMAC is valid, the Ed25519 signature is not there) does not
    forged = dict(good)
    forged.pop("sig2")
    assert R.verify_approval("pct set 101 --memory 2048", forged, TOKEN, now=1001, seen={}, pubkey=pub)[0] is False
    # nor does the engine's signature moved onto other bytes
    assert R.verify_approval("pct destroy 101", good, TOKEN, now=1001, seen={}, pubkey=pub)[0] is False
    # a runner installed before v27 (no pubkey) still verifies the legacy HMAC — nothing breaks until re-install
    assert R.verify_approval("pct set 101 --memory 2048", good, TOKEN, now=1001, seen={}) == (True, "")


def test_the_public_key_depends_on_the_engine_secret_not_only_the_token():
    sw = _engine_signer()
    with patch("app.utils.secrets._derivation_secret", return_value="engine-a"):
        a = sw.approval_public_key(TOKEN)
    with patch("app.utils.secrets._derivation_secret", return_value="engine-b"):
        b = sw.approval_public_key(TOKEN)
    assert a and b and a != b


def test_the_install_line_carries_the_public_key():
    from app.modules import engine_setup as es
    with patch("app.utils.secrets._derivation_secret", return_value="made-up-engine-secret"):
        line = es.install_line({"token": TOKEN, "port": 8790})
        pub = _engine_signer().approval_public_key(TOKEN)
    assert f"--approval-pubkey {pub}" in line
    assert "--approval-pubkey" not in es.install_line({"token": None, "port": 8790})


def test_a_used_nonce_survives_a_restart(tmp_path):
    sw = _engine_signer()
    path = str(tmp_path / "nonces.json")
    ap = sw.mint_approval("qm start 106", TOKEN, now=1000)
    assert R.verify_approval("qm start 106", ap, TOKEN, now=1001, seen={}, nonce_path=path) == (True, "")
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    # a fresh process: an empty in-memory set, the same state directory
    assert R.verify_approval("qm start 106", ap, TOKEN, now=1002, seen={}, nonce_path=path) == \
        (False, "approval already used")


def test_the_unit_hands_over_the_token_as_a_credential_and_keeps_state():
    u = R.unit_text(python="p", script="s", host="0.0.0.0", port=8790, token="t", approval_pubkey="ab" * 32,
                    write_allow=["pct set"], write_file_allow=[], tls_cert="/etc/x.crt", tls_key="/etc/x.key")
    assert f"LoadCredential={R.TOKEN_CREDENTIAL}:{R.TOKEN_FILE}" in u and "EnvironmentFile" not in u
    assert "StateDirectory=scaffold-runner" in u
    assert "--approval-pubkey " + "ab" * 32 in u
    assert "--write-file-allow" in u                         # the file grant is carried, even when it is "none"
    assert "LoadCredential=tls-key:/etc/x.key" in u and "--tls-key %d/tls-key" in u
    assert "--token" not in u


def test_the_helper_reads_its_token_from_the_credential(tmp_path, monkeypatch):
    (tmp_path / R.TOKEN_CREDENTIAL).write_text("cred-token\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    assert R.read_credential_token() == "cred-token"
    monkeypatch.delenv("CREDENTIALS_DIRECTORY")
    assert R.read_credential_token() is None


def _tools(server) -> set:
    got = asyncio.run(server.list_tools())
    return {t.name for t in (got.tools if hasattr(got, "tools") else got)}


def test_a_read_only_runner_has_no_file_write_tool():
    assert "write_file" not in _tools(R.build_server("t"))
    assert "write_file" in _tools(R.build_server("t", write_allow=["pct set"]))
    assert "write_file" in _tools(R.build_server("t", write_file_allow=["/srv/drop"]))
