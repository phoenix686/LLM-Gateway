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
    this.textContent = '';
    this.hidden = false;
    this.style = {};
  }
  appendChild(child) {
    this.children.push(child);
    if (!this.value && child.value) this.value = child.value;
    return child;
  }
  replaceChildren(...children) { this.children = children; this.textContent = ''; this.value = ''; }
  setAttribute(name, value) { this[name] = value; }
  getAttribute(name) { return this[name]; }
  removeAttribute(name) { delete this[name]; }
  get options() { return this.children; }
  get selectedOptions() { return this.children.filter(option => option.selected); }
  focus() { this.focused = true; }
  querySelectorAll() { return []; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  createTHead() { return this.appendChild(new Element()); }
  createTBody() { return this.appendChild(new Element()); }
  insertRow() { return this.appendChild(new Element()); }
  insertCell() { return this.appendChild(new Element()); }
}

function navigation(document, hash = '') {
  const ids = ['overview', 'traces-section', 'prompts-section', 'evaluations-section', 'configuration'];
  const links = ids.map(id => {
    const link = new Element();
    link.href = '#' + id;
    return link;
  });
  document.getElementById('section-nav').querySelectorAll = () => links;
  const listeners = {};
  const window = {
    location: { hash },
    history: { pushState(_state, _title, url) { window.location.hash = url; } },
    addEventListener(name, handler) { listeners[name] = handler; },
  };
  return { ids, links, listeners, window };
}

test('non-JSON server responses show safe actionable errors', async () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  let response = { ok: false, status: 500, json: async () => { throw new SyntaxError('sensitive server body'); } };
  const fetch = async () => response;
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document, fetch, window: navigation(document).window, encodeURIComponent });
  vm.runInContext(script, context);

  await assert.rejects(context.request('/synthetic'), { message: 'Request failed (HTTP 500). Please try again.' });
  response = { ok: true, status: 200, json: async () => { throw new SyntaxError('sensitive server body'); } };
  await assert.rejects(context.request('/synthetic'), { message: 'Server returned an invalid response.' });
  response = { ok: false, status: 403, json: async () => ({ detail: 'Access denied' }) };
  await assert.rejects(context.request('/synthetic'), { message: 'Access denied' });
  response = { ok: false, status: 503, json: async () => { throw new TypeError('connection interrupted'); } };
  await assert.rejects(context.request('/synthetic'), { message: 'connection interrupted' });
});

test('dashboard renders API data as text and revokes its in-memory session', async () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const nav = navigation(document);
  const calls = [];
  const fetch = async (url, options) => {
    calls.push({ url, options });
    let data = {};
    if (url === '/api/auth/login') data = { access_token: 'tc_synthetic' };
    else if (url === '/api/auth/me') data = { role: 'viewer' };
    else if (url.startsWith('/api/admin/teams?')) data = { items: [{ id: 'team-one', name: '<img>' }] };
    else if (url.startsWith('/api/admin/metrics?')) data = { requests: 2, spend_inr: '1.25', error_rate: 0, p95_ms: null };
    else if (url.startsWith('/api/admin/metrics/breakdown?')) data = {
      series: [{ start: '2026-01-01T00:00:00Z', requests: 2, errors: 0, error_rate: 0 }],
      models: [{ requested_model: 'synthetic', requests: 2, errors: 0, p95_ms: 10 }],
      spend_by_actual_model: [{ actual_model: 'synthetic', spend_inr: '1.25' }],
    };
    else if (url === '/api/admin/health/providers') data = { items: [], redis_available: true };
    else if (url === '/api/admin/teams/team-one') data = { id: 'team-one', rpm: 20 };
    else if (url.startsWith('/api/admin/models?')) data = { items: [{ id: '<script>', provider: 'synthetic', enabled: true }] };
    else if (url.startsWith('/api/admin/teams/team-one/keys?') || url.startsWith('/api/admin/teams/team-one/policies?') ||
             url.startsWith('/api/admin/prompts?') || url.startsWith('/api/admin/eval/datasets?') || url.startsWith('/api/admin/eval/runs?') ||
             url.startsWith('/api/admin/traces?')) data = { items: [] };
    else if (url !== '/api/auth/logout') throw new Error('Unexpected request: ' + url);
    return { ok: true, json: async () => data };
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  vm.runInNewContext(script, { document, fetch, Date, Promise, encodeURIComponent, window: nav.window });
  document.getElementById('login').value = 'synthetic';
  document.getElementById('password').value = 'private';
  await document.getElementById('login-form').listeners.submit({ preventDefault() {}, submitter: new Element() });

  assert.equal(document.getElementById('dashboard').hidden, false);
  assert.equal(document.getElementById('limits-form').hidden, true);
  document.getElementById('limit-rpm').value = '10';
  await document.getElementById('limits-form').listeners.submit({ preventDefault() {} });
  assert.equal(calls.some(call => call.options.method === 'PATCH'), false);
  assert.equal(document.getElementById('password').value, '');
  const metrics = document.getElementById('metrics').children;
  assert.equal(metrics[0].children[1].textContent, '2');
  assert.equal(metrics[1].children[1].textContent, '₹1.25');
  assert.equal(metrics[2].children[1].textContent, '0%');
  assert.equal(metrics[3].children[1].textContent, '—');
  assert.equal(metrics[0].children[0].children[0].textContent, 'Requests');
  assert.equal(metrics[0].children[0].children.length, 1);
  const teamDetails = document.getElementById('team-details').children;
  assert.equal(teamDetails[0].children[1].textContent, '20');
  assert.equal(teamDetails[1].children[1].textContent, '—');
  assert.equal(document.getElementById('team-status').textContent, 'Status unavailable');
  assert.equal(document.getElementById('team').children[0].textContent, '<img> (team-one)');
  assert.equal(document.getElementById('team-selected').textContent, '<img> (team-one)');
  const modelCell = document.getElementById('models').children[0].children[1].children[0].children[0];
  assert.equal(document.getElementById('models').children[0].tabIndex, 0);
  assert.match(document.getElementById('models').children[0]['aria-label'], /scroll horizontally/);
  assert.equal(modelCell.textContent, '<script>');
  assert.equal(modelCell.children.length, 0);
  const enabledBadge = document.getElementById('models').children[0].children[1].children[0].children[2].children[0];
  assert.equal(enabledBadge.textContent, 'Enabled');
  assert.equal(enabledBadge.className, 'status-badge status-positive');
  assert.equal(document.getElementById('keys').children[0].children[0].textContent, 'No keys yet');
  assert.equal(document.getElementById('run-details').children[0].children[0].textContent, 'No run selected');
  assert.equal(document.getElementById('requests-chart').children.length, 5);
  assert.equal(document.getElementById('model-breakdown').children[0].children[1].children[0].children[0].textContent, 'synthetic');
  const chartPoint = document.getElementById('requests-chart').children[1].children.find(node => node.role === 'button');
  const chartTooltip = document.getElementById('requests-chart').children[4];
  assert.equal(chartTooltip.hidden, true);
  chartPoint.listeners.pointerenter();
  assert.equal(chartTooltip.hidden, false);
  assert.match(chartTooltip.textContent, /team-one.*2 requests.*0 errors.*0\.0% error rate/);
  chartPoint.listeners.pointerleave();
  assert.equal(chartTooltip.hidden, true);
  chartPoint.listeners.focus();
  assert.equal(chartTooltip.hidden, false);
  chartPoint.listeners.blur();
  assert.equal(chartTooltip.hidden, true);
  chartPoint.listeners.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(document.getElementById('trace-window').hidden, false);
  assert.ok(calls.some(call => call.url.includes('start=2026-01-01T00%3A00%3A00Z') && call.url.startsWith('/api/admin/traces?')));
  document.getElementById('trace-status').value = '503';
  document.getElementById('trace-provider').value = 'gemini';
  document.getElementById('model-breakdown').children[0].children[1].children[0].children[4].children[0].listeners.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(document.getElementById('traces-section').hidden, false);
  assert.equal(document.getElementById('overview').hidden, true);
  assert.equal(nav.window.location.hash, '#traces-section');
  assert.equal(nav.links[1].focused, true);
  assert.equal(document.getElementById('trace-model').value, 'synthetic');
  assert.equal(document.getElementById('trace-window').hidden, true);
  assert.ok(calls.some(call => call.url.includes('/api/admin/traces?team_id=team-one&start=') && call.url.includes('model=synthetic')));
  document.getElementById('trace-filters').listeners.submit({ preventDefault() {} });
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(calls.some(call => call.url.includes('/api/admin/traces?') && call.url.includes('status=503') && call.url.includes('provider=gemini')));
  document.getElementById('time-range').value = '168';
  await document.getElementById('time-range').listeners.change();
  const latestMetrics = calls.filter(call => call.url.startsWith('/api/admin/metrics?')).at(-1).url;
  const params = new URL(latestMetrics, 'http://control').searchParams;
  assert.equal(new Date(params.get('end')) - new Date(params.get('start')), 7 * 24 * 60 * 60 * 1000);
  assert.equal(document.getElementById('time-label').textContent, 'Last 7 days');
  assert.ok(calls.some(call => call.url.startsWith('/api/admin/traces?team_id=team-one&start=')));
  assert.ok(calls.filter(call => call.url.startsWith('/api/admin/'))
    .every(call => call.options.headers.Authorization === 'Bearer tc_synthetic'));
  document.getElementById('sign-out').listeners.click();
  assert.equal(document.getElementById('dashboard').hidden, true);
  assert.equal(document.getElementById('models').children.length, 0);
  assert.equal(calls.at(-1).url, '/api/auth/logout');
  assert.equal(calls.at(-1).options.headers.Authorization, 'Bearer tc_synthetic');
});

