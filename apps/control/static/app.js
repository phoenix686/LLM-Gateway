'use strict';

let token = null;
let generation = 0;
let usageReviewLoad = 0;
let sessionLoad = 0;
let teamPage = 0;
let teamLoad = 0;
let traceListLoad = 0;
let role = null;
let globalAdmin = false;
let currentWindow = '';
let currentEnd = '';
let traceWindow = '';
let selectedPrompt = null;
let selectedVersion = null;
let selectedRun = null;
let scoreRun = null;
let scoreExperiments = [];
let selectedTrace = null;
let loadedTeam = null;
let updatingLimits = false;
let creatingKey = false;
let updatingManagement = false;
const selections = { prompt: 0, version: 0, run: 0, trace: 0 };
const choiceLoads = { policy: 0, run: 0, a: 0, b: 0 };
const pageSize = 50;
const el = id => document.getElementById(id);
const detailIds = ['metrics', 'metrics-raw', 'requests-chart', 'errors-chart', 'model-breakdown', 'model-spend', 'gateway-health', 'provider-health',
  'team-details', 'team-raw', 'keys', 'policies', 'models', 'prompts',
  'prompt-details', 'prompt-version-detail', 'datasets', 'runs', 'run-details', 'run-results', 'traces', 'trace-details'];

function setupSectionNavigation() {
  const links = Array.from(el('section-nav').querySelectorAll('a[href^="#"]'));
  if (!links.length) return { sync() {}, activate() {} };
  const ids = links.map(link => link.getAttribute('href').slice(1));
  const sections = ids.map(id => el(id));
  const aliases = { 'teams-section': 'configuration', 'keys-section': 'configuration', 'policies-section': 'configuration', 'catalog-section': 'configuration', 'mcp-tokens-section': 'configuration' };
  function show(id, focus) {
    const index = Math.max(0, ids.indexOf(aliases[id] || id));
    links.forEach((link, i) => {
      sections[i].hidden = i !== index;
      if (i === index) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    });
    if (focus) links[index].focus();
  }
  function sync() {
    show(window.location.hash.slice(1));
  }
  function activate(id, focus = false) {
    if (window.location.hash !== '#' + id) window.history.pushState(null, '', '#' + id);
    show(id, focus);
  }
  links.forEach((link, index) => link.addEventListener('click', event => {
    if ((event.button != null && event.button !== 0) || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    activate(ids[index]);
  }));
  window.addEventListener('popstate', sync);
  window.addEventListener('hashchange', sync);
  sync();
  return { sync, activate };
}

async function request(path, options = {}) {
  const headers = { 'Content-Type': 'application/json' };
  if (token) headers.Authorization = 'Bearer ' + token;
  const response = await fetch(path, { ...options, headers, cache: 'no-store' });
  let data;
  try {
    data = await response.json();
  } catch (error) {
    if (error.name !== 'SyntaxError') throw error;
    throw new Error(response.ok ? 'Server returned an invalid response.' :
      'Request failed (HTTP ' + response.status + '). Please try again.');
  }
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Request failed. Check the submitted fields.');
  return data;
}

async function loadRefundStatus() {
  const link = el('refund-nav-link');
  const status = el('refund-nav-status');
  if (!link || !status) return;
  link.removeAttribute('href');
  link.setAttribute('aria-disabled', 'true');
  link.setAttribute('aria-describedby', 'refund-nav-status');
  status.hidden = false;
  status.textContent = 'Checking Refund Agent…';
  try {
    const result = await request('/api/refund/status');
    if (result.url) {
      link.href = result.url + '/playground';
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.setAttribute('aria-disabled', 'false');
    }
    if (result.available) {
      status.textContent = '';
      status.hidden = true;
      link.removeAttribute('aria-describedby');
    } else {
      status.textContent = result.message || 'Refund Agent is temporarily unavailable. Try again shortly.';
    }
  } catch (_error) {
    status.textContent = 'Refund Agent status is unavailable. Try again shortly.';
  }
}

function message(error) {
  el('notice').textContent = error.message || 'Request failed';
}

function confirmAction(text) {
  const warning = el('key-result').children.length ? ' Any displayed key will be cleared when the page refreshes.' : '';
  return window.confirm(text + warning);
}

function showJson(id, value) {
  const pre = document.createElement('pre');
  pre.textContent = JSON.stringify(value, null, 2);
  el(id).replaceChildren(pre);
}

function showRun(value) {
  const container = el('run-details');
  const summary = document.createElement('p');
  summary.textContent = 'Status: ' + value.status + ' · Completed: ' + value.completed + ' / ' + value.total + ' · Failed: ' + value.failed;
  const worker = document.createElement('p');
  worker.className = 'data-caption';
  worker.textContent = value.worker_status === 'recent'
    ? 'A worker recently reported for this run; this does not guarantee progress.'
    : value.worker_status === 'not_seen'
      ? 'No recent worker signal for this run. A pending run requires a separately configured and explicitly started worker.'
      : 'Worker status is unavailable. A pending run requires a separately configured and explicitly started worker.';
  const selector = el('score-experiment');
  const previous = scoreRun === value.id ? selector.value : '';
  scoreRun = value.id;
  scoreExperiments = value.experiments || [];
  selector.replaceChildren();
  const placeholder = document.createElement('option');
  placeholder.value = '';
  placeholder.textContent = 'Select a prompt version and model';
  selector.appendChild(placeholder);
  scoreExperiments.forEach((item, index) => {
    const option = document.createElement('option');
    option.value = String(index);
    option.textContent = item.prompt_version_id + ' · ' + item.model_id;
    selector.appendChild(option);
  });
  selector.value = previous;
  const rows = (value.experiments || []).map(item => ({
    prompt: item.prompt_version_id,
    model: item.model_id,
    sample: item.finished + ' / ' + item.total,
    accuracy: item.accuracy == null ? 'Unavailable / incomplete' : (item.accuracy * 100).toFixed(1) + '%',
    latency: item.p95_latency_ms == null ? '—' : Number(item.p95_latency_ms).toFixed(1) + ' ms' + (item.finished < item.total ? ' (partial)' : ''),
    cost: item.known_cost_inr == null ? 'Unknown' : '₹' + String(item.known_cost_inr) + (item.unknown_usage || item.finished < item.total ? ' (partial)' : ''),
    unknown: item.unknown_usage,
  }));
  const note = document.createElement('p');
  note.className = 'data-caption';
  note.textContent = 'Known cost excludes unknown usage. Accuracy is unavailable until all cases finish.';
  const raw = document.createElement('details');
  raw.className = 'disclosure';
  const label = document.createElement('summary');
  label.textContent = 'View raw run';
  const pre = document.createElement('pre');
  pre.textContent = JSON.stringify(value, null, 2);
  raw.appendChild(label);
  raw.appendChild(pre);
  container.replaceChildren(summary, worker, table(rows, [['Prompt version', 'prompt'], ['Model', 'model'],
    ['Finished / cases', 'sample'], ['Accuracy', 'accuracy'], ['p95 latency', 'latency'], ['Known cost', 'cost'], ['Unknown usage', 'unknown']]), note, raw);
}

function statusBadge(key, value) {
  let label = value;
  let tone;
  if ((key === 'enabled' || key === 'active') && typeof value === 'boolean') {
    label = value ? (key === 'enabled' ? 'Enabled' : 'Active') : (key === 'enabled' ? 'Disabled' : 'Inactive');
    tone = value ? 'positive' : 'attention';
  } else if (key === 'status' && typeof value === 'string') {
    const status = value.toLowerCase();
    if (['completed', 'complete', 'success', 'succeeded', 'passed'].includes(status)) tone = 'positive';
    else if (['pending', 'queued', 'running', 'failed', 'error'].includes(status)) tone = 'attention';
  } else if (key === 'http_status' && Number.isInteger(value)) {
    if (value >= 200 && value < 300) tone = 'positive';
    else if (value >= 400 && value < 600) tone = 'attention';
  }
  if (!tone) return null;
  const badge = document.createElement('span');
  badge.className = 'status-badge status-' + tone;
  badge.textContent = String(label);
  return badge;
}

function showMetrics(value) {
  const numeric = (item, suffix = '') => item == null || !Number.isFinite(Number(item))
    ? '—' : new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 }).format(Number(item)) + suffix;
  const cards = [
    ['Requests', numeric(value.requests), 'Requests observed'],
    ['Settled spend', value.spend_inr == null ? '—' : '₹' + String(value.spend_inr), 'Ledger charges · INR'],
    ['Error rate', value.error_rate == null ? '—' : numeric(Number(value.error_rate) * 100, '%'), 'Of observed requests'],
    ['p95 latency', numeric(value.p95_ms, ' ms'), 'Observed request latency'],
  ];
  const nodes = cards.map(([label, amount, caption]) => {
    const card = document.createElement('article');
    card.className = 'metric-card';
    const top = document.createElement('div');
    top.className = 'metric-card-top';
    const title = document.createElement('span');
    title.className = 'metric-label';
    title.textContent = label;
    top.appendChild(title);
    const number = document.createElement('strong');
    number.className = 'metric-value';
    number.textContent = amount;
    const note = document.createElement('span');
    note.className = 'metric-caption';
    note.textContent = caption;
    card.appendChild(top);
    card.appendChild(number);
    card.appendChild(note);
    return card;
  });
  el('metrics').replaceChildren(...nodes);
  showJson('metrics-raw', value);
  const health = document.createElement('div');
  health.className = 'health-facts';
  for (const [label, amount] of [
    ['Eligible cache hit rate', value.cache_hit_rate_eligible == null ? '—' : numeric(value.cache_hit_rate_eligible * 100, '%')],
    ['Fallbacks', numeric(value.fallbacks)],
    ['p50 latency', numeric(value.p50_ms, ' ms')],
    ['Guardrail events', value.blocked_topics == null || value.privacy_unavailable == null ? '—' :
      numeric(value.blocked_topics + value.privacy_unavailable)],
  ]) {
    const fact = document.createElement('div');
    fact.className = 'health-fact';
    const title = document.createElement('span');
    title.textContent = label;
    const number = document.createElement('strong');
    number.textContent = amount;
    fact.appendChild(title);
    fact.appendChild(number);
    health.appendChild(fact);
  }
  el('gateway-health').replaceChildren(health);
}

