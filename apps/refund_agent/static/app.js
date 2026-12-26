'use strict';

let token = null;
let proposalId = null;
let conversationEpoch = 0;
let contextBlocked = false;
let turnPending = false;
const element = id => document.getElementById(id);

async function request(path, options = {}) {
  const headers = { 'Content-Type': 'application/json' };
  const requestToken = token;
  if (requestToken) headers.Authorization = 'Bearer ' + requestToken;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 150000);
  try {
    const response = await fetch(path, { ...options, headers, cache: 'no-store', signal: controller.signal });
    const data = await response.json();
    if (!response.ok) {
      if (response.status === 401 && path !== '/api/playground/session') {
        const message = 'Your session expired or is no longer valid. Sign in again.';
        if (token === requestToken) {
          signOut(false);
          element('notice').textContent = message;
        }
        throw new Error(message);
      }
      if (response.status === 503) throw new Error('The service or provider is unavailable. The request outcome may be unknown; check before trying again.');
      if (response.status === 409 && path === '/api/playground/confirm') {
        throw new Error('This proposal is unavailable. It may have expired or already been decided; request a new proposal if needed.');
      }
      throw new Error(data.detail || 'Request failed');
    }
    return data;
  } catch (error) {
    if (error.name === 'AbortError') throw new Error('The request timed out; its outcome may be unknown.');
    if (error instanceof TypeError) throw new Error('Could not reach the service. Check your connection and try again.');
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}

function showError(error) {
  element('notice').textContent = error.message || 'Request failed';
}

function addMessage(role, text) {
  const entry = document.createElement('p');
  entry.className = 'message';
  const label = document.createElement('strong');
  label.textContent = role + ': ';
  entry.appendChild(label);
  entry.appendChild(document.createTextNode(text));
  const history = element('reply');
  history.appendChild(entry);
  if (history.children.length > 50) history.removeChild(history.firstChild);
}

function updateSelectedOrderLabel() {
  const select = element('order');
  const selected = Array.from(select.options).find(option => option.value && option.value === select.value);
  element('order-selected').textContent = selected ? selected.textContent : '';
}

function signOut(revoke = true) {
  conversationEpoch += 1;
  contextBlocked = false;
  turnPending = false;
  const previous = token;
  token = null;
  proposalId = null;
  element('password').value = '';
  element('message').value = '';
  element('reason').value = '';
  element('request-refund').checked = false;
  for (const id of ['order', 'reason', 'message', 'request-refund', 'chat-submit']) element(id).disabled = false;
  element('order').replaceChildren();
  updateSelectedOrderLabel();
  element('reply').textContent = '';
  element('proposal').hidden = true;
  element('chat-panel').hidden = true;
  element('login-panel').hidden = false;
  if (previous && revoke) {
    fetch('/api/playground/logout', {
      method: 'POST', headers: { Authorization: 'Bearer ' + previous }, cache: 'no-store',
    }).then(response => {
      if (!response.ok) throw new Error();
    }).catch(() => {
      element('notice').textContent = 'Signed out locally; server session expires automatically.';
    });
  }
}