test('workspace navigation preserves state and supports legacy fragments and history', () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
  };
  const nav = navigation(document, '#catalog-section');
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  vm.runInNewContext(script, { document, window: nav.window });
  assert.equal(document.getElementById('configuration').hidden, false);
  assert.equal(nav.links[4]['aria-current'], 'page');
  document.getElementById('team').value = 'team-one';
  document.getElementById('time-range').value = '168';
  document.getElementById('trace-status').value = '503';
  document.getElementById('key-result').textContent = 'one-time secret';
  nav.links[1].listeners.click({ preventDefault() {} });
  assert.equal(nav.window.location.hash, '#traces-section');
  for (const [i, id] of nav.ids.entries()) assert.equal(document.getElementById(id).hidden, i !== 1);
  assert.equal(nav.links[1]['aria-current'], 'page');
  assert.equal(nav.links[4]['aria-current'], undefined);
  assert.equal(document.getElementById('team').value, 'team-one');
  assert.equal(document.getElementById('time-range').value, '168');
  assert.equal(document.getElementById('trace-status').value, '503');
  assert.equal(document.getElementById('key-result').textContent, 'one-time secret');
  nav.window.location.hash = '#teams-section';
  nav.listeners.popstate();
  assert.equal(document.getElementById('configuration').hidden, false);
  nav.window.location.hash = '#unrecognized';
  nav.listeners.hashchange();
  assert.equal(document.getElementById('overview').hidden, false);
  assert.equal(nav.links[0]['aria-current'], 'page');
});

test('empty later pages retain guidance to return to earlier records', () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement() { return new Element(); },
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document });
  vm.runInContext(script, context);
  const empty = context.table([], [], null, 'keys', 1);
  assert.equal(empty.children[0].textContent, 'No records on this page');
  assert.match(empty.children[1].textContent, /Previous/);
});

