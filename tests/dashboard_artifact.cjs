// Quest artifact tab: dashboard host bridge and the sq-artifact.js SDK.
'use strict';
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.resolve(__dirname, '../src/sidequestor/runtime/dashboard.html'), 'utf8');
const lines = html.split('\n');
function fn(name) {
  const start = lines.findIndex(l => l.startsWith(`function ${name}(`) || l.startsWith(`async function ${name}(`));
  assert.ok(start >= 0, `missing ${name}`);
  return lines[start];
}
const esc = lines.find(l => l.startsWith('const esc='));
assert.ok(esc, 'esc helper');

function host(overrides = {}) {
  const hellos = [];
  const frameWindow = { postMessage: (m, origin, transfer) => hellos.push({ m, origin, port: transfer && transfer[0] }) };
  const elements = {
    '#quest-artifact': { hidden: true },
    '#quest-focus-main': { classList: { on: false, toggle(_, v) { this.on = v; } } },
    '#quest-artifact-frame': { hidden: false, dataset: {}, src: '', contentWindow: frameWindow },
    '#quest-artifact-note': { hidden: true, textOnce: '' },
  };
  const fetched = [];
  const ctx = {
    state: { selected: 'quest-demo', focusTab: 'artifact', detail: null },
    artifactHost: { quest: null, scopes: [], stamp: '', key: '', loads: 0, port: null, closed: false },
    $: sel => elements[sel],
    getComputedStyle: () => ({ getPropertyValue: n => ({ '--ink': '#123', '--line': '#ccc' }[n] || '') }),
    document: { documentElement: {} },
    fetch: async url => { fetched.push(url); return { ok: true, json: async () => ({ url, data: { rows: [1] } }) }; },
    MessageChannel, encodeURIComponent, String, Array, Error, JSON, Object,
    ...overrides,
  };
  vm.createContext(ctx);
  vm.runInContext([esc, ...['artifactActive', 'artifactTabs', 'artifactNote', 'artifactKey', 'artifactClosePort',
    'syncArtifactPane', 'artifactTheme', 'artifactAnswer', 'artifactLoaded', 'artifactRequest'].map(fn)].join('\n'), ctx);
  return { ctx, elements, hellos, frameWindow, fetched };
}
const tick = () => new Promise(r => setTimeout(r, 20));
function ask(port, id, scope) {
  return new Promise(resolve => {
    port.onmessage = e => { if (e.data.id === id) resolve(e.data); };
    port.postMessage({ type: 'sq-artifact:request', id, scope });
  });
}

