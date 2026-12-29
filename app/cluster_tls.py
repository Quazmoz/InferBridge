"""Certificate helpers for pinned, self-signed Shared PCs connections."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import logging
import os
import socket
import ssl
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path


def create_identity(common_name: str) -> tuple[str, str, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name[:64])])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    certificate_pem = certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    fingerprint = hashlib.sha256(certificate.public_bytes(serialization.Encoding.DER)).hexdigest()
    return certificate_pem, key_pem, fingerprint


def certificate_fingerprint(certificate_pem: str) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    certificate = x509.load_pem_x509_certificate(certificate_pem.encode("ascii"))
    return hashlib.sha256(certificate.public_bytes(serialization.Encoding.DER)).hexdigest()


def pinned_ssl_context(certificate_pem: str, fingerprint: str) -> ssl.SSLContext:
    if not fingerprint or certificate_fingerprint(certificate_pem) != fingerprint.casefold():
        raise ValueError("The paired TLS certificate fingerprint is invalid.")
    context = ssl.create_default_context()
    context.check_hostname = False
    context.load_verify_locations(cadata=certificate_pem)
    return context


def identity_matches(certificate_pem: str, private_key_pem: str) -> bool:
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    certificate = x509.load_pem_x509_certificate(certificate_pem.encode("ascii"))
    key = serialization.load_pem_private_key(private_key_pem.encode("ascii"), password=None)
    return certificate.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    ) == key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def run_with_peer_tls(server, app, *, host: str, port: int) -> bool:
    import uvicorn

    service = app.state.cluster
    tls_port = port + 1
    tls_key = getattr(service, "_tls_private_key", "")
    if not tls_key or not service.tls_key_secret or tls_port > 65535:
        server.run()
        return bool(server.started)

    listener = None
    try:
        listener = socket.create_server((host, tls_port))
        listener.setblocking(False)
    except OSError as exc:
        service.tls_error = f"HTTPS peer listener could not start on port {tls_port}: {exc}"
        logging.getLogger(__name__).warning("%s", service.tls_error)
        server.run()
        return bool(server.started)

    try:
        with tempfile.TemporaryDirectory(prefix="inferbridge-peer-tls-") as directory:
            certificate_path = Path(directory) / "peer-cert.pem"
            key_path = Path(directory) / "peer-key.pem"
            certificate_path.write_text(service.tls_certificate, encoding="ascii")
            key_path.write_text(tls_key, encoding="ascii")
            os.chmod(key_path, 0o600)
            tls_server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    host=host,
                    port=tls_port,
                    log_level=server.config.log_level,
                    access_log=False,
                    lifespan="off",
                    ssl_certfile=str(certificate_path),
                    ssl_keyfile=str(key_path),
                )
            )
            tls_server.capture_signals = contextlib.nullcontext
            service.tls_port = tls_port
            service.tls_error = None

            async def serve_both() -> None:
                tls_task = asyncio.create_task(tls_server.serve(sockets=[listener]))
                try:
                    deadline = asyncio.get_running_loop().time() + 10.0
                    while not tls_server.started:
                        if tls_task.done():
                            await tls_task
                            raise RuntimeError("HTTPS peer listener exited during startup.")
                        if asyncio.get_running_loop().time() >= deadline:
                            raise TimeoutError("HTTPS peer listener did not become ready.")
                        await asyncio.sleep(0.05)
                    await server.serve()
                finally:
                    tls_server.should_exit = True
                    await tls_task

            asyncio.run(serve_both())
    except (OSError, RuntimeError, ssl.SSLError) as exc:
        service.tls_port = None
        service.tls_error = f"HTTPS peer listener stopped: {exc}"
        logging.getLogger(__name__).exception("HTTPS peer listener failed")
        if not server.started:
            server.run()
    finally:
        listener.close()
    return bool(server.started)