test('status badges distinguish known states without changing unknown values', () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document });
  vm.runInContext(script, context);
  assert.equal(context.statusBadge('active', false).textContent, 'Inactive');
  assert.equal(context.statusBadge('status', 'failed').className, 'status-badge status-attention');
  assert.equal(context.statusBadge('status', 'completed').className, 'status-badge status-positive');
  assert.equal(context.statusBadge('http_status', 503).textContent, '503');
  assert.equal(context.statusBadge('http_status', 302), null);
  assert.equal(context.statusBadge('status', '<script>'), null);
  context.showTeam({ enabled: true });
  assert.equal(document.getElementById('team-status').children[0].textContent, 'Status');
  assert.equal(document.getElementById('team-status').children[1].textContent, 'Enabled');
  assert.equal(document.getElementById('team-details').children.length, 3);
  context.showTeam({ enabled: false });
  assert.equal(document.getElementById('team-status').children[1].textContent, 'Disabled');
  context.showTeam({ active_policy_id: null, active_policy_version: 2,
    active_policy_strategy: 'fastest', active_policy_primary_model: 'test-model' });
  assert.equal(document.getElementById('active-policy-summary').textContent,
    'Active policy: version 2 · fastest · Primary model: test-model');
  context.showTeam({ active_policy_id: 'policy-one', active_policy_version: 1,
    active_policy_strategy: 'cheapest', active_policy_primary_model: 'test-model' });
  assert.equal(document.getElementById('active-policy-summary').textContent,
    'Active policy: version 1 · cheapest · Primary model: test-model');
  context.showTeam({});
  assert.equal(document.getElementById('team-status').textContent, 'Status unavailable');
});

test('trace details show recorded timings and attempts without HTML interpretation', () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document });
  vm.runInContext(script, context);
  context.showTrace({ http_status: 200, requested_model: '<model>', latency_ms: 20,
    spans: [{ stage: '<stage>', start_offset_ms: 5, duration_ms: 10 },
      { stage: 'missing', start_offset_ms: null, duration_ms: null }],
    attempts: [{ ordinal: 1, status: 'settled', actual_model: 'synthetic', charge_inr: '0.1' }] });
  const detail = document.getElementById('trace-details');
  assert.equal(detail.children[0].children[2].textContent, 'Model: <model>');
  assert.equal(detail.children[1].textContent, 'Stage timing: start offset + duration (ms).');
  assert.equal(detail.children[2].children[0].children[0].textContent, '<stage>');
  assert.equal(detail.children[2].children[0].children[2].textContent, '5 + 10 ms');
  assert.equal(detail.children[2].children[1].children[2].textContent, 'Timing unavailable');
  assert.equal(detail.children[3].children[1].children[1].children[0].children[2].textContent, 'synthetic');
  assert.equal(detail.children[4].children[0].textContent, 'View trace metadata');
});

test('management actions respect roles and require confirmation', async () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
  };
  let calls = 0;
  const window = { confirm: () => false };
  const fetch = async () => { calls++; throw new Error('Unexpected request'); };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document, window, fetch, encodeURIComponent });
  vm.runInContext(script, context);
  vm.runInContext("role = 'viewer'", context);
  assert.equal(context.managementAction('keys', { id: 'key' }), null);
  vm.runInContext("role = 'admin'; globalAdmin = false", context);
  assert.equal(context.managementAction('models', { id: 'model', enabled: true }), null);
  const action = context.managementAction('keys', { id: 'key', revoked_at: null });
  assert.equal(action.label, 'Revoke');
  await context.performManagement(action, new Element());
  assert.equal(calls, 0);
  vm.runInContext('globalAdmin = true', context);
  assert.equal(context.managementAction('models', { id: 'model', enabled: true }).label, 'Disable');
  assert.equal(context.managementAction('policies', { version: 1, active: true }), null);
});

test('key revocation reports success and failure beside the keys', async () => {
  const elements = new Map();
  const document = { getElementById(id) {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  } };
  let success = true;
  const fetch = async () => ({ ok: success, json: async () => success ? {} : { detail: 'Synthetic rejection' } });
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document, window: { confirm: () => true }, fetch, encodeURIComponent });
  vm.runInContext(script, context);
  vm.runInContext("token='test-token';role='admin';refresh=async()=>{}", context);
  document.getElementById('team').value = 'team-one';
  const action = context.managementAction('keys', { id: 'key', revoked_at: null });
  await context.performManagement(action, new Element());
  assert.match(document.getElementById('key-status').textContent, /Key revoked/);
  success = false;
  await context.performManagement(action, new Element());
  assert.match(document.getElementById('key-status').textContent, /Unable to save: Synthetic rejection/);
});

test('team and model lists move between pages without losing the selected team scope', async () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const calls = [];
  const teams = Array.from({ length: 51 }, (_, i) => ({ id: 'team-' + i, name: 'Team ' + i }));
  const models = Array.from({ length: 51 }, (_, i) => ({ id: 'model-' + i }));
  const fetch = async (url, options) => {
    calls.push(url);
    let data = {};
    if (url === '/api/auth/login') data = { access_token: 'tc_synthetic' };
    else if (url === '/api/auth/me') data = { role: 'admin' };
    else if (url.startsWith('/api/admin/teams?')) {
      const offset = Number(new URL(url, 'http://control').searchParams.get('offset'));
      data = { items: teams.slice(offset, offset + 51) };
    } else if (url.startsWith('/api/admin/models?')) {
      const offset = Number(new URL(url, 'http://control').searchParams.get('offset'));
      data = { items: models.slice(offset, offset + 51) };
    } else if (url.startsWith('/api/admin/metrics/breakdown?')) {
      const team = new URL(url, 'http://control').searchParams.get('team_id');
      data = {
        series: [{ start: '2026-01-01T00:00:00Z', requests: team === 'team-50' ? 50 : 1, errors: 0, error_rate: 0 }],
        models: [], spend_by_actual_model: [],
      };
    } else if (url === '/api/admin/health/providers') {
      data = { items: [], redis_available: true };
    } else if (url.startsWith('/api/admin/metrics?')) {
      const team = new URL(url, 'http://control').searchParams.get('team_id');
      data = { requests: team === 'team-50' ? 50 : 1 };
    } else if (/^\/api\/admin\/teams\/team-\d+$/.test(url)) {
      data = {};
    } else if (url.startsWith('/api/admin/')) data = { items: [] };
    else throw new Error('Unexpected request: ' + url);
    return { ok: true, json: async () => data };
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  vm.runInNewContext(script, { document, fetch, Date, Promise, encodeURIComponent });
  await document.getElementById('login-form').listeners.submit({ preventDefault() {}, submitter: new Element() });
  assert.equal(document.getElementById('team').children.length, 50);
  assert.equal(document.getElementById('metrics').children[0].children[1].textContent, '1');
  assert.match(document.getElementById('requests-chart').children[0].textContent, /^Scale: 0–1 requests/);
  assert.equal(document.getElementById('team-next').disabled, false);
  const modelControls = document.getElementById('models').children[1];
  assert.equal(modelControls.children[0].disabled, true);
  assert.equal(modelControls.children[2].disabled, false);
  await modelControls.children[2].listeners.click();
  assert.equal(document.getElementById('models').children[0].children[1].children[0].children[0].textContent, 'model-50');
  assert.equal(document.getElementById('models').children[1].children[2].disabled, true);
  await document.getElementById('models').children[1].children[0].listeners.click();
  assert.equal(document.getElementById('models').children[0].children[1].children[0].children[0].textContent, 'model-0');
  await document.getElementById('team-next').listeners.click();
  assert.equal(document.getElementById('team').value, 'team-50');
  assert.equal(document.getElementById('team-selected').textContent, 'Team 50 (team-50)');
  assert.equal(document.getElementById('metrics').children[0].children[1].textContent, '50');
  assert.match(document.getElementById('requests-chart').children[0].textContent, /^Scale: 0–50 requests/);
  assert.equal(document.getElementById('team-next').disabled, true);
  assert.ok(calls.some(url => url.startsWith('/api/admin/traces?team_id=team-50&')));
  assert.ok(calls.some(url => url.startsWith('/api/admin/metrics/breakdown?team_id=team-50&')));
  await document.getElementById('team-previous').listeners.click();
  assert.equal(document.getElementById('team').value, 'team-0');
  assert.equal(document.getElementById('team-selected').textContent, 'Team 0 (team-0)');
  document.getElementById('team').value = 'team-1';
  await document.getElementById('team').listeners.change();
  assert.equal(document.getElementById('team-selected').textContent, 'Team 1 (team-1)');
  document.getElementById('team').value = 'team-0';
  await document.getElementById('team').listeners.change();
  assert.equal(document.getElementById('metrics').children[0].children[1].textContent, '1');
  assert.match(document.getElementById('requests-chart').children[0].textContent, /^Scale: 0–1 requests/);
  assert.equal(document.getElementById('team-previous').disabled, true);
});