function chart(containerId, series, key) {
  const container = el(containerId);
  if (!series.length || !series.some(item => item.requests > 0)) {
    container.replaceChildren(emptyState('No requests in this window', 'Activity will appear when traces are available.'));
    return;
  }
  const isRate = key === 'error_rate';
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 480 130');
  svg.setAttribute('preserveAspectRatio', 'none');
  svg.setAttribute('role', 'group');
  svg.setAttribute('aria-label', (isRate ? 'Error rate' : 'Requests') + ' by interval. Use arrow keys to select a point, then Enter to view traces.');
  for (const y of [5, 65, 125]) {
    const line = document.createElementNS('http://www.w3.org/2000/svg', 'line');
    for (const [name, value] of [['x1', 0], ['x2', 480], ['y1', y], ['y2', y]]) line.setAttribute(name, String(value));
    line.setAttribute('class', 'chart-gridline');
    svg.appendChild(line);
  }
  const maximum = isRate ? 1 : Math.max(1, ...series.map(item => item.requests));
  let points = [];
  function flush() {
    if (!points.length) return;
    if (points.length === 1) {
      const circle = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
      circle.setAttribute('cx', String(points[0][0]));
      circle.setAttribute('cy', String(points[0][1]));
      circle.setAttribute('r', '3');
      circle.setAttribute('class', isRate ? 'chart-point chart-point-error' : 'chart-point');
      svg.appendChild(circle);
    } else {
      const line = document.createElementNS('http://www.w3.org/2000/svg', 'polyline');
      line.setAttribute('points', points.map(point => point.join(',')).join(' '));
      line.setAttribute('class', isRate ? 'chart-line chart-line-error' : 'chart-line');
      svg.appendChild(line);
    }
    points = [];
  }
  const markers = [];
  series.forEach((item, index) => {
    const value = item[key];
    if (value == null || !Number.isFinite(value)) return flush();
    points.push([series.length === 1 ? 240 : index * 480 / (series.length - 1), 125 - value / maximum * 120]);
  });
  flush();
  const tooltip = document.createElement('div');
  tooltip.className = 'chart-tooltip';
  tooltip.hidden = true;
  tooltip.setAttribute('aria-hidden', 'true');
  series.forEach((item, index) => {
    const end = index + 1 < series.length ? series[index + 1].start : currentEnd;
    if (!end || item[key] == null || !Number.isFinite(item[key])) return;
    const x = series.length === 1 ? 240 : index * 480 / (series.length - 1);
    const previousX = index === 0 ? 0 : (index - 1) * 480 / (series.length - 1);
    const nextX = index === series.length - 1 ? 480 : (index + 1) * 480 / (series.length - 1);
    const left = index === 0 ? 0 : (previousX + x) / 2;
    const right = index === series.length - 1 ? 480 : (x + nextX) / 2;
    const point = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
    point.setAttribute('x', String(left));
    point.setAttribute('y', '0');
    point.setAttribute('width', String(right - left));
    point.setAttribute('height', '130');
    point.setAttribute('class', 'chart-hit-area');
    point.setAttribute('tabindex', markers.length ? '-1' : '0');
    point.setAttribute('role', 'button');
    const intervalLabel = new Date(item.start).toLocaleString() + ' to ' + new Date(end).toLocaleString();
    const rate = item.error_rate == null ? 'unavailable' : (item.error_rate * 100).toFixed(1) + '%';
    const description = intervalLabel + ' · ' + item.requests + ' requests · ' + item.errors +
      (item.errors === 1 ? ' error · ' : ' errors · ') + rate + ' error rate';
    point.setAttribute('aria-label', description + '. View traces.');
    const highlight = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
    highlight.setAttribute('cx', String(x));
    highlight.setAttribute('cy', String(125 - item[key] / maximum * 120));
    highlight.setAttribute('r', '4');
    highlight.setAttribute('class', isRate ? 'chart-highlight chart-highlight-error' : 'chart-highlight');
    const showTooltip = () => {
      const team = el('team');
      const selected = team.selectedOptions && team.selectedOptions[0];
      tooltip.textContent = (selected ? selected.textContent : team.value) + ' · ' + description;
      tooltip.style.left = 'clamp(0px, calc(' + (x / 480 * 100) + '% - 125px), max(0px, calc(100% - 250px)))';
      tooltip.hidden = false;
    };
    const hideTooltip = () => { tooltip.hidden = true; };
    point.addEventListener('pointerenter', showTooltip);
    point.addEventListener('pointerleave', hideTooltip);
    point.addEventListener('focus', showTooltip);
    point.addEventListener('blur', hideTooltip);
    const open = () => {
      traceWindow = '&start=' + encodeURIComponent(item.start) + '&end=' + encodeURIComponent(end);
      el('trace-window-label').textContent = 'Chart interval: ' + new Date(item.start).toLocaleString() + ' – ' + new Date(end).toLocaleString();
      el('trace-window').hidden = false;
      sectionNavigation.activate('traces-section', true);
      loadTraces();
    };
    point.addEventListener('click', open);
    point.addEventListener('keydown', event => {
      if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); open(); }
      if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
        event.preventDefault();
        const index = markers.indexOf(point);
        const next = markers[(index + (event.key === 'ArrowRight' ? 1 : markers.length - 1)) % markers.length];
        point.setAttribute('tabindex', '-1');
        next.setAttribute('tabindex', '0');
        next.focus();
      }
    });
    markers.push(point);
    svg.appendChild(point);
    svg.appendChild(highlight);
  });
  const scale = document.createElement('p');
  scale.className = 'chart-scale';
  scale.textContent = (isRate ? 'Scale: 0–100%' : 'Scale: 0–' + maximum + ' requests') + ' · Hover or focus an interval; select to view traces';
  const axis = document.createElement('div');
  axis.className = 'chart-axis';
  const first = document.createElement('span');
  first.textContent = new Date(series[0].start).toLocaleString();
  const last = document.createElement('span');
  last.textContent = new Date(series[series.length - 1].start).toLocaleString();
  axis.appendChild(first);
  axis.appendChild(last);
  const details = document.createElement('details');
  details.className = 'chart-details';
  const summary = document.createElement('summary');
  summary.textContent = 'View chart data';
  const rows = series.map(item => ({
    time: new Date(item.start).toLocaleString(),
    value: isRate ? (item.error_rate == null ? '—' : (item.error_rate * 100).toFixed(1) + '%') : item.requests,
  }));
  details.appendChild(summary);
  details.appendChild(table(rows, [['Interval starts', 'time'], [isRate ? 'Error rate' : 'Requests', 'value']]));
  container.replaceChildren(scale, svg, axis, details, tooltip);
}

function showBreakdown(value) {
  chart('requests-chart', value.series, 'requests');
  chart('errors-chart', value.series, 'error_rate');
  const models = value.models.map(item => ({
    model: item.requested_model == null ? 'Unknown' : item.requested_model,
    modelId: item.requested_model,
    requests: item.requests,
    errors: item.errors,
    latency: item.p95_ms == null ? '—' : new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 }).format(item.p95_ms) + ' ms',
  }));
  el('model-breakdown').replaceChildren(table(models,
    [['Requested model', 'model'], ['Requests', 'requests'], ['Errors', 'errors'], ['p95 latency', 'latency']], item => {
      el('trace-model').value = item.modelId;
      clearTraceWindow();
      sectionNavigation.activate('traces-section', true);
      loadTraces();
    }, 'model-breakdown', 0));
  const spend = value.spend_by_actual_model.map(item => ({
    model: item.actual_model == null ? 'Unknown' : item.actual_model,
    spend: '₹' + String(item.spend_inr),
  }));
  el('model-spend').replaceChildren(table(spend, [['Actual model', 'model'], ['Settled spend', 'spend']], null, 'model-spend', 0));
}

function showProviderHealth(value) {
  const container = el('provider-health');
  const note = document.createElement('p');
  note.className = 'data-caption';
  note.textContent = value.redis_available ? 'Gateway-wide breaker state · up to 200 models' :
    'Breaker state unavailable; connectivity to the health store failed.';
  container.replaceChildren(note, table(value.items,
    [['Model', 'id'], ['Provider', 'provider'], ['Breaker', 'breaker'], ['Enabled', 'enabled']], null, 'provider-health', 0));
}

function showTraceHealth(value) {
  const note = document.createElement('p');
  note.className = 'data-caption';
  note.textContent = 'Reported counts may omit drops not yet reported by gateway processes. A missing group does not identify why a worker is absent.';
  const counts = document.createElement('p');
  counts.textContent = 'Stream entries: ' + value.stream_length + ' · reported drops: ' + value.reported_drops +
    ' · dead-letter entries: ' + value.dlq_length + ' · dropped dead-letter notices: ' + value.dlq_dropped_notices;
  el('trace-health').replaceChildren(note, counts,
    table(value.groups, [['Consumer group', 'name'], ['Pending', 'pending'], ['Lag', 'lag']], null, 'trace-health', 0));
}

function showTeam(value) {
  const facts = [
    ['Requests / minute', value.rpm],
    ['Monthly budget', value.budget_inr == null ? null : '₹' + String(value.budget_inr)],
    ['Monthly tokens', value.token_budget],
  ];
  const items = facts.map(([label, amount]) => {
    const item = document.createElement('div');
    item.className = 'team-fact';
    const title = document.createElement('span');
    title.textContent = label;
    const number = document.createElement('strong');
    number.textContent = amount == null ? '—' : String(amount);
    item.appendChild(title);
    item.appendChild(number);
    return item;
  });
  el('team-details').replaceChildren(...items);
  const badge = statusBadge('enabled', value.enabled);
  const statusLabel = document.createElement('span');
  statusLabel.textContent = 'Status';
  if (badge) el('team-status').replaceChildren(statusLabel, badge);
  else el('team-status').textContent = 'Status unavailable';
  el('active-policy-summary').textContent = value.active_policy_version != null ?
    'Active policy: version ' + value.active_policy_version + ' · ' + value.active_policy_strategy +
      ' · Primary model: ' + value.active_policy_primary_model :
    value.active_policy_id === null ? 'No active policy for this team.' : 'Active policy details unavailable.';
  showJson('team-raw', value);
}

