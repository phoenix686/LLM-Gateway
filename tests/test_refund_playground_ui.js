'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

class Element {
  constructor() {
    this.children = [];
    this.listeners = {};
    this.value = '';
    this._text = '';
    this.checked = false;
    this.hidden = false;
  }
  set textContent(value) { this._text = value; this.children = []; }
  get textContent() { return this._text; }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...children) { this.children = children; this.value = ''; }
  removeChild(child) { this.children.splice(this.children.indexOf(child), 1); }
  get firstChild() { return this.children[0]; }
  get options() { return this.children; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
}

function setup() {
  const elements = new Map();
  const calls = [];
  let expired = false;
  let unavailable = false;
  let proposal = null;
  let resetUnavailable = false;
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement() { return new Element(); },
    createTextNode(text) { return { textContent: text }; },
  };
  const fetch = async (url, options) => {
    calls.push({ url, options });
    if (url === '/api/playground/chat' && expired) return { ok: false, status: 401, json: async () => ({}) };
    if (url === '/api/playground/chat' && unavailable) return { ok: false, status: 503, json: async () => ({}) };
    if (url === '/api/playground/reset' && resetUnavailable) return { ok: false, status: 503, json: async () => ({}) };
    if (url === '/api/playground/confirm') return { ok: false, status: 409, json: async () => ({}) };
    const data = url.endsWith('/session') ? { token: 'demo_synthetic' }
      : url.endsWith('/orders') ? { items: [{ id: '12345678-0000-0000-0000-000000000000',
        status: 'delivered', paid_paise: 12345, delivered_at: '2026-01-01T00:00:00Z' }] }
      : url.endsWith('/chat') ? { reply: 'Synthetic answer', proposal }
      : {};
    return { ok: true, json: async () => data };
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'refund_agent', 'static', 'app.js'), 'utf8');
  vm.runInNewContext(script, { document, fetch, AbortController, setTimeout, clearTimeout, Date });
  return { document, calls, expire() { expired = true; }, makeUnavailable() { unavailable = true; },
    failReset() { resetUnavailable = true; },
    createProposal() { proposal = { proposal_id: 'p1', amount_paise: 12345,
      order_id: 'synthetic-order', reason: 'damaged', expires_at: '2027-01-01T00:00:00Z' }; } };
}

test('reset clears the visible transcript and blocks chat if server reset fails', async () => {
  const { document, calls, failReset } = setup();
  const get = id => document.getElementById(id);
  const event = { preventDefault() {}, submitter: new Element() };
  await get('login-form').listeners.submit(event);
  get('message').value = 'First question';
  await get('chat-form').listeners.submit(event);
  await get('reset-conversation').listeners.click();
  assert.equal(get('reply').children.length, 0);
  assert.match(get('notice').textContent, /cleared/i);
  failReset();
  await get('reset-conversation').listeners.click();
  assert.equal(get('chat-submit').disabled, true);
  get('message').value = 'Blocked question';
  await get('chat-form').listeners.submit(event);
  assert.equal(calls.filter(call => call.url.endsWith('/chat')).length, 1);
  assert.match(get('notice').textContent, /sign out/i);
});

test('general questions need no order and proposals require explicit selections', async () => {
  const { document, calls } = setup();
  const get = id => document.getElementById(id);
  const event = { preventDefault() {}, submitter: new Element() };
  await get('login-form').listeners.submit(event);
  assert.equal(get('order').children[0].textContent, 'Select an order');
  assert.match(get('order').children[1].textContent, /12345678.*delivered.*123\.45/);
  assert.equal(get('order-selected').textContent, '');
  get('message').value = 'What is the policy?';
  await get('chat-form').listeners.submit(event);
  const body = JSON.parse(calls.find(call => call.url.endsWith('/chat')).options.body);
  assert.equal(body.order_id, null);
  assert.equal(body.reason, null);
  assert.equal(body.request_refund, false);
  assert.equal(get('reply').children.length, 2);
  get('message').value = 'Another question';
  await get('chat-form').listeners.submit(event);
  assert.equal(get('reply').children.length, 4);
  get('request-refund').checked = true;
  get('message').value = 'Refund please';
  await get('chat-form').listeners.submit(event);
  assert.match(get('notice').textContent, /Select an order and reason/);
  assert.equal(calls.filter(call => call.url.endsWith('/chat')).length, 2);
  get('order').value = '12345678-0000-0000-0000-000000000000';
  get('order').listeners.change();
  assert.equal(get('order-selected').textContent, get('order').children[1].textContent);
  get('reason').value = 'damaged';
  await get('chat-form').listeners.submit(event);
  const proposalRequest = JSON.parse(calls.filter(call => call.url.endsWith('/chat'))[2].options.body);
  assert.equal(proposalRequest.order_id, get('order').value);
  assert.equal(proposalRequest.reason, 'damaged');
  assert.equal(proposalRequest.request_refund, true);
  get('sign-out').listeners.click();
  assert.equal(get('reply').children.length, 0);
  assert.equal(get('order-selected').textContent, '');
});

test('expired sessions clear local state and show a useful message', async () => {
  const { document, expire } = setup();
  const get = id => document.getElementById(id);
  const event = { preventDefault() {}, submitter: new Element() };
  await get('login-form').listeners.submit(event);
  expire();
  get('message').value = 'Hello';
  await get('chat-form').listeners.submit(event);
  assert.equal(get('login-panel').hidden, false);
  assert.match(get('notice').textContent, /session expired/i);
});

test('provider failures are visible without clearing the conversation', async () => {
  const { document, makeUnavailable } = setup();
  const get = id => document.getElementById(id);
  const event = { preventDefault() {}, submitter: new Element() };
  await get('login-form').listeners.submit(event);
  makeUnavailable();
  get('message').value = 'Hello';
  await get('chat-form').listeners.submit(event);
  assert.match(get('notice').textContent, /provider is unavailable/i);
  assert.equal(get('reply').children.length, 1);
});

test('an unavailable proposal remains visible with guidance', async () => {
  const { document, createProposal } = setup();
  const get = id => document.getElementById(id);
  const event = { preventDefault() {}, submitter: new Element() };
  await get('login-form').listeners.submit(event);
  createProposal();
  get('message').value = 'Refund';
  await get('chat-form').listeners.submit(event);
  await get('approve').listeners.click({});
  assert.match(get('notice').textContent, /may have expired/);
  assert.equal(get('proposal').hidden, false);
  get('reason').listeners.change();
  assert.equal(get('proposal').hidden, true);
});