test('only explicit admin limit fields are sent to the selected team', async () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const calls = [];
  const fetch = async (url, options) => {
    calls.push({ url, options });
    let data = {};
    if (url === '/api/auth/login') data = { access_token: 'tc_synthetic' };
    else if (url === '/api/auth/me') data = { role: 'admin' };
    else if (url.startsWith('/api/admin/teams?')) data = { items: [{ id: 'team-one', name: 'Team' }] };
    else if (url === '/api/admin/teams/team-one/keys' && options.method === 'POST') data = { api_key: 'tm_synthetic_once' };
    else if (url.startsWith('/api/admin/metrics/breakdown?')) data = { series: [], models: [], spend_by_actual_model: [] };
    else if (url === '/api/admin/health/providers') data = { items: [], redis_available: true };
    else if (url.startsWith('/api/admin/metrics?') || url === '/api/admin/teams/team-one') data = {};
    else if (url.startsWith('/api/admin/')) data = { items: [] };
    else throw new Error('Unexpected request: ' + url);
    return { ok: true, json: async () => data };
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const copied = [];
  vm.runInNewContext(script, { document, fetch, Date, Promise, encodeURIComponent, window: { confirm: () => true },
    navigator: { clipboard: { writeText: async value => copied.push(value) } } });
  await document.getElementById('login-form').listeners.submit({ preventDefault() {}, submitter: new Element() });
  assert.equal(document.getElementById('limits-form').hidden, false);
  document.getElementById('limit-rpm').value = '0';
  document.getElementById('limit-budget').value = '12.123456789';
  await document.getElementById('limits-form').listeners.submit({ preventDefault() {} });
  const updates = calls.filter(call => call.options.method === 'PATCH');
  assert.equal(updates.length, 1);
  assert.equal(updates[0].url, '/api/admin/teams/team-one');
  assert.deepEqual(JSON.parse(updates[0].options.body), { rpm: 0, budget_inr: '12.123456789' });
  assert.equal(updates[0].options.headers.Authorization, 'Bearer tc_synthetic');
  assert.equal(document.getElementById('limits-status').textContent, 'Limits updated.');
  document.getElementById('limit-budget').value = '1.0000000001';
  await document.getElementById('limits-form').listeners.submit({ preventDefault() {} });
  assert.equal(calls.filter(call => call.options.method === 'PATCH').length, 1);
  assert.match(document.getElementById('limits-status').textContent, /valid budget/);
  document.getElementById('key-purpose').value = 'interactive';
  await document.getElementById('key-form').listeners.submit({ preventDefault() {} });
  assert.equal(document.getElementById('key-result').children[1].textContent, 'tm_synthetic_once');
  assert.match(document.getElementById('key-status').textContent, /Key created/);
  await document.getElementById('key-result').children[3].listeners.click();
  assert.deepEqual(copied, ['tm_synthetic_once']);
  document.getElementById('key-result').children[2].listeners.click();
  assert.equal(document.getElementById('key-result').children.length, 0);
  await document.getElementById('key-form').listeners.submit({ preventDefault() {} });
  await document.getElementById('refresh').listeners.click();
  assert.equal(document.getElementById('key-result').children.length, 0);
  await document.getElementById('key-form').listeners.submit({ preventDefault() {} });
  await document.getElementById('team').listeners.change();
  assert.equal(document.getElementById('key-result').children.length, 0);
  await document.getElementById('key-form').listeners.submit({ preventDefault() {} });
  document.getElementById('sign-out').listeners.click();
  assert.equal(document.getElementById('key-result').children.length, 0);
});