const emptyMessages = {
  keys: ['No keys yet', 'Keys for this team will appear here.'],
  policies: ['No policies yet', 'Policies for this team will appear here.'],
  models: ['No models available', 'Configured models will appear here.'],
  prompts: ['No prompts yet', 'Prompts for this team will appear here.'],
  'prompt-details': ['No versions yet', 'Versions for the selected prompt will appear here.'],
  runs: ['No evaluation runs yet', 'Runs for this team will appear here.'],
  'run-results': ['No results yet', 'Results for the selected run will appear here.'],
  traces: ['No traces in this window', 'Traces for the selected team and time window will appear here.'],
};

function emptyState(title, description) {
  const container = document.createElement('div');
  container.className = 'empty-state';
  const heading = document.createElement('strong');
  heading.textContent = title;
  const text = document.createElement('p');
  text.textContent = description;
  container.appendChild(heading);
  container.appendChild(text);
  return container;
}

function managementAction(id, item) {
  if (role !== 'admin') return null;
  if (id === 'keys' && !item.revoked_at) return {
    label: 'Revoke', prompt: 'Revoke key ' + item.id + ' for the selected team? Applications using it will lose access.',
    path: '/api/admin/keys/' + encodeURIComponent(item.id) + '/revoke', method: 'POST', feedback: 'key-status',
    success: 'Key revoked. Applications using it will no longer have access.',
  };
  if (id === 'policies' && !item.active) return {
    label: 'Activate', prompt: 'Activate policy version ' + item.version + ' for the selected team? Routing and blocked topics will change.',
    path: '/api/admin/teams/' + encodeURIComponent(el('team').value) + '/policies/' + encodeURIComponent(item.version) + '/activate',
    method: 'POST',
  };
  if (id === 'models' && globalAdmin && typeof item.enabled === 'boolean') return {
    label: item.enabled ? 'Disable' : 'Enable',
    prompt: (item.enabled ? 'Disable' : 'Enable') + ' model ' + item.id + ' for the gateway?',
    path: '/api/admin/models/' + encodeURIComponent(item.id), method: 'PATCH', body: { enabled: !item.enabled },
  };
  return null;
}

async function performManagement(action, button) {
  if (role !== 'admin' || creatingKey || updatingLimits || updatingManagement || !confirmAction(action.prompt)) return;
  const activeToken = token;
  const current = generation;
  const team = el('team').value;
  updatingManagement = true;
  button.disabled = true;
  if (action.feedback) el(action.feedback).textContent = 'Saving…';
  el('key-submit').disabled = true;
  el('limits-submit').disabled = true;
  try {
    await request(action.path, { method: action.method, ...(action.body ? { body: JSON.stringify(action.body) } : {}) });
    if (token === activeToken && generation === current) {
      await refresh();
      if (token === activeToken && el('team').value === team) {
        if (action.feedback) el(action.feedback).textContent = action.success;
        else el('action-status').textContent = 'Change saved.';
      }
    }
  } catch (error) {
    if (token === activeToken && generation === current) {
      if (action.feedback) el(action.feedback).textContent = 'Unable to save: ' + error.message;
      else message(error);
    }
  } finally {
    updatingManagement = false;
    button.disabled = false;
    el('key-submit').disabled = creatingKey || updatingLimits;
    el('limits-submit').disabled = updatingLimits;
  }
}

function table(items, columns, select, id, page) {
  if (!items.length) {
    const [title, description] = page > 0 ? ['No records on this page', 'Use Previous to return to earlier records.'] :
      (emptyMessages[id] || ['No records yet', 'Records will appear here when available.']);
    return emptyState(title, description);
  }
  const result = document.createElement('table');
  result.tabIndex = 0;
  result.setAttribute('aria-label', (id ? id.replace(/-/g, ' ') : 'Data') + ' table; scroll horizontally for more columns');
  const head = result.createTHead().insertRow();
  for (const [label] of columns) {
    const th = document.createElement('th');
    th.textContent = label;
    head.appendChild(th);
  }
  if (select) {
    const th = document.createElement('th');
    th.textContent = 'Details';
    head.appendChild(th);
  }
  const manageable = role === 'admin' && (id === 'keys' || id === 'policies' || (id === 'models' && globalAdmin));
  if (manageable) {
    const th = document.createElement('th');
    th.textContent = 'Actions';
    head.appendChild(th);
  }
  const body = result.createTBody();
  for (const item of items) {
    const row = body.insertRow();
    for (const [, key] of columns) {
      const value = item[key];
      const cell = row.insertCell();
      const badge = statusBadge(key, value);
      if (badge) cell.appendChild(badge);
      else cell.textContent = value == null ? '—' :
        Array.isArray(value) ? value.join(', ') : typeof value === 'object' ? JSON.stringify(value) : String(value);
    }
    if (select) {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = id === 'model-breakdown' ? 'View traces' : id === 'datasets' ? 'Use in evaluation' : 'View';
      if (id === 'model-breakdown' && item.modelId == null) button.disabled = true;
      button.addEventListener('click', () => select(item));
      row.insertCell().appendChild(button);
    }
    if (manageable) {
      const cell = row.insertCell();
      const action = managementAction(id, item);
      if (action) {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = action.label;
        button.addEventListener('click', () => performManagement(action, button));
        cell.appendChild(button);
      } else cell.textContent = '—';
    }
  }
  return result;
}

function pageUrl(path, page) {
  return path + (path.includes('?') ? '&' : '?') + 'limit=' + (pageSize + 1) + '&offset=' + page * pageSize;
}

async function choiceItems(path, valid) {
  const items = [];
  for (let offset = 0; offset < 10000; offset += 200) {
    const separator = path.includes('?') ? '&' : '?';
    const result = await request(path + separator + 'limit=200&offset=' + offset);
    if (!valid()) return null;
    if (!Array.isArray(result.items)) throw new Error('Invalid list response.');
    items.push(...result.items);
    if (result.items.length < 200) return items;
  }
  throw new Error('Too many choices to display. Use the API for this operation.');
}

function setChoices(id, items, placeholder, label) {
  const select = el(id);
  const selected = select.multiple ? Array.from(select.selectedOptions, option => option.value) : [select.value];
  const options = [];
  if (!select.multiple) {
    const blank = document.createElement('option');
    blank.value = '';
    blank.textContent = placeholder;
    options.push(blank);
  }
  for (const item of items) {
    const option = document.createElement('option');
    option.value = item.id;
    option.textContent = label(item);
    option.selected = selected.includes(String(item.id));
    options.push(option);
  }
  select.replaceChildren(...options);
  if (!select.multiple) select.value = items.some(item => String(item.id) === selected[0]) ? selected[0] : '';
  select.disabled = false;
}

function ensureChoice(id, value, label) {
  const select = el(id);
  if (!Array.from(select.options).some(option => option.value === value)) {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = label;
    select.appendChild(option);
  }
  select.value = value;
}

function clearChoices() {
  for (const key of Object.keys(choiceLoads)) choiceLoads[key]++;
  for (const id of ['policy-primary', 'policy-models', 'run-dataset', 'run-template-a', 'run-template-b',
    'run-prompt-a', 'run-prompt-b', 'run-model-a', 'run-model-b']) {
    el(id).replaceChildren();
    el(id).value = '';
    el(id).disabled = true;
  }
  for (const id of ['policy-options-status', 'run-options-status', 'run-version-a-status', 'run-version-b-status']) el(id).textContent = '';
}

async function loadPolicyChoices() {
  if (role !== 'admin' || !el('team').value) return;
  const current = generation, team = el('team').value, load = ++choiceLoads.policy;
  const valid = () => current === generation && team === el('team').value && load === choiceLoads.policy;
  const ids = ['policy-primary', 'policy-models'];
  ids.forEach(id => { el(id).disabled = true; });
  el('policy-options-status').textContent = 'Loading models…';
  try {
    const items = await choiceItems('/api/admin/models', valid);
    if (!valid()) return;
    const models = items.filter(item => item.enabled === true);
    setChoices('policy-primary', models, 'Select a model', item => item.id + ' · ' + item.provider);
    setChoices('policy-models', models, '', item => item.id + ' · ' + item.provider);
    el('policy-options-status').textContent = models.length ? '' : 'No enabled models are available.';
  } catch (error) {
    if (valid()) el('policy-options-status').textContent = 'Unable to load models: ' + error.message + ' Close and reopen to retry.';
  }
}

async function loadVersionChoices(slot) {
  const template = el('run-template-' + slot).value;
  const id = 'run-prompt-' + slot, status = 'run-version-' + slot + '-status';
  const current = generation, team = el('team').value, load = ++choiceLoads[slot];
  const valid = () => current === generation && team === el('team').value &&
    template === el('run-template-' + slot).value && load === choiceLoads[slot];
  el(id).disabled = true;
  if (!template) {
    setChoices(id, [], 'Select a prompt first', item => String(item.version));
    el(id).disabled = true;
    el(status).textContent = '';
    return;
  }
  el(status).textContent = 'Loading versions…';
  try {
    const versions = await choiceItems('/api/admin/prompts/' + encodeURIComponent(template) + '/versions', valid);
    if (!valid()) return;
    setChoices(id, versions, 'Select a version', item => 'Version ' + item.version);
    el(status).textContent = versions.length ? '' : 'This prompt has no versions.';
  } catch (error) {
    if (valid()) el(status).textContent = 'Unable to load versions: ' + error.message + ' Re-select the prompt to retry.';
  }
}

