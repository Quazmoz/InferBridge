"""Request-level sharing between InferBridge PCs (hub topology).

A hub forwards whole OpenAI-style requests to paired worker PCs that already have the
requested model loaded. Models are never split across machines. See docs/MULTI_NODE.md.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import secrets
import socket
import struct
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile

from app import device_replicas
from app.desktop_network import DesktopApiKeyStore, detect_private_lan_ipv4
from app.linux_secrets import SecretServiceStore
from app.network_exposure_safety import host_is_loopback

logger = logging.getLogger(__name__)

MDNS_GROUP = "224.0.0.251"
DISCOVERY_PORT = 5353
SERVICE_TYPE = "_inferbridge._tcp.local"
FORWARDED_HEADER = "X-InferBridge-Forwarded"
NODE_HEADER = "X-InferBridge-Node"
POLL_SECONDS = 5.0
PAIRING_TTL_SECONDS = 300
PAIRING_MAX_ATTEMPTS = 5
REMOTE_ACTIONS = frozenset({"register", "convert", "load", "unload"})
# A peer answering one of these did not run the request, so the hub serves it locally.
_FALLBACK_STATUSES = frozenset({401, 403, 404, 409, 503})
_HOP_HEADERS = frozenset(
    {"content-length", "transfer-encoding", "connection", "keep-alive", "date", "server"}
)
_A, _PTR, _TXT, _SRV, _ANY = 1, 12, 16, 33, 255
_MAX_PACKET = 9000
_COLD_SPEED = {
    "generation": 8.0,
    "embedding": 0.25,
    "rerank": 0.25,
    "audio": 0.1,
    "image": 0.02,
}
_SPEED_HALF_LIFE_SECONDS = 900.0
_SPEED_ALPHA = 0.3


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _route_kind(path: str) -> str:
    if path == "/v1/embeddings":
        return "embedding"
    if path.endswith("/rerank") or path in {"/rerank", "/v2/rerank"}:
        return "rerank"
    if path.startswith("/v1/audio/"):
        return "audio"
    if path == "/v1/images/generations":
        return "image"
    return "generation"


def normalize_peer_url(raw: str) -> str:
    text = str(raw or "").strip().rstrip("/")
    if "://" not in text:
        text = "http://" + text
    parts = urlsplit(text)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise HTTPException(status_code=400, detail="Peer URL must look like http://host:port.")
    path = parts.path.rstrip("/")
    if path not in {"", "/v1"}:
        raise HTTPException(status_code=400, detail="Peer URL must not include a path.")
    return f"{parts.scheme}://{parts.netloc}"


class ForwardedResponse(Exception):  # noqa: N818 - control flow, not an error
    """Raised by the routing dependency once a peer has accepted the request."""

    def __init__(self, response: httpx.Response, peer: Peer, kind: str, started_at: float) -> None:
        super().__init__(peer.name)
        self.response = response
        self.peer = peer
        self.kind = kind
        self.started_at = started_at


@dataclass
class Peer:
    id: str
    name: str
    url: str
    token: str = field(default="", repr=False)
    secret: dict[str, Any] = field(default_factory=dict, repr=False)
    reachable: bool = False
    last_seen: float | None = None
    error: str | None = None
    models: list[dict[str, Any]] = field(default_factory=list)
    busy_models: set[str] = field(default_factory=set)
    inflight: int = 0
    rtt_s: float | None = None
    ttft_s: float | None = None
    speeds: dict[str, float] = field(default_factory=dict)
    speed_updated: dict[str, float] = field(default_factory=dict)
    tls_certificate: str | None = field(default=None, repr=False)
    tls_fingerprint: str | None = None

    def loaded_models(self) -> set[str]:
        return {m["id"] for m in self.models if m.get("loaded")}

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "url": self.url,
            "reachable": self.reachable,
            "last_seen": self.last_seen,
            "error": self.error,
            "inflight": self.inflight,
            "token_saved": bool(self.secret),
            "models": self.models,
            "busy_models": sorted(self.busy_models),
            "rtt_ms": round(self.rtt_s * 1000, 1) if self.rtt_s is not None else None,
            "ttft_ms": round(self.ttft_s * 1000, 1) if self.ttft_s is not None else None,
            "speeds": {
                kind: {
                    "per_second": self.speeds[kind],
                    "updated_at": self.speed_updated.get(kind),
                    "unit": "tokens" if kind == "generation" else "requests",
                }
                for kind in self.speeds
            },
            "encrypted": urlsplit(self.url).scheme == "https",
            "tls_fingerprint": self.tls_fingerprint,
        }


# --- minimal mDNS / DNS-SD (RFC 6762/6763), standard library only ----------------
# ponytail: answers PTR browse queries only (SRV/TXT/A ride along as additionals); no
# probing, announcements or known-answer suppression. Instance names embed the node ID,
# so name conflicts are not expected. Move to python-zeroconf if full compliance is needed.


def _dns_name(name: str) -> bytes:
    out = b""
    for label in name.split("."):
        raw = label.encode("utf-8")[:63].decode("utf-8", "ignore").encode("utf-8")
        out += bytes([len(raw)]) + raw
    return out + b"\0"


def _dns_record(name: str, rtype: int, rdata: bytes, *, unique: bool = False) -> bytes:
    rclass = 1 | (0x8000 if unique else 0)  # IN, plus the mDNS cache-flush bit
    return _dns_name(name) + struct.pack("!HHIH", rtype, rclass, 120, len(rdata)) + rdata


def _read_dns_name(data: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    end: int | None = None
    for _ in range(128):
        length = data[offset]
        if length & 0xC0 == 0xC0:
            end = offset + 2 if end is None else end
            offset = ((length & 0x3F) << 8) | data[offset + 1]
            continue
        offset += 1
        if length == 0:
            return ".".join(labels), offset if end is None else end
        labels.append(data[offset : offset + length].decode("utf-8"))
        offset += length
    raise ValueError("DNS name too long or compression loop")


def _parse_dns(data: bytes):
    """Returns (id, flags, [(name, qtype, qclass)], [(name, rtype, rdata_offset, rdlen)])."""
    query_id, flags, qd, an, ns, ar = struct.unpack_from("!6H", data)
    offset = 12
    questions = []
    for _ in range(qd):
        name, offset = _read_dns_name(data, offset)
        qtype, qclass = struct.unpack_from("!HH", data, offset)
        offset += 4
        questions.append((name.lower(), qtype, qclass))
    records = []
    for _ in range(an + ns + ar):
        name, offset = _read_dns_name(data, offset)
        rtype, _rclass, _ttl, rdlen = struct.unpack_from("!HHIH", data, offset)
        offset += 10
        if offset + rdlen > len(data):
            raise ValueError("truncated record")
        records.append((name.lower(), rtype, offset, rdlen))
        offset += rdlen
    return query_id, flags, questions, records


def _mdns_query() -> bytes:
    # QU bit asks responders for a unicast reply; the ephemeral source port makes this a
    # "legacy unicast" query too, so the hub never needs to bind UDP 5353.
    question = _dns_name(SERVICE_TYPE) + struct.pack("!HH", _PTR, 0x8001)
    return struct.pack("!6H", 0, 0, 1, 0, 0, 0) + question


def _txt_items(rdata: bytes) -> dict[str, str]:
    items: dict[str, str] = {}
    offset = 0
    while offset < len(rdata):
        length = rdata[offset]
        key, _, value = rdata[offset + 1 : offset + 1 + length].partition(b"=")
        items[key.decode("utf-8", "replace").lower()] = value.decode("utf-8", "replace")
        offset += 1 + length
    return items


class _MdnsResponder(asyncio.DatagramProtocol):
    def __init__(self, service: ClusterService) -> None:
        self.service = service
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        if not self.service.sharing or self.transport is None:
            return
        try:
            query_id, flags, questions, _ = _parse_dns(data[:_MAX_PACKET])
        except (IndexError, ValueError, struct.error):
            return
        asked = [q for q in questions if q[0] == SERVICE_TYPE and q[1] in (_PTR, _ANY)]
        if flags & 0x8000 or not asked:
            return
        legacy = addr[1] != DISCOVERY_PORT
        unicast = legacy or any(q[2] & 0x8000 for q in asked)
        packet = self.service.mdns_answer(query_id if legacy else 0, echo_question=legacy)
        with contextlib.suppress(OSError):
            self.transport.sendto(packet, addr if unicast else (MDNS_GROUP, DISCOVERY_PORT))


class _MdnsCollector(asyncio.DatagramProtocol):
    def __init__(self, own_id: str) -> None:
        self.own_id = own_id
        self.found: dict[str, dict[str, Any]] = {}

    def datagram_received(self, data: bytes, addr) -> None:
        data = data[:_MAX_PACKET]
        try:
            _, flags, _, records = _parse_dns(data)
            ports: dict[str, int] = {}
            txt: dict[str, dict[str, str]] = {}
            for name, rtype, start, length in records:
                if not name.endswith("." + SERVICE_TYPE):
                    continue
                if rtype == _SRV:
                    ports[name] = struct.unpack_from("!H", data, start + 4)[0]
                elif rtype == _TXT:
                    txt[name] = _txt_items(data[start : start + length])
        except (IndexError, ValueError, struct.error):
            return
        if not flags & 0x8000:
            return
        for instance, port in ports.items():
            info = txt.get(instance, {})
            node_id = info.get("id", "")[:64]
            if not node_id or node_id == self.own_id or not 1 <= port <= 65535:
                continue
            self.found[node_id] = {
                "id": node_id,
                "name": (info.get("name") or node_id)[:64],
                "url": f"http://{addr[0]}:{port}",
            }


class ClusterService:
    """Peers this PC forwards to (hub role) and tokens it issued (worker role)."""

    def __init__(
        self,
        settings: Any,
        manager: Any,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        discovery_port: int = DISCOVERY_PORT,
    ) -> None:
        self.settings = settings
        self.manager = manager
        self.path = Path(settings.cluster_file)
        self.discovery_port = discovery_port
        self.node_id = uuid.uuid4().hex[:16]
        self.name = socket.gethostname()[:64] or "InferBridge"
        self.sharing = False
        self.peers: dict[str, Peer] = {}
        self.issued: dict[str, dict[str, Any]] = {}
        self.discovery_error: str | None = None
        self._pairing: list[Any] | None = None  # [code, expires_at, failed_attempts]
        self._transport = transport
        self._client = httpx.AsyncClient(
            transport=transport, timeout=httpx.Timeout(10.0, read=None)
        )
        self._tls_clients: dict[str, httpx.AsyncClient] = {}
        self.tls_certificate = ""
        self.tls_fingerprint = ""
        self.tls_key_secret: dict[str, Any] = {}
        self._tls_private_key = ""
        self.tls_port: int | None = None
        self.tls_error: str | None = None
        self.last_routing: dict[str, dict[str, Any]] = {}
        self._poller: asyncio.Task | None = None
        self._responder: _MdnsResponder | None = None
        self._load()
        self._ensure_tls_identity()

    # --- persistence -------------------------------------------------------

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            logger.warning("Ignoring unreadable cluster file %s: %s", self.path, exc)
            return
        self.node_id = str(data.get("node_id") or self.node_id)
        self.name = str(data.get("name") or self.name)[:64]
        self.sharing = bool(data.get("sharing"))
        self.tls_certificate = str(data.get("tls_certificate") or "")
        self.tls_key_secret = dict(data.get("tls_key_secret") or {})
        for row in data.get("peers") or []:
            peer = Peer(
                id=str(row["id"]),
                name=str(row.get("name") or row["id"]),
                url=str(row["url"]),
                secret=dict(row.get("secret") or {}),
            )
            peer.token = self._unseal(peer.id, peer.secret)
            if not peer.token:
                peer.error = "Saved token is unavailable on this PC; pair again."
            self.peers[peer.id] = peer
        for row in data.get("issued") or []:
            self.issued[str(row["id"])] = {
                "id": str(row["id"]),
                "name": str(row.get("name") or "peer"),
                "sha256": str(row["sha256"]),
                "created": row.get("created"),
            }
        for row in data.get("peers") or []:
            peer = self.peers.get(str(row.get("id")))
            if peer is not None:
                peer.tls_certificate = str(row.get("tls_certificate") or "") or None
                peer.tls_fingerprint = str(row.get("tls_fingerprint") or "") or None
                peer.speeds = {
                    str(kind): float(rate)
                    for kind, rate in dict(row.get("speeds") or {}).items()
                    if kind in _COLD_SPEED and isinstance(rate, int | float) and rate > 0
                }
                peer.speed_updated = {
                    str(kind): float(updated)
                    for kind, updated in dict(row.get("speed_updated") or {}).items()
                    if kind in _COLD_SPEED and isinstance(updated, int | float) and updated > 0
                }
                peer.rtt_s = (
                    float(row["rtt_s"]) if isinstance(row.get("rtt_s"), int | float) else None
                )
                peer.ttft_s = (
                    float(row["ttft_s"]) if isinstance(row.get("ttft_s"), int | float) else None
                )

    def _ensure_tls_identity(self) -> None:
        try:
            from app.cluster_tls import certificate_fingerprint, create_identity, identity_matches
        except ImportError:
            self.tls_error = "HTTPS is unavailable because the cryptography package is missing."
            return

        key = self._unseal("tls-server", self.tls_key_secret) if self.tls_key_secret else ""
        if self.tls_certificate and key:
            try:
                if identity_matches(self.tls_certificate, key):
                    self._tls_private_key = key
                    self.tls_fingerprint = certificate_fingerprint(self.tls_certificate)
                    return
            except ValueError:
                pass

        certificate, key, fingerprint = create_identity(f"InferBridge {self.node_id}")
        secret = self._seal("tls-server", key)
        self.tls_certificate = certificate
        self.tls_fingerprint = fingerprint
        self._tls_private_key = key
        self.tls_key_secret = secret
        if not secret:
            self.tls_error = (
                "HTTPS is unavailable because this PC has no protected credential store."
            )
        self._save()

    def _save(self) -> None:
        data = {
            "node_id": self.node_id,
            "name": self.name,
            "sharing": self.sharing,
            "peers": [
                {
                    "id": p.id,
                    "name": p.name,
                    "url": p.url,
                    "secret": p.secret,
                    "tls_certificate": p.tls_certificate,
                    "tls_fingerprint": p.tls_fingerprint,
                    "speeds": p.speeds,
                    "speed_updated": p.speed_updated,
                    "rtt_s": p.rtt_s,
                    "ttft_s": p.ttft_s,
                }
                for p in self.peers.values()
            ],
            "issued": list(self.issued.values()),
            "tls_certificate": self.tls_certificate,
            "tls_key_secret": self.tls_key_secret,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def _seal(self, peer_id: str, token: str) -> dict[str, Any]:
        """Protect a peer token at rest; an empty result keeps it in memory only."""
        if os.name == "nt":
            try:
                blob = DesktopApiKeyStore._protect_windows(token.encode("utf-8"))
            except OSError:
                return {}
            return {"dpapi": base64.b64encode(blob).decode("ascii")}
        store = SecretServiceStore(f"cluster-peer-{peer_id}", self.path.parent)
        return {"keyring": True} if store.store(f"InferBridge peer {peer_id}", token) else {}

    def _unseal(self, peer_id: str, secret: dict[str, Any]) -> str:
        try:
            if "dpapi" in secret:
                blob = base64.b64decode(secret["dpapi"])
                return DesktopApiKeyStore._unprotect_windows(blob).decode("utf-8")
            if secret.get("keyring"):
                return (
                    SecretServiceStore(f"cluster-peer-{peer_id}", self.path.parent).lookup() or ""
                )
        except (OSError, ValueError):
            pass
        return ""

    # --- worker role: sharing, pairing, issued tokens ------------------------

    def status(self) -> dict[str, Any]:
        return {
            "node": {"id": self.node_id, "name": self.name},
            "sharing": self.sharing,
            "lan": not host_is_loopback(self.settings.host),
            "api_key_configured": bool(self.settings.api_key),
            "discovery_listening": self._responder is not None,
            "discovery_error": self.discovery_error,
            "https_available": self.tls_port is not None,
            "https_port": self.tls_port,
            "tls_error": self.tls_error,
            "routing": self.last_routing,
            "peers": [p.public() for p in self.peers.values()],
            "issued": [
                {"id": t["id"], "name": t["name"], "created": t["created"]}
                for t in self.issued.values()
            ],
        }

    async def set_sharing(self, enabled: bool) -> None:
        self.sharing = bool(enabled)
        if not self.sharing:
            self._pairing = None
        self._save()
        await self._apply_responder()

    def new_pairing_code(self) -> dict[str, Any]:
        if not self.sharing:
            raise HTTPException(status_code=409, detail="Turn on sharing before pairing.")
        code = f"{secrets.randbelow(10**6):06d}"
        self._pairing = [code, time.monotonic() + PAIRING_TTL_SECONDS, 0]
        return {"code": code, "expires_in": PAIRING_TTL_SECONDS}

    def pair(self, code: str, name: str) -> dict[str, Any]:
        pending = self._pairing
        if not self.sharing or pending is None or time.monotonic() > pending[1]:
            self._pairing = None
            raise HTTPException(
                status_code=403, detail="No active pairing code. Create one on this PC."
            )
        if not secrets.compare_digest(str(code).encode("utf-8"), pending[0].encode("utf-8")):
            pending[2] += 1
            if pending[2] >= PAIRING_MAX_ATTEMPTS:
                self._pairing = None
            raise HTTPException(status_code=403, detail="Wrong pairing code.")
        self._pairing = None
        token = secrets.token_urlsafe(32)
        token_id = uuid.uuid4().hex[:12]
        self.issued[token_id] = {
            "id": token_id,
            "name": (str(name).strip() or "peer")[:64],
            "sha256": _sha256(token),
            "created": int(time.time()),
        }
        self._save()
        return {
            "token": token,
            "node": {"id": self.node_id, "name": self.name},
            "tls_certificate": self.tls_certificate,
            "tls_fingerprint": self.tls_fingerprint,
            "https_port": self.tls_port,
        }

    def revoke(self, token_id: str) -> None:
        if self.issued.pop(token_id, None) is None:
            raise HTTPException(status_code=404, detail="Unknown peer token.")
        self._save()

    def match_issued_token(self, token: str) -> str | None:
        """Name of the peer owning ``token``; issued tokens stop working when sharing is off."""
        if not self.sharing or not self.issued:
            return None
        digest = _sha256(token).encode("ascii")
        for entry in self.issued.values():
            if secrets.compare_digest(digest, entry["sha256"].encode("ascii")):
                return entry["name"]
        return None

    async def _apply_responder(self) -> None:
        wanted = self.sharing and not host_is_loopback(self.settings.host)
        if wanted and self._responder is None:
            await self.start_responder("0.0.0.0")
        elif not wanted:
            self.stop_responder()

    async def start_responder(self, host: str) -> int | None:
        """Answer mDNS browse queries for SERVICE_TYPE; returns the bound UDP port."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            # Share UDP 5353 with the OS mDNS stack (Windows DNS Client, Avahi, Bonjour).
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                with contextlib.suppress(OSError):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            sock.bind((host, self.discovery_port))
            if not host_is_loopback(host):
                for interface in detect_private_lan_ipv4() or ["0.0.0.0"]:
                    membership = socket.inet_aton(MDNS_GROUP) + socket.inet_aton(interface)
                    with contextlib.suppress(OSError):
                        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
            sock.setblocking(False)
            transport, protocol = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: _MdnsResponder(self), sock=sock
            )
        except OSError as exc:
            sock.close()
            self.discovery_error = f"mDNS port {self.discovery_port} unavailable: {exc}"
            logger.warning(self.discovery_error)
            return None
        self.discovery_error = None
        self._responder = protocol
        return int(transport.get_extra_info("sockname")[1])

    def stop_responder(self) -> None:
        if self._responder is not None and self._responder.transport is not None:
            self._responder.transport.close()
        self._responder = None

    def mdns_answer(self, query_id: int, *, echo_question: bool) -> bytes:
        label = f"{self.name}-{self.node_id[:6]}".replace(".", "-")
        instance = f"{label}.{SERVICE_TYPE}"
        host = f"inferbridge-{self.node_id}.local"
        items = [
            f"id={self.node_id}".encode(),
            f"name={self.name}".encode()[:250],
            b"v=1",
        ]
        if self.tls_port is not None:
            items.extend((b"https=1", f"https_port={self.tls_port}".encode()))
        txt = b"".join(bytes([len(item)]) + item for item in items)
        answers = [_dns_record(SERVICE_TYPE, _PTR, _dns_name(instance))]
        port = int(self.settings.port)
        extra = [
            _dns_record(
                instance, _SRV, struct.pack("!3H", 0, 0, port) + _dns_name(host), unique=True
            ),
            _dns_record(instance, _TXT, txt, unique=True),
            *(
                _dns_record(host, _A, socket.inet_aton(ip), unique=True)
                for ip in detect_private_lan_ipv4()
            ),
        ]
        question = _dns_name(SERVICE_TYPE) + struct.pack("!HH", _PTR, 1) if echo_question else b""
        header = struct.pack(
            "!6H", query_id, 0x8400, int(echo_question), len(answers), 0, len(extra)
        )
        return header + question + b"".join(answers + extra)

    # --- hub role: discovery, peers, polling --------------------------------

    async def discover(
        self, *, timeout: float = 1.5, targets: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Browse SERVICE_TYPE over mDNS. ``targets`` replaces the multicast group (tests)."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            sock.bind(("0.0.0.0", 0))
            sock.setblocking(False)
            transport, collector = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: _MdnsCollector(self.node_id), sock=sock
            )
        except OSError:
            sock.close()
            raise
        try:
            query = _mdns_query()
            if targets:
                for host in targets:
                    with contextlib.suppress(OSError):
                        transport.sendto(query, (host, self.discovery_port))
            else:
                for interface in detect_private_lan_ipv4() or ["0.0.0.0"]:
                    with contextlib.suppress(OSError):
                        sock.setsockopt(
                            socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(interface)
                        )
                        transport.sendto(query, (MDNS_GROUP, self.discovery_port))
            await asyncio.sleep(timeout)
        finally:
            transport.close()
        return [{**row, "paired": row["id"] in self.peers} for row in collector.found.values()]

    def _auth_headers(self, peer: Peer) -> dict[str, str]:
        headers = {FORWARDED_HEADER: "1"}
        if peer.token:
            headers["Authorization"] = f"Bearer {peer.token}"
        return headers

    def _client_for(self, peer: Peer) -> httpx.AsyncClient:
        if (
            urlsplit(peer.url).scheme != "https"
            or not peer.tls_certificate
            or not peer.tls_fingerprint
            or self._transport is not None
        ):
            return self._client
        client = self._tls_clients.get(peer.id)
        if client is None:
            from app.cluster_tls import pinned_ssl_context

            try:
                context = pinned_ssl_context(peer.tls_certificate, peer.tls_fingerprint)
            except ValueError as exc:
                raise HTTPException(
                    status_code=502,
                    detail="The paired TLS fingerprint is invalid. Remove and re-pair this PC.",
                ) from exc
            client = httpx.AsyncClient(
                verify=context,
                timeout=httpx.Timeout(10.0, read=None),
            )
            self._tls_clients[peer.id] = client
        return client

    async def add_peer(
        self, url: str, *, code: str | None = None, token: str | None = None
    ) -> dict[str, Any]:
        base = normalize_peer_url(url)
        node: dict[str, Any] = {}
        tls_certificate = None
        tls_fingerprint = None
        if code:
            try:
                reply = await self._client.post(
                    base + "/v1/cluster/pair",
                    json={"code": code, "name": self.name},
                    headers={FORWARDED_HEADER: "1"},
                    timeout=10.0,
                )
            except httpx.HTTPError as exc:
                raise HTTPException(status_code=502, detail=f"Peer unreachable: {exc}") from exc
            if reply.status_code != 200:
                detail = _detail(reply)
                if reply.status_code == 403 and "API key" in detail:
                    detail += " Turn on LAN access with an API key on that PC."
                raise HTTPException(status_code=502, detail=f"Pairing refused: {detail}")
            body = reply.json()
            token, node = str(body["token"]), dict(body.get("node") or {})
            tls_certificate = body.get("tls_certificate")
            tls_fingerprint = body.get("tls_fingerprint")
            https_port = body.get("https_port")
            if (
                isinstance(tls_certificate, str)
                and len(tls_certificate) <= 16_384
                and isinstance(tls_fingerprint, str)
                and len(tls_fingerprint) == 64
                and isinstance(https_port, int)
                and 1 <= https_port <= 65535
            ):
                from app.cluster_tls import certificate_fingerprint

                try:
                    actual_fingerprint = certificate_fingerprint(tls_certificate)
                except (ValueError, TypeError) as exc:
                    raise HTTPException(
                        status_code=502, detail="Peer pairing returned an invalid TLS certificate."
                    ) from exc
                if actual_fingerprint != tls_fingerprint.casefold():
                    raise HTTPException(
                        status_code=502,
                        detail="Peer pairing returned a mismatched TLS fingerprint.",
                    )
                parts = urlsplit(base)
                host = parts.hostname or ""
                host = f"[{host}]" if ":" in host else host
                base = f"https://{host}:{https_port}"
        if not token:
            raise HTTPException(status_code=400, detail="Provide a pairing code or a token.")
        if node.get("id") == self.node_id:
            raise HTTPException(status_code=400, detail="That address is this PC.")
        peer = Peer(
            id=str(node.get("id") or uuid.uuid4().hex[:16]),
            name=str(node.get("name") or urlsplit(base).hostname)[:64],
            url=base,
            token=token,
            tls_certificate=tls_certificate,
            tls_fingerprint=tls_fingerprint,
        )
        await self.poll_peer(peer)
        if not peer.reachable:
            raise HTTPException(status_code=502, detail=f"Peer check failed: {peer.error}")
        old = self.peers.get(peer.id)
        if old is not None:
            self._forget_secret(old)
        peer.secret = self._seal(peer.id, token)
        self.peers[peer.id] = peer
        self._save()
        return peer.public()

    def _forget_secret(self, peer: Peer) -> None:
        if peer.secret.get("keyring"):
            SecretServiceStore(f"cluster-peer-{peer.id}", self.path.parent).clear()

    def remove_peer(self, peer_id: str) -> None:
        peer = self.peers.pop(peer_id, None)
        if peer is None:
            raise HTTPException(status_code=404, detail="Unknown peer.")
        self._forget_secret(peer)
        client = self._tls_clients.pop(peer_id, None)
        if client is not None:
            asyncio.create_task(client.aclose())
        self._save()

    async def poll_peer(self, peer: Peer) -> None:
        started = time.perf_counter()
        try:
            reply = await self._client_for(peer).get(
                peer.url + "/v1/models", headers=self._auth_headers(peer), timeout=3.0
            )
            reply.raise_for_status()
            body = reply.json()
            peer.models = [
                {
                    "id": str(m["id"]),
                    "name": m.get("name"),
                    "role": m.get("role"),
                    "status": m.get("status"),
                    "loaded": bool(m.get("loaded")),
                    "device": m.get("device"),
                }
                for m in body.get("data") or []
            ]
            peer.busy_models = {
                str(row["model"])
                for row in body.get("slots") or []
                if row.get("busy") and row.get("model")
            }
            peer.reachable, peer.error, peer.last_seen = True, None, time.time()
            sample = time.perf_counter() - started
            peer.rtt_s = (
                sample if peer.rtt_s is None else peer.rtt_s + _SPEED_ALPHA * (sample - peer.rtt_s)
            )
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            peer.reachable = False
            from app.errors import is_tls_certificate_error

            peer.error = (
                "The peer's TLS certificate changed. Remove and re-pair to trust the new "
                "certificate."
                if is_tls_certificate_error(exc)
                else (str(exc) or type(exc).__name__)[:200]
            )

    async def poll_all(self) -> None:
        await asyncio.gather(*(self.poll_peer(p) for p in list(self.peers.values())))

    async def _poll_forever(self) -> None:
        while True:
            await self.poll_all()
            await asyncio.sleep(POLL_SECONDS)

    async def manage(self, peer_id: str, action: str, payload: dict[str, Any]):
        if action not in REMOTE_ACTIONS:
            raise HTTPException(status_code=404, detail="Unknown model action.")
        peer = self.peers.get(peer_id)
        if peer is None:
            raise HTTPException(status_code=404, detail="Unknown peer.")
        try:
            reply = await self._client_for(peer).post(
                f"{peer.url}/v1/models/{action}",
                json=payload,
                headers=self._auth_headers(peer),
                timeout=30.0,
            )
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Peer unreachable: {exc}") from exc
        try:
            body = reply.json()
        except ValueError:
            body = {"detail": reply.text[:500]}
        await self.poll_peer(peer)
        return reply.status_code, body

    # --- routing --------------------------------------------------------------

    def _peer_speed(self, peer: Peer, kind: str) -> float:
        cold = _COLD_SPEED[kind]
        measured = peer.speeds.get(kind)
        updated = peer.speed_updated.get(kind)
        if measured is None or updated is None:
            return cold
        age = max(0.0, time.time() - updated)
        decay = 2 ** (-age / _SPEED_HALF_LIFE_SECONDS)
        return cold + (measured - cold) * decay

    def _local_finish(self, model_id: str, kind: str) -> float | None:
        if model_id not in self.manager.engines:
            return None
        if kind == "generation":
            return device_replicas.expected_finish_seconds(self.manager, model_id)
        metrics = getattr(self.manager, "metrics", {}).get(model_id, {})
        requests = int(metrics.get("requests", 0))
        total_s = float(metrics.get("total_latency_s", 0.0))
        service_s = total_s / requests if requests and total_s > 0 else 1.0 / _COLD_SPEED[kind]
        lock = self.manager.locks.get(model_id)
        return service_s * (2 if lock is not None and lock.locked() else 1)

    def choose_peer(self, model_id: str, kind: str = "generation") -> Peer | None:
        """Return the candidate with the shortest estimated finish, or keep work local."""
        if kind not in _COLD_SPEED:
            kind = "generation"
        candidates = [
            p
            for p in self.peers.values()
            if p.reachable and p.token and model_id in p.loaded_models()
        ]
        local_finish = self._local_finish(model_id, kind)

        def work_s(peer: Peer) -> float:
            if kind == "generation":
                return 64.0 / self._peer_speed(peer, kind)
            return 1.0 / self._peer_speed(peer, kind)

        peer_finish = {
            peer.id: (peer.rtt_s or 0.15)
            + (peer.ttft_s or 0.0 if kind == "generation" else 0.0)
            + (peer.inflight + int(model_id in peer.busy_models and peer.inflight == 0) + 1)
            * work_s(peer)
            for peer in candidates
        }
        selected = min(candidates, key=lambda peer: peer_finish[peer.id]) if candidates else None
        use_peer = selected is not None and (
            local_finish is None or peer_finish[selected.id] < local_finish
        )
        self.last_routing[model_id] = {
            "kind": kind,
            "node": selected.name if use_peer else self.name,
            "peer_id": selected.id if use_peer else None,
            "expected_finish_s": round(
                peer_finish[selected.id] if use_peer else (local_finish or 0.0), 3
            ),
        }
        return selected if use_peer else None

    async def route(self, request: Request) -> None:
        """FastAPI dependency: raise ForwardedResponse when a peer should serve this."""
        if request.headers.get(FORWARDED_HEADER):
            return
        content_type = request.headers.get("content-type", "")
        multipart_form = None
        body = b""
        try:
            if content_type.startswith("multipart/form-data"):
                multipart_form = await request.form()
                model_id = multipart_form.get("model")
                payload = {"model": model_id}
            else:
                body = await request.body()
                payload = json.loads(body)
                model_id = payload.get("model") if isinstance(payload, dict) else None
        except (ValueError, AssertionError):
            return
        if not isinstance(payload, dict) or payload.get("inferbridge_engine_id") is not None:
            return
        if not isinstance(model_id, str) or not model_id or model_id.startswith("auto"):
            return
        kind = _route_kind(request.url.path)
        peer = self.choose_peer(model_id, kind)
        if peer is None:
            return
        url = peer.url + request.url.path
        if request.url.query:
            url += "?" + request.url.query
        headers = {
            **self._auth_headers(peer),
            "Accept": request.headers.get("accept", "*/*"),
        }
        if multipart_form is None:
            headers["Content-Type"] = content_type or "application/json"
        if (
            kind == "generation"
            and request.url.path == "/v1/chat/completions"
            and isinstance(payload, dict)
            and payload.get("stream")
        ):
            stream_options = payload.get("stream_options")
            payload["stream_options"] = {
                **(stream_options if isinstance(stream_options, dict) else {}),
                "include_usage": True,
            }
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request_id = getattr(request.state, "request_id", None)
        if request_id:
            headers["X-Request-ID"] = request_id
        client = self._client_for(peer)
        if multipart_form is not None:
            fields = []
            files = []
            for name, value in multipart_form.multi_items():
                if isinstance(value, UploadFile):
                    files.append(
                        (
                            name,
                            (
                                value.filename or "",
                                await value.read(),
                                value.content_type or "application/octet-stream",
                            ),
                        )
                    )
                    await value.seek(0)
                else:
                    fields.append((name, value))
            # Materialize HTTPX's sync multipart stream before sending through AsyncClient.
            multipart_request = client.build_request(
                "POST", url, data=dict(fields), files=files, headers=headers
            )
            outgoing = client.build_request(
                "POST",
                url,
                content=multipart_request.read(),
                headers={
                    **headers,
                    "Content-Type": multipart_request.headers["content-type"],
                },
            )
        else:
            outgoing = client.build_request("POST", url, content=body, headers=headers)
        peer.inflight += 1
        started_at = time.perf_counter()
        try:
            upstream = await client.send(
                outgoing,
                stream=True,
            )
        except httpx.HTTPError as exc:
            peer.inflight -= 1
            peer.reachable, peer.error = False, (str(exc) or type(exc).__name__)[:200]
            from app.errors import is_tls_certificate_error

            if is_tls_certificate_error(exc):
                peer.error = (
                    "The peer's TLS certificate changed. Remove and re-pair to trust the new "
                    "certificate."
                )
                raise HTTPException(status_code=502, detail=peer.error) from exc
            if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                logger.warning("Peer %s unreachable; serving %s locally", peer.name, model_id)
                return
            raise HTTPException(
                status_code=502,
                detail="The peer connection failed after dispatch; the request was not retried "
                "to avoid running it twice.",
            ) from exc
        if upstream.status_code in _FALLBACK_STATUSES:
            peer.inflight -= 1
            await upstream.aclose()
            if upstream.status_code in {401, 403}:
                peer.reachable, peer.error = (
                    False,
                    f"Peer rejected the token ({upstream.status_code})",
                )
            else:
                peer.models = [m for m in peer.models if m["id"] != model_id]
            return
        raise ForwardedResponse(upstream, peer, kind, started_at)

    def _record_peer_speed(
        self, peer: Peer, kind: str, tokens: int, elapsed: float, ttft: float | None
    ) -> None:
        active = elapsed - (ttft or 0.0) if kind == "generation" else elapsed
        if active <= 0:
            return
        if kind == "generation":
            if tokens > 0:
                sample = tokens / active
                previous = peer.speeds.get(kind)
                peer.speeds[kind] = (
                    sample if previous is None else previous + _SPEED_ALPHA * (sample - previous)
                )
                peer.speed_updated[kind] = time.time()
        else:
            sample = 1.0 / active
            previous = peer.speeds.get(kind)
            peer.speeds[kind] = (
                sample if previous is None else previous + _SPEED_ALPHA * (sample - previous)
            )
            peer.speed_updated[kind] = time.time()
        if ttft is not None:
            peer.ttft_s = (
                ttft if peer.ttft_s is None else peer.ttft_s + _SPEED_ALPHA * (ttft - peer.ttft_s)
            )

    def response_for(self, forwarded: ForwardedResponse) -> StreamingResponse:
        upstream, peer = forwarded.response, forwarded.peer
        content_type = upstream.headers.get("content-type", "")
        is_stream = "text/event-stream" in content_type
        raw_body = bytearray()
        pending = ""
        output_tokens = 0
        first_token_at: float | None = None

        def observe_event(raw: str) -> None:
            nonlocal output_tokens, first_token_at
            try:
                payload = json.loads(raw)
            except ValueError:
                return
            usage = payload.get("usage") if isinstance(payload, dict) else None
            if isinstance(usage, dict):
                output_tokens = int(
                    usage.get("completion_tokens", usage.get("output_tokens", output_tokens)) or 0
                )
            text = ""
            if isinstance(payload, dict):
                choices = payload.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta") or {}
                    text = str(delta.get("content") or "") if isinstance(delta, dict) else ""
                if payload.get("type") == "content_block_delta":
                    delta = payload.get("delta") or {}
                    text = str(delta.get("text") or "") if isinstance(delta, dict) else ""
                if payload.get("type") == "response.output_text.delta":
                    text = str(payload.get("delta") or "")
            if text and first_token_at is None:
                first_token_at = time.perf_counter()

        async def relay():
            nonlocal output_tokens, pending
            try:
                async for chunk in upstream.aiter_raw():
                    if is_stream:
                        pending += chunk.decode("utf-8", errors="ignore")
                        while "\n" in pending:
                            line, pending = pending.split("\n", 1)
                            if line.startswith("data: ") and line[6:].strip() != "[DONE]":
                                observe_event(line[6:].strip())
                    elif len(raw_body) < 2 * 1024 * 1024:
                        raw_body.extend(chunk[: 2 * 1024 * 1024 - len(raw_body)])
                    yield chunk
            finally:
                await upstream.aclose()
                peer.inflight -= 1
                if not is_stream and raw_body:
                    try:
                        payload = json.loads(raw_body)
                        usage = payload.get("usage") if isinstance(payload, dict) else None
                        if isinstance(usage, dict):
                            output_tokens = int(
                                usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0
                            )
                    except (ValueError, TypeError):
                        pass
                ttft = first_token_at - forwarded.started_at if first_token_at is not None else None
                self._record_peer_speed(
                    peer,
                    forwarded.kind,
                    output_tokens,
                    time.perf_counter() - forwarded.started_at,
                    ttft,
                )

        headers = {
            k: v
            for k, v in upstream.headers.items()
            if k.lower() not in _HOP_HEADERS and k.lower() != NODE_HEADER.lower()
        }
        headers[NODE_HEADER] = peer.name
        return StreamingResponse(relay(), status_code=upstream.status_code, headers=headers)

    def annotate_models(self, data: list[dict[str, Any]]) -> None:
        """Add which peers have each model loaded, plus peer-only loaded models."""
        local = {row["id"]: row for row in data}
        for peer in self.peers.values():
            if not peer.reachable:
                continue
            for model in peer.models:
                if not model.get("loaded"):
                    continue
                row = local.get(model["id"])
                if row is None:
                    row = {
                        "id": model["id"],
                        "object": "model",
                        "created": int(time.time()),
                        "owned_by": f"peer:{peer.name}",
                        "name": model.get("name") or model["id"],
                        "status": "loaded",
                        "role": model.get("role"),
                        "loaded": False,
                        "device": None,
                    }
                    local[model["id"]] = row
                    data.append(row)
                row.setdefault("peers", []).append(
                    {"id": peer.id, "name": peer.name, "device": model.get("device")}
                )

    # --- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        await self._apply_responder()
        if self._poller is None:
            self._poller = asyncio.create_task(self._poll_forever())

    async def stop(self) -> None:
        self.stop_responder()
        if self._poller is not None:
            self._poller.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poller
            self._poller = None
        await self._client.aclose()