test('admin workflows use scoped APIs, require confirmation and validate JSON', async () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const calls = [];
  let confirmed = false;
  let fail = false;
  const window = { confirm: () => confirmed };
  const fetch = async (url, options) => {
    calls.push({ url, method: options.method, body: JSON.parse(options.body), headers: options.headers });
    return { ok: !fail, json: async () => fail ? { detail: 'Synthetic rejection' } : {} };
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document, window, fetch, encodeURIComponent });
  vm.runInContext(script, context);
  vm.runInContext("token='test-token'; role='admin'; globalAdmin=true; refresh=async()=>{}; loadTeams=async()=>{}", context);
  vm.runInContext('clearTeamDrafts()', context);
  const html = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'index.html'), 'utf8');
  const schemaDefault = html.match(/<textarea id="version-schema">([^<]+)<\/textarea>/)[1];
  assert.deepEqual(JSON.parse(document.getElementById('version-schema').value), JSON.parse(schemaDefault));
  const set = (id, value) => { document.getElementById(id).value = value; };
  const submit = id => document.getElementById(id).listeners.submit({ preventDefault() {}, submitter: new Element() });
  set('team', 'team-one');
  set('policy-strategy', 'fastest'); set('policy-primary', 'model-a');
  document.getElementById('policy-primary').disabled = false;
  document.getElementById('policy-models').disabled = false;
  for (const value of ['model-a', 'model-b']) {
    const option = new Element(); option.value = value; option.selected = true;
    document.getElementById('policy-models').appendChild(option);
  }
  set('policy-topics', 'topic-a'); set('policy-threshold', '0.950'); set('policy-ttl', '3600');
  document.getElementById('policy-fallback').checked = true;
  await submit('policy-create-form');
  assert.equal(calls.length, 0);
  confirmed = true;
  await submit('policy-create-form');
  assert.equal(calls[0].url, '/api/admin/teams/team-one/policies');
  assert.deepEqual(calls[0].body.allowed_models, ['model-a', 'model-b']);
  assert.deepEqual(calls[0].body.blocked_topics, ['topic-a']);
  assert.equal(calls[0].body.fallbacks_enabled, true);
  assert.equal(calls[0].headers.Authorization, 'Bearer test-token');
  assert.equal(document.getElementById('key-submit').disabled, false);

  vm.runInContext("role='viewer'", context);
  set('new-prompt-name', 'refund');
  await submit('prompt-create-form');
  assert.equal(calls.length, 1);
  vm.runInContext("role='admin'; globalAdmin=false", context);
  await submit('team-create-form');
  assert.equal(calls.length, 1);
  set('team-edit-name', 'renamed');
  set('team-edit-enabled', 'false');
  await submit('team-edit-form');
  assert.equal(calls[1].method, 'PATCH');
  assert.deepEqual(calls[1].body, { name: 'renamed', enabled: false });
  await submit('prompt-create-form');
  assert.equal(calls[2].url, '/api/admin/prompts');
  assert.deepEqual(calls[2].body, { team_id: 'team-one', name: 'refund' });
  vm.runInContext("selectedPrompt={id:'prompt-one',name:'refund'}; selectedVersion={id:'version-one',version:2}", context);
  document.getElementById('version-custom-schema').checked = true;
  set('version-content', 'synthetic content'); set('version-schema', '{bad');
  await submit('version-create-form');
  assert.equal(calls.length, 3);
  assert.match(document.getElementById('notice').textContent, /valid JSON/);
  set('version-schema', schemaDefault);
  await submit('version-create-form');
  assert.equal(calls[3].url, '/api/admin/prompts/prompt-one/versions');
  assert.deepEqual(calls[3].body.variables_schema, JSON.parse(schemaDefault));
  set('promotion-label', 'production');
  await submit('promotion-form');
  assert.deepEqual(calls[4].body, { version: 2, label: 'production' });
  set('dataset-name', 'synthetic');
  set('dataset-cases', '[{"category":"example","input":{"message":"hello"},"expected":{}}]');
  await submit('dataset-create-form');
  assert.equal(calls[5].url, '/api/admin/eval/datasets');
  assert.equal(calls[5].body.team_id, 'team-one');
  set('run-dataset', 'dataset-one'); set('run-prompt-a', 'version-one'); set('run-prompt-b', 'version-two');
  set('run-template-a', 'template-one'); set('run-template-b', 'template-two');
  set('run-model-a', 'model-a'); set('run-model-b', 'model-b');
  for (const id of ['run-dataset', 'run-template-a', 'run-template-b', 'run-prompt-a', 'run-prompt-b', 'run-model-a', 'run-model-b']) {
    document.getElementById(id).disabled = false;
  }
  await submit('run-create-form');
  assert.equal(calls[6].url, '/api/admin/eval/runs');
  assert.deepEqual(calls[6].body, { dataset_version_id: 'dataset-one',
    prompt_version_ids: ['version-one', 'version-two'], model_ids: ['model-a', 'model-b'] });
  vm.runInContext("selectedRun={id:'run-one'}", context);
  context.showRun({ id: 'run-one', status: 'COMPLETED', completed: 1, total: 1, failed: 0,
    experiments: [{ prompt_version_id: 'version-one', model_id: 'model-a', finished: 1, total: 1 }] });
  set('score-task', 'synthetic'); set('score-experiment', '0');
  await submit('score-approve-form');
  assert.equal(calls[7].url, '/api/admin/eval/runs/run-one/approve');
  assert.deepEqual(calls[7].body, { task: 'synthetic', prompt_version_id: 'version-one', model_id: 'model-a' });
  vm.runInContext("selectedRun={id:'other-run'}", context);
  set('score-experiment', '0');
  await submit('score-approve-form');
  assert.equal(calls.length, 8);
  assert.match(document.getElementById('notice').textContent, /Select an experiment/);
  vm.runInContext('globalAdmin=true', context);
  set('new-team-name', 'new team'); set('new-team-primary', 'model-a'); set('new-team-models', 'model-a');
  set('new-team-rpm', '60'); set('new-team-budget', '100'); set('new-team-tokens', '1000000');
  await submit('team-create-form');
  assert.equal(calls[8].url, '/api/admin/teams');
  assert.deepEqual(calls[8].body.allowed_models, ['model-a']);
  set('price-model', 'model-a'); set('price-ceiling', '1000'); set('price-input', '0.1');
  set('price-output', '0.5'); set('price-source', 'synthetic pricing'); set('price-effective', '2026-01-01T10:00');
  await submit('model-price-form');
  assert.equal(calls[9].url, '/api/admin/models/model-a');
  assert.equal(calls[9].method, 'PATCH');
  assert.equal(calls[9].body.price.input_usd_per_million, '0.1');
  assert.equal(calls[9].body.price.effective_at, new Date('2026-01-01T10:00').toISOString());
  fail = true;
  set('new-prompt-name', 'not-saved');
  await submit('prompt-create-form');
  assert.equal(document.getElementById('notice').textContent, 'Synthetic rejection');
  assert.equal(document.getElementById('action-status').textContent, '');
  assert.equal(document.getElementById('new-prompt-name').value, 'not-saved');
});

