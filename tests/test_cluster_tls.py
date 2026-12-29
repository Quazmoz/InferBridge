from __future__ import annotations

import socket
import ssl
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

from app.cluster_tls import create_identity, pinned_ssl_context, run_with_peer_tls


def _handshake(server_certificate: str, server_key: str, client_context: ssl.SSLContext) -> None:
    listener = socket.create_server(("127.0.0.1", 0))
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as directory:
        certificate_path = Path(directory) / "certificate.pem"
        key_path = Path(directory) / "key.pem"
        certificate_path.write_text(server_certificate, encoding="ascii")
        key_path.write_text(server_key, encoding="ascii")
        server_context.load_cert_chain(certificate_path, key_path)

        def serve() -> None:
            try:
                connection, _ = listener.accept()
                with server_context.wrap_socket(connection, server_side=True) as stream:
                    stream.recv(1)
            except (OSError, ssl.SSLError):
                pass

        thread = threading.Thread(target=serve)
        thread.start()
        try:
            connection = socket.create_connection(listener.getsockname(), timeout=3)
            with client_context.wrap_socket(connection, server_hostname="localhost") as stream:
                stream.sendall(b"x")
        finally:
            listener.close()
            thread.join(timeout=3)
        if thread.is_alive():
            raise AssertionError("TLS test server did not stop.")


def test_pinned_certificate_accepts_exact_peer_and_rejects_replacement():
    certificate, key, fingerprint = create_identity("peer")
    replacement, replacement_key, _ = create_identity("replacement")
    pinned = pinned_ssl_context(certificate, fingerprint)

    _handshake(certificate, key, pinned)
    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(replacement, replacement_key, pinned)


def test_http_ui_and_pinned_https_peer_listener_run_together():
    certificate, key, fingerprint = create_identity("peer")
    app = FastAPI()
    app.state.cluster = SimpleNamespace(
        _tls_private_key=key,
        tls_key_secret={"dpapi": "protected"},
        tls_certificate=certificate,
        tls_port=None,
        tls_error=None,
    )

    @app.get("/")
    def home():
        return {"ok": True}

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    )
    failures: list[Exception] = []

    def serve() -> None:
        try:
            run_with_peer_tls(server, app, host="127.0.0.1", port=port)
        except Exception as exc:
            failures.append(exc)

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        assert app.state.cluster.tls_port == port + 1
        context = pinned_ssl_context(certificate, fingerprint)
        with httpx.Client() as client:
            assert client.get(f"http://127.0.0.1:{port}/").json() == {"ok": True}
        with httpx.Client(verify=context) as client:
            assert client.get(f"https://127.0.0.1:{port + 1}/").json() == {"ok": True}
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert not failures
