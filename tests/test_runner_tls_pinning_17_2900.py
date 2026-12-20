"""§17.2900 — the engine reaches an https:// runner only if its certificate matches the pinned SHA-256.

A REAL local TLS server with a freshly generated self-signed P-256 certificate (the shape the helper's
`--install --tls` makes) stands in for the runner and records every byte it receives after the handshake, so
"refused before any request bytes" is measured at the server, not inferred from the client.
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import ssl
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules import runner_tls
from app.modules.mcp_registry import McpServerSpec

TOKEN = "tok-" + "7a1e" * 8


def _make_cert(tmp_path, tag: str) -> tuple[str, str, str]:
    """A self-signed P-256 cert like the helper's (CN=scaffold-runner). Returns (cert path, key path, sha256 hex)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "scaffold-runner")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    cp, kp = tmp_path / f"{tag}.crt", tmp_path / f"{tag}.key"
    cp.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    kp.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()))
    return str(cp), str(kp), hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


class _Runner:
    """A TLS server that answers any HTTP request with 401 and keeps what it received."""

    def __init__(self, cert: str, key: str) -> None:
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.ctx.load_cert_chain(cert, key)
        self.received = bytearray()
        self.connections = 0
        self.server = None

    async def _handle(self, reader, writer):
        self.connections += 1
        try:
            data = await asyncio.wait_for(reader.read(65536), timeout=3)
            self.received += data
            if data:
                writer.write(b"HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\n"
                             b"Content-Length: 21\r\nConnection: close\r\n\r\n{\"error\":\"bad token\"}")
                await writer.drain()
        except (OSError, TimeoutError):    # a refused handshake (ssl.SSLError is an OSError) or a silent client
            pass
        finally:
            writer.close()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=self.ctx)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    def spec(self, fingerprint, *, name="pve-runner") -> McpServerSpec:
        return McpServerSpec(name=name, transport="streamable_http", endpoint=f"https://127.0.0.1:{self.port}/mcp/",
                             headers={"X-Runner-Token": TOKEN}, tls_fingerprint=fingerprint)


def _colon(hexfp: str) -> str:
    return ":".join(hexfp[i:i + 2] for i in range(0, 64, 2)).upper()


# ---- normalisation -----------------------------------------------------------------------------------------------

def test_every_pasted_form_normalises_to_one_stored_form():
    h = hashlib.sha256(b"x").hexdigest()
    forms = [h, h.upper(), f"sha256:{h}", f"SHA256:{h.upper()}", _colon(h), f"sha256 Fingerprint={_colon(h)}",
             f"  {_colon(h).replace(':', ' ')}  ", f"SHA-256 {h}"]
    assert {runner_tls.normalize_fingerprint(f) for f in forms} == {h}
    assert runner_tls.display(h) == f"sha256:{h}"


@pytest.mark.parametrize("bad", ["", "sha256:", "abcd", "z" * 64, hashlib.sha1(b"x").hexdigest(),
                                 hashlib.sha256(b"x").hexdigest() + "00", "md5:" + "0" * 64])
def test_anything_but_a_sha256_is_refused(bad):
    with pytest.raises(ValueError):
        runner_tls.normalize_fingerprint(bad)


def test_the_helpers_printed_line_is_what_the_engine_accepts(tmp_path, monkeypatch):
    """The helper (§17.2326) prints what follows the `=` of `openssl x509 -fingerprint -sha256`: the colon form.
    Run its own `ensure_tls` against a real certificate and real openssl, and feed what it returns to the engine."""
    import importlib.util
    import pathlib
    import shutil
    if not shutil.which("openssl"):
        pytest.skip("no openssl binary")
    root = pathlib.Path(__file__).resolve().parents[1]
    sp = importlib.util.spec_from_file_location("local_runner_mcp", root / "scripts" / "local_runner_mcp.py")
    lr = importlib.util.module_from_spec(sp); sp.loader.exec_module(lr)
    cert, key, fp = _make_cert(tmp_path, "helper")
    monkeypatch.setattr(lr, "TLS_CERT", cert)
    monkeypatch.setattr(lr, "TLS_KEY", key)
    ok, printed = lr.ensure_tls()
    assert ok and ":" in printed
    assert runner_tls.normalize_fingerprint(printed) == fp


# ---- registration rules ------------------------------------------------------------------------------------------

