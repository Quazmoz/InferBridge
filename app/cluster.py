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


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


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

    def __init__(self, response: httpx.Response, peer: Peer) -> None:
        super().__init__(peer.name)
        self.response = response
        self.peer = peer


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
        self._client = httpx.AsyncClient(
            transport=transport, timeout=httpx.Timeout(10.0, read=None)
        )
        self._poller: asyncio.Task | None = None
        self._responder: _MdnsResponder | None = None
        self._load()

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

    def _save(self) -> None:
        data = {
            "node_id": self.node_id,
            "name": self.name,
            "sharing": self.sharing,
            "peers": [
                {"id": p.id, "name": p.name, "url": p.url, "secret": p.secret}
                for p in self.peers.values()
            ],
            "issued": list(self.issued.values()),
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
        return {"token": token, "node": {"id": self.node_id, "name": self.name}}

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
        txt = b"".join(
            bytes([len(item)]) + item
            for item in (
                f"id={self.node_id}".encode(),
                f"name={self.name}".encode()[:250],
                b"v=1",
            )
        )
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

    async def add_peer(
        self, url: str, *, code: str | None = None, token: str | None = None
    ) -> dict[str, Any]:
        base = normalize_peer_url(url)
        node: dict[str, Any] = {}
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
        if not token:
            raise HTTPException(status_code=400, detail="Provide a pairing code or a token.")
        if node.get("id") == self.node_id:
            raise HTTPException(status_code=400, detail="That address is this PC.")
        peer = Peer(
            id=str(node.get("id") or uuid.uuid4().hex[:16]),
            name=str(node.get("name") or urlsplit(base).hostname)[:64],
            url=base,
            token=token,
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
        self._save()

    async def poll_peer(self, peer: Peer) -> None:
        try:
            reply = await self._client.get(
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
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            peer.reachable = False
            peer.error = (str(exc) or type(exc).__name__)[:200]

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
            reply = await self._client.post(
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

    def _local_busy(self, model_id: str) -> bool:
        lock = self.manager.locks.get(model_id)
        if lock is None or not lock.locked():
            return False
        replicas = [r for mid, r in device_replicas.all_replicas(self.manager) if mid == model_id]
        return all(r.lock.locked() for r in replicas)

    def choose_peer(self, model_id: str) -> Peer | None:
        """Peer that should serve ``model_id``, or None to serve it locally."""
        candidates = [
            p
            for p in self.peers.values()
            if p.reachable and p.token and model_id in p.loaded_models()
        ]
        if not candidates:
            return None
        local_loaded = model_id in self.manager.engines
        if local_loaded and not self._local_busy(model_id):
            return None
        # ponytail: least-in-flight, not speed-aware. A slow peer can still lose to a
        # queued fast local engine; feed peer tokens/s into an expected-finish model like
        # device_replicas.acquire_fastest_free if that shows up in benchmarks.
        free = [p for p in candidates if p.inflight == 0 and model_id not in p.busy_models]
        if free:
            return free[0]
        return None if local_loaded else min(candidates, key=lambda p: p.inflight)

    async def route(self, request: Request) -> None:
        """FastAPI dependency: raise ForwardedResponse when a peer should serve this."""
        if request.headers.get(FORWARDED_HEADER) or not self.peers:
            return
        body = await request.body()
        try:
            payload = json.loads(body)
        except ValueError:
            return
        if not isinstance(payload, dict) or payload.get("inferbridge_engine_id") is not None:
            return
        model_id = payload.get("model")
        if not isinstance(model_id, str) or not model_id or model_id.startswith("auto"):
            return
        peer = self.choose_peer(model_id)
        if peer is None:
            return
        url = peer.url + request.url.path
        if request.url.query:
            url += "?" + request.url.query
        headers = {
            **self._auth_headers(peer),
            "Content-Type": request.headers.get("content-type", "application/json"),
            "Accept": request.headers.get("accept", "*/*"),
        }
        request_id = getattr(request.state, "request_id", None)
        if request_id:
            headers["X-Request-ID"] = request_id
        peer.inflight += 1
        try:
            upstream = await self._client.send(
                self._client.build_request("POST", url, content=body, headers=headers),
                stream=True,
            )
        except httpx.HTTPError as exc:
            peer.inflight -= 1
            peer.reachable, peer.error = False, (str(exc) or type(exc).__name__)[:200]
            logger.warning("Peer %s unreachable; serving %s locally", peer.name, model_id)
            return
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
        raise ForwardedResponse(upstream, peer)

    def response_for(self, forwarded: ForwardedResponse) -> StreamingResponse:
        upstream, peer = forwarded.response, forwarded.peer

        async def relay():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()
                peer.inflight -= 1

        headers = {k: v for k, v in upstream.headers.items() if k.lower() not in _HOP_HEADERS}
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