async function loadEvaluationChoices() {
  if (role !== 'admin' || !el('team').value) return;
  const current = generation, team = el('team').value, load = ++choiceLoads.run;
  const valid = () => current === generation && team === el('team').value && load === choiceLoads.run;
  const ids = ['run-dataset', 'run-template-a', 'run-template-b', 'run-prompt-a', 'run-prompt-b', 'run-model-a', 'run-model-b'];
  ids.forEach(id => { el(id).disabled = true; });
  el('run-options-status').textContent = 'Loading datasets, prompts and models…';
  try {
    const [datasets, prompts, models] = await Promise.all([
      choiceItems('/api/admin/eval/datasets?team_id=' + encodeURIComponent(team), valid),
      choiceItems('/api/admin/prompts?team_id=' + encodeURIComponent(team), valid),
      choiceItems('/api/admin/models', valid),
    ]);
    if (!valid()) return;
    setChoices('run-dataset', datasets, 'Select a dataset', item => item.name + ' · version ' + item.version);
    for (const slot of ['a', 'b']) {
      setChoices('run-template-' + slot, prompts, 'Select a prompt', item => item.name);
      setChoices('run-model-' + slot, models.filter(item => item.enabled === true), 'Select a model', item => item.id + ' · ' + item.provider);
    }
    el('run-options-status').textContent = 'Only enabled models are listed. Select a prompt to load its versions.';
    await Promise.all([loadVersionChoices('a'), loadVersionChoices('b')]);
  } catch (error) {
    if (valid()) el('run-options-status').textContent = 'Unable to load choices: ' + error.message + ' Close and reopen to retry.';
  }
}

async function pagedTable(id, path, columns, select, valid = () => true) {
  const current = generation;
  let page = 0;
  let load = 0;
  async function display(target) {
    const requestId = ++load;
    const container = el(id);
    container.textContent = 'Loading…';
    try {
      const { items } = await request(pageUrl(path, target));
      if (current !== generation || requestId !== load || !valid()) return;
      page = target;
      const controls = document.createElement('div');
      controls.className = 'pagination';
      const previous = document.createElement('button');
      previous.type = 'button';
      previous.textContent = 'Previous';
      previous.disabled = page === 0;
      previous.addEventListener('click', () => display(page - 1));
      const label = document.createElement('span');
      label.textContent = 'Page ' + (page + 1);
      const next = document.createElement('button');
      next.type = 'button';
      next.textContent = 'Next';
      next.disabled = items.length <= pageSize;
      next.addEventListener('click', () => display(page + 1));
      controls.appendChild(previous);
      controls.appendChild(label);
      controls.appendChild(next);
      const content = table(items.slice(0, pageSize), columns, select, id, page);
      if (!items.length && page === 0) container.replaceChildren(content);
      else container.replaceChildren(content, controls);
    } catch (error) {
      if (current === generation && requestId === load && valid()) {
        container.textContent = 'Unable to load. Refresh to retry.';
        message(error);
      }
    }
  }
  await display(0);
}

function showTrace(value) {
  const container = el('trace-details');
  const summary = document.createElement('div');
  summary.className = 'trace-summary';
  for (const [label, amount] of [
    ['Status', value.http_status], ['Outcome', value.outcome], ['Model', value.requested_model],
    ['Latency', value.latency_ms == null ? null : value.latency_ms + ' ms'],
  ]) {
    const item = document.createElement('span');
    item.textContent = label + ': ' + (amount == null ? '—' : String(amount));
    summary.appendChild(item);
  }
  if (value.session_ref) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'button-secondary';
    button.textContent = 'Inspect session';
    button.addEventListener('click', () => {
      el('trace-session').value = value.session_ref;
      loadSession();
    });
    summary.appendChild(button);
  }
  const stages = document.createElement('div');
  stages.className = 'trace-stages';
  const spans = value.spans || [];
  const timingNote = document.createElement('p');
  timingNote.className = 'data-caption';
  timingNote.textContent = 'Stage timing: start offset + duration (ms).';
  const validTiming = span => Number.isFinite(span.start_offset_ms) && span.start_offset_ms >= 0 &&
    Number.isFinite(span.duration_ms) && span.duration_ms >= 0;
  const duration = Math.max(1, ...spans.filter(validTiming).map(span => span.start_offset_ms + span.duration_ms));
  for (const span of spans) {
    const row = document.createElement('div');
    row.className = 'trace-stage';
    const label = document.createElement('span');
    label.textContent = String(span.stage);
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 100 12');
    svg.setAttribute('preserveAspectRatio', 'none');
    svg.setAttribute('aria-hidden', 'true');
    const timing = document.createElement('span');
    if (validTiming(span)) {
      const bar = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
      bar.setAttribute('x', String(span.start_offset_ms / duration * 100));
      bar.setAttribute('width', String(span.duration_ms / duration * 100));
      bar.setAttribute('height', '12');
      svg.appendChild(bar);
      timing.textContent = span.start_offset_ms + ' + ' + span.duration_ms + ' ms';
    } else timing.textContent = 'Timing unavailable';
    row.appendChild(label);
    row.appendChild(svg);
    row.appendChild(timing);
    stages.appendChild(row);
  }
  if (!spans.length) stages.appendChild(emptyState('No timing stages', 'No recorded stage timings are available for this trace.'));
  const attempts = document.createElement('div');
  attempts.className = 'trace-attempts';
  const title = document.createElement('h3');
  title.textContent = 'Attempts';
  attempts.appendChild(title);
  attempts.appendChild(table(value.attempts || [], [
    ['#', 'ordinal'], ['Status', 'status'], ['Actual model', 'actual_model'], ['Elapsed ms', 'attempt_elapsed_ms'],
    ['Input tokens', 'prompt_tokens'], ['Output tokens', 'completion_tokens'], ['Charge INR', 'charge_inr'],
  ]));
  const raw = document.createElement('details');
  raw.className = 'disclosure';
  const rawLabel = document.createElement('summary');
  rawLabel.textContent = 'View trace metadata';
  const pre = document.createElement('pre');
  pre.textContent = JSON.stringify(value, null, 2);
  raw.appendChild(rawLabel);
  raw.appendChild(pre);
  if (spans.length) container.replaceChildren(summary, timingNote, stages, attempts, raw);
  else container.replaceChildren(summary, stages, attempts, raw);
}

async function loadSession() {
  const team = el('team').value, reference = el('trace-session').value.trim(), current = generation;
  const load = ++sessionLoad;
  const valid = () => current === generation && load === sessionLoad && team === el('team').value &&
    reference === el('trace-session').value.trim();
  el('session-view').hidden = false;
  el('session-attempts').replaceChildren();
  if (!team || !/^[a-f0-9]{64}$/.test(reference)) {
    el('session-summary').textContent = 'Select a team and enter a valid session reference.';
    return;
  }
  el('session-summary').textContent = 'Loading session…';
  const base = '/api/admin/sessions/' + encodeURIComponent(reference);
  const query = '?team_id=' + encodeURIComponent(team);
  try {
    const value = await request(base + query);
    if (!valid()) return;
    const lines = [
      'Recorded requests: ' + value.requests + ' (may be incomplete if traces were dropped).',
      'Recorded traces: ' + value.recorded_traces + '; known requests missing traces: ' + value.requests_missing_traces + '.',
      'Recorded attempts: ' + value.attempts + '; attempts with incomplete accounting: ' + value.unsettled_attempts + '.',
      'Known ledger cost: ₹' + value.settled_cost_inr + ' (not necessarily total cost).',
      value.confirmed_refunds === null ? 'Refund outcome unavailable for this session.' :
        'Confirmed synthetic refunds: ' + value.confirmed_refunds + '.',
      value.known_cost_per_refund_inr === null ? 'Cost per confirmed refund is unavailable.' :
        'Known ledger cost per confirmed refund: ₹' + value.known_cost_per_refund_inr +
        ' (session average, potentially incomplete; not necessarily caused by each refund).',
      'A successful model response does not confirm a refund. Session summary covers all time; trace filters use the selected time range.',
    ];
    const nodes = lines.map(line => { const p = document.createElement('p'); p.textContent = line; return p; });
    el('session-summary').replaceChildren(...nodes);
    await pagedTable('session-attempts', base + '/attempts' + query,
      [['Request', 'request_id'], ['Attempt', 'ordinal'], ['Status', 'status'], ['Provider', 'provider'],
        ['Model', 'actual_model'], ['Charge INR', 'charge_inr'], ['Trace available', 'trace_available']],
      null, valid);
  } catch (error) {
    if (valid()) {
      el('session-summary').textContent = 'Unable to load session: ' + error.message;
      message(error);
    }
  }
}

function clearSessionView() {
  sessionLoad++;
  el('session-view').hidden = true;
  el('session-summary').replaceChildren();
  el('session-attempts').replaceChildren();
}

async function detail(id, path, kind, selection, render = value => showJson(id, value)) {
  const current = generation;
  el(id).textContent = 'Loading…';
  try {
    const value = await request(path);
    if (current === generation && selections[kind] === selection) render(value);
  } catch (error) {
    if (current === generation && selections[kind] === selection) {
      el(id).textContent = 'Unable to load details.';
      message(error);
    }
  }
}

function traceUrl(team) {
  const filters = [];
  for (const [id, key] of [['trace-status', 'status'], ['trace-provider', 'provider'],
    ['trace-cache', 'cache'], ['trace-model', 'model'], ['trace-session', 'session_ref']]) {
    const value = el(id).value.trim();
    if (value) filters.push('&' + key + '=' + encodeURIComponent(value));
  }
  return '/api/admin/traces?team_id=' + encodeURIComponent(team) + (traceWindow || currentWindow) + filters.join('');
}

function clearTraceWindow() {
  traceWindow = '';
  el('trace-window').hidden = true;
  el('trace-window-label').textContent = '';
}

function clearTeamDrafts() {
  for (const id of ['version-content', 'new-prompt-name', 'dataset-name', 'dataset-cases', 'run-dataset',
    'run-prompt-a', 'run-prompt-b', 'run-model-a', 'run-model-b', 'policy-primary', 'policy-models',
    'policy-topics', 'policy-task', 'policy-prompt', 'key-rpm', 'team-edit-name', 'team-edit-enabled',
    'score-task', 'score-experiment', 'case-category', 'case-message', 'case-variable-name',
    'case-variable-value', 'case-expected-key', 'case-expected-value', 'trace-session']) el(id).value = '';
  el('case-expected-type').value = 'string';
  updateCaseStatus();
  el('promotion-label').value = 'production';
  el('version-schema').value = '{"type":"object","properties":{},"required":[],"additionalProperties":false}';
  el('version-custom-schema').checked = false;
  updateVersionVariables();
  el('policy-strategy').value = 'cheapest';
  el('policy-fallback').checked = true;
  el('policy-cache').checked = false;
  el('policy-threshold').value = '0.950';
  el('policy-ttl').value = '3600';
  el('key-purpose').value = 'interactive';
  el('key-status').textContent = '';
  clearChoices();
  el('action-status').textContent = '';
}