(async () => {
  // Tabs: hidden without an artifact (switch off), escaped title, selection, invalid note.
  {
    const { ctx } = host();
    assert.equal(ctx.artifactTabs({ id: 'q' }), '');
    const tabs = ctx.artifactTabs({ id: 'q', artifact: { kind: 'custom', title: '<b>Tracker</b>', description: 'x"y' } });
    assert.ok(tabs.includes('&lt;b&gt;Tracker&lt;/b&gt;') && !tabs.includes('<b>Tracker'));
    assert.ok(tabs.includes('data-focus-tab="artifact" aria-selected="true"'));
    assert.ok(tabs.includes('>custom<'));
    ctx.state.focusTab = 'context';
    assert.ok(ctx.artifactTabs({ id: 'q', artifact: { kind: 'default', title: 'Quest replay' } }).includes('data-focus-tab="context" aria-selected="true"'));
    assert.ok(ctx.artifactNote({ id: 'q', artifact: { kind: 'invalid', error: 'bad link' } }).includes('sq artifact reset q'));
    assert.equal(ctx.artifactNote({ id: 'q', artifact: { kind: 'default' } }), '');
  }

  // Pane + private port: one port per load, scopes captured, reload on change, close on navigation.
  {
    const { ctx, elements, hellos, fetched } = host();
    const frame = elements['#quest-artifact-frame'];
    ctx.state.detail = { id: 'quest-demo', timeline_total: 3, artifact: { kind: 'default', title: 'Quest replay', frame_url: '/artifact/quest-demo/t/index.html', scopes: ['visualization'] } };
    ctx.syncArtifactPane();
    assert.equal(frame.src, '/artifact/quest-demo/t/index.html');
    assert.equal(elements['#quest-artifact'].hidden, false);
    assert.equal(elements['#quest-focus-main'].classList.on, true);
    frame.src = 'sentinel';
    ctx.syncArtifactPane();
    assert.equal(frame.src, 'sentinel', 'an unchanged artifact never reloads the frame');
    ctx.artifactLoaded();
    assert.equal(hellos.length, 1);
    assert.equal(hellos[0].m.type, 'sq-artifact:hello');
    assert.deepEqual(hellos[0].m.scopes, ['visualization']);
    assert.deepEqual(hellos[0].m.theme, { '--ink': '#123', '--line': '#ccc' });
    const port = hellos[0].port;
    assert.ok(port, 'the hello transfers a private port');
    const refused = await ask(port, 'r1', 'data');
    assert.equal(refused.ok, false);
    assert.ok(refused.error.includes('"data" scope'));
    assert.equal(fetched.length, 0, 'an undeclared scope never reaches the server');
    const ok = await ask(port, 'r2', 'visualization');
    assert.equal(ok.ok, true);
    assert.deepEqual(fetched, ['/api/quest/quest-demo/visualization']);

    // A timeline change is pushed over the port.
    const refreshed = new Promise(r => { port.onmessage = e => r(e.data); });
    ctx.state.detail.timeline_total = 4;
    ctx.syncArtifactPane();
    assert.equal((await refreshed).type, 'sq-artifact:refresh');

    // Replacing the artifact (same URL, new scopes) reloads the frame and retires the old port.
    ctx.state.detail.artifact = { kind: 'custom', title: 'Board', frame_url: '/artifact/quest-demo/t/index.html', scopes: ['data'] };
    frame.src = 'sentinel';
    ctx.syncArtifactPane();
    assert.equal(frame.src, '/artifact/quest-demo/t/index.html', 'a replaced artifact reloads');
    let stale = 'no reply';
    port.onmessage = () => { stale = 'replied'; };
    port.postMessage({ type: 'sq-artifact:request', id: 'old', scope: 'data' });
    await tick();
    assert.equal(stale, 'no reply', 'the old document cannot use the new scopes');

    // A second load of the same frame (the page navigated itself) closes the artifact.
    ctx.artifactLoaded();
    assert.equal(hellos.length, 2);
    ctx.artifactLoaded();
    assert.equal(hellos.length, 2, 'no port for a navigated-to page');
    assert.equal(ctx.artifactHost.closed, true);
    assert.equal(frame.hidden, true);
    assert.ok(elements['#quest-artifact-note'].textOnce.includes('closed it'));

    // Invalid artifacts show the reason and never load.
    ctx.artifactHost.closed = false;
    ctx.state.detail.artifact = { kind: 'invalid', error: 'nope', frame_url: null, scopes: [] };
    ctx.syncArtifactPane();
    assert.equal(frame.hidden, true);
    assert.equal(elements['#quest-artifact-note'].hidden, false);
    ctx.state.focusTab = 'context';
    ctx.syncArtifactPane();
    assert.equal(elements['#quest-artifact'].hidden, true);
    assert.equal(elements['#quest-focus-main'].classList.on, false);
  }

  // Quest data scope returns only the documented fields.
  {
    const { ctx } = host();
    ctx.state.detail = { id: 'quest-demo', meta: { title: 'Demo', status: 'active' }, context_md: '# Hi', watches: [{ secret: 1 }] };
    assert.deepEqual(await ctx.artifactAnswer('quest', 'quest-demo'),
      { id: 'quest-demo', title: 'Demo', status: 'active', priority: 'normal', context_md: '# Hi' });
    assert.deepEqual(await ctx.artifactAnswer('data', 'quest-demo'), { rows: [1] });
  }

  // SDK inside the frame: one port from the parent, theme filtering, request/response.
  {
    const listeners = [], props = {};
    const parent = { postMessage() {} };
    const win = {
      parent, document: { documentElement: { style: { setProperty: (k, v) => { props[k] = v; } } } },
      addEventListener: (type, fn) => { if (type === 'message') listeners.push(fn); },
      setTimeout, clearTimeout, console, Promise, Map, Set, Object, Array, String, Error,
    };
    win.window = win;
    vm.createContext(win);
    vm.runInContext(fs.readFileSync(path.resolve(__dirname, '../src/sidequestor/runtime/artifacts/sq-artifact.js'), 'utf8'), win);
    const deliver = (data, source = parent, ports = []) => listeners.forEach(fn => fn({ source, data, ports }));
    const evil = new MessageChannel();
    deliver({ type: 'sq-artifact:hello', quest_id: 'evil' }, {}, [evil.port2]);
    deliver({ type: 'sq-artifact:hello', quest_id: 'no-port' });
    const channel = new MessageChannel();
    const seen = [];
    channel.port1.onmessage = e => {
      seen.push(e.data);
      if (e.data.scope === 'quest') channel.port1.postMessage({ type: 'sq-artifact:response', id: e.data.id, ok: true, data: { title: 'Demo' } });
      else channel.port1.postMessage({ type: 'sq-artifact:response', id: e.data.id, ok: false, error: 'not declared' });
    };
    deliver({ type: 'sq-artifact:hello', quest_id: 'quest-demo', scopes: ['quest'],
      theme: { '--ink': '#111', '--bad;': 'x', '--line': 'red;}body{', 'color': 'x' } }, parent, [channel.port2]);
    const info = await win.SQArtifact.ready();
    assert.equal(info.quest_id, 'quest-demo');
    assert.deepEqual(props, { '--ink': '#111' });
    const other = new MessageChannel();
    deliver({ type: 'sq-artifact:hello', quest_id: 'second' }, parent, [other.port2]);
    assert.deepEqual(await win.SQArtifact.get('quest'), { title: 'Demo' });
    await assert.rejects(win.SQArtifact.get('data'), /not declared/);
    assert.equal(seen.length, 2, 'requests use the first port only');
    let refreshed = 0;
    win.SQArtifact.onRefresh(() => refreshed++);
    channel.port1.postMessage({ type: 'sq-artifact:refresh' });
    await tick();
    assert.equal(refreshed, 1);
    channel.port1.close(); evil.port1.close(); other.port1.close();
  }

  // Static wiring: the frame is sandboxed without same-origin, and the old dialog button is gone.
  assert.ok(/<iframe class="artifact-frame" id="quest-artifact-frame"[^>]*sandbox="allow-scripts allow-popups allow-popups-to-escape-sandbox"/.test(html));
  assert.ok(!html.includes('allow-same-origin'));
  assert.ok(!html.includes('data-visualise-quest'));
  assert.ok(html.includes("$('#quest-artifact-frame').addEventListener('load',artifactLoaded)"));
  assert.ok(!html.includes("addEventListener('message'"), 'the dashboard never answers window messages');
  console.log('Quest artifact tab, bridge and SDK checks passed');
})().catch(error => { console.error(error); process.exit(1); });