test('prompt versions infer variables and retain the selected prompt after saving', async () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const calls = [];
  const fetch = async (url, options) => {
    calls.push({ url, method: options.method, body: options.body && JSON.parse(options.body) });
    return { ok: true, json: async () => options.method === 'POST' ? { version: 1 } : { items: [] } };
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document, window: { confirm: () => true }, fetch, encodeURIComponent });
  vm.runInContext(script, context);
  vm.runInContext("token='test-token'; role='admin'; selectedPrompt={id:'p1',name:'refund'}; refresh=async()=>{generation++;selectedPrompt=null}", context);
  document.getElementById('team').value = 'team-one';
  const content = document.getElementById('version-content');
  content.value = 'Summarize {{topic}} for {{__proto__}} about {{ topic }}';
  content.listeners.input();
  assert.equal(document.getElementById('version-variables').textContent, 'Variables: topic, __proto__');
  const submit = () => document.getElementById('version-create-form').listeners.submit({ preventDefault() {}, submitter: new Element() });
  await submit();
  assert.deepEqual(calls[0].body.variables_schema, {
    type: 'object',
    properties: JSON.parse('{"topic":{"type":"string","maxLength":4096},"__proto__":{"type":"string","maxLength":4096}}'),
    required: ['topic', '__proto__'], additionalProperties: false,
  });
  assert.equal(calls[1].url, '/api/admin/prompts/p1/versions?limit=51&offset=0');
  assert.equal(document.getElementById('selected-prompt-label').textContent, 'refund (p1)');
  assert.equal(document.getElementById('version-create').hidden, false);
  assert.equal(document.getElementById('version-variables').textContent, 'No variables detected.');

  content.value = 'Malformed {{bad-name}}';
  content.listeners.input();
  assert.match(document.getElementById('version-variables').textContent, /Use variable names/);
  await submit();
  assert.equal(calls.length, 2);
  assert.match(document.getElementById('notice').textContent, /Use variable names/);
  content.value = Array.from({ length: 33 }, (_, i) => '{{v' + i + '}}').join(' ');
  await submit();
  assert.equal(calls.length, 2);
  assert.match(document.getElementById('notice').textContent, /at most 32/);

  document.getElementById('version-custom-schema').checked = true;
  document.getElementById('version-schema').value =
    '{"type":"object","properties":{"topic":{"type":"string","maxLength":256}},"required":["topic"],"additionalProperties":false}';
  content.value = 'Summarize {{topic}}';
  await submit();
  assert.equal(calls[2].body.variables_schema.properties.topic.maxLength, 256);

  vm.runInContext("refresh=async()=>{generation++;selectedPrompt={id:'p2',name:'other'}}", context);
  content.value = 'No variables';
  document.getElementById('version-custom-schema').checked = false;
  await submit();
  assert.equal(vm.runInContext('selectedPrompt.id', context), 'p2');
});

test('policy and evaluation selectors load scoped pages, versions and enabled models', async () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const calls = [];
  let rejectModels = false;
  const fetch = async url => {
    calls.push(url);
    let items;
    if (url.startsWith('/api/admin/models?')) {
      if (rejectModels) return { ok: false, json: async () => ({ detail: 'Model service unavailable' }) };
      items = url.includes('offset=0')
        ? Array.from({ length: 200 }, (_, i) => ({ id: 'm' + i, provider: 'test', enabled: i !== 0 }))
        : [{ id: 'last-model', provider: 'test', enabled: true }];
    } else if (url.startsWith('/api/admin/eval/datasets?')) items = [{ id: 'd1', name: 'refunds', version: 2 }];
    else if (url.startsWith('/api/admin/prompts?')) items = [{ id: 'p1', name: 'refund' }];
    else if (url.startsWith('/api/admin/prompts/p1/versions?')) items = [{ id: 'v1', version: 1 }, { id: 'v2', version: 2 }];
    else throw new Error('Unexpected request: ' + url);
    return { ok: true, json: async () => ({ items }) };
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document, fetch, encodeURIComponent });
  vm.runInContext(script, context);
  vm.runInContext("token='test-token';role='admin'", context);
  document.getElementById('team').value = 'team-one';
  document.getElementById('policy-models').multiple = true;
  await context.loadPolicyChoices();
  assert.ok(calls.some(url => url.includes('/api/admin/models?limit=200&offset=200')));
  assert.equal(document.getElementById('policy-models').children.length, 200);
  assert.ok(!document.getElementById('policy-models').children.some(option => option.value === 'm0'));
  assert.ok(document.getElementById('policy-models').children.some(option => option.value === 'last-model'));
  await context.loadEvaluationChoices();
  assert.equal(document.getElementById('run-dataset').children[1].textContent, 'refunds · version 2');
  assert.equal(document.getElementById('run-template-a').children[1].textContent, 'refund');
  assert.ok(calls.some(url => url.includes('team_id=team-one')));
  document.getElementById('run-template-a').value = 'p1';
  await context.loadVersionChoices('a');
  assert.equal(document.getElementById('run-prompt-a').children[2].textContent, 'Version 2');
  document.getElementById('run-prompt-a').value = 'v2';
  await context.loadEvaluationChoices();
  assert.equal(document.getElementById('run-template-a').value, 'p1');
  assert.equal(document.getElementById('run-prompt-a').value, 'v2');
  rejectModels = true;
  await context.loadPolicyChoices();
  assert.equal(document.getElementById('policy-primary').disabled, true);
  assert.match(document.getElementById('policy-options-status').textContent, /Model service unavailable/);
});