function promptVariables(content) {
  const pattern = /\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}/g;
  const names = [...new Set(Array.from(content.matchAll(pattern), match => match[1]))];
  const remainder = content.replace(pattern, '');
  if (remainder.includes('{{') || remainder.includes('}}') || names.some(name => name.length > 64)) {
    throw new Error('Use variable names like {{topic}}: letters, numbers and underscores, starting with a letter or underscore, up to 64 characters.');
  }
  if (names.length > 32) throw new Error('A prompt can contain at most 32 different variables.');
  return names;
}

function updateVersionVariables() {
  try {
    const names = promptVariables(el('version-content').value);
    el('version-variables').textContent = names.length ? 'Variables: ' + names.join(', ') : 'No variables detected.';
  } catch (error) {
    el('version-variables').textContent = error.message;
  }
}

el('version-content').addEventListener('input', updateVersionVariables);

function loadTraces() {
  const team = el('team').value;
  if (!team) return Promise.resolve();
  selectedTrace = null;
  const selectedTeam = team;
  const list = ++traceListLoad;
  ++selections.trace;
  el('trace-details').replaceChildren(emptyState('No trace selected', 'Select a trace to see its details.'));
  return pagedTable('traces', traceUrl(team),
    [['Request', 'request_id'], ['Status', 'http_status'], ['Model', 'requested_model'], ['Latency ms', 'latency_ms'], ['Started', 'started_at']],
    selectTrace, () => el('team').value === selectedTeam && traceListLoad === list);
}

function selectTrace(item) {
  clearSessionView();
  selectedTrace = item;
  const selected = ++selections.trace;
  return detail('trace-details', '/api/admin/traces/' + encodeURIComponent(item.request_id) +
    '?team_id=' + encodeURIComponent(el('team').value), 'trace', selected, showTrace);
}

function selectVersion(item, version) {
  selectedVersion = version;
  const selected = ++selections.version;
  el('promotion-form').hidden = role !== 'admin';
  return detail('prompt-version-detail', '/api/admin/prompts/' + encodeURIComponent(item.id) + '/versions/' +
    encodeURIComponent(version.version), 'version', selected);
}

function selectPrompt(item, version = null) {
  const selected = ++selections.prompt;
  selectedPrompt = item;
  selectedVersion = null;
  ++selections.version;
  el('selected-prompt-label').textContent = item.name + ' (' + item.id + ')';
  el('version-create').hidden = role !== 'admin';
  el('promotion-form').hidden = true;
  el('prompt-version-detail').replaceChildren();
  const list = pagedTable('prompt-details', '/api/admin/prompts/' + encodeURIComponent(item.id) + '/versions',
    [['Version', 'version'], ['ID', 'id'], ['Created', 'created_at']], row => selectVersion(item, row),
    () => selections.prompt === selected);
  return version ? Promise.all([list, selectVersion(item, version)]) : list;
}

function selectRun(item) {
  const selected = ++selections.run;
  selectedRun = item;
  scoreRun = null;
  scoreExperiments = [];
  el('score-experiment').replaceChildren();
  el('score-approve').hidden = role !== 'admin';
  const base = '/api/admin/eval/runs/' + encodeURIComponent(item.id);
  return Promise.all([
    detail('run-details', base, 'run', selected, showRun),
    pagedTable('run-results', base + '/results',
      [['Case', 'case_id'], ['Model', 'model_id'], ['Status', 'status'], ['Score', 'score'], ['Cost INR', 'cost_inr'], ['Usage', 'usage_source']],
      null, () => selections.run === selected),
  ]);
}

function loadUsageReview() {
  const team = el('team').value;
  if (role !== 'admin' || !team || !el('usage-review').open) return Promise.resolve();
  const load = ++usageReviewLoad;
  return pagedTable('usage-review-data', '/api/admin/teams/' + encodeURIComponent(team) + '/usage-review',
    [['Attempt', 'id'], ['Request', 'request_id'], ['Status', 'status'], ['Model', 'actual_model'],
      ['Created', 'created_at'], ['Reserved tokens', 'reserved_tokens'], ['Reserved INR', 'reserved_inr'],
      ['Discrepancy needs review', 'needs_discrepancy_review'], ['Missing settlement', 'missing_settlement']],
    null, () => role === 'admin' && el('team').value === team && el('usage-review').open && load === usageReviewLoad);
}

async function refresh() {
  const current = ++generation;
  clearSessionView();
  const team = el('team').value;
  const mcpResult = el('mcp-spend-result');
  if (mcpResult) mcpResult.textContent = team ? 'Loading synthetic spend insight…' : 'Select the synthetic demo team to load this insight.';
  const previous = loadedTeam === team ? { prompt: selectedPrompt, version: selectedVersion, run: selectedRun, trace: selectedTrace } : {};
  loadedTeam = team;
  selectedPrompt = null;
  selectedVersion = null;
  selectedRun = null;
  selectedTrace = null;
  ++selections.prompt;
  ++selections.version;
  ++selections.run;
  el('selected-prompt-label').textContent = 'Select a prompt.';
  el('version-create').hidden = true;
  el('promotion-form').hidden = true;
  el('score-approve').hidden = true;
  el('refresh-status').textContent = 'Refreshing…';
  el('active-policy-summary').textContent = team ? 'Loading active policy…' : 'Select a team to see its active policy.';
  for (const id of ['limit-rpm', 'limit-budget', 'limit-tokens']) el(id).value = '';
  el('limits-status').textContent = '';
  el('limits-form').hidden = !team || role !== 'admin';
  el('key-form').hidden = !team || role !== 'admin';
  for (const id of ['team-edit', 'policy-create', 'prompt-create', 'dataset-create', 'run-create', 'usage-review']) el(id).hidden = !team || role !== 'admin';
  el('usage-review-data').replaceChildren();
  el('team-create').hidden = role !== 'admin' || !globalAdmin;
  el('mcp-tokens-nav').hidden = role !== 'admin' || !globalAdmin;
  el('mcp-tokens-section').hidden = role !== 'admin' || !globalAdmin;
  if (role === 'admin' && globalAdmin) loadMcpTokens();
  el('model-price').hidden = role !== 'admin' || !globalAdmin;
  el('trace-health-panel').hidden = role !== 'admin' || !globalAdmin;
  el('trace-health').replaceChildren();
  if (role === 'admin' && globalAdmin) el('trace-health').textContent = 'Loading…';
  el('access-label').textContent = role === 'admin' ? (globalAdmin ? 'Global administrator' : 'Team administrator') : 'Viewer · read-only';
  el('key-result').replaceChildren();
  el('key-result').className = '';
  el('limits-submit').disabled = updatingLimits || updatingManagement;
  el('key-submit').disabled = creatingKey || updatingLimits || updatingManagement;
  for (const id of detailIds) el(id).textContent = team ? 'Loading…' : 'No team selected.';
  el('team-status').textContent = team ? 'Loading status…' : '';
  if (team) {
    for (const [id, title, description] of [
      ['prompt-details', 'No prompt selected', 'Select a prompt to see its versions.'],
      ['run-details', 'No run selected', 'Select an evaluation run to see its details.'],
      ['run-results', 'No run selected', 'Select an evaluation run to see its results.'],
      ['trace-details', 'No trace selected', 'Select a trace to see its details.'],
    ]) el(id).replaceChildren(emptyState(title, description));
  }
  el('notice').textContent = '';
  if (!team) {
    el('refresh-status').textContent = 'Select a team to refresh.';
    if (role === 'admin' && globalAdmin) {
      try {
        const health = await request('/api/admin/health/traces');
        if (current === generation) showTraceHealth(health);
      } catch (error) {
        if (current === generation) {
          el('trace-health').textContent = 'Unable to load.';
          message(new Error('Unable to load trace pipeline health: ' + error.message));
        }
      }
    }
    return;
  }
  const query = 'team_id=' + encodeURIComponent(team);
  const end = new Date();
  currentEnd = end.toISOString();
  const hours = Number(el('time-range').value || 24);
  const start = new Date(end.getTime() - hours * 60 * 60 * 1000);
  const windowQuery = '&start=' + encodeURIComponent(start.toISOString()) + '&end=' + encodeURIComponent(end.toISOString());
  currentWindow = windowQuery;
  el('time-label').textContent = ({ 1: 'Last hour', 24: 'Last 24 hours', 168: 'Last 7 days', 720: 'Last 30 days' })[hours];
  const teamPath = '/api/admin/teams/' + encodeURIComponent(team);
  const tasks = [
    ['metrics', '/api/admin/metrics?' + query + windowQuery, showMetrics],
    ['team-details', teamPath, showTeam],
    ['provider-health', '/api/admin/health/providers', showProviderHealth],
  ];
  if (team === '3df488d4-f008-4830-af8b-ef2541a8ef2f') tasks.push(['mcp-spend-result', '/api/admin/mcp/spend-yesterday?team_id=' + encodeURIComponent(team), showMcpSpend]);
  else if (mcpResult) mcpResult.textContent = 'Choose the synthetic demo team to view this MCP result.';
  if (role === 'admin' && globalAdmin) tasks.push(['trace-health', '/api/admin/health/traces', showTraceHealth]);
  const lists = [
    ['keys', teamPath + '/keys', [['ID', 'id'], ['Purpose', 'purpose'], ['RPM', 'rpm_limit'], ['Revoked', 'revoked_at']]],
    ['policies', teamPath + '/policies', [['Version', 'version'], ['Active', 'active'], ['Strategy', 'strategy'], ['Primary', 'primary_model_id'], ['Allowed', 'allowed_models']]],
    ['models', '/api/admin/models', [['Model', 'id'], ['Provider', 'provider'], ['Enabled', 'enabled'], ['Context', 'context_window']]],
    ['prompts', '/api/admin/prompts?' + query, [['Name', 'name'], ['ID', 'id']], selectPrompt],
    ['datasets', '/api/admin/eval/datasets?' + query, [['Name', 'name'], ['Version', 'version'], ['ID', 'id']],
      role === 'admin' ? item => {
        ensureChoice('run-dataset', item.id, item.name + ' · version ' + item.version);
        el('run-create').open = true;
        el('run-dataset').focus();
      } : null],
    ['runs', '/api/admin/eval/runs?' + query, [['Run ID', 'id'], ['Status', 'status'], ['Created', 'created_at']], selectRun],
  ];
  const breakdown = (async () => {
    try {
      const value = await request('/api/admin/metrics/breakdown?' + query + windowQuery);
      if (current === generation) showBreakdown(value);
    } catch (error) {
      if (current === generation) {
        for (const id of ['requests-chart', 'errors-chart', 'model-breakdown', 'model-spend']) el(id).textContent = 'Unable to load analytics.';
        message(error);
      }
    }
  })();
  const traceList = loadTraces();
  const preserved = [];
  if (role === 'admin' && el('usage-review').open) preserved.push(loadUsageReview());
  if (previous.prompt) preserved.push(selectPrompt(previous.prompt, previous.version));
  if (previous.run) preserved.push(selectRun(previous.run));
  if (previous.trace) preserved.push(selectTrace(previous.trace));
  await Promise.all([traceList, breakdown, ...preserved, ...lists.map(args => pagedTable(...args)), ...tasks.map(async ([id, path, render]) => {
    try {
      const value = await request(path);
      if (current === generation) render(value);
    } catch (error) {
      if (current === generation) {
        el(id).textContent = 'Unable to load.';
        if (id === 'metrics') el('metrics-raw').textContent = 'Unable to load.';
        if (id === 'team-details') {
          el('team-status').textContent = 'Status unavailable';
          el('team-raw').textContent = 'Unable to load.';
          el('active-policy-summary').textContent = 'Unable to load active policy.';
        }
        message(id === 'trace-health' ? new Error('Unable to load trace pipeline health: ' + error.message) : error);
      }
    }
  })]);
  if (current === generation) {
    el('refresh-status').textContent = 'Last refresh attempted at ' + new Date().toLocaleTimeString() + ' · manual refresh';
    if (el('policy-create').open) loadPolicyChoices();
    if (el('run-create').open) loadEvaluationChoices();
  }
}

