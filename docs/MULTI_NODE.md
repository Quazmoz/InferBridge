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
- **Routing.** A request naming a model compares local expected-finish time with every reachable worker that has the model loaded. Generation speed is learned from response usage and stream time-to-first-token; embedding, rerank, audio and image-generation throughput are estimated separately. Polling measures each worker's round-trip time. Unmeasured workers start conservatively (8 generated tokens/s, 0.25 embedding/rerank requests/s, 0.1 audio requests/s, 0.02 image-generation requests/s); measurements decay toward those estimates after inactivity. The hub routes to the quickest estimated finish, including busy local replicas and busy workers.
- **Forwarding.** The hub sends the request to the same path on the worker, rebuilding multipart form bodies when needed. The worker applies its own chat template, tool-call parsing and streaming. Responses are streamed back unchanged. Forwarded replies carry `X-InferBridge-Node: <worker name>`.
- **Fallback.** A connection failure before dispatch, rejected token, or pre-execution `404`, `409` or `503` falls back locally. If a connection fails after dispatch and acceptance is uncertain, the hub returns `502` instead of risking duplicate execution.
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
3. The worker issues a dedicated **peer token** and returns its HTTPS certificate and SHA-256 fingerprint. The hub verifies the certificate fingerprint and pins that certificate for subsequent peer traffic. It stores the peer token with Windows DPAPI or in the Linux Secret Service keyring. If no protected credential store is available, HTTPS is disabled and the UI labels the peer's HTTP connection as unencrypted.

A peer token works on the worker like an API key, but only while **Share this PC** is on. Turning sharing off disables all issued tokens immediately. **Revoke** on the worker removes one token. Removing a worker on the hub deletes the hub's copy only.

Pairing, revoking, scanning and remote model actions are limited to the local UI: a loopback request that carries the `X-OV-LLM-UI` header. A remote caller cannot use the hub's saved peer credentials. `POST /v1/cluster/pair` is the only unauthenticated cluster route, and the one-time code acts as its credential.

**Encryption.** New code-based pairings use HTTPS for peer traffic when the worker can start its TLS listener; the normal HTTP listener remains available for the worker's browser UI and older clients. HTTPS listens on the server port plus one. The private key is protected with the same DPAPI/Secret Service mechanism as peer credentials. If the certificate changes, the hub refuses the connection; remove and re-pair to trust the replacement. The one-time pairing exchange itself uses the address you entered. Peers configured with a token over HTTP remain unencrypted and are labelled in the panel.

## Discovery

**Scan network** uses mDNS/DNS-SD (RFC 6762/6763). The hub sends one query for `_inferbridge._tcp.local` to `224.0.0.251:5353` on each private IPv4 interface. Workers with sharing on reply with a PTR record and SRV, TXT (`id`, `name`, `v=1`) and A records, so standard tools such as `dns-sd -B _inferbridge._tcp` or `avahi-browse _inferbridge._tcp` can see them too. The hub sends its query from an ephemeral port and asks for a unicast reply, so it never binds UDP 5353. Workers share UDP 5353 with the operating system's own mDNS service (`SO_REUSEADDR`). Windows asks for firewall permission on workers only.

The responder is a small standard-library implementation, so no new discovery dependency is needed. Its TXT record may advertise HTTPS availability and port, but the hub never trusts a certificate fingerprint from mDNS; only the one-time pairing response establishes the pin. It answers browse queries only; it does not probe or announce, and it relies on the node ID in each instance name to avoid name conflicts. mDNS stays on one network segment. If multicast is blocked (guest Wi-Fi, client isolation, VLANs), or a host firewall drops the unicast reply, type the worker's `http://address:port` instead.

## Managing worker models from the hub

The **Shared PCs** panel shows each worker's model list from its last status check, learned throughput, round-trip time, encryption state and the latest routing choice, with **Load** and **Unload** buttons. Behind the panel, `POST /v1/cluster/peers/{id}/models/{register|convert|load|unload}` forwards the JSON body to the worker's own `/v1/models/{action}` route. The worker checks the request exactly as if it had been made locally.

## API

| Method | Route | Access | Purpose |
|---|---|---|---|
| `GET` | `/v1/cluster` | local UI | This node, sharing state, peers (no tokens) and issued tokens (no hashes). |
| `POST` | `/v1/cluster/sharing` | local UI | `{enabled}`. Turns sharing, discovery replies and issued tokens on or off. |
| `POST` | `/v1/cluster/pairing-code` | local UI | Creates a one-time 6-digit code (5-minute lifetime). |
| `POST` | `/v1/cluster/pair` | unauthenticated, LAN mode with an API key | `{code, name}`. Returns `{token, node, tls_certificate, tls_fingerprint, https_port}` once. |
| `DELETE` | `/v1/cluster/issued/{id}` | local UI | Revokes an issued peer token. |
| `POST` | `/v1/cluster/discover` | local UI | `{timeout}`. Returns `{nodes: [{id, name, url, paired}]}`. |
| `POST` | `/v1/cluster/peers` | local UI | `{url, code}` or `{url, token}`. Pairs with the worker, checks the connection, then saves it. |
| `DELETE` | `/v1/cluster/peers/{id}` | local UI | Removes a peer and its saved token. |
| `POST` | `/v1/cluster/peers/{id}/models/{action}` | local UI | Runs `register`, `convert`, `load` or `unload` on the worker. |

`GET /v1/models` on the hub adds `peers: [{id, name, device}]` to every model a reachable worker has loaded. Models loaded only on a worker are listed with `owned_by: "peer:<name>"` and `loaded: false`, because `loaded` describes this PC.

State is stored in `cluster.json` in the configuration directory (`Settings.cluster_file`).

## Limitations and next steps

- **The native WinUI client has no Shared PCs panel yet.** Use the browser UI on the hub.
- **Peer tokens have no per-route scopes.** A peer token can call any authenticated route on the worker.
- **Not yet tested on real hardware across two PCs**, including Windows Firewall prompts, sharing UDP 5353 with the Windows DNS Client or Avahi, and Wi-Fi multicast filtering. Automated tests run two in-process servers and exchange mDNS packets over loopback.