def test_scheme_and_pin_rules_at_registration():
    h = hashlib.sha256(b"x").hexdigest()
    runner = dict(name="r", transport="streamable_http", headers={"X-Runner-Token": TOKEN})
    # https runner without a pin: refused
    with pytest.raises(runner_tls.PinRequired):
        McpServerSpec(endpoint="https://10.9.8.7:8790/mcp/", **runner).validate()
    # a pin on http: refused (it would protect nothing)
    with pytest.raises(ValueError, match="https"):
        McpServerSpec(endpoint="http://10.9.8.7:8790/mcp/", tls_fingerprint=h, **runner).validate()
    # http stays allowed, and says it is unencrypted
    s = McpServerSpec(endpoint="http://10.9.8.7:8790/mcp/", **runner); s.validate()
    assert runner_tls.is_unencrypted(s) and s.public_dict()["unencrypted"] is True
    # https + pin: stored in its one form, shown as sha256:<hex>, not unencrypted
    s = McpServerSpec(endpoint="https://10.9.8.7:8790/mcp/", tls_fingerprint=_colon(h), **runner); s.validate()
    assert s.tls_fingerprint == h and s.public_dict()["tls_fingerprint"] == f"sha256:{h}"
    assert s.public_dict()["unencrypted"] is False
    # a non-runner https server keeps CA verification (no pin needed)
    McpServerSpec(name="pub", transport="streamable_http", endpoint="https://mcp.tools.invalid/mcp").validate()


def test_a_re_registration_keeps_the_pin_for_the_same_address_only():
    h = hashlib.sha256(b"x").hexdigest()
    old = McpServerSpec(name="r", transport="streamable_http", endpoint="https://10.9.8.7:8790/mcp/",
                        headers={"X-Runner-Token": TOKEN}, tls_fingerprint=h)
    assert runner_tls.kept_pin(old, "10.9.8.7", 8790) == h
    assert runner_tls.kept_pin(old, "10.9.8.8", 8790) is None
    assert runner_tls.kept_pin(old, "10.9.8.7", 8791) is None
    assert runner_tls.kept_pin(None, "10.9.8.7", 8790) is None
    assert runner_tls.runner_endpoint("10.9.8.7", 8790, h) == "https://10.9.8.7:8790/mcp/"
    assert runner_tls.runner_endpoint("10.9.8.7", 8790, None) == "http://10.9.8.7:8790/mcp/"


async def test_the_assist_re_registering_a_pinned_runner_does_not_drop_it_to_http(monkeypatch):
    from app.modules import engine_setup as es
    from app.modules import mcp_registry
    h = hashlib.sha256(b"x").hexdigest()
    old = McpServerSpec(name="pve-runner", transport="streamable_http", endpoint="https://10.9.8.7:8790/mcp/",
                        headers={"X-Runner-Token": TOKEN}, tls_fingerprint=h)
    seen = {}
    async def fake_upsert(db, spec): seen["spec"] = spec; return spec
    monkeypatch.setattr(mcp_registry, "upsert_server", fake_upsert)
    monkeypatch.setattr(mcp_registry, "get_server", AsyncMock(return_value=old))
    db = MagicMock(); db.commit = AsyncMock()
    ctx = {**es._UNKNOWN, "target_ip": "10.9.8.7", "target_host": "pve", "token": TOKEN}
    assert await es.register_local_runner(db, ctx) is True
    assert seen["spec"].endpoint == "https://10.9.8.7:8790/mcp/" and seen["spec"].tls_fingerprint == h


# ---- the real TLS server -----------------------------------------------------------------------------------------

async def test_the_right_pin_connects_and_the_request_carries_the_token(tmp_path):
    import httpx2
    cert, key, fp = _make_cert(tmp_path, "a")
    async with _Runner(cert, key) as srv:
        ctx = await runner_tls.pinned_ssl_context(f"https://127.0.0.1:{srv.port}/mcp/", _colon(fp))
        async with httpx2.AsyncClient(verify=ctx, headers={"X-Runner-Token": TOKEN}) as c:
            r = await c.get(f"https://127.0.0.1:{srv.port}/mcp/")
        assert r.status_code == 401
        assert f"X-Runner-Token: {TOKEN}".lower().encode() in bytes(srv.received).lower()


async def test_the_probe_with_the_right_pin_reaches_the_runner(tmp_path):
    from app.modules import engine_setup as es
    cert, key, fp = _make_cert(tmp_path, "a")
    async with _Runner(cert, key) as srv:
        assert await es._http_status(srv.spec(f"sha256:{fp}")) == 401
        assert TOKEN.encode() in bytes(srv.received)