async function loadMcpTokens() {
  const box = el('mcp-token-list');
  if (!box || role !== 'admin' || !globalAdmin) return;
  box.textContent = 'Loading MCP tokens…';
  try {
    const result = await request('/api/admin/mcp/tokens');
    box.replaceChildren();
    const items = result.items || [];
    if (!items.length) { box.textContent = 'No MCP tokens have been created.'; return; }
    const table = document.createElement('table');
    const head = document.createElement('tr');
    for (const label of ['Label', 'Team', 'Expires', 'Status', 'Action']) {
      const th = document.createElement('th'); th.textContent = label; head.append(th);
    }
    table.append(head);
    for (const item of items) {
      const row = document.createElement('tr');
      for (const value of [item.label, item.team_name || 'Global', item.expires_at || 'No expiry', item.revoked_at ? 'Revoked' : 'Active']) {
        const cell = document.createElement('td'); cell.textContent = value; row.append(cell);
      }
      const action = document.createElement('td');
      if (!item.revoked_at) {
        const button = document.createElement('button'); button.type = 'button'; button.className = 'button-secondary';
        button.textContent = 'Revoke'; button.addEventListener('click', async () => {
          if (!window.confirm('Revoke this MCP token? Existing clients will stop working immediately.')) return;
          try { await request('/api/admin/mcp/tokens/' + encodeURIComponent(item.id) + '/revoke', {method:'POST'}); await loadMcpTokens(); }
          catch (error) { el('mcp-token-status').textContent = 'Could not revoke token: ' + error.message; }
        }); action.append(button);
      } else action.textContent = '—';
      row.append(action); table.append(row);
    }
    box.append(table);
  } catch (error) { box.textContent = 'Unable to load MCP tokens.'; }
}

el('mcp-token-create')?.addEventListener('click', async () => {
  if (role !== 'admin' || !globalAdmin) return;
  if (!window.confirm('Create a 45-day read-only MCP token for the synthetic demo team? The token is shown once.')) return;
  const status = el('mcp-token-status'); status.textContent = 'Creating token…';
  try {
    const result = await request('/api/admin/mcp/tokens', {method:'POST', body:JSON.stringify({
      team_id:'3df488d4-f008-4830-af8b-ef2541a8ef2f', label:'public synthetic demo', expires_in_days:45
    })});
    const secret = el('mcp-token-secret'); secret.replaceChildren();
    const note = document.createElement('p'); note.textContent = 'Copy this token now. It cannot be shown again.';
    const code = document.createElement('code'); code.textContent = result.token;
    secret.append(note, code); status.textContent = 'Scoped MCP token created.';
    await loadMcpTokens();
  } catch (error) { status.textContent = 'Could not create token: ' + error.message; }
});

function showMcpSpend(value) {
  const target = el('mcp-spend-result');
  if (!target) return;
  const amount = value.settled_spend_inr;
  target.textContent = 'Yesterday’s settled spend: ₹' + amount + '. ' +
    (value.unsettled_usage?.attempt_count ?? 0) + ' unsettled reservations are listed separately and are not included.';
}

el('mcp-spend-refresh')?.addEventListener('click', async () => {
  const target = el('mcp-spend-result');
  if (!target) return;
  target.textContent = 'Refreshing MCP spend insight…';
  try {
    const team = el('team').value;
    const value = await request('/api/admin/mcp/spend-yesterday?team_id=' + encodeURIComponent(team));
    showMcpSpend(value);
  } catch (error) {
    target.textContent = 'MCP spend insight is unavailable right now. Try Refresh again.';
  }
});

function updateSelectedTeamLabel() {
  const select = el('team');
  const selected = Array.from(select.options).find(option => option.value === select.value);
  el('team-selected').textContent = selected ? selected.textContent : '';
}

async function loadTeams(page) {
  const current = ++teamLoad;
  const activeToken = token;
  const previousDisabled = el('team-previous').disabled;
  const nextDisabled = el('team-next').disabled;
  el('team-previous').disabled = true;
  el('team-next').disabled = true;
  try {
    const { items } = await request(pageUrl('/api/admin/teams', page));
    if (current !== teamLoad || token !== activeToken) return;
    teamPage = page;
    const select = el('team');
    const previousTeam = select.value;
    select.replaceChildren();
    for (const team of items.slice(0, pageSize)) {
      const option = document.createElement('option');
      option.value = team.id;
      option.textContent = team.name + ' (' + team.id + ')';
      select.appendChild(option);
    }
    if (items.slice(0, pageSize).some(team => team.id === previousTeam)) select.value = previousTeam;
    updateSelectedTeamLabel();
    if (select.value !== previousTeam) { clearTraceWindow(); clearTeamDrafts(); }
    el('team-page').textContent = 'Page ' + (page + 1);
    el('team-previous').disabled = page === 0;
    el('team-next').disabled = items.length <= pageSize;
    await refresh();
  } catch (error) {
    if (current === teamLoad && token === activeToken) {
      el('team-previous').disabled = previousDisabled;
      el('team-next').disabled = nextDisabled;
      message(error);
      throw error;
    }
  }
}

function signOut() {
  const previous = token;
  token = null;
  role = null;
  globalAdmin = false;
  selectedPrompt = null;
  selectedVersion = null;
  selectedRun = null;
  selectedTrace = null;
  loadedTeam = null;
  clearTraceWindow();
  clearTeamDrafts();
  for (const id of ['new-team-name', 'new-team-primary', 'new-team-models', 'price-model', 'price-ceiling',
    'price-input', 'price-output', 'price-cache-read', 'price-cache-5m', 'price-cache-1h', 'price-source',
    'price-effective']) el(id).value = '';
  el('refresh-status').textContent = 'Not refreshed yet';
  const refundLink = el('refund-nav-link');
  if (refundLink) { refundLink.removeAttribute('href'); refundLink.setAttribute('aria-disabled', 'true'); }
  if (el('refund-nav-status')) el('refund-nav-status').textContent = 'Sign in to check availability.';
  generation++;
  teamLoad++;
  el('password').value = '';
  for (const id of ['limit-rpm', 'limit-budget', 'limit-tokens']) el(id).value = '';
  el('limits-status').textContent = '';
  el('limits-form').hidden = true;
  el('key-form').hidden = true;
  el('key-result').replaceChildren();
  el('usage-review-data').replaceChildren();
  el('usage-review').hidden = true;
  usageReviewLoad++;
  el('trace-health-panel').hidden = true;
  el('trace-health').replaceChildren();
  clearSessionView();
  el('key-result').className = '';
  for (const id of ['team', 'time-range', 'team-previous', 'team-next', 'refresh']) el(id).disabled = false;
  el('team').replaceChildren();
  updateSelectedTeamLabel();
  for (const id of detailIds) el(id).replaceChildren();
  el('team-status').replaceChildren();
  el('dashboard').hidden = true;
  el('login-panel').hidden = false;
  if (previous) {
    fetch('/api/auth/logout', { method: 'POST', headers: { Authorization: 'Bearer ' + previous }, cache: 'no-store' })
      .then(response => { if (!response.ok) throw new Error(); })
      .catch(() => { if (!token) el('notice').textContent = 'Signed out locally; server session expires automatically.'; });
  }
}

