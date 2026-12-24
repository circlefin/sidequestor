// Dream now: button rendering, disabled state, POST path, and dream_completed trail detail.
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
const names = ['queuedFor', 'attentionFor', 'dreamQueued', 'dreamButton', 'dreamNow', 'dreamDetail', 'normalizeTimeline'];
const context = {assert, console};
vm.createContext(context);
vm.runInContext(definitions.concat(names.map(declaration)).join('\n') + String.raw`
(async () => {
  const tooltip = 'Ask the agent to re-read this whole quest — context, history, watches and pending drafts — then fill gaps in what it watches, refresh stale drafts and suggest missing follow-ups. It only drafts; nothing is sent without your review.';
  globalThis.state = {selected: 'q1', control: {queued: [
    {id: 'a1', quest_id: 'q2', action_type: 'manual_instruction', instruction_kind: 'dream'},
    {id: 'a2', quest_id: 'q1', action_type: 'manual_instruction'},
  ]}};

  // Idle: enabled, labelled, with the plan's tooltip.
  let button = dreamButton('q1');
  assert.ok(button.includes('>Dream now</button>'));
  assert.ok(button.includes('data-dream-quest'));
  assert.ok(!button.includes('disabled'));
  // A styled tooltip, not title=: the Mac app's web view never shows native title tooltips.
  assert.ok(button.includes('data-tooltip="' + esc(tooltip) + '"'));
  assert.ok(button.includes('aria-description="' + esc(tooltip) + '"'));
  assert.ok(!button.includes('title='));
  assert.equal(dreamQueued('q1'), false, 'a plain instruction is not a dream');
  assert.equal(dreamQueued(''), false);

  // Another quest's dream does not disable this one; this quest's does.
  assert.equal(dreamQueued('q2'), true);
  state.control.queued.push({id: 'a3', quest_id: 'q1', instruction_kind: 'dream', status: 'executing'});
  button = dreamButton('q1');
  assert.ok(button.includes(' disabled'));
  assert.ok(button.includes('>Dream queued</button>'));
  assert.ok(button.includes('already queued'));

  // A dream sent back for review (pending_review/needs_reply) sits under attention; the
  // server still refuses a second one, so the button stays disabled.
  for (const status of ['pending_review', 'needs_reply']) {
    globalThis.state = {selected: 'q3', control: {queued: [], attention: [
      {id: 'worker-readiness:slack', detail: 'not an approval'},
      {id: 'approval:a4', quest_id: 'q3', approval: {id: 'a4', quest_id: 'q3', instruction_kind: 'dream', status}},
    ]}};
    assert.equal(dreamQueued('q3'), true, status);
    assert.ok(dreamButton('q3').includes(' disabled'), status);
    assert.equal(dreamQueued('q1'), false);
  }
  state.control.attention[1].approval.instruction_kind = undefined;
  assert.equal(dreamQueued('q3'), false, 'other reviews do not disable it');

  // Click posts to the quest's dream endpoint once and polls.
  const posts = [], toasts = [];
  let polls = 0;
  globalThis.post = async (path, payload) => { posts.push([path, payload]); return {queued: true}; };
  globalThis.poll = async () => { polls++; };
  globalThis.toast = message => toasts.push(message);
  const el = {disabled: false};
  state.selected = 'q 1/x';
  await dreamNow(el);
  assert.deepEqual(posts, [['/api/quest/q%201%2Fx/dream', undefined]]);
  assert.equal(polls, 1);
  assert.equal(el.disabled, true);
  assert.ok(toasts[0].includes('Dream queued'));

  // A disabled button never posts; a refused post re-enables it and says why.
  await dreamNow({disabled: true});
  assert.equal(posts.length, 1);
  globalThis.post = async () => { throw Error('a dream is already queued for this quest'); };
  const retry = {disabled: false};
  await dreamNow(retry);
  assert.equal(retry.disabled, false);
  assert.ok(toasts.at(-1).includes('already queued'));

  // dream_completed reads as agent work with its list of changes.
  const event = normalizeTimeline({ts: '2026-12-03T01:00:00Z', display_timestamp: '2026-12-03T01:00:00Z', event: 'dream_completed', note: 'Tidied the quest', changes: ['Added watch', '', 'Superseded draft A1']}, {id: 'q1', title: 'Quest'});
  assert.equal(event.actor, 'agent');
  assert.equal(event.action, 'dream completed');
  assert.equal(event.detail, 'Tidied the quest\n\n- Added watch\n- Superseded draft A1');
  assert.equal(dreamDetail({event: 'dream_completed'}), 'Dream pass finished.');
  assert.equal(dreamDetail({note: 'Nothing to change', changes: 'not a list'}), 'Nothing to change');
  // Other events are unchanged.
  assert.equal(normalizeTimeline({ts: 't', display_timestamp: 't', event: 'note', note: 'hello'}, {id: 'q1'}).detail, 'hello');
})().catch(error => { console.error(error); process.exitCode = 1; });
`, Object.assign(context, {process}));

// The quest page pins the button to the header's lower-right corner, level with the tabs,
// shows its tooltip on hover and keyboard focus, and clicks reach dreamNow.
assert.ok(html.includes('<div class="focus-foot">${artifactTabs(d)}${dreamButton(d.id)}</div></header>'));
// Review cards keep the risk tag and the status on one line.
assert.ok(html.includes('.attention-row .state-row{display:flex;flex-wrap:nowrap'));
assert.ok(html.includes('.attention-row .state-row>span{display:inline-block;flex:none}'));
assert.ok(html.includes('.dream-btn:hover::after,.dream-btn:focus-visible::after{opacity:1;visibility:visible}'));
assert.ok(html.includes("const dream=e.target.closest('[data-dream-quest]');if(dream){await dreamNow(dream);return}"));