test('guided dataset cases support typed expected values and advanced JSON', () => {
  const elements = new Map();
  const document = {
    getElementById(id) { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const markup = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'index.html'), 'utf8');
  const styles = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'style.css'), 'utf8');
  assert.match(markup, /id="case-add" class="button-secondary"/);
  assert.match(markup, /id="case-remove" class="button-secondary"/);
  assert.match(styles, /\.case-actions\s*\{[^}]*flex-wrap:\s*wrap/);
  const context = vm.createContext({ document });
  vm.runInContext(script, context);
  const set = (id, value) => { document.getElementById(id).value = value; };
  set('case-category', 'refund');
  set('case-message', 'Synthetic case');
  set('case-variable-name', 'topic');
  set('case-variable-value', 'refund');
  set('case-expected-key', 'eligible');
  set('case-expected-type', 'boolean');
  set('case-expected-value', 'true');
  document.getElementById('case-add').listeners.click();
  assert.deepEqual(JSON.parse(document.getElementById('dataset-cases').value), [
    { category: 'refund', input: { message: 'Synthetic case', variables: { topic: 'refund' } }, expected: { eligible: true } },
  ]);
  assert.equal(document.getElementById('case-status').textContent, '1 case added.');
  assert.match(document.getElementById('case-list').children[0].textContent, /refund.*Synthetic case/);
  document.getElementById('case-remove').listeners.click();
  assert.equal(document.getElementById('case-status').textContent, 'No cases added.');
  assert.equal(document.getElementById('case-list').children.length, 0);
  set('dataset-cases', '{invalid');
  document.getElementById('dataset-cases').listeners.input();
  assert.match(document.getElementById('case-status').textContent, /valid JSON/);
});

test('refund navigation uses configured status and renders an unavailable message safely', async () => {
  const elements = new Map();
  const document = {
    getElementById(id) { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
    createElement() { return new Element(); },
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  let payload = { available: true, url: 'https://refund.example.test', message: 'Refund Agent is available.' };
  const fetch = async url => ({ ok: true, json: async () => { assert.equal(url, '/api/refund/status'); return payload; } });
  const context = vm.createContext({ document, fetch, encodeURIComponent });
  vm.runInContext(script, context);
  context.token = 'test-session';
  await context.loadRefundStatus();
  assert.equal(document.getElementById('refund-nav-link').href, 'https://refund.example.test/playground');
  assert.equal(document.getElementById('refund-nav-link').target, '_blank');
  assert.equal(document.getElementById('refund-nav-link').rel, 'noopener noreferrer');
  assert.equal(document.getElementById('refund-nav-status').textContent, '');
  assert.equal(document.getElementById('refund-nav-status').hidden, true);
  assert.equal(document.getElementById('refund-nav-link')['aria-describedby'], undefined);
  payload = { available: false, url: 'https://refund.example.test', message: 'Refund Agent is temporarily unavailable. Try again shortly.' };
  await context.loadRefundStatus();
  assert.equal(document.getElementById('refund-nav-link').href, 'https://refund.example.test/playground');
  assert.match(document.getElementById('refund-nav-status').textContent, /temporarily unavailable/);
  assert.equal(document.getElementById('refund-nav-status').hidden, false);
  assert.equal(document.getElementById('refund-nav-link')['aria-describedby'], 'refund-nav-status');
});

test('usage review loads only for the selected administrator team', async () => {
  const elements = new Map(), calls = [];
  const document = {
    getElementById(id) { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const fetch = async url => { calls.push(url); return { ok: true, json: async () => ({ items: [] }) }; };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document, fetch, encodeURIComponent });
  vm.runInContext(script, context);
  document.getElementById('team').value = 'team-one';
  document.getElementById('usage-review').open = true;
  vm.runInContext("token='test-token';role='viewer'", context);
  await context.loadUsageReview();
  assert.equal(calls.length, 0);
  vm.runInContext("role='admin'", context);
  await context.loadUsageReview();
  assert.equal(calls.length, 1);
  assert.match(calls[0], /^\/api\/admin\/teams\/team-one\/usage-review\?/);
});

test('usage review discards stale team responses and displays load errors', async () => {
  const elements = new Map(), pending = [];
  const document = {
    getElementById(id) { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const fetch = url => new Promise(resolve => pending.push({ url, resolve }));
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document, fetch, encodeURIComponent });
  vm.runInContext(script, context);
  vm.runInContext("token='test-token';role='admin'", context);
  document.getElementById('usage-review').open = true;
  document.getElementById('team').value = 'team-one';
  const first = context.loadUsageReview();
  document.getElementById('team').value = 'team-two';
  const second = context.loadUsageReview();
  pending[1].resolve({ ok: false, status: 503, json: async () => ({ detail: 'unavailable' }) });
  await second;
  assert.equal(document.getElementById('usage-review-data').textContent, 'Unable to load. Refresh to retry.');
  pending[0].resolve({ ok: true, json: async () => ({ items: [{ id: 'old-team-attempt' }] }) });
  await first;
  assert.equal(document.getElementById('usage-review-data').textContent, 'Unable to load. Refresh to retry.');
});

test('session details distinguish confirmed refunds, partial costs and missing traces', async () => {
  const elements = new Map(), calls = [];
  const document = {
    getElementById(id) { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const fetch = async url => {
    calls.push(url);
    const data = url.includes('/attempts?') ? { items: [] } : {
      requests: 2, recorded_traces: 1, requests_missing_traces: 1, attempts: 2, unsettled_attempts: 1,
      settled_cost_inr: '0.1', confirmed_refunds: 1, known_cost_per_refund_inr: '0.1',
    };
    return { ok: true, json: async () => data };
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document, fetch, encodeURIComponent });
  vm.runInContext(script, context);
  vm.runInContext("token='test-token';role='viewer'", context);
  document.getElementById('team').value = 'team-one';
  document.getElementById('trace-session').value = 'a'.repeat(64);
  await context.loadSession();
  const lines = document.getElementById('session-summary').children.map(item => item.textContent).join(' ');
  assert.match(lines, /known requests missing traces: 1/);
  assert.match(lines, /Confirmed synthetic refunds: 1/);
  assert.match(lines, /potentially incomplete/);
  assert.match(lines, /successful model response does not confirm a refund/);
  assert.equal(calls.length, 2);
});

test('session details do not render after the selected team changes', async () => {
  const elements = new Map(), pending = [];
  const document = {
    getElementById(id) { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const fetch = url => new Promise(resolve => pending.push({ url, resolve }));
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document, fetch, encodeURIComponent });
  vm.runInContext(script, context);
  vm.runInContext("token='test-token';role='viewer'", context);
  document.getElementById('team').value = 'team-one';
  document.getElementById('trace-session').value = 'a'.repeat(64);
  const load = context.loadSession();
  document.getElementById('team').value = 'team-two';
  document.getElementById('session-view').hidden = true;
  document.getElementById('session-summary').replaceChildren();
  pending[0].resolve({ ok: true, json: async () => ({ confirmed_refunds: 1 }) });
  await load;
  assert.equal(document.getElementById('session-summary').children.length, 0);
  assert.equal(document.getElementById('session-view').hidden, true);
  assert.equal(pending.length, 1);
});

test('trace health labels its drop counts as reported, not complete', () => {
  const elements = new Map();
  const document = {
    getElementById(id) { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document });
  vm.runInContext(script, context);
  context.showTraceHealth({ stream_length: 5, reported_drops: 2, dlq_length: 1, dlq_dropped_notices: 3, groups: [] });
  const children = document.getElementById('trace-health').children;
  assert.match(children[0].textContent, /may omit drops/);
  assert.match(children[1].textContent, /reported drops: 2/);
  assert.match(children[1].textContent, /dropped dead-letter notices: 3/);
});

test('trace health errors identify the unavailable feature', async () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const fetch = async () => ({ ok: false, json: async () => ({ detail: 'Trace queue unavailable' }) });
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document, fetch, window: navigation(document).window });
  vm.runInContext(script, context);
  vm.runInContext("role = 'admin'; globalAdmin = true", context);
  await context.refresh();
  assert.equal(document.getElementById('notice').textContent,
    'Unable to load trace pipeline health: Trace queue unavailable');
});

