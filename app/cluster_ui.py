"""Shared PCs panel: share this PC, pair other InferBridge PCs, and use their models."""

from __future__ import annotations

from app.ui_registry import UiExtension

CLUSTER_CSS = r"""
#cluster-entry{padding:12px;border:1px solid var(--border);border-radius:11px;background:color-mix(in srgb,var(--surface-2) 72%,transparent)}
#cluster-entry h4{margin:0 0 5px;color:var(--text-1);font-size:11px}
.cl-body{display:grid;gap:14px;padding:4px 2px 2px;max-height:70vh;overflow:auto}
.cl-row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.cl-note{margin:0;color:var(--text-3);font-size:10.5px;line-height:1.45}
.cl-code{font:700 20px/1.2 ui-monospace,monospace;letter-spacing:.2em;color:var(--text-1)}
.cl-input{min-height:34px;padding:6px 9px;border:1px solid var(--border);border-radius:8px;background:var(--surface-1);color:var(--text-1);font:inherit;font-size:11px}
.cl-input:focus-visible{outline:2px solid var(--primary);outline-offset:2px}
.cl-list{display:grid;gap:8px;margin:0;padding:0;list-style:none}
.cl-card{padding:10px;border:1px solid var(--border);border-radius:9px;background:var(--surface-2)}
.cl-card h5{margin:0 0 4px;font-size:11px;color:var(--text-1)}
.cl-dot{display:inline-block;width:8px;height:8px;margin-right:6px;border-radius:50%;background:var(--text-3)}
.cl-dot.ok{background:#22c55e}.cl-dot.bad{background:#ef4444}
.cl-models{display:grid;gap:4px;margin-top:6px;font-size:10.5px}
.cl-status{min-height:1.2em;color:var(--text-2);font-size:10.5px}
"""