async def test_a_wrong_pin_is_refused_before_any_request_byte(tmp_path):
    from app.modules import engine_setup as es
    from app.modules import mcp_client
    cert, key, fp = _make_cert(tmp_path, "a")
    _, _, other = _make_cert(tmp_path, "b")
    async with _Runner(cert, key) as srv:
        spec = srv.spec(other)
        with pytest.raises(runner_tls.PinMismatch) as ei:
            await runner_tls.client_verify(spec)
        msg = str(ei.value)
        assert other[:16] in msg and fp[:16] in msg and other not in msg and fp not in msg   # both named, truncated
        # every engine client that carries the token: the MCP session and the probe
        with pytest.raises(mcp_client.McpError, match="PinMismatch"):
            await mcp_client.list_tools(spec, use_cache=False)
        assert await es._http_status(spec) is None
        diag = await es.diagnose_runner_path(spec)
        assert diag["class"] == "tls_pin" and other[:16] in diag["detail"]
        assert "openssl x509" in es.runner_repair_block(diag)
        await asyncio.sleep(0.2)
        assert srv.connections >= 3          # it WAS reached (handshakes) ...
        assert bytes(srv.received) == b""    # ... and was sent nothing: no request line, no header, no token


async def test_a_context_pinned_to_one_certificate_refuses_another(tmp_path):
    """The sole-trust-anchor half: a certificate swapped in after the check fails the real handshake."""
    import httpx2
    cert_a, key_a, fp_a = _make_cert(tmp_path, "a")
    cert_b, key_b, _ = _make_cert(tmp_path, "b")
    async with _Runner(cert_a, key_a) as a:
        ctx = await runner_tls.pinned_ssl_context(f"https://127.0.0.1:{a.port}/mcp/", fp_a)
    async with _Runner(cert_b, key_b) as b:
        async with httpx2.AsyncClient(verify=ctx, headers={"X-Runner-Token": TOKEN}) as c:
            with pytest.raises(httpx2.ConnectError):
                await c.get(f"https://127.0.0.1:{b.port}/mcp/")
        await asyncio.sleep(0.2)
        assert bytes(b.received) == b""


async def test_an_https_runner_without_a_pin_is_never_connected(tmp_path):
    from app.modules import engine_setup as es
    from app.modules import mcp_client
    cert, key, _ = _make_cert(tmp_path, "a")
    async with _Runner(cert, key) as srv:
        spec = McpServerSpec(name="pve-runner", transport="streamable_http",
                             endpoint=f"https://127.0.0.1:{srv.port}/mcp/", headers={"X-Runner-Token": TOKEN})
        with pytest.raises(runner_tls.PinRequired):
            await runner_tls.client_verify(spec)
        with pytest.raises(mcp_client.McpError, match="fingerprint"):
            await mcp_client.list_tools(spec, use_cache=False)
        assert await es._http_status(spec) is None
        await asyncio.sleep(0.2)
        assert srv.connections == 0 and bytes(srv.received) == b""


# ---- persistence -------------------------------------------------------------------------------------------------

@pytest.mark.integration
async def test_the_pin_round_trips_through_the_registry():
    from sqlalchemy import text

    from app.database import async_session
    from app.modules import mcp_registry as mr
    h = hashlib.sha256(b"x").hexdigest()
    name = f"t-{uuid.uuid4().hex[:8]}"
    spec = McpServerSpec(name=name, transport="streamable_http", endpoint="https://10.9.8.7:8790/mcp/",
                         headers={"X-Runner-Token": TOKEN}, tls_fingerprint=f"sha256:{h.upper()}", enabled=False)
    try:
        async with async_session() as db:
            await mr.upsert_server(db, spec)
            await db.commit()
            stored = (await db.execute(text("SELECT tls_fingerprint FROM mcp_servers WHERE name = :n"),
                                       {"n": name})).scalar_one()
            assert stored == h
            back = await mr.get_server(db, name)
            assert back.tls_fingerprint == h and back.endpoint.startswith("https://")
            # clearing it: back to http, the column is NULL
            await mr.upsert_server(db, McpServerSpec(name=name, transport="streamable_http",
                                                     endpoint="http://10.9.8.7:8790/mcp/",
                                                     headers={"X-Runner-Token": TOKEN}, enabled=False))
            await db.commit()
            assert (await mr.get_server(db, name)).tls_fingerprint is None
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM mcp_servers WHERE name = :n"), {"n": name})
            await db.commit()