element('sign-out').addEventListener('click', () => signOut());
element('reset-conversation').addEventListener('click', async () => {
  const activeToken = token;
  const epoch = ++conversationEpoch;
  contextBlocked = true;
  element('chat-submit').disabled = true;
  element('reply').textContent = '';
  element('notice').textContent = 'Clearing conversation…';
  try {
    await request('/api/playground/reset', { method: 'POST' });
    if (token === activeToken && conversationEpoch === epoch) {
      contextBlocked = false;
      element('chat-submit').disabled = turnPending;
      element('notice').textContent = 'Conversation cleared.';
    }
  } catch (error) {
    if (token === activeToken && conversationEpoch === epoch) {
      element('notice').textContent = 'Could not clear server context. Sign out and sign in again.';
    }
  }
});
for (const id of ['order', 'reason']) {
  element(id).addEventListener('change', () => {
    if (id === 'order') updateSelectedOrderLabel();
    proposalId = null;
    element('proposal').hidden = true;
  });
}
element('login-form').addEventListener('submit', async event => {
  event.preventDefault();
  element('notice').textContent = '';
  const button = event.submitter;
  button.disabled = true;
  element('notice').textContent = 'Signing in…';
  try {
    const data = await request('/api/playground/session', {
      method: 'POST', body: JSON.stringify({ login: element('login').value, password: element('password').value }),
    });
    token = data.token;
    element('password').value = '';
    const orders = await request('/api/playground/orders');
    const select = element('order');
    select.replaceChildren();
    const placeholder = document.createElement('option');
    placeholder.value = '';
    placeholder.textContent = 'Select an order';
    select.appendChild(placeholder);
    for (const order of orders.items) {
      const option = document.createElement('option');
      option.value = order.id;
      const delivery = order.delivered_at ? `delivered ${new Date(order.delivered_at).toLocaleDateString()}` : 'not delivered';
      option.textContent = `${order.id.slice(0, 8)} · ${order.status} · ₹${(order.paid_paise / 100).toFixed(2)} · ${delivery}`;
      select.appendChild(option);
    }
    updateSelectedOrderLabel();
    element('login-panel').hidden = true;
    element('chat-panel').hidden = false;
    element('notice').textContent = orders.items.length
      ? ''
      : 'No synthetic orders are available. You can still ask a general question.';
  } catch (error) {
    signOut();
    showError(error);
  } finally {
    button.disabled = false;
  }
});

element('chat-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (contextBlocked || turnPending) return;
  element('notice').textContent = '';
  const wantsRefund = element('request-refund').checked;
  const order = element('order').value;
  const reason = element('reason').value;
  if ((wantsRefund && (!order || !reason)) || (reason && !order)) {
    element('notice').textContent = wantsRefund
      ? 'Select an order and reason to request a refund proposal.'
      : 'Select an order before choosing a reason.';
    return;
  }
  element('proposal').hidden = true;
  proposalId = null;
  const activeToken = token;
  const epoch = conversationEpoch;
  const button = event.submitter;
  turnPending = true;
  button.disabled = true;
  for (const id of ['order', 'reason', 'message', 'request-refund']) element(id).disabled = true;
  const message = element('message').value;
  addMessage('You', message);
  element('notice').textContent = 'Waiting for a response…';
  try {
    const data = await request('/api/playground/chat', {
      method: 'POST', body: JSON.stringify({
        message, order_id: order || null,
        reason: reason || null, request_refund: wantsRefund,
      }),
    });
    if (token !== activeToken || conversationEpoch !== epoch) return;
    element('notice').textContent = '';
    element('message').value = '';
    addMessage('Assistant', data.reply);
    if (data.proposal) {
      proposalId = data.proposal.proposal_id;
      element('proposal-details').textContent =
        `Refund ₹${(data.proposal.amount_paise / 100).toFixed(2)} for order ${data.proposal.order_id}. Reason: ${data.proposal.reason}. Expires ${new Date(data.proposal.expires_at).toLocaleString()}.`;
      element('proposal').hidden = false;
    }
  } catch (error) {
    if (token === activeToken && conversationEpoch === epoch) showError(error);
  } finally {
    if (token === activeToken || token === null) {
      turnPending = false;
      button.disabled = contextBlocked;
      for (const id of ['order', 'reason', 'message', 'request-refund']) element(id).disabled = false;
    }
  }
});

for (const [id, approve] of [['approve', true], ['deny', false]]) {
  element(id).addEventListener('click', async event => {
    if (!proposalId) return;
    const activeToken = token;
    element('notice').textContent = '';
    for (const name of ['approve', 'deny']) element(name).disabled = true;
    element('notice').textContent = 'Recording your decision…';
    try {
      const result = await request('/api/playground/confirm', {
        method: 'POST', body: JSON.stringify({ proposal_id: proposalId, approve }),
      });
      if (token !== activeToken) return;
      element('notice').textContent = '';
      addMessage('Decision', result.status === 'APPROVED'
        ? `Synthetic refund approved: ₹${(result.amount_paise / 100).toFixed(2)}.`
        : 'Synthetic refund denied.');
      proposalId = null;
      element('proposal').hidden = true;
    } catch (error) {
      if (token === activeToken) showError(error);
    } finally {
      for (const name of ['approve', 'deny']) element(name).disabled = false;
    }
  });
}
