const { test } = require('node:test');
const assert = require('node:assert/strict');
const { createJobsPoller } = require('../../pauk/admin/static/jobs.js');

function fixture(initialActive = false, initialPage = '2') {
  const timers = new Map();
  let next = 0;
  let listener;
  let responseActive = initialActive;
  let focused = null;
  let responsePage = "2";
  const focusedElement = {};
  const detail = { dataset: { jobDetails: 'one' }, open: true };
  const incomingDetail = { dataset: { jobDetails: 'one' }, open: false };
  const active = { contains: (x) => x === focusedElement && focused === 'active', querySelectorAll: () => [],
    replaceChildren(...nodes) { this.nodes = nodes; } };
  const history = { contains: (x) => x === focusedElement && focused === 'history', querySelectorAll: () => [detail], replaceChildren(...nodes) {
    this.nodes = nodes;
  } };
  const incoming = { childNodes: ['active'], querySelectorAll: () => [] };
  const incomingHistory = { childNodes: ['history'], querySelectorAll: () => [incomingDetail] };
  const banner = { contains: (x) => x === focusedElement && focused === 'banner', replaceChildren(...nodes) { this.nodes = nodes; } };
  const workers = { contains: () => false, replaceChildren(...nodes) { this.nodes = nodes; } };
  const incomingWorkers = { childNodes: ['offline'] };
  const incomingBanner = { childNodes: ['graph warning'] };
  const marker = { dataset: { active: String(initialActive), page: initialPage } };
  const box = { children: [], replaceChildren(...items) { this.children = items; },
    append(...items) { this.children.push(...items); }, hidden: true };
  const elements = { 'jobs-fragment': marker, 'jobs-active': active, 'jobs-history': history,
    'jobs-refresh-status': box, 'jobs-graph-banner': banner, 'jobs-workers': workers };
  const document = { hidden: false, activeElement: null, getElementById: (id) => elements[id],
    addEventListener: (_, fn) => { listener = fn; }, createTextNode: (s) => s,
    createElement: () => ({}) };
  const env = { document, AbortController, location: { search: '?kind=collect&page=2&ignored=x' },
    setTimeout: (fn, delay) => { timers.set(++next, { fn, delay }); return next; },
    clearTimeout: (id) => timers.delete(id),
    DOMParser: class { parseFromString() { return { getElementById: (id) => ({
      'jobs-fragment': { dataset: { active: String(responseActive), page: responsePage } },
      'jobs-active': incoming, 'jobs-history': incomingHistory, 'jobs-graph-banner': incomingBanner, 'jobs-workers': incomingWorkers,
    })[id] }; } },
    fetch: async () => ({ ok: true, status: 200, redirected: false, text: async () => 'fragment' }),
  };
  return { env, timers, box, detail, incomingDetail, active, incoming, history, incomingHistory,
    banner, incomingBanner, workers, incomingWorkers,
    setPage: (value) => { responsePage = value; },
    visibility: (hidden) => { document.hidden = hidden; listener(); },
    setActive: (value) => { responseActive = value; },
    focus: (value) => { focused = value; document.activeElement = value ? focusedElement : null; } };
}

function activeRows(f, initial, updated) {
  const document = f.env.document;
  const rows = [];
  const parent = {
    get firstElementChild() { return rows[0] || null; },
    insertBefore(item, before) {
      if (rows.includes(item)) rows.splice(rows.indexOf(item), 1);
      rows.splice(before ? rows.indexOf(before) : rows.length, 0, item);
      item.parentNode = this;
    },
  };
  const makeRow = ([id, progress, canCancel = true]) => {
    const form = { getAttribute: () => '/jobs/cancel', querySelector: () => button };
    const button = {
      closest: (selector) => selector === 'form[action]' ? form : row,
      focus: () => { document.activeElement = button; },
    };
    const row = {
      dataset: { jobId: id }, progress, button: canCancel ? button : null,
      get previousElementSibling() { return rows[rows.indexOf(row) - 1] || null; },
      get nextElementSibling() { return rows[rows.indexOf(row) + 1] || null; },
      querySelectorAll: () => canCancel ? [form] : [],
      isEqualNode: (other) => id === other.dataset.jobId && progress === other.progress &&
        canCancel === Boolean(other.button),
      remove() {
        rows.splice(rows.indexOf(row), 1);
        if (document.activeElement === button) document.activeElement = null;
      },
    };
    return row;
  };
  initial.map(makeRow).forEach((item) => parent.insertBefore(item, null));
  f.active.contains = (item) => Boolean(item) && rows.some((row) => row.button === item);
  f.active.querySelectorAll = () => [...rows];
  f.incoming.querySelectorAll = () => updated.map(makeRow);
  f.incoming.childNodes = [];
  return rows;
}