test('refresh retains selected details only for the same team', async () => {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const calls = [];
  const fetch = async url => {
    calls.push(url);
    let data = { items: [] };
    if (url.startsWith('/api/admin/metrics/breakdown?')) data = { series: [], models: [], spend_by_actual_model: [] };
    else if (url.startsWith('/api/admin/metrics?')) data = {};
    else if (url === '/api/admin/health/providers') data = { items: [], redis_available: true };
    else if (/\/api\/admin\/teams\/team-(one|two)$/.test(url)) data = { active_policy_id: null };
    else if (url === '/api/admin/prompts/p1/versions/2') data = { id: 'v2', version: 2 };
    else if (url === '/api/admin/eval/runs/r1') data = { status: 'COMPLETED', completed: 1, total: 1, failed: 0 };
    else if (url.startsWith('/api/admin/traces/t1?')) data = { request_id: 't1', spans: [], attempts: [] };
    return { ok: true, json: async () => data };
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document, fetch, encodeURIComponent, Date, Promise });
  vm.runInContext(script, context);
  document.getElementById('team').value = 'team-one';
  vm.runInContext("token='test-token'; role='admin'; loadedTeam='team-one'; selectedPrompt={id:'p1',name:'refund'}; selectedVersion={id:'v2',version:2}; selectedRun={id:'r1'}; selectedTrace={request_id:'t1'}", context);
  await context.refresh();
  assert.equal(vm.runInContext('selectedPrompt.id', context), 'p1');
  assert.equal(vm.runInContext('selectedVersion.id', context), 'v2');
  assert.equal(vm.runInContext('selectedRun.id', context), 'r1');
  assert.equal(vm.runInContext('selectedTrace.request_id', context), 't1');
  assert.equal(document.getElementById('selected-prompt-label').textContent, 'refund (p1)');
  document.getElementById('team').value = 'team-two';
  calls.length = 0;
  await context.refresh();
  assert.equal(vm.runInContext('selectedPrompt', context), null);
  assert.equal(vm.runInContext('selectedRun', context), null);
  assert.equal(vm.runInContext('selectedTrace', context), null);
  assert.ok(!calls.some(url => url.includes('/prompts/p1/') || url.includes('/runs/r1') || url.includes('/traces/t1')));
});

test('evaluation summary distinguishes incomplete accuracy and partial cost', () => {
  const elements = new Map();
  const document = {
    getElementById(id) { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
    createElement() { return new Element(); },
    createElementNS() { return new Element(); },
  };
  const script = fs.readFileSync(path.join(__dirname, '..', 'apps', 'control', 'static', 'app.js'), 'utf8');
  const context = vm.createContext({ document });
  vm.runInContext(script, context);
  context.showRun({ status: 'PARTIAL', completed: 1, total: 2, failed: 1, experiments: [
    { prompt_version_id: 'v1', model_id: 'm1', finished: 1, total: 2, accuracy: null, p95_latency_ms: null, known_cost_inr: '0.1', unknown_usage: 1 },
  ] });
  const row = document.getElementById('run-details').children[2].children[1].children[0];
  assert.equal(row.children[2].textContent, '1 / 2');
  assert.equal(row.children[3].textContent, 'Unavailable / incomplete');
  assert.equal(row.children[5].textContent, '₹0.1 (partial)');
  context.showRun({ id: 'r1', status: 'RUNNING', completed: 1, total: 2, failed: 0,
    experiments: [{ prompt_version_id: 'v1', model_id: 'm1', finished: 1, total: 2,
      accuracy: null, p95_latency_ms: 10, known_cost_inr: '0.1', unknown_usage: 0 }] });
  const pending = document.getElementById('run-details').children[2].children[1].children[0];
  assert.equal(pending.children[4].textContent, '10.0 ms (partial)');
  assert.equal(pending.children[5].textContent, '₹0.1 (partial)');
  context.showRun({ id: 'r1', status: 'PENDING', completed: 0, total: 4, failed: 0,
    experiments: [], worker_status: 'not_seen' });
  assert.match(document.getElementById('run-details').children[1].textContent, /No recent worker signal/);
  context.showRun({ id: 'r1', status: 'RUNNING', completed: 0, total: 4, failed: 0,
    experiments: [], worker_status: 'recent' });
  assert.match(document.getElementById('run-details').children[1].textContent, /recently reported/);
});