const sectionNavigation = setupSectionNavigation();
el('login-form').addEventListener('submit', async event => {
  event.preventDefault();
  el('notice').textContent = '';
  const button = event.submitter;
  button.disabled = true;
  try {
    const result = await request('/api/auth/login', { method: 'POST', body: JSON.stringify({
      login: el('login').value, password: el('password').value,
    }) });
    token = result.access_token;
    el('password').value = '';
    const actor = await request('/api/auth/me');
    role = actor.role;
    globalAdmin = actor.role === 'admin' && actor.team_id == null;
    el('login-panel').hidden = true;
    el('dashboard').hidden = false;
    await loadRefundStatus();
    teamPage = 0;
    await loadTeams(0);
    sectionNavigation.sync();
  } catch (error) {
    signOut();
    message(error);
  } finally {
    button.disabled = false;
  }
});
el('team').addEventListener('change', () => {
  updateSelectedTeamLabel();
  clearTraceWindow();
  clearTeamDrafts();
  return refresh();
});
el('time-range').addEventListener('change', () => { clearTraceWindow(); selectedTrace = null; return refresh(); });
el('trace-filters').addEventListener('submit', event => { event.preventDefault(); selectedTrace = null; loadTraces(); });
el('session-open').addEventListener('click', loadSession);
el('trace-session').addEventListener('input', clearSessionView);
el('trace-window-clear').addEventListener('click', () => { clearTraceWindow(); selectedTrace = null; loadTraces(); });
el('policy-create').addEventListener('toggle', () => { if (el('policy-create').open) loadPolicyChoices(); });
el('run-create').addEventListener('toggle', () => { if (el('run-create').open) loadEvaluationChoices(); });
el('usage-review').addEventListener('toggle', () => {
  if (el('usage-review').open) loadUsageReview();
  else usageReviewLoad++;
});
for (const slot of ['a', 'b']) {
  el('run-template-' + slot).addEventListener('change', () => {
    el('run-prompt-' + slot).value = '';
    loadVersionChoices(slot);
  });
}
for (const [id, slot] of [['version-use-a', 'a'], ['version-use-b', 'b']]) {
  el(id).addEventListener('click', () => {
    if (role !== 'admin' || !selectedPrompt || !selectedVersion) return;
    ensureChoice('run-template-' + slot, selectedPrompt.id, selectedPrompt.name);
    ensureChoice('run-prompt-' + slot, selectedVersion.id, 'Version ' + selectedVersion.version);
    el('run-create').open = true;
    sectionNavigation.activate('evaluations-section', true);
    loadEvaluationChoices();
  });
}
el('team-previous').addEventListener('click', () => loadTeams(teamPage - 1).catch(message));
el('team-next').addEventListener('click', () => loadTeams(teamPage + 1).catch(message));
el('refresh').addEventListener('click', refresh);
el('sign-out').addEventListener('click', signOut);
el('key-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (role !== 'admin' || creatingKey || updatingLimits || updatingManagement || !el('team').value) return;
  const rpm = el('key-rpm').value;
  if (rpm !== '' && (!Number.isSafeInteger(Number(rpm)) || Number(rpm) < 0 || Number(rpm) > 100000)) {
    el('key-status').textContent = 'Enter a valid key RPM limit.';
    return;
  }
  const existingKeyWarning = el('key-result').children.length ? ' The currently displayed key will be replaced.' : '';
  if (!window.confirm('Create a key for the selected team? Its secret is shown only once.' + existingKeyWarning)) return;
  const team = el('team').value;
  const activeToken = token;
  const current = generation;
  const button = el('key-submit');
  const controls = ['team', 'time-range', 'team-previous', 'team-next', 'refresh'].map(id => el(id));
  const disabled = controls.map(control => control.disabled);
  creatingKey = true;
  button.disabled = true;
  el('key-status').textContent = 'Creating key…';
  controls.forEach(control => { control.disabled = true; });
  try {
    const result = await request('/api/admin/teams/' + encodeURIComponent(team) + '/keys', {
      method: 'POST', body: JSON.stringify({ purpose: el('key-purpose').value, ...(rpm === '' ? {} : { rpm_limit: Number(rpm) }) }),
    });
    if (token !== activeToken || generation !== current) return;
    const keyMessage = document.createElement('p');
    keyMessage.textContent = 'Copy this key now. It will be cleared on refresh, team change or sign-out and cannot be shown again:';
    const secret = document.createElement('code');
    secret.textContent = result.api_key;
    const dismiss = document.createElement('button');
    dismiss.type = 'button';
    dismiss.className = 'button-secondary';
    dismiss.textContent = 'Dismiss';
    dismiss.addEventListener('click', () => {
      el('key-result').replaceChildren();
      el('key-result').className = '';
    });
    const copy = document.createElement('button');
    copy.type = 'button';
    copy.className = 'button-secondary';
    copy.textContent = 'Copy key';
    copy.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(result.api_key);
        copy.textContent = 'Copied';
      } catch {
        el('key-status').textContent = 'Could not copy the key. Select and copy it manually before dismissing.';
      }
    });
    el('key-result').className = 'key-result';
    el('key-result').replaceChildren(keyMessage, secret, dismiss, copy);
    el('key-status').textContent = 'Key created. Copy the secret before leaving this page.';
    await pagedTable('keys', '/api/admin/teams/' + encodeURIComponent(team) + '/keys',
      [['ID', 'id'], ['Purpose', 'purpose'], ['RPM', 'rpm_limit'], ['Revoked', 'revoked_at']],
      null, () => token === activeToken && generation === current);
  } catch (error) {
    if (token === activeToken && generation === current) el('key-status').textContent = 'Unable to create key: ' + error.message;
  } finally {
    creatingKey = false;
    button.disabled = false;
    if (token === activeToken && generation === current) {
      controls.forEach((control, index) => { control.disabled = disabled[index]; });
    }
  }
});
el('limits-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (role !== 'admin' || updatingLimits || creatingKey || updatingManagement || !el('team').value) return;
  const changes = {};
  for (const [id, key] of [['limit-rpm', 'rpm'], ['limit-tokens', 'token_budget']]) {
    const value = el(id).value;
    if (value !== '') {
      const number = Number(value);
      if (!Number.isSafeInteger(number) || number < 0 ||
          number > (key === 'rpm' ? 100000 : 1000000000)) {
        el('limits-status').textContent = 'Enter valid whole-number limits.';
        return;
      }
      changes[key] = number;
    }
  }
  const budget = el('limit-budget').value;
  if (budget !== '') {
    if (!/^(?:\d+(?:\.\d{1,9})?|\.\d{1,9})$/.test(budget) || Number(budget) > 1000000) {
      el('limits-status').textContent = 'Enter a valid budget with at most nine decimal places.';
      return;
    }
    changes.budget_inr = budget;
  }
  if (!Object.keys(changes).length) {
    el('limits-status').textContent = 'Enter at least one limit.';
    return;
  }
  if (!confirmAction('Update limits for the selected team?')) return;
  const team = el('team').value;
  const activeToken = token;
  const current = generation;
  updatingLimits = true;
  el('limits-submit').disabled = true;
  el('key-submit').disabled = true;
  el('limits-status').textContent = 'Updating…';
  try {
    await request('/api/admin/teams/' + encodeURIComponent(team), {
      method: 'PATCH', body: JSON.stringify(changes),
    });

    if (token === activeToken && generation === current) {
      await refresh();
      if (token === activeToken && el('team').value === team) {
        el('limits-status').textContent = 'Limits updated.';
      }
    }
  } catch (error) {
    if (token === activeToken && generation === current) el('limits-status').textContent = error.message || 'Update failed.';
  } finally {
    updatingLimits = false;
    el('limits-submit').disabled = false;
    el('key-submit').disabled = creatingKey;
  }
});

async function submitAdmin(event, { path, body, confirmation, success, method = 'POST', global = false, reloadTeams = false, clear = [], restorePrompt = null }) {
  event.preventDefault();
  if (role !== 'admin' || (global && !globalAdmin) || (!global && !el('team').value) ||
      creatingKey || updatingLimits || updatingManagement || !confirmAction(confirmation)) return;
  const activeToken = token;
  const current = generation;
  const controls = ['team', 'time-range', 'team-previous', 'team-next', 'refresh'].map(id => el(id));
  const disabled = controls.map(control => control.disabled);
  const button = event.submitter;
  let teamReloaded = false;
  updatingManagement = true;
  if (button) button.disabled = true;
  controls.forEach(control => { control.disabled = true; });
  el('notice').textContent = '';
  el('action-status').textContent = '';
  try {
    await request(path, { method, body: JSON.stringify(body) });
    if (token !== activeToken || generation !== current) return;
    for (const id of clear) el(id).value = '';
    if (clear.includes('version-content')) updateVersionVariables();
    if (clear.includes('dataset-cases')) updateCaseStatus();
    if (reloadTeams) {
      await loadTeams(0);
      teamReloaded = true;
    } else {
      await refresh();
      if (restorePrompt && token === activeToken && generation === current + 1 && !selectedPrompt) {
        await selectPrompt(restorePrompt);
      }
    }
    if (token === activeToken) el('action-status').textContent = success;
  } catch (error) {
    if (token === activeToken && generation === current) message(error);
  } finally {
    updatingManagement = false;
    if (button) button.disabled = false;
    if (token === activeToken) {
      controls.forEach((control, index) => {
        if (!teamReloaded || (index !== 2 && index !== 3)) control.disabled = disabled[index];
      });
      el('limits-submit').disabled = updatingLimits;
      el('key-submit').disabled = creatingKey || updatingLimits;
    }
  }
}

function commaList(id) {
  return el(id).value.split(',').map(value => value.trim()).filter(Boolean);
}

function jsonField(id, description) {
  try { return JSON.parse(el(id).value); }
  catch { throw new Error(description + ' must be valid JSON.'); }
}

function registerAdminForm(id, build) {
  el(id).addEventListener('submit', event => {
    event.preventDefault();
    try { return submitAdmin(event, build()); }
    catch (error) { message(error); }
  });
}

function datasetCases() {
  if (!el('dataset-cases').value.trim()) return [];
  const cases = jsonField('dataset-cases', 'Cases');
  if (!Array.isArray(cases)) throw new Error('Cases must be a JSON array.');
  return cases;
}

function updateCaseStatus() {
  const list = el('case-list');
  list.replaceChildren();
  try {
    const cases = datasetCases();
    const count = cases.length;
    el('case-status').textContent = count ? count + (count === 1 ? ' case added.' : ' cases added.') : 'No cases added.';
    cases.forEach((item, index) => {
      const row = document.createElement('li');
      const category = typeof item?.category === 'string' ? item.category : 'Invalid category';
      const message = typeof item?.input?.message === 'string' ? item.input.message : 'Invalid message';
      row.textContent = (index + 1) + '. ' + category + ' · ' + message.slice(0, 100);
      list.appendChild(row);
    });
  } catch (error) {
    el('case-status').textContent = error.message;
  }
}