test('active rows follow job IDs while another cancel action has focus', async () => {
  const f = fixture(true);
  const rows = activeRows(f, [['A', '1/3'], ['B', '2/2']], [['C', '1/2'], ['A', '2/3']]);
  rows[0].button.focus();
  f.incomingHistory.childNodes = [{ id: 'B', state: 'done' }];

  await createJobsPoller(f.env).poll();

  assert.deepEqual(rows.map((row) => [row.dataset.jobId, row.progress]), [['C', '1/2'], ['A', '2/3']]);
  assert.equal(f.env.document.activeElement, rows[1].button);
  assert.deepEqual(f.history.nodes, [{ id: 'B', state: 'done' }]);
});

test('an active row drops a focused action that no longer exists', async () => {
  const f = fixture(true);
  const rows = activeRows(f, [['A', '1/3'], ['B', '1/2']], [['A', '2/3', false], ['B', '2/2']]);
  rows[0].button.focus();

  await createJobsPoller(f.env).poll();

  assert.equal(rows[0].button, null);
  assert.equal(f.env.document.activeElement, null);
  assert.equal(rows[1].progress, '2/2');
});

test('initial interval follows active state', () => {
  for (const [active, delay] of [[true, 15000], [false, 60000]]) {
    const f = fixture(active); createJobsPoller(f.env);
    assert.equal([...f.timers.values()][0].delay, delay);
  }
});

test('request completes before the next timer and preserves details', async () => {
  const f = fixture(true); let finish; let calls = 0; let url;
  f.env.fetch = (value) => { calls++; url = value; return new Promise((resolve) => { finish = resolve; }); };
  const poller = createJobsPoller(f.env);
  const first = poller.poll(); await poller.poll(); assert.equal(calls, 1);
  finish({ ok: true, status: 200, redirected: false, text: async () => 'fragment' });
  await first;
  assert.equal(url, '/jobs/fragment?kind=collect&page=2');
  assert.equal(f.incomingDetail.open, true);
  assert.deepEqual(f.history.nodes, ['history']);
  assert.equal([...f.timers.values()][0].delay, 15000);
});

test('hidden tab stops timers and resumes immediately', () => {
  const f = fixture(); createJobsPoller(f.env); f.visibility(true);
  assert.equal(f.timers.size, 0); f.visibility(false);
  assert.equal([...f.timers.values()][0].delay, 0);
});

test('HTTP errors back off to the cap and preserve content', async () => {
  const f = fixture(true); f.env.fetch = async () => ({ ok: false, status: 503 });
  const poller = createJobsPoller(f.env);
  for (const expected of [30000, 60000, 120000, 120000]) {
    await poller.poll(); assert.equal([...f.timers.values()][0].delay, expected);
  }
  assert.equal(f.history.nodes, undefined); assert.equal(f.box.hidden, false);
});

test('expired session stops polling and leaves job content intact', async () => {
  for (const response of [
    { ok: false, status: 401, redirected: false },
    { ok: false, status: 403, redirected: false },
    { ok: true, status: 200, redirected: true },
  ]) {
    const f = fixture(); let calls = 0; let bodyRead = false;
    f.env.fetch = async () => { calls++; return { ...response, text: async () => {
      bodyRead = true; return '<html>login</html>';
    } }; };
    const poller = createJobsPoller(f.env); await poller.poll();
    assert.equal(f.timers.size, 0); assert.equal(f.box.hidden, false);
    assert.equal(f.box.children[2].href, '/login?next=%2Fjobs');
    assert.equal(f.box.children[2].textContent, 'Войти снова');
    assert.equal(f.history.nodes, undefined); assert.equal(bodyRead, false);
    f.visibility(true); f.visibility(false); await poller.poll();
    assert.equal(calls, 1); assert.equal(f.timers.size, 0);
  }
});