CLUSTER_JS = r"""
(() => {
'use strict';
if (window.__ovllmClusterInstalled) return;
window.__ovllmClusterInstalled = true;

const anchor = document.getElementById('connection-hub-entry')
    || document.getElementById('settings-api-key')?.closest('.setting-group');
if (!anchor || document.getElementById('cluster-entry')) return;

function headers(json) {
    let key = '';
    try { key = String(localStorage.getItem('ovllm.apikey.v1') || '').trim(); } catch {}
    return {'X-OV-LLM-UI': '1', ...(key ? {Authorization: `Bearer ${key}`} : {}), ...(json ? {'Content-Type': 'application/json'} : {})};
}
async function api(path, method = 'GET', body) {
    const response = await fetch(path, {method, cache: 'no-store', headers: headers(body !== undefined), body: body === undefined ? undefined : JSON.stringify(body)});
    let data = null;
    try { data = await response.json(); } catch {}
    if (!response.ok) {
        const detail = typeof data?.detail === 'string' ? data.detail : `Request failed (HTTP ${response.status}).`;
        throw new Error(detail);
    }
    return data;
}
function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
        if (key === 'text') node.textContent = String(value ?? '');
        else if (key === 'onclick') node.addEventListener('click', value);
        else node.setAttribute(key, value);
    }
    node.append(...children);
    return node;
}
function button(label, onclick, extra = {}) { return el('button', {type: 'button', class: 'ch-btn', text: label, onclick, ...extra}); }

const entry = el('div', {class: 'setting-group', id: 'cluster-entry'},
    el('h4', {text: 'Shared PCs'}),
    el('p', {class: 'ch-entry-copy', text: 'Send requests to other InferBridge PCs on your network that already have the model loaded.'}),
    el('button', {type: 'button', class: 'ch-open-btn', id: 'cluster-open', text: 'Open Shared PCs'}));
anchor.insertAdjacentElement('afterend', entry);

const modal = el('div', {class: 'modal-overlay hidden', id: 'cluster-modal', 'aria-hidden': 'true'});
const card = el('div', {class: 'modal-card', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'cl-title'});
const statusLine = el('p', {class: 'cl-status', role: 'status', 'aria-live': 'polite'});
const shareSection = el('section', {class: 'ch-section', 'aria-labelledby': 'cl-share-h'});
const peersSection = el('section', {class: 'ch-section', 'aria-labelledby': 'cl-peers-h'});
const closeButton = el('button', {type: 'button', class: 'close-btn', 'aria-label': 'Close Shared PCs', text: '\u00d7'});
card.append(
    el('div', {class: 'modal-header'}, el('h3', {id: 'cl-title', text: 'Shared PCs'}), closeButton),
    el('div', {class: 'cl-body'}, statusLine, shareSection, peersSection));
modal.append(card);
document.body.append(modal);

let returnFocus = null;
function say(text) { statusLine.textContent = text || ''; }
async function act(work, done) {
    say('Working...');
    try { await work(); say(done); } catch (error) { say(error.message); }
    await render();
}

function renderShare(state) {
    const code = el('span', {class: 'cl-code', 'aria-live': 'polite'});
    const notes = [];
    if (!state.lan) notes.push('Turn on LAN access in Network settings so other PCs can reach this one.');
    if (!state.api_key_configured) notes.push('An API key is required before other PCs can pair.');
    if (state.discovery_error) notes.push(state.discovery_error);
    const issued = el('ul', {class: 'cl-list'});
    for (const row of state.issued) {
        issued.append(el('li', {class: 'cl-row'}, el('span', {text: `Paired with ${row.name}`}),
            button('Revoke', () => act(() => api(`/v1/cluster/issued/${encodeURIComponent(row.id)}`, 'DELETE'), 'Access revoked.'))));
    }
    shareSection.replaceChildren(
        el('h4', {id: 'cl-share-h', text: `Share this PC (${state.node.name})`}),
        el('div', {class: 'cl-row'},
            button(state.sharing ? 'Stop sharing' : 'Share this PC', () => act(() => api('/v1/cluster/sharing', 'POST', {enabled: !state.sharing}), state.sharing ? 'Sharing stopped.' : 'Sharing on.'), {'aria-pressed': String(state.sharing)}),
            ...(state.sharing ? [button('Show pairing code', async () => {
                try { const reply = await api('/v1/cluster/pairing-code', 'POST'); code.textContent = reply.code; say('Enter this code on the other PC within 5 minutes.'); }
                catch (error) { say(error.message); }
            }), code] : [])),
        ...notes.map(text => el('p', {class: 'cl-note', text})),
        issued);
}

function renderPeers(state, found) {
    const url = el('input', {class: 'cl-input', id: 'cl-url', placeholder: 'http://192.168.1.20:8000', 'aria-label': 'Peer address'});
    const pin = el('input', {class: 'cl-input', id: 'cl-code', inputmode: 'numeric', maxlength: '6', size: '7', placeholder: 'Code', 'aria-label': 'Pairing code'});
    const pair = (address) => act(() => api('/v1/cluster/peers', 'POST', {url: address || url.value, code: pin.value.trim()}), 'Paired.');
    const list = el('ul', {class: 'cl-list'});
    const routing = Object.entries(state.routing || {}).map(([model, choice]) =>
        `${model}: ${choice.node} (${Math.round(choice.expected_finish_s * 1000)} ms expected)`);
    const routeSummary = routing.length
        ? el('p', {class: 'cl-note', text: `Last routing choices - ${routing.join('; ')}`})
        : null;
    for (const peer of state.peers) {
        const models = el('div', {class: 'cl-models'});
        const speeds = Object.entries(peer.speeds || {}).map(([kind, speed]) =>
            `${kind}: ${Number(speed.per_second).toFixed(1)} ${speed.unit}/s`).join('; ');
        const connection = peer.encrypted ? 'HTTPS encrypted' : 'Unencrypted HTTP';
        for (const model of peer.models) {
            models.append(el('div', {class: 'cl-row'},
                el('span', {text: `${model.id} - ${model.loaded ? `loaded on ${model.device || '?'}` : (model.status || 'available')}`}),
                button(model.loaded ? 'Unload' : 'Load', () => act(
                    () => api(`/v1/cluster/peers/${encodeURIComponent(peer.id)}/models/${model.loaded ? 'unload' : 'load'}`, 'POST', {model: model.id}),
                    model.loaded ? 'Unload requested.' : 'Load requested.'))));
        }
        list.append(el('li', {class: 'cl-card'},
            el('h5', {}, el('span', {class: `cl-dot ${peer.reachable ? 'ok' : 'bad'}`, 'aria-hidden': 'true'}), `${peer.name} (${peer.reachable ? 'online' : 'offline'})`),
            el('p', {class: 'cl-note', text: peer.error ? `${peer.url} - ${connection} - ${peer.error}` : `${peer.url} - ${connection} - ${peer.inflight} request(s) in flight${peer.rtt_ms == null ? '' : ` - ${peer.rtt_ms} ms RTT`}${peer.ttft_ms == null ? '' : ` - ${peer.ttft_ms} ms TTFT`}${speeds ? ` - ${speeds}` : ''}`}),
            el('div', {class: 'cl-row'}, button('Remove', () => act(() => api(`/v1/cluster/peers/${encodeURIComponent(peer.id)}`, 'DELETE'), 'Removed.'))),
            models));
    }
    const nearby = el('ul', {class: 'cl-list'});
    for (const node of found.filter(n => !n.paired)) {
        nearby.append(el('li', {class: 'cl-row'}, el('span', {text: `${node.name} - ${node.url}`}),
            button('Use address', () => { url.value = node.url; pin.focus(); })));
    }
    peersSection.replaceChildren(
        el('h4', {id: 'cl-peers-h', text: 'Use other PCs'}),
        ...(routeSummary ? [routeSummary] : []),
        el('div', {class: 'cl-row'}, button('Scan network', () => act(async () => { lastFound = (await api('/v1/cluster/discover', 'POST', {})).nodes; }, 'Scan finished.'))),
        nearby,
        el('div', {class: 'cl-row'}, url, pin, button('Pair', () => pair(), {class: 'ch-btn primary'})),
        el('p', {class: 'cl-note', text: 'On the other PC: Shared PCs > Share this PC > Show pairing code.'}),
        list);
}

let lastFound = [];
async function render() {
    try {
        const state = await api('/v1/cluster');
        renderShare(state);
        renderPeers(state, lastFound);
    } catch (error) { say(error.message); }
}

function focusables() { return [...card.querySelectorAll('button,input')].filter(node => !node.disabled); }
function open(source) {
    returnFocus = source || document.activeElement;
    modal.classList.remove('hidden'); modal.setAttribute('aria-hidden', 'false');
    document.getElementById('app')?.setAttribute('inert', '');
    closeButton.focus();
    void render();
}
function close() {
    modal.classList.add('hidden'); modal.setAttribute('aria-hidden', 'true');
    document.getElementById('app')?.removeAttribute('inert');
    returnFocus?.focus?.();
}
document.getElementById('cluster-open').addEventListener('click', event => open(event.currentTarget));
closeButton.addEventListener('click', close);
modal.addEventListener('click', event => { if (event.target === modal) close(); });
modal.addEventListener('keydown', event => {
    if (event.key === 'Escape') { event.preventDefault(); close(); return; }
    if (event.key !== 'Tab') return;
    const items = focusables(); if (!items.length) return;
    const first = items[0]; const last = items.at(-1);
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
});
})();
"""

EXTENSION = UiExtension(
    extension_id="ovllm-cluster-extension",
    javascript=CLUSTER_JS,
    css=CLUSTER_CSS,
    description="Shared PCs: pair InferBridge PCs and share requests between them.",
)