el('case-add').addEventListener('click', () => {
  try {
    const category = el('case-category').value.trim();
    const message = el('case-message').value.trim();
    const variable = el('case-variable-name').value.trim();
    const variableValue = el('case-variable-value').value;
    const expectedKey = el('case-expected-key').value.trim();
    const expectedValue = el('case-expected-value').value;
    const expectedType = el('case-expected-type').value;
    if (!/^[A-Za-z0-9_-]{1,64}$/.test(category) || !message || message.length > 4096) {
      throw new Error('Enter a category using letters, numbers, underscores or hyphens and a message.');
    }
    if ((!variable && variableValue) || (!expectedKey && expectedValue)) {
      throw new Error('Enter a field name for each variable or expected value.');
    }
    const variables = Object.create(null);
    if (variable) variables[variable] = variableValue;
    const expected = Object.create(null);
    if (expectedKey) {
      let value = expectedValue;
      if (expectedType === 'number') {
        value = Number(expectedValue);
        if (!expectedValue.trim() || !Number.isFinite(value)) throw new Error('Enter a valid expected number.');
      } else if (expectedType === 'boolean') {
        if (!['true', 'false'].includes(expectedValue.trim().toLowerCase())) throw new Error('Enter true or false.');
        value = expectedValue.trim().toLowerCase() === 'true';
      } else if (expectedType === 'null') {
        value = null;
      } else if (expectedType !== 'string') {
        throw new Error('Select a valid expected value type.');
      }
      expected[expectedKey] = value;
    }
    const cases = datasetCases();
    if (cases.length >= 100) throw new Error('A dataset can contain at most 100 cases.');
    cases.push({ category, input: { message, variables }, expected });
    el('dataset-cases').value = JSON.stringify(cases, null, 2);
    for (const id of ['case-category', 'case-message', 'case-variable-name', 'case-variable-value',
      'case-expected-key', 'case-expected-value']) el(id).value = '';
    updateCaseStatus();
  } catch (error) {
    el('case-status').textContent = error.message;
  }
});

el('case-remove').addEventListener('click', () => {
  try {
    const cases = datasetCases();
    if (!cases.length) throw new Error('No cases to remove.');
    cases.pop();
    el('dataset-cases').value = cases.length ? JSON.stringify(cases, null, 2) : '';
    updateCaseStatus();
  } catch (error) {
    el('case-status').textContent = error.message;
  }
});
el('dataset-cases').addEventListener('input', updateCaseStatus);

registerAdminForm('team-create-form', () => ({
  path: '/api/admin/teams', global: true, reloadTeams: true,
  body: { name: el('new-team-name').value.trim(), primary_model_id: el('new-team-primary').value.trim(),
    allowed_models: commaList('new-team-models'), rpm: Number(el('new-team-rpm').value),
    budget_inr: el('new-team-budget').value, token_budget: Number(el('new-team-tokens').value) },
  confirmation: 'Create this team and its initial routing policy?',
  success: 'Team created. Find it using the team selector and pagination.',
  clear: ['new-team-name', 'new-team-primary', 'new-team-models'],
}));

registerAdminForm('team-edit-form', () => {
  const body = {};
  const name = el('team-edit-name').value.trim();
  const enabled = el('team-edit-enabled').value;
  if (name) body.name = name;
  if (enabled === 'true' || enabled === 'false') body.enabled = enabled === 'true';
  if (!Object.keys(body).length) throw new Error('Enter a team name or choose a status.');
  return { path: '/api/admin/teams/' + encodeURIComponent(el('team').value), method: 'PATCH', body,
    confirmation: enabled === 'false' ? 'Disable this team? Requests using its keys may stop.' : 'Update the selected team?',
    success: 'Team updated. Refresh the team list to see a changed name.',
    clear: ['team-edit-name', 'team-edit-enabled'] };
});

registerAdminForm('model-price-form', () => {
  const effective = new Date(el('price-effective').value);
  if (!Number.isFinite(effective.getTime())) throw new Error('Enter a valid effective time.');
  const price = { input_token_ceiling: Number(el('price-ceiling').value),
    input_usd_per_million: el('price-input').value, output_usd_per_million: el('price-output').value,
    source: el('price-source').value.trim(), effective_at: effective.toISOString() };
  for (const [id, key] of [['price-cache-read', 'cache_read_usd_per_million'],
    ['price-cache-5m', 'cache_write_5m_usd_per_million'], ['price-cache-1h', 'cache_write_1h_usd_per_million']]) {
    if (el(id).value !== '') price[key] = el(id).value;
  }
  const model = el('price-model').value.trim();
  return { path: '/api/admin/models/' + encodeURIComponent(model), method: 'PATCH', global: true,
    body: { price }, confirmation: 'Add a price version for ' + model + ' effective ' + effective.toISOString() + '? Verify the USD rates and source.',
    success: 'Model price version added.',
    clear: ['price-model', 'price-ceiling', 'price-input', 'price-output', 'price-cache-read', 'price-cache-5m',
      'price-cache-1h', 'price-source', 'price-effective'] };
});

registerAdminForm('policy-create-form', () => {
  const primary = el('policy-primary').value;
  const allowed = Array.from(el('policy-models').selectedOptions, option => option.value);
  if (el('policy-primary').disabled || el('policy-models').disabled || !primary || !allowed.includes(primary)) {
    throw new Error('Select an available primary model and include it in the allowed models.');
  }
  return {
  path: '/api/admin/teams/' + encodeURIComponent(el('team').value) + '/policies',
  body: { strategy: el('policy-strategy').value, primary_model_id: primary,
    allowed_models: allowed, blocked_topics: commaList('policy-topics'),
    fallbacks_enabled: el('policy-fallback').checked, cache_enabled: el('policy-cache').checked,
    similarity_threshold: el('policy-threshold').value, ttl_seconds: Number(el('policy-ttl').value),
    quality_task: el('policy-task').value.trim() || null, quality_prompt_version_id: el('policy-prompt').value.trim() || null },
  confirmation: 'Create an inactive policy version for the selected team?',
  success: 'Policy version created. Activate it separately when ready.',
  };
});

registerAdminForm('prompt-create-form', () => ({
  path: '/api/admin/prompts', body: { team_id: el('team').value, name: el('new-prompt-name').value.trim() },
  confirmation: 'Create this prompt for the selected team?', success: 'Prompt created.',
  clear: ['new-prompt-name'],
}));

registerAdminForm('version-create-form', () => {
  if (!selectedPrompt) throw new Error('Select a prompt first.');
  const content = el('version-content').value;
  const names = promptVariables(content);
  const schema = el('version-custom-schema').checked ? jsonField('version-schema', 'Variables schema') : {
    type: 'object', properties: Object.fromEntries(names.map(name => [name, { type: 'string', maxLength: 4096 }])),
    required: names, additionalProperties: false,
  };
  if (!schema || Array.isArray(schema) || typeof schema !== 'object') throw new Error('Variables schema must be a JSON object.');
  return { path: '/api/admin/prompts/' + encodeURIComponent(selectedPrompt.id) + '/versions',
    body: { content, variables_schema: schema },
    confirmation: 'Create an immutable version of ' + selectedPrompt.name + '?',
    success: 'Prompt version created.', clear: ['version-content'], restorePrompt: selectedPrompt };
});

registerAdminForm('promotion-form', () => {
  if (!selectedPrompt || !selectedVersion) throw new Error('Select a prompt version first.');
  return { path: '/api/admin/prompts/' + encodeURIComponent(selectedPrompt.id) + '/promote',
    body: { version: selectedVersion.version, label: el('promotion-label').value.trim() },
    confirmation: 'Promote ' + selectedPrompt.name + ' version ' + selectedVersion.version + ' to ' + el('promotion-label').value.trim() + '?',
    success: 'Prompt version promoted.' };
});

registerAdminForm('dataset-create-form', () => {
  const cases = datasetCases();
  if (!cases.length || cases.length > 100) throw new Error('Add between 1 and 100 cases.');
  return { path: '/api/admin/eval/datasets', body: { team_id: el('team').value, name: el('dataset-name').value.trim(), cases },
    confirmation: 'Create this evaluation dataset for the selected team?', success: 'Dataset created.',
    clear: ['dataset-name', 'dataset-cases'] };
});

registerAdminForm('run-create-form', () => {
  const prompts = [el('run-prompt-a').value.trim(), el('run-prompt-b').value.trim()];
  const models = [el('run-model-a').value.trim(), el('run-model-b').value.trim()];
  if (['run-dataset', 'run-template-a', 'run-template-b', 'run-prompt-a', 'run-prompt-b', 'run-model-a', 'run-model-b']
    .some(id => el(id).disabled || !el(id).value)) throw new Error('Select a dataset, two prompt versions and two models.');
  if (prompts[0] === prompts[1] || models[0] === models[1]) throw new Error('Choose two distinct prompt versions and two distinct models.');
  return { path: '/api/admin/eval/runs', body: { dataset_version_id: el('run-dataset').value.trim(),
    prompt_version_ids: prompts, model_ids: models },
    confirmation: 'Create this evaluation run? Execution requires a separately configured worker and can incur gateway charges.',
    success: 'Evaluation run created. Refresh to see its status; execution requires a separately configured worker.' };
});

registerAdminForm('score-approve-form', () => {
  if (!selectedRun) throw new Error('Select an evaluation run first.');
  const choice = el('score-experiment').value;
  const experiment = /^\d+$/.test(choice) && scoreRun === selectedRun.id ? scoreExperiments[Number(choice)] : null;
  if (!experiment) throw new Error('Select an experiment from the selected run.');
  return { path: '/api/admin/eval/runs/' + encodeURIComponent(selectedRun.id) + '/approve',
    body: { task: el('score-task').value.trim(), prompt_version_id: experiment.prompt_version_id,
      model_id: experiment.model_id },
    confirmation: 'Approve this model score from the selected evaluation? This can affect quality-based routing.',
    success: 'Model score approved.', clear: ['score-task', 'score-experiment'] };
});
