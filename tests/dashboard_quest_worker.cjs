// Per-quest worker chip, fallback badge and editor, using the shipped dashboard functions.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('src/sidequestor/runtime/dashboard.html', 'utf8');
function declaration(name) {
  const lines = html.split('\n');
  const index = lines.findIndex(line => line.startsWith(`function ${name}(`) || line.startsWith(`async function ${name}(`));
  assert.ok(index >= 0, name);
  if (lines[index].endsWith('}')) return lines[index];
  const end = lines.findIndex((line, i) => i > index && line === '}');
  return lines.slice(index, end + 1).join('\n');
}
const definitions = ['esc'].map(name => html.split('\n').find(line => line.startsWith(`const ${name}=`)));
const names = ['workerLabel', 'questWorkerChip', 'questWorkerSettings', 'saveQuestWorker'];
const context = {assert, console};
vm.createContext(context);
vm.runInContext(definitions.concat(names.map(declaration)).join('\n') + String.raw`
(async () => {
  globalThis.state = {};
  const global = {agent:'codex', model:'gpt-6.1-sol', effort:'high', model_label:'gpt-6.1-sol'};
  const base = {global, agents:['claude','codex','cursor'],
    efforts:{claude:['low','medium','high','xhigh','max'], codex:['none','low','medium','high','xhigh','max'], cursor:[]},
    defaults:{claude:{agent:'claude', model:'', effort:'', model_label:'opus'}, codex:global, cursor:{agent:'cursor', model:'', effort:'', model_label:'CLI default'}}};

  // Inherited: "Default (Codex · gpt-6.1-sol)", no effort in the default label, no warning.
  const inherited = questWorkerChip({...base, configured:null, effective:global, fallback:null});
  assert.ok(inherited.includes('>Default (Codex · gpt-6.1-sol)</button>'), inherited);
  assert.ok(inherited.includes('pill worker-chip neutral'));
  assert.ok(!inherited.includes('worker-fallback'));

  // Override: the effective worker, including effort.
  const override = questWorkerChip({...base, configured:{agent:'claude', effort:'max'},
    effective:{agent:'claude', model:'', effort:'max', model_label:'opus'}, fallback:null});
  assert.ok(override.includes('>Claude · opus · max</button>'), override);
  assert.ok(override.includes('pill worker-chip info'));
  assert.ok(!override.includes('worker-fallback'));

  // Fallback: chip still shows the requested worker, plus a visible warning badge.
  const fallback = questWorkerChip({...base, configured:{agent:'claude'},
    effective:{agent:'claude', model:'', effort:'', model_label:'opus'},
    fallback:{ts:'2026-12-03T00:00:00Z', requested_agent:'claude', used_agent:'codex', reason:'The claude CLI is not installed or not on PATH.'}});
  assert.ok(fallback.includes('>Claude · opus</button>'));
  assert.ok(fallback.includes('class="pill high worker-fallback" role="status"'));
  assert.ok(fallback.includes('⚠ Using codex: claude not ready'));
  assert.ok(fallback.includes('The claude CLI is not installed'));

  // Same agent, own model: the badge names the model that was not ready.
  const modelFallback = questWorkerChip({...base, configured:{model:'gpt-bogus'},
    effective:{agent:'codex', model:'gpt-bogus', effort:'high', model_label:'gpt-bogus'},
    fallback:{ts:'2026-12-03T00:00:00Z', requested_agent:'codex', requested_model:'gpt-bogus', used_agent:'codex', reason:'model rejected'}});
  assert.ok(modelFallback.includes('⚠ Using codex: codex · gpt-bogus not ready'), modelFallback);
  assert.ok(modelFallback.includes('codex (gpt-bogus) was not ready'));

  // Escaping and absent data.
  assert.equal(questWorkerChip(null), '');
  const hostile = questWorkerChip({...base, configured:{model:'<b>'}, effective:{agent:'codex', model:'<b>', model_label:'<b>', effort:''}, fallback:null});
  assert.ok(!hostile.includes('<b>') && hostile.includes('&lt;b&gt;'));
  assert.ok(questWorkerChip({...base, configured:null, effective:global, invalid:'worker agent must be one of: claude'}).includes('Worker setting ignored'));

  // Editor: inherited placeholders, agent-specific effort list, reset only when overridden.
  const editor = questWorkerSettings({id:'quest-a', worker:{...base, configured:null, effective:global, fallback:null}});
  assert.ok(editor.includes('data-worker-form data-quest="quest-a"'));
  assert.ok(editor.includes('<option value="">Default (codex)</option>'));
  assert.ok(editor.includes('placeholder="gpt-6.1-sol"'));
  assert.ok(editor.includes('<option value="none">none</option>'));
  assert.ok(editor.includes('Default (high)'));
  assert.ok(!editor.includes('data-worker-clear'));
  const claudeEditor = questWorkerSettings({id:'quest-b', worker:{...base, configured:{agent:'claude', effort:'max'}, effective:{agent:'claude'}, fallback:null}});
  assert.ok(claudeEditor.includes('<option value="claude" selected>'));
  assert.ok(claudeEditor.includes('<option value="max" selected>'));
  assert.ok(!claudeEditor.includes('value="none"'));
  assert.ok(claudeEditor.includes('placeholder="opus"'));
  assert.ok(claudeEditor.includes('data-worker-clear'));
  // An invalid stored override can still be reset from the editor.
  assert.ok(questWorkerSettings({id:'quest-x', worker:{...base, configured:null, invalid:'bad agent', effective:global}}).includes('data-worker-clear'));
  const cursorEditor = questWorkerSettings({id:'quest-c', worker:{...base, configured:{agent:'cursor'}, effective:{agent:'cursor'}, fallback:null}});
  assert.ok(cursorEditor.includes('<select name="effort" disabled>'));
  assert.ok(cursorEditor.includes('Not supported'));
  // An unsaved draft survives re-rendering.
  state.workerDrafts = new Map([['quest-a', {agent:'claude', model:'draft-model', effort:''}]]);
  assert.ok(questWorkerSettings({id:'quest-a', worker:{...base, configured:null, effective:global}}).includes('value="draft-model"'));

  // Saving posts the full override with a compare-and-set value, then clears the draft.
  const posts = [];
  globalThis.post = async (path, payload) => { posts.push({path, payload}); return {worker:payload.worker||null}; };
  globalThis.toast = () => {}; globalThis.poll = async () => {};
  globalThis.FormData = class { constructor(form) { this.values = form.values } get(key) { return this.values[key] ?? null } };
  const form = {dataset:{quest:'quest-a'}, values:{agent:'claude', model:' claude-opus-5-5 ', effort:'max'}, querySelectorAll:() => []};
  state.detail = {id:'quest-a', worker:{...base, configured:{model:'old'}}};
  await saveQuestWorker(form);
  assert.deepEqual(posts[0], {path:'/api/quest/quest-a/worker', payload:{worker:{agent:'claude', model:'claude-opus-5-5', effort:'max'}, expected:{model:'old'}}});
  assert.ok(!state.workerDrafts.has('quest-a'));
  await saveQuestWorker(form, true);
  assert.deepEqual(posts[1].payload, {clear:true, expected:{model:'old'}});
  state.detail.worker.invalid = 'bad';
  await saveQuestWorker(form, true);
  assert.deepEqual(posts[2].payload, {clear:true});
  console.log('dashboard quest worker: ok');
})().catch(error => { console.error(error); globalThis.failed = true; });
`, context);
setImmediate(() => { if (context.failed) process.exitCode = 1; });
