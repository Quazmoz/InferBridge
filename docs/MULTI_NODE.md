# Shared PCs (multi-node request sharing)

InferBridge can send requests to other InferBridge PCs on your network. A request goes to a PC that already has the requested model loaded. Each request still runs on one PC. InferBridge does not split one model across machines.

## Why requests are shared and models are not split

Splitting a model across machines does not make a single response faster:

- **Pipeline split.** Each machine holds some of the layers. Every token still passes through every layer in order, so the machines take turns instead of working at the same time. You gain memory capacity, not speed.
- **Tensor split.** Every layer is divided across machines, and they exchange data several times per token. Over Wi-Fi or Ethernet that adds milliseconds to every token. Thunderbolt 5 and USB4 networking add more bandwidth, but each exchange is a small message, so wait time matters more than bandwidth.
- **OpenVINO GenAI** has no support for running one model across several machines.

Sharing whole requests avoids these problems. Two PCs can serve two users, or one agent's parallel calls, at the same time. A small laptop can use a model that only a desktop has loaded. Within one PC, `HETERO`/`AUTO` and [device replicas](DEVICE_SUPPORT.md#device-replicas-use-cpu-gpu-and-npu-together) already combine CPU, GPU and NPU.

Phones and tablets are clients, not workers. They can use a hub's API over LAN access.

## How it works

```text
client ──▶ hub PC ──(same request, peer token)──▶ worker PC
              │                                      │
              └─ serves locally when it should ◀─────┘ streams the reply back
```

- **Hub.** The PC your apps talk to. It keeps a list of paired workers and checks each one's `/v1/models` every 5 seconds.
- **Worker.** Any PC with **Share this PC** turned on. A PC can be a hub and a worker at the same time.
- **Routing.** This applies to `/v1/chat/completions`, `/v1/responses`, `/v1/embeddings` and `/v1/rerank` (plus `/rerank` and `/v2/rerank`) when the request names a model. The hub forwards a request when:
  1. the model is not loaded on the hub but a reachable worker has it loaded; or
  2. the hub's copy and all of its replicas are busy, and a worker with the model has nothing in flight.

  Otherwise the hub serves the request itself.
- **Forwarding.** The hub sends the original request body to the same path on the worker. The worker applies its own chat template, tool-call parsing and streaming. Responses are streamed back unchanged. Forwarded replies carry `X-InferBridge-Node: <worker name>`.
- **Fallback.** Sometimes the worker can't serve the request: it can't be reached, rejects the token, or answers `404`, `409` or `503` (the model was unloaded or is loading). The hub then serves the request locally, so the client gets the same answer or error it would get without sharing. Once a worker has accepted a request it is never retried elsewhere, so a request never runs twice.
- **Loop guard.** Forwarded requests carry `X-InferBridge-Forwarded: 1`, and a worker never forwards them again.
- **Not forwarded:**
  - `model: "auto…"` requests.
  - Requests without `model`, which go to the hub's resident rerank or embedding model.
  - Guarded embedding requests (`inferbridge_engine_id`), because the engine ID belongs to one PC.

## Pairing and trust

1. **On the worker:**
   - Turn on [LAN access with an API key](LAN_ACCESS.md).
   - Open **Settings > Shared PCs**, select **Share this PC**, then select **Show pairing code**.
   - The 6-digit code works once and expires after 5 minutes. Five wrong attempts cancel it.
2. **On the hub:**
   - Open **Shared PCs** and select **Scan network**, or type the worker's address.
   - Enter the code and select **Pair**.
3. The worker issues a dedicated **peer token**. It stores only a SHA-256 hash of the token. The hub stores the token encrypted with Windows DPAPI, or in the Linux Secret Service keyring. If no keyring is available, the token is kept only in memory and the worker must be paired again after a restart. Tokens are never written in plaintext.

A peer token works on the worker like an API key, but only while **Share this PC** is on. Turning sharing off disables all issued tokens immediately. **Revoke** on the worker removes one token. Removing a worker on the hub deletes the hub's copy only.

