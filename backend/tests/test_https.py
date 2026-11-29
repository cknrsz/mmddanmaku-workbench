import asyncio
import json
import ssl
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from danmaku.adapters import https
from danmaku.adapters.bilibili import BilibiliSession
from danmaku.diagnostics import context, open_log


@pytest.fixture
def tls_server(tmp_path):
    now = datetime.now(UTC)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    root_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic Test Root")])
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])

    def certificate(subject, issuer, public_key):
        return (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(public_key)
                .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
                .not_valid_after(now + timedelta(days=1)))

    root = (certificate(root_name, root_name, root_key.public_key())
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(root_key.public_key()), critical=False)
            .sign(root_key, hashes.SHA256()))
    leaf = (certificate(leaf_name, root_name, key.public_key())
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key()), critical=False)
            .sign(root_key, hashes.SHA256()))
    root_pem = root.public_bytes(serialization.Encoding.PEM)
    cert_file, key_file = tmp_path / "chain.pem", tmp_path / "key.pem"
    cert_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM) + root_pem)
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_file, key_file)
    calls = []

    async def respond(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            method = head.split(b" ", 1)[0]
            calls.append(method)
            status = b"502 Bad Gateway" if method == b"CONNECT" else b"200 OK"
            writer.write(b"HTTP/1.1 " + status + b"\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    @asynccontextmanager
    async def server():
        async with await asyncio.start_server(respond, "127.0.0.1", 0, ssl=server_context) as listener:
            yield listener.sockets[0].getsockname()[1]

    original_context = https.system_tls_context

    def trusted_context():
        tls = original_context()
        tls.load_verify_locations(cadata=root_pem.decode("ascii"))
        return tls

    return server, trusted_context, calls


def records(tmp_path):
    return [json.loads(line) for line in (tmp_path / "logs/workbench.jsonl").read_text(encoding="utf-8").splitlines()]


def test_system_tls_accepts_trusted_chain_and_rejects_unknown_ca_and_wrong_host(tls_server, tmp_path, monkeypatch):
    server, trusted, calls = tls_server
    monkeypatch.setenv("DANMAKU_LOG_LEVEL", "DEBUG")

    async def exercise():
        async with server() as port:
            async with https.HttpsClient("untrusted") as client:
                with pytest.raises(httpx.ConnectError):
                    await client.get(f"https://localhost:{port}/")
            monkeypatch.setattr(https, "system_tls_context", trusted)
            async with https.HttpsClient("trusted") as client:
                assert (await client.get(f"https://localhost:{port}/")).status_code == 200
                with pytest.raises(httpx.ConnectError):
                    await client.get(f"https://127.0.0.1:{port}/")

    sink = open_log(tmp_path)
    try:
        with context(sink):
            asyncio.run(exercise())
    finally:
        sink.close()
    assert calls == [b"GET"]
    peer, = [r for r in records(tmp_path) if r["event"] == "peer_verified"]
    assert peer["issuer"] == "Synthetic Test Root"
    assert peer["not_before"] and peer["not_after"]
    failures = [r for r in records(tmp_path) if r["event"] == "certificate_verification_failed"]
    assert {r["target_host"] for r in failures} == {"localhost", "127.0.0.1"}


def test_sdk_https_proxy_trust_bypass_and_direct_clients(tls_server, tmp_path, monkeypatch, caplog):
    sdk = pytest.importorskip("bilibili_api")
    server, trusted, calls = tls_server
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)

    async def exercise():
        sdk.select_client("httpx")
        previous = sdk.get_session()
        async with server() as port:
            monkeypatch.setenv("HTTPS_PROXY", f"https://synthetic-user:synthetic-password@localhost:{port}")
            monkeypatch.setenv("NO_PROXY", "localhost")
            async with BilibiliSession() as source:
                source.bind()
                with pytest.raises(httpx.ConnectError):
                    await sdk.get_session().get("https://target.example.invalid/")
            assert sdk.get_session() is previous

            monkeypatch.setattr(https, "system_tls_context", trusted)
            async with BilibiliSession() as source:
                source.bind()
                with pytest.raises(httpx.ProxyError, match="502"):
                    await sdk.get_session().get("https://target.example.invalid/")
                assert (await sdk.get_session().get(f"https://localhost:{port}/")).status_code == 200

            monkeypatch.delenv("NO_PROXY")
            async with https.HttpsClient("direct") as client:
                assert (await client.get(f"https://localhost:{port}/")).status_code == 200
        await previous.aclose()

    sink = open_log(tmp_path)
    try:
        with context(sink), caplog.at_level("DEBUG"):
            asyncio.run(exercise())
    finally:
        sink.close()
    assert calls == [b"CONNECT", b"GET", b"GET"]
    failure, = [r for r in records(tmp_path) if r["event"] == "certificate_verification_failed"]
    assert failure["target_host"] == "target.example.invalid"
    assert failure["proxy_transport"] == "https"
    assert failure["proxy_mode"] == "environment_and_os"
    for secret in ("synthetic-user", "synthetic-password"):
        assert secret not in str(records(tmp_path)) + caplog.text