class SharingRequest(BaseModel):
    enabled: bool


class PairRequest(BaseModel):
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")
    name: str = Field(default="peer", max_length=64)


class AddPeerRequest(BaseModel):
    url: str = Field(min_length=1, max_length=256)
    code: str | None = Field(default=None, pattern=r"^\d{6}$")
    token: str | None = Field(default=None, max_length=512)


class DiscoverRequest(BaseModel):
    timeout: float = Field(default=1.5, ge=0.2, le=5.0)


def install_cluster_api(app: Any, *, service: ClusterService, auth: list[Any]) -> None:
    """Cluster routes. Everything except /pair is limited to the local UI because it
    exposes peer state, mints pairing codes or spends stored peer credentials."""

    from app.desktop_network import _local_ui_dependency

    local = [*auth, Depends(_local_ui_dependency())]

    @app.middleware("http")
    async def identify_serving_node(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault(NODE_HEADER, service.name)
        return response

    @app.exception_handler(ForwardedResponse)
    async def forwarded_response(_request: Request, exc: ForwardedResponse):
        return service.response_for(exc)

    @app.get("/v1/cluster", dependencies=local)
    async def cluster_status():
        return service.status()

    @app.post("/v1/cluster/sharing", dependencies=local)
    async def cluster_sharing(body: SharingRequest):
        await service.set_sharing(body.enabled)
        return service.status()

    @app.post("/v1/cluster/pairing-code", dependencies=local)
    async def cluster_pairing_code():
        return service.new_pairing_code()

    # Deliberately unauthenticated: the one-time code is the credential. Remote callers
    # still need LAN mode with an API key, which network_exposure_safety enforces.
    @app.post("/v1/cluster/pair")
    async def cluster_pair(body: PairRequest):
        return service.pair(body.code, body.name)

    @app.delete("/v1/cluster/issued/{token_id}", dependencies=local)
    async def cluster_revoke(token_id: str):
        service.revoke(token_id)
        return {"revoked": token_id}

    @app.post("/v1/cluster/discover", dependencies=local)
    async def cluster_discover(body: DiscoverRequest | None = None):
        return {"nodes": await service.discover(timeout=(body or DiscoverRequest()).timeout)}

    @app.post("/v1/cluster/peers", dependencies=local)
    async def cluster_add_peer(body: AddPeerRequest):
        return await service.add_peer(body.url, code=body.code, token=body.token)

    @app.delete("/v1/cluster/peers/{peer_id}", dependencies=local)
    async def cluster_remove_peer(peer_id: str):
        service.remove_peer(peer_id)
        return {"removed": peer_id}

    @app.post("/v1/cluster/peers/{peer_id}/models/{action}", dependencies=local)
    async def cluster_manage(peer_id: str, action: str, payload: dict[str, Any]):
        status_code, body = await service.manage(peer_id, action, payload)
        return JSONResponse(status_code=status_code, content=body)


def _detail(reply: httpx.Response) -> str:
    try:
        detail = reply.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return str(detail or reply.text or reply.status_code)[:300]