Pairing, revoking, scanning and remote model actions are limited to the local UI: a loopback request that carries the `X-OV-LLM-UI` header. A remote caller cannot use the hub's saved peer credentials. `POST /v1/cluster/pair` is the only unauthenticated cluster route, and the one-time code acts as its credential.

**Encryption.** Traffic between PCs is plain HTTP, the same as LAN access today. Anyone on the same network segment can read prompts and tokens. Use sharing only on trusted private networks.

## Discovery

**Scan network** uses mDNS/DNS-SD (RFC 6762/6763). The hub sends one query for `_inferbridge._tcp.local` to `224.0.0.251:5353` on each private IPv4 interface. Workers with sharing on reply with a PTR record and SRV, TXT (`id`, `name`, `v=1`) and A records, so standard tools such as `dns-sd -B _inferbridge._tcp` or `avahi-browse _inferbridge._tcp` can see them too. The hub sends its query from an ephemeral port and asks for a unicast reply, so it never binds UDP 5353. Workers share UDP 5353 with the operating system's own mDNS service (`SO_REUSEADDR`). Windows asks for firewall permission on workers only.

The responder is a small standard-library implementation, so no new dependency is needed. It answers browse queries only; it does not probe or announce, and it relies on the node ID in each instance name to avoid name conflicts. mDNS stays on one network segment. If multicast is blocked (guest Wi-Fi, client isolation, VLANs), or a host firewall drops the unicast reply, type the worker's `http://address:port` instead.

## Managing worker models from the hub

The **Shared PCs** panel shows each worker's model list from its last status check, with **Load** and **Unload** buttons. Behind the panel, `POST /v1/cluster/peers/{id}/models/{register|convert|load|unload}` forwards the JSON body to the worker's own `/v1/models/{action}` route. The worker checks the request exactly as if it had been made locally.

## API

| Method | Route | Access | Purpose |
|---|---|---|---|
| `GET` | `/v1/cluster` | local UI | This node, sharing state, peers (no tokens) and issued tokens (no hashes). |
| `POST` | `/v1/cluster/sharing` | local UI | `{enabled}`. Turns sharing, discovery replies and issued tokens on or off. |
| `POST` | `/v1/cluster/pairing-code` | local UI | Creates a one-time 6-digit code (5-minute lifetime). |
| `POST` | `/v1/cluster/pair` | unauthenticated, LAN mode with an API key | `{code, name}`. Returns `{token, node}` once. |
| `DELETE` | `/v1/cluster/issued/{id}` | local UI | Revokes an issued peer token. |
| `POST` | `/v1/cluster/discover` | local UI | `{timeout}`. Returns `{nodes: [{id, name, url, paired}]}`. |
| `POST` | `/v1/cluster/peers` | local UI | `{url, code}` or `{url, token}`. Pairs with the worker, checks the connection, then saves it. |
| `DELETE` | `/v1/cluster/peers/{id}` | local UI | Removes a peer and its saved token. |
| `POST` | `/v1/cluster/peers/{id}/models/{action}` | local UI | Runs `register`, `convert`, `load` or `unload` on the worker. |

`GET /v1/models` on the hub adds `peers: [{id, name, device}]` to every model a reachable worker has loaded. Models loaded only on a worker are listed with `owned_by: "peer:<name>"` and `loaded: false`, because `loaded` describes this PC.

State is stored in `cluster.json` in the configuration directory (`Settings.cluster_file`).

## Limitations and next steps

- **Placement is not speed-aware.** Routing chooses the worker with the fewest requests in flight. A slow worker can take a request that a busy but faster local engine would finish sooner; [device replicas](DEVICE_SUPPORT.md#device-replicas-use-cpu-gpu-and-npu-together) already showed this problem. Next step: use each worker's measured tokens per second in the expected-finish model.
- **The native WinUI client has no Shared PCs panel yet.** Use the browser UI on the hub.
- **No TLS and no per-route token scopes.** A peer token can call any authenticated route on the worker.
- **Not yet tested on real hardware across two PCs**, including Windows Firewall prompts, sharing UDP 5353 with the Windows DNS Client or Avahi, and Wi-Fi multicast filtering. Automated tests run two in-process servers and exchange mDNS packets over loopback.
