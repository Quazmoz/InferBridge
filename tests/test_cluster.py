"""Multi-node request sharing: pairing, peer auth, forwarding, fallback and discovery."""

from __future__ import annotations

import asyncio
import io
import os
import time
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import cluster, device_replicas
from app.config import BASE_DIR, Settings
from app.model_registry import ModelConfig
from app.server import create_app
from runtime.openvino_engine import MockImageGenerationEngine, MockWhisperEngine

CHAT = "tinyllama-1.1b-chat-fp16"
PEER_KEY = "peer-admin-key"
LOCAL_UI = {"X-OV-LLM-UI": "1"}
PEER_URL = "http://peer.test:8000"


class _Bridge(httpx.AsyncBaseTransport):
    """Lets the hub's async client call the peer app running in its own TestClient."""

    def __init__(self, peer: TestClient) -> None:
        self.peer = peer
        self.down = False
        self.failure: httpx.HTTPError | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("peer offline", request=request)
        if self.failure is not None:
            raise self.failure
        await request.aread()

        def call():
            response = self.peer._transport.handle_request(request)
            return response.status_code, response.headers, response.read()

        status, headers, content = await asyncio.to_thread(call)
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(content))


def _settings(tmp_path, name, **extra) -> Settings:
    return Settings(
        models_file=BASE_DIR / "models.json",
        models_dir=BASE_DIR / "models" / "openvino",
        device="CPU",
        force_mock=True,
        cluster_file=tmp_path / name / "cluster.json",
        **extra,
    )