test('does not replace history while a history control has focus', async () => {
  const f = fixture(); f.focus('history'); const poller = createJobsPoller(f.env);
  await poller.poll(); assert.equal(f.history.nodes, undefined);
  assert.deepEqual(f.active.nodes, ['active']);
});

test('a hung request is aborted, backs off, and recovers without overlap', async () => {
  const f = fixture(true); let calls = 0; let signal;
  f.env.fetch = (_, options) => {
    calls++; signal = options.signal;
    return new Promise((resolve, reject) => {
      signal.addEventListener('abort', () => reject(new Error('aborted')));
    });
  };
  const poller = createJobsPoller(f.env);
  const pending = poller.poll(); await poller.poll();
  assert.equal(calls, 1);
  const [id, timeout] = [...f.timers.entries()][0];
  assert.equal(timeout.delay, 10000); f.timers.delete(id); timeout.fn();
  await pending;
  assert.equal(signal.aborted, true);
  assert.equal(f.history.nodes, undefined);
  assert.equal([...f.timers.values()][0].delay, 30000);
  f.env.fetch = async () => ({ ok: true, status: 200, redirected: false, text: async () => 'fragment' });
  await poller.poll();
  assert.deepEqual(f.history.nodes, ['history']);
  assert.equal(f.box.hidden, true);
  assert.equal(f.timers.size, 1);
  assert.equal([...f.timers.values()][0].delay, 15000);
});

test('graph warning follows the fragment', async () => {
  const f = fixture(); const poller = createJobsPoller(f.env);
  await poller.poll(); assert.deepEqual(f.banner.nodes, ['graph warning']);
  f.incomingBanner.childNodes = [];
  await poller.poll(); assert.deepEqual(f.banner.nodes, []);
});

test('worker indicator follows polling while the active jobs block has focus', async () => {
  const f = fixture(true);
  const poller = createJobsPoller(f.env);
  f.focus('active');
  for (const label of ['offline', 'online', 'offline']) {
    f.incomingWorkers.childNodes = [label];
    await poller.poll();
    assert.deepEqual(f.workers.nodes, [label]);
    assert.deepEqual(f.active.nodes, ['active']);
  }
});

test('focused block alone is deferred and updates after blur', async () => {
  for (const block of ['history', 'banner']) {
    const f = fixture(); f.focus(block); const poller = createJobsPoller(f.env);
    await poller.poll();
    for (const name of ['active', 'history', 'banner']) {
      assert.equal(f[name].nodes === undefined, name === block, `${block} focus, ${name}`);
    }
    f.focus(null); await poller.poll();
    assert.notEqual(f[block].nodes, undefined);
  }
});

test('clamped page updates the URL only when history is replaced', async () => {
  const f = fixture(); f.setPage('1'); f.focus('history');
  f.env.location.pathname = '/jobs'; f.env.location.hash = '#history';
  f.env.history = {state: null, replaceState(state, title, url) { this.url = url; }};
  const poller = createJobsPoller(f.env); await poller.poll();
  assert.equal(f.env.history.url, undefined);
  f.focus(null); await poller.poll();
  assert.equal(f.env.history.url, '/jobs?kind=collect&page=1&ignored=x#history');
});

test('initial full page normalizes an invalid page in the address', () => {
  const f = fixture(false, '1');
  f.env.location.pathname = '/jobs'; f.env.location.hash = '#history';
  f.env.history = {state: null, replaceState(state, title, url) { this.url = url; }};
  createJobsPoller(f.env);
  assert.equal(f.env.history.url, '/jobs?kind=collect&page=1&ignored=x#history');
});