def _wait(predicate, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError("condition not reached")


@pytest.fixture()
def nodes(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "app.hardware_advisor.snapshot.memory_stats",
        lambda: {"total_gb": 64.0, "available_gb": 48.0, "used_percent": 25.0},
    )
    monkeypatch.setattr(
        "app.huggingface_access.HuggingFaceAccessService.preflight",
        AsyncMock(return_value={"code": "hf_access_granted"}),
    )
    peer_app = create_app(_settings(tmp_path, "peer", api_key=PEER_KEY))
    hub_app = create_app(_settings(tmp_path, "hub"))
    peer_headers = {"Authorization": f"Bearer {PEER_KEY}", **LOCAL_UI}
    with TestClient(peer_app, base_url="http://127.0.0.1", headers=peer_headers) as peer:
        bridge = _Bridge(peer)
        hub_app.state.cluster._client = httpx.AsyncClient(transport=bridge)
        with TestClient(hub_app, base_url="http://127.0.0.1", headers=LOCAL_UI) as hub:
            yield hub, peer, bridge


def _pair(hub, peer) -> dict:
    assert peer.post("/v1/cluster/sharing", json={"enabled": True}).status_code == 200
    code = peer.post("/v1/cluster/pairing-code").json()["code"]
    response = hub.post("/v1/cluster/peers", json={"url": PEER_URL, "code": code})
    assert response.status_code == 200, response.text
    return response.json()


def _load_on_peer(hub, peer_id) -> None:
    response = hub.post(f"/v1/cluster/peers/{peer_id}/models/load", json={"model": CHAT})
    assert response.status_code == 200, response.text
    status = hub.app.state.cluster

    def loaded():
        asyncio.run(status.poll_peer(status.peers[peer_id]))
        return CHAT in status.peers[peer_id].loaded_models()

    _wait(loaded)


def _chat(hub, **extra):
    return hub.post(
        "/v1/chat/completions",
        json={"model": CHAT, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}
        | extra,
    )


def test_pairing_issues_a_peer_token_and_persists_it_sealed(nodes, tmp_path):
    hub, peer, _ = nodes
    paired = _pair(hub, peer)

    assert paired["reachable"] is True
    assert len(paired["tls_fingerprint"]) == 64
    assert paired["encrypted"] is False
    issued = peer.get("/v1/cluster").json()["issued"]
    assert [row["name"] for row in issued] == [hub.app.state.cluster.name]
    # The one-time code is spent.
    second = hub.post("/v1/cluster/peers", json={"url": PEER_URL, "code": "000000"})
    assert second.status_code == 502

    saved = (tmp_path / "hub" / "cluster.json").read_text(encoding="utf-8")
    token = hub.app.state.cluster.peers[paired["id"]].token
    assert token and token not in saved
    assert token not in (tmp_path / "peer" / "cluster.json").read_text(encoding="utf-8")
    if os.name == "nt":
        reloaded = cluster.ClusterService(hub.app.state.settings, hub.app.state.manager)
        assert reloaded.peers[paired["id"]].token == token


def test_peer_token_authenticates_only_while_sharing(nodes):
    hub, peer, _ = nodes
    paired = _pair(hub, peer)
    token = hub.app.state.cluster.peers[paired["id"]].token
    as_peer = {"Authorization": f"Bearer {token}"}

    assert peer.get("/v1/models", headers=as_peer).status_code == 200
    peer.post("/v1/cluster/sharing", json={"enabled": False})
    assert peer.get("/v1/models", headers=as_peer).status_code == 401


def test_wrong_pairing_codes_burn_the_code(tmp_path):
    service = cluster.ClusterService(_settings(tmp_path, "w"), manager=None)
    asyncio.run(service.set_sharing(True))
    code = service.new_pairing_code()["code"]
    wrong = "999999" if code != "999999" else "111111"
    for _ in range(cluster.PAIRING_MAX_ATTEMPTS):
        with pytest.raises(Exception, match="Wrong pairing code"):
            service.pair(wrong, "hub")
    with pytest.raises(Exception, match="No active pairing code"):
        service.pair(code, "hub")


def test_chat_is_forwarded_to_the_peer_that_has_the_model(nodes):
    hub, peer, _ = nodes
    paired = _pair(hub, peer)
    _load_on_peer(hub, paired["id"])

    models = {row["id"]: row for row in hub.get("/v1/models").json()["data"]}
    assert models[CHAT]["loaded"] is False
    assert models[CHAT]["peers"][0]["name"] == paired["name"]

    response = _chat(hub)
    assert response.status_code == 200, response.text
    assert response.headers[cluster.NODE_HEADER] == paired["name"]
    assert response.json()["choices"][0]["message"]["content"]
    assert hub.app.state.cluster.peers[paired["id"]].speeds["generation"] > 0

    local = _chat(hub, model="auto")
    assert local.headers[cluster.NODE_HEADER] == hub.app.state.cluster.name

    streamed = _chat(hub, stream=True)
    assert streamed.status_code == 200
    assert "data: [DONE]" in streamed.text
    learned = hub.app.state.cluster.peers[paired["id"]]
    assert learned.inflight == 0
    assert learned.ttft_s is not None


def test_anthropic_messages_are_forwarded_to_the_peer_that_has_the_model(nodes):
    hub, peer, _ = nodes
    paired = _pair(hub, peer)
    _load_on_peer(hub, paired["id"])

    response = hub.post(
        "/v1/messages",
        json={
            "model": CHAT,
            "messages": [{"role": "user", "content": "Say hello."}],
            "max_tokens": 16,
        },
    )

    assert response.status_code == 200, response.text
    assert response.headers[cluster.NODE_HEADER] == paired["name"]
    assert response.json()["type"] == "message"
    assert response.json()["content"][0]["type"] == "text"


def test_audio_transcription_multipart_is_forwarded_to_peer(nodes):
    hub, peer, _ = nodes
    model_id = "whisper-test"
    for client, loaded in ((hub, False), (peer, True)):
        manager = client.app.state.manager
        manager.catalog[model_id] = ModelConfig(
            id=model_id,
            name="Whisper test",
            description="",
            backend="openvino-whisper",
            model_path="",
            source_model="",
            weight_format="fp16",
            recommended_device="CPU",
            max_context_len=128,
            max_output_tokens=0,
        )
        if loaded:
            manager.engines[model_id] = MockWhisperEngine(model_id)
            manager.devices[model_id] = "MOCK"

    paired = _pair(hub, peer)
    audio = io.BytesIO()
    with wave.open(audio, "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(16000)
        target.writeframes(b"\x00\x00" * 16000)

    response = hub.post(
        "/v1/audio/transcriptions",
        data={"model": model_id},
        files={"file": ("speech.wav", audio.getvalue(), "audio/wav")},
    )

    assert response.status_code == 200, response.text
    assert response.headers[cluster.NODE_HEADER] == paired["name"]
    assert response.json()["text"] == "Mock transcription for 1.0 seconds of audio."


def test_image_generation_is_forwarded_to_peer(nodes):
    hub, peer, _ = nodes
    model_id = "image-test"
    for client, loaded in ((hub, False), (peer, True)):
        manager = client.app.state.manager
        manager.catalog[model_id] = ModelConfig(
            id=model_id,
            name="Image test",
            description="",
            backend="openvino-image-generation",
            model_path="",
            source_model="",
            weight_format="fp16",
            recommended_device="CPU",
            max_context_len=512,
            max_output_tokens=0,
        )
        if loaded:
            manager.engines[model_id] = MockImageGenerationEngine(model_id)
            manager.devices[model_id] = "MOCK"

    paired = _pair(hub, peer)
    response = hub.post(
        "/v1/images/generations",
        json={"model": model_id, "prompt": "A blue square"},
    )

    assert response.status_code == 200, response.text
    assert response.headers[cluster.NODE_HEADER] == paired["name"]
    assert response.json()["data"][0]["b64_json"]
    assert hub.app.state.cluster.peers[paired["id"]].speeds["image"] > 0


def test_unreachable_peer_falls_back_to_local_and_loop_guard_holds(nodes):
    hub, peer, bridge = nodes
    paired = _pair(hub, peer)
    _load_on_peer(hub, paired["id"])

    # A request already forwarded once is never forwarded again.
    looped = hub.post(
        "/v1/chat/completions",
        json={"model": CHAT, "messages": [{"role": "user", "content": "hi"}]},
        headers={cluster.FORWARDED_HEADER: "1"},
    )
    assert looped.status_code == 409
    assert looped.headers[cluster.NODE_HEADER] == hub.app.state.cluster.name

    bridge.down = True
    response = _chat(hub)
    assert response.status_code == 409  # served (and refused) locally, not a 502
    assert hub.app.state.cluster.peers[paired["id"]].reachable is False


def test_ambiguous_peer_failure_does_not_retry_locally(nodes):
    hub, peer, bridge = nodes
    paired = _pair(hub, peer)
    _load_on_peer(hub, paired["id"])
    bridge.failure = httpx.ReadTimeout("peer response interrupted")

    response = _chat(hub)

    assert response.status_code == 502
    assert "not retried" in response.json()["detail"]


def test_expected_finish_compares_local_speed_and_peer_speed(tmp_path):
    lock = asyncio.Lock()
    asyncio.run(lock.acquire())
    manager = SimpleNamespace(
        engines={CHAT: SimpleNamespace(device="CPU")},
        locks={CHAT: lock},
        catalog={CHAT: SimpleNamespace(backend="chat")},
        force_mock=True,
    )
    device_replicas._speeds(manager).setdefault(CHAT, {})["CPU"] = 20.0
    device_replicas._load(manager, CHAT, "CPU").started = time.monotonic() - 0.5
    service = cluster.ClusterService(_settings(tmp_path, "route"), manager)
    peer = cluster.Peer(
        id="slow",
        name="slow peer",
        url="http://peer.test:8000",
        token="peer-token",
        reachable=True,
        models=[{"id": CHAT, "loaded": True}],
        rtt_s=0.01,
        speeds={"generation": 3.0},
        speed_updated={"generation": time.time()},
    )
    service.peers[peer.id] = peer

    assert service.choose_peer(CHAT) is None
    assert service.last_routing[CHAT]["node"] == service.name


def test_peer_speed_has_conservative_cold_start_and_decays(tmp_path):
    service = cluster.ClusterService(_settings(tmp_path, "speed"), manager=None)
    peer = cluster.Peer(id="p", name="p", url="http://peer.test:8000")

    assert service._peer_speed(peer, "generation") == cluster._COLD_SPEED["generation"]
    peer.speeds["generation"] = 40.0
    peer.speed_updated["generation"] = time.time() - cluster._SPEED_HALF_LIFE_SECONDS
    assert service._peer_speed(peer, "generation") == pytest.approx(24.0, abs=0.2)


def test_remote_model_actions_are_allow_listed_and_local_only(nodes):
    hub, peer, _ = nodes
    paired = _pair(hub, peer)

    assert hub.post(f"/v1/cluster/peers/{paired['id']}/models/delete", json={}).status_code == 404
    remote = TestClient(hub.app, base_url="http://192.168.1.50")
    assert remote.get("/v1/cluster", headers=LOCAL_UI).status_code == 403


def test_mdns_discovery_finds_a_sharing_worker_on_loopback(tmp_path):
    async def scenario():
        worker = cluster.ClusterService(_settings(tmp_path, "w"), manager=None, discovery_port=0)
        worker.sharing = True
        port = await worker.start_responder("127.0.0.1")
        hub = cluster.ClusterService(_settings(tmp_path, "h"), manager=None, discovery_port=port)
        try:
            found = await hub.discover(timeout=0.3, targets=["127.0.0.1"])
            worker.sharing = False
            hidden = await hub.discover(timeout=0.3, targets=["127.0.0.1"])
            return worker.node_id, found, hidden
        finally:
            worker.stop_responder()

    worker_id, found, hidden = asyncio.run(scenario())
    assert [(row["id"], row["url"]) for row in found] == [(worker_id, "http://127.0.0.1:8000")]
    assert hidden == []


def test_mdns_parser_follows_compressed_names():
    # Other mDNS stacks compress names; "x" + pointer to offset 12 must decode in full.
    packet = b"\0" * 12 + cluster._dns_name(cluster.SERVICE_TYPE) + b"\x01x\xc0\x0c"
    name, end = cluster._read_dns_name(packet, 12 + len(cluster._dns_name(cluster.SERVICE_TYPE)))
    assert name == "x." + cluster.SERVICE_TYPE
    assert end == len(packet)
    with pytest.raises(ValueError):
        cluster._read_dns_name(b"\xc0\x00", 0)
