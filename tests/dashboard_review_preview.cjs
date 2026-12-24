// Exercise the shipped dashboard functions without adding a DOM dependency.
process.env.TZ = 'America/New_York'; // Fixed zone for localStamp.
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
const definitions = ['esc', 'ago', 'safeUrl'].map(name => html.split('\n').find(line => line.startsWith(`const ${name}=`)));
const names = ['renderBuild', 'technicalReview', 'reviewBoilerplate', 'reviewPlain', 'reviewSentence', 'clipText', 'reviewTo', 'reviewHeadline', 'reviewRisk', 'localStamp', 'stampAttrs', 'cardStamp', 'ageMarkup', 'attentionFor', 'questReviewPreview', 'attentionRow', 'stateLabel', 'mdInline', 'markdown', 'reviewPreview', 'setReviewMode', 'approvalCard', 'targetText', 'reviewDestination', 'reviewMessageCopy', 'reviewAlert', 'conversation', 'actionNoun', 'pill', 'actionLabel', 'setValue', 'captureUi', 'captureFocus', 'restoreUi', 'approvalAction', 'updateCheckMessage', 'dispatchTarget', 'renderSubhead', 'renderPool', 'cancellationDetails', 'renderAudit', 'briefingPrompt', 'briefingEmptyState', 'createBriefingQuest', 'renderBriefings'];
const context = {assert, URL, console, Element: class {}};
vm.createContext(context);
definitions.push(html.split('\n').find(line=>line.startsWith("Object.defineProperty(Element.prototype,'htmlOnce'")));
vm.runInContext(definitions.concat(names.map(declaration)).join('\n') + String.raw`
(async () => {
  globalThis.location={href:'https://dashboard.example/'};
  assert.ok(updateCheckMessage({status:'available',update:{latest:'0.1.54'}}).includes('0.1.54'));
  // Review headline: summary, then context, then cleaned draft, then destination.
  const slackTarget={channel_id:'C1',channel_name:'ops-alerts',thread_ts:'1.2'};
  const legacy={id:'l1',action_type:'slack_message',target:slackTarget,context:'Draft only because allow_send is false. Dana asked for the Q3 numbers.',message_text:'Hi',risk_reason:''};
  assert.equal(reviewHeadline(legacy),'→ #ops-alerts · thread · Dana asked for the Q3 numbers.');
  assert.equal(reviewHeadline({...legacy,summary:'  Reply to Dana\n with the deck '}),'→ #ops-alerts · thread · Reply to Dana with the deck');
  assert.equal(reviewHeadline({...legacy,summary:'',context:'allow_send is false; draft-only.'}),'→ #ops-alerts · thread · Hi');
  assert.equal(reviewHeadline({target:{channel_id:'C9'},context:'',message_text:'<@U123|dana> see <#C456|launch> and <https://example.com/x?a=1|the doc> <!here> *now* &amp; <@W9>'}),
    '→ C9 · @dana see #launch and the doc @here now & @user');
  assert.equal(reviewHeadline({target:{channel_id:'C9',audience:'Dana (DM)'},message_text:''}),'→ Dana (DM)');
  assert.equal(reviewHeadline({target:{channel_id:'C9'},message_text:''}),'→ C9');
  // Legacy channel-only targets keep their destination ahead of the context.
  assert.equal(reviewHeadline({target:{channel_id:'C9',thread_ts:'1.2'},context:'Dana asked.'}),'→ C9 · thread · Dana asked.');
  assert.equal(reviewHeadline({target:{surface:'gmail',recipients:{to:['a@example.com','b@example.com']}},message_text:'Hello.'}),'→ a@example.com, b@example.com · Hello.');
  assert.equal(reviewHeadline({target:{to:'x@example.com',subject:'Deck'},context:'## Why\n\n- Partner asked twice. Second line.'}),'→ x@example.com · Partner asked twice.');
  assert.equal(reviewHeadline({}),'No target recorded');
  assert.ok(reviewHeadline({summary:'x'.repeat(400)}).length<=160);
  // Risk reason is a badge, hidden when it is only draft-only boilerplate.
  assert.equal(reviewRisk({risk_reason:'Draft only: allow_send is false.'}),'');
  assert.equal(reviewRisk({}),'');
  const risk=reviewRisk({risk_reason:'allow_send is off. Mentions <b>pricing</b> to "Acme".'});
  assert.ok(risk.includes('class="pill risk review-risk"'),risk);
  assert.ok(risk.includes('>Mentions &lt;b&gt;pricing&lt;/b&gt; to &quot;Acme&quot;.<'),risk);
  assert.ok(!risk.includes('<b>'),risk);
  // Escaping: hostile summary and destination never become markup.
  const hostile={id:'x"><img>',action_type:'slack_message',status:'pending_review',created_at:'2026-12-03T15:11:00Z',
    summary:'<img src=x onerror=alert(1)>',target:{channel_id:'C1',channel_name:'"><script>'},risk_reason:'<script>alert(1)</script>'};
  const hostileRow=attentionRow(hostile);
  assert.ok(!/<img|<script/.test(hostileRow),hostileRow);
  assert.ok(hostileRow.includes('&lt;img src=x onerror=alert(1)&gt;'),hostileRow);
  assert.ok(attentionRow({...legacy,risk_reason:'Draft only.'}).includes('Dana asked for the Q3 numbers.'));
  assert.ok(!attentionRow({...legacy,risk_reason:'Draft only.'}).includes('pill risk'));
  assert.ok(attentionRow({...legacy,risk_reason:'Touches pricing.'}).includes('>Touches pricing.<'));
  assert.ok(attentionRow({...legacy,status:'reviewed'},true).includes('Dana asked for the Q3 numbers.'));
  assert.ok(attentionRow({...legacy,processing_error:'channel_not_found',risk_reason:'Touches pricing.'}).includes('channel_not_found'));
  // Quest list: newest pending review plus "+N more".
  globalThis.state={control:{attention:[
    {kind:'review',quest_id:'q1',approval:{...legacy,id:'old',summary:'Older draft',created_at:'2026-12-01T00:00:00Z'}},
    {kind:'review',quest_id:'q1',approval:{...legacy,id:'new',summary:'Newest draft',created_at:'2026-12-03T00:00:00Z'}},
    {kind:'review',quest_id:'q1',approval:{...legacy,id:'mid',summary:'Middle draft',created_at:'2026-12-02T00:00:00Z'}},
    {kind:'review',quest_id:'q1',approval:{...legacy,id:'queued',status:'reviewed',summary:'Queued',created_at:'2026-12-04T00:00:00Z'}},
    {kind:'quest_health',quest_id:'q1',detail:'health'},
    {kind:'review',quest_id:'q2',approval:{...legacy,id:'solo',created_at:'2026-12-03T00:00:00Z'}}]}};
  assert.equal(questReviewPreview('q1'),'→ #ops-alerts · thread · Newest draft +2 more');
  assert.equal(questReviewPreview('q2'),'→ #ops-alerts · thread · Dana asked for the Q3 numbers.');
  assert.equal(questReviewPreview('q3'),'');
  // Local time with timezone name, fixed to America/New_York above.
  const plain=s=>s.replace(/\s/g,' ');
  assert.equal(plain(localStamp('2026-12-03T15:11:00Z','en-US')),'Dec 3, 10:11 AM EST');
  assert.equal(plain(localStamp(Date.parse('2026-07-03T15:11:00Z'),'en-US')),'Jul 3, 11:11 AM EDT');
  assert.equal(localStamp(''),'');assert.equal(localStamp(null),'');assert.equal(localStamp('not a date'),'');
  const age=ageMarkup('2026-12-03T15:11:00Z','card-age');
  assert.ok(age.startsWith('<time class="card-age" datetime="2026-12-03T15:11:00.000Z" title="'),age);
  assert.ok(age.includes('data-relative-ts="2026-12-03T15:11:00Z"'),age);
  assert.equal(ageMarkup(undefined),'<time class="time" data-relative-ts=""></time>');
  const stamped=cardStamp('2026-12-03T15:11:00Z');
  assert.ok(stamped.includes('<time datetime="2026-12-03T15:11:00.000Z"'),stamped);
  assert.ok(stamped.includes('</time> · <span data-relative-ts="2026-12-03T15:11:00Z">'),stamped);
  assert.equal(cardStamp(null),'<span class="card-age"><span data-relative-ts=""></span></span>');
  const fullCard=approvalCard({...legacy,summary:'Reply <b>Dana</b>',created_at:'2026-12-03T15:11:00Z',available_actions:[]});
  assert.ok(fullCard.includes('<p class="review-headline">→ #ops-alerts · thread · Reply &lt;b&gt;Dana&lt;/b&gt;</p>'),fullCard);
  assert.ok(fullCard.includes(stamped),fullCard);
  assert.ok(updateCheckMessage({status:'current'}).includes('latest stable'));
  assert.ok(updateCheckMessage({status:'rate_limited',retry_after:42}).includes('42s'));
  assert.ok(updateCheckMessage({status:'failed'}).includes('failed'));
  globalThis.watchTime=()=>'';
  assert.equal(reviewDestination({target:{action:'quest_setup'},quest_title:'Launch'}).value,'Launch');
  const linkedReview=approvalCard({id:'links',action_type:'slack_message',target:{channel_id:'C123'},link_url:'https://example.com/destination',source_url:'https://example.com/source',available_actions:[]});
  assert.ok(linkedReview.includes('href="https://example.com/destination" target="_blank" rel="noopener">Open destination'));
  assert.ok(linkedReview.includes('href="https://example.com/source" target="_blank" rel="noopener">Open Source'));
  assert.ok(linkedReview.indexOf('Open destination')<linkedReview.indexOf('Prior context'));
  assert.ok(approvalCard({target:{},available_actions:[]}).includes('Source link not recorded'));

  globalThis.restoreFocus=()=>{};
  globalThis.CSS={escape:x=>x};
  const tip={},timing={};
  const subhead={innerHTML:'',dataset:{},removeAttribute(){},setAttribute(){},querySelector:()=>timing};
  globalThis.$=s=>s==='#dispatch-tip'?tip:subhead;
  globalThis.state={control:{attention:[{id:'worker-readiness:slack',detail:'Claude Slack MCP needs reconnection. Run sq setup.'}]}};
  renderSubhead('live',null,{});
  assert.ok(subhead.innerHTML.includes('run <code>sq --workspace . setup</code> from this workspace’s folder'));
  state.control.workspace={path:"/Users/me/new workspace's folder"};
  renderSubhead('live',null,{});
  assert.ok(subhead.innerHTML.includes(esc("sq --workspace '/Users/me/new workspace'\"'\"'s folder' setup")));
  assert.ok(subhead.innerHTML.includes('from any folder'));
  state.control.attention=[];
  const activeTargets=['quest-alpha','quest-<beta>&'];
  renderSubhead('dispatching',null,{targets:[...activeTargets,'reactions']});
  assert.ok(subhead.innerHTML.includes('Workers handling 2 quests'));
  assert.ok(!subhead.innerHTML.includes('beta'));
  assert.ok(tip.innerHTML.includes('<code>quest-&lt;beta&gt;&amp;</code>'));
  const rotate=subhead.onanimationiteration, nameNode={};
  renderSubhead('dispatching',null,{targets:[...activeTargets,'reactions']});
  assert.equal(subhead.onanimationiteration,rotate);
  rotate({animationName:'quest-fade',target:nameNode});
  assert.equal(nameNode.textContent,activeTargets[1]);
  rotate({animationName:'quest-fade',target:nameNode});
  assert.equal(nameNode.textContent,activeTargets[0]);
  renderSubhead('dispatching',null,{targets:['quest-alpha']});
  assert.equal(subhead.onanimationiteration,null);
  assert.ok(timing.textContent.includes('heartbeat'));
  for(const phase of ['worker_stale','worker_overdue']){
    renderSubhead(phase,null,{targets:activeTargets});
    assert.equal(tip.innerHTML,'');
    assert.ok(subhead.innerHTML.includes('<code class="dispatch-target">quest-alpha</code> <code class="dispatch-target">quest-&lt;beta&gt;&amp;</code>'));
  }
  renderSubhead('dispatching',null,{targets:[]});
  assert.ok(subhead.textContent.includes('an unreported target'));
  const holdsEl=new Element(),rowsEl=new Element();
  globalThis.$=s=>s==='#pool-holds'?holdsEl:s==='#pool-rows'?rowsEl:subhead;
  renderPool({configured:8,active:activeTargets.map(target=>({target,wait_ms:10,run_id:'run'}))});
  assert.equal((rowsEl.innerHTML.match(/<code class="dispatch-target">/g)||[]).length,2);
  assert.ok(rowsEl.innerHTML.includes('quest-&lt;beta&gt;&amp;</code>'));
  renderPool({configured:8,total_checks:39,remaining_checks:33});
  assert.equal(subhead.textContent,'0 of 8 quest workers active · 0 dispatches queued · 0 dispatches held for review · 6 of 39 quests checked this scan');
  renderPool({configured:8,active:[{target:'quest-a'},{target:'reactions'}],queue:[{target:'quest-b'}],holds:[{target:'quest-c'}]});
  assert.equal(subhead.textContent,'1 of 8 quest workers active · Processing reactions · 1 dispatch queued · 1 dispatch held for review');
  assert.ok(holdsEl.innerHTML.includes('role="tooltip"'));
  assert.ok(!holdsEl.innerHTML.includes('hold-command'));
  const held={target:'quest-<unsafe>',run_id:'run-6',reason:'Missing <ack>',next:'Compare history',release_command:'python3 <file> --reconciled'};
  renderPool({configured:10,holds:[held]});
  assert.ok(subhead.title.includes('Missing <ack>'));
  assert.ok(holdsEl.innerHTML.includes('Missing &lt;ack&gt;'));
  assert.ok(holdsEl.innerHTML.includes('Compare history'));
  assert.ok(holdsEl.innerHTML.includes('&lt;file&gt; --reconciled'));
  assert.ok(!holdsEl.innerHTML.includes('<unsafe>'));
  holdsEl.innerHTML='still open';
  renderPool({configured:10,holds:[held],queue:[{target:'quest-x'}]});
  assert.equal(holdsEl.innerHTML,'still open');
  renderPool({configured:10,slots:8});
  assert.equal(holdsEl.innerHTML,'');
  assert.equal(subhead.title,'');
  assert.ok(subhead.textContent.startsWith('0 of 8 quest workers active · Next scan limit 10'));
  const historyPanels={};
  globalThis.surfaceBadge=()=>'';
  globalThis.$=s=>historyPanels[s]||(historyPanels[s]={});
  state.control.history={approvals:[{id:'retired',status:'cancelled',cancel_reason:'Already <sent>',available_actions:['undo']}]};
  renderAudit();
  assert.ok(historyPanels['#approval-history'].htmlOnce.includes('Already &lt;sent&gt;'));
  assert.ok(historyPanels['#approval-history'].htmlOnce.includes('Source not recorded'));
  const cancelledBy=actor=>cancellationDetails({status:'cancelled',cancelled_by:actor});
  assert.ok(cancelledBy({kind:'dashboard'}).includes('Dashboard reviewer'));
  assert.ok(cancelledBy({kind:'worker',target:'<quest>',run_id:'run-9'}).includes('Dispatch worker · &lt;quest&gt; · run-9'));
  assert.ok(cancelledBy({kind:'system'}).includes('Automatic cleanup'));
  assert.ok(cancelledBy({kind:'cli'}).includes('Command line'));
  assert.equal(cancellationDetails({status:'pending_review',cancelled_by:{kind:'worker'}}),'');
  assert.ok(historyPanels['#approval-history'].htmlOnce.includes('data-history-action="undo"'));
  globalThis.$=()=>subhead;
  const savedState=state,savedDollar=$;let buildWrites=0;
  const chip=new Element();chip.classList={toggle(){}};chip.dataset={};chip.removeAttribute=()=>{};
  Object.defineProperty(chip,'innerHTML',{set(value){buildWrites++;this.markup=value}});
  globalThis.updateCheckPending=false;globalThis.$=()=>chip;
  globalThis.state={control:{build:{version:'0.2.8.dev0'}}};
  renderBuild();renderBuild();assert.equal(buildWrites,1,'stable build polling preserves button nodes/focus');
  state.control.build.update={latest:'0.2.9'};renderBuild();assert.equal(buildWrites,2);
  globalThis.state=savedState;globalThis.$=savedDollar;
  const original='## Proposal\n\n**Read this**\n\n- First\n- Second';
  const spec={id:'a',quest_id:'q',action_type:'file_edit',message_text:original,context:'## Why\n\nA reason',available_actions:['review','revise']};
  const markup=approvalCard(spec);
  assert.ok(markup.includes('>Execute</button>'));assert.ok(!markup.includes('data-close-review>Cancel'));assert.ok(markup.includes('Queue this reviewed action'));
  for(const [mode,label] of Object.entries({headless:'Agent repair proposed',interactive:'Setup or sign-in needed',uncertain:'Cause needs investigation'})){
    assert.ok(approvalCard({...spec,action_type:'remote_request',target:{action:'health_repair',repair_mode:mode}}).includes(label));
  }
  assert.ok(approvalCard({...spec,action_type:'remote_request',target:{action:'health_repair',repair_mode:'uncertain'}}).includes('Approval queues an agent check'));
  assert.ok(approvalCard({...spec,action_type:'remote_request',target:{action:'sidequestor_upgrade',version:'9.0'}}).includes('Independent upgrade after approval'));
  assert.ok(markup.includes('data-review-mode="preview"'));
  assert.ok(markup.includes('<h2>Proposal</h2>'));
  assert.ok(markup.includes('<h2>Why</h2>'));
  assert.ok(markup.includes('source" hidden'));
  assert.ok(approvalCard({...spec,available_actions:[]}).includes('View source'));
  assert.ok(approvalCard({...spec,action_type:'slack_message'}).includes('sent using the source text'));
  // The approval pins one file's bytes, so the reviewer must see which file it is.
  const upload=approvalCard({id:'u',quest_id:'q',action_type:'remote_request',message_text:'Q3 numbers',available_actions:['review'],
    target:{surface:'slack',action:'file_upload',channel_id:'C1',thread_ts:'1.2',file:'/Users/me/q3<b>.pdf',filename:'q3<b>.pdf',size:2048,sha256:'ab'}});
  assert.ok(upload.includes('q3&lt;b&gt;.pdf (2048 bytes)'), upload);
  assert.ok(upload.includes('/Users/me/q3&lt;b&gt;.pdf'), upload);
  assert.ok(upload.includes('C1 · thread 1.2'), upload);
  // A reply approval shows the resolved To/Cc audience, including original recipients.
  const reply=approvalCard({id:'r',quest_id:'q',action_type:'remote_request',message_text:'Deck attached',available_actions:['review'],
    target:{surface:'gmail',action:'reply_all',message_id:'m-9',cc:['new@example.com'],recipients:{to:['alice@example.com'],cc:['bob@example.com','new@example.com']},remove:['old@example.com'],attachments:[{path:'/Users/me/deck.pdf',size:9,sha256:'ab'}],html:false}});
  assert.ok(reply.includes('Gmail reply-all'), reply);
  assert.ok(reply.includes('message m-9 · to alice@example.com · cc bob@example.com · cc new@example.com · remove old@example.com · attach /Users/me/deck.pdf (9 bytes)'), reply);
  assert.ok(reviewPreview('').includes('No proposed content.'));
  assert.ok(reviewPreview('plain text').includes('<p>plain text</p>'));
  assert.ok(!reviewPreview('<img src=x onerror=alert(1)>').includes('<img'));
  assert.ok(!reviewPreview('[bad](javascript:alert(1))').includes('href='));
  assert.ok(reviewPreview('*Slack bold* and ~removed~ <https://example.com|source>').includes('<strong>Slack bold</strong>'));
  assert.ok(reviewPreview('*Slack bold* and ~removed~ <https://example.com|source>').includes('<del>removed</del>'));
  assert.ok(reviewPreview('~~~\n  indented <script>\n~~~').includes('  indented &lt;script&gt;'));
  const sourceUrl='https://github.com/smathison_crcl/solutions-engineering/issues/346';
  const issueRepo='smathison_crcl/solutions-engineering';
  const screenshotCard=approvalCard({...spec,target:{repo:issueRepo,issue:346},
    context:'Issue #346 ('+sourceUrl+') was filed.',message_text:'Review #346 separately from #345.',
    risk_reason:'See '+sourceUrl});
  assert.ok(screenshotCard.includes('href="'+sourceUrl+'"'));
  assert.ok(screenshotCard.includes('href="https://github.com/'+issueRepo+'/issues/345"'));
  assert.ok(reviewPreview('[Issue #346]('+sourceUrl+')').includes('>Issue #346</a>'));
  assert.ok(!reviewPreview('No known repository: #345').includes('href='));
  const backtick=String.fromCharCode(96);
  assert.ok(!reviewPreview(backtick+sourceUrl+backtick).includes('href='));
  assert.ok(!reviewPreview(backtick+'#345'+backtick,issueRepo).includes('href='));
  assert.ok(reviewPreview('See ('+sourceUrl+').').includes('>'+sourceUrl+'</a>).'));
  assert.ok(reviewPreview('See https://example.com/page_(section).').includes('href="https://example.com/page_(section)"'));
  const query=reviewPreview('https://example.com/?a=1&b=2');
  assert.ok(query.includes('href="https://example.com/?a=1&amp;b=2"'));
  assert.ok(!query.includes('&amp;amp;'));
  assert.ok(reviewPreview('[Source](https://example.com/?a=1&b=2)').includes('href="https://example.com/?a=1&amp;b=2"'));
  // Briefings use markdown() directly: raw link labels and URLs escape exactly once.
  for(const [label,escaped] of [["Ant's",'Ant&#39;s'],['R&D','R&amp;D'],['"quoted"','&quot;quoted&quot;'],['&amp;','&amp;amp;'],['<img src=x onerror=alert(1)>','&lt;img src=x onerror=alert(1)&gt;']]){
    const source='['+label+'](https://example.com/)';
    const anchor='<a href="https://example.com/" target="_blank" rel="noopener">'+escaped+'</a>';
    assert.equal(mdInline(source),anchor);
    assert.equal(markdown(source),'<p>'+anchor+'</p>');
  }
  assert.equal(mdInline("Ant's"),'Ant&#39;s');
  assert.equal(mdInline('[Query](https://example.com/?q=one&two=2)'),'<a href="https://example.com/?q=one&amp;two=2" target="_blank" rel="noopener">Query</a>');
  assert.ok(!markdown('[bad](javascript:alert(1))').includes('href='));
  assert.ok(!markdown('[bad](data:text/html,<svg/onload=alert(1)>)').includes('href='));
  assert.equal(mdInline(backtick+"[Ant's](https://example.com/)"+backtick),'<code>[Ant&#39;s](https://example.com/)</code>');
  assert.ok(!reviewPreview('<img onerror=alert(1)> [bad](javascript:alert(1))').includes('<img'));
  assert.ok(!reviewPreview('[bad](javascript:alert(1))').includes('href='));
  assert.equal((reviewPreview('[Source]('+sourceUrl+')').match(/<a /g)||[]).length,1);
  assert.ok(!reviewPreview('#345','../../evil').includes('href='));

  const onboarding=briefingEmptyState();
  assert.ok(onboarding.includes('Your first briefing starts with a quest.'));
  assert.ok(onboarding.includes('data-briefing-create="daily"'));
  assert.ok(onboarding.includes('data-briefing-create="once"'));
  assert.ok(briefingPrompt('daily').includes('Confirm my sources and timezone'));
  assert.ok(briefingPrompt('once').includes('state/briefs/'));
  assert.ok(briefingPrompt('once').includes('do not post or email'));
  const briefingElements={};let dialogOpened=false,focused=false;
  globalThis.$=s=>briefingElements[s]||(briefingElements[s]={value:'',textContent:'',showModal(){dialogOpened=true},focus(){focused=true}});
  createBriefingQuest('daily');
  assert.ok(dialogOpened&&focused);
  assert.equal(briefingElements['#quest-prompt'].value,briefingPrompt('daily'));
  assert.equal(briefingElements['#quest-priority'].value,'normal');
  globalThis.state={briefs:[],briefsLoading:false,briefsError:''};
  renderBriefings();
  assert.equal(briefingElements['#brief-reader'].htmlOnce,onboarding);
  state.briefsError='Request failed';renderBriefings();
  assert.ok(!briefingElements['#brief-reader'].htmlOnce.includes('Create a morning'));

  function makeCard(readOnly=false) {
    const field={value:original,hidden:true,readOnly,scrollTop:0};
    const preview={hidden:false,htmlOnce:''};
    const toggle={textContent:'',setAttribute(k,v){this[k]=v}};
    const note={value:'',scrollTop:0};
    const status={};
    return {dataset:{card:'a',reviewMode:'preview'},field,preview,toggle,note,
      querySelector(s){return {'[data-message]':field,'[data-message-preview]':preview,'[data-review-mode]':toggle,'[data-note]':note,'[data-card-status]':status}[s]||null}};
  }
  let card=makeCard();
  setReviewMode(card,true);
  assert.equal(card.field.hidden,false);
  assert.equal(card.preview.hidden,true);
  assert.equal(card.toggle['aria-pressed'],'true');
  const edited='## Updated\n\n- Unsaved';
  card.field.value=edited;
  setReviewMode(card,false);
  assert.ok(card.preview.htmlOnce.includes('<h2>Updated</h2>'));
  assert.equal(card.field.value,edited);
  assert.equal(card.toggle.textContent,'Edit');
  card.dataset.reviewRepo=issueRepo;card.field.value='Review #345 and '+sourceUrl;
  setReviewMode(card,false);
  assert.ok(card.preview.htmlOnce.includes('href="https://github.com/'+issueRepo+'/issues/345"'));
  assert.equal(card.field.value,'Review #345 and '+sourceUrl); // Render only; never rewrite the approved body.
  card.field.value=edited;
  const readonly=makeCard(true);
  setReviewMode(readonly,false);
  assert.equal(readonly.toggle.textContent,'View source');
  assert.equal(readonly.field.readOnly,true);

  // Simulate a poll rebuilding the DOM from the stale server draft.
  globalThis.state={selected:null};
  globalThis.document={activeElement:null};
  const surfaces={};
  globalThis.$=s=>surfaces[s]||(surfaces[s]={scrollTop:0,classList:{contains:()=>false}});
  globalThis.$$=s=>s==='[data-card]' || s==='[data-card="a"]'?[card]:[];
  for(const source of [false,true]) {
    setReviewMode(card,source);
    card.field.scrollTop=48;
    card.note.value='Keep this note';
    const saved=captureUi();
    card=makeCard();
    restoreUi(saved);
    assert.equal(card.field.value,edited);
    assert.equal(card.note.value,'Keep this note');
    assert.equal(card.field.scrollTop,48);
    assert.equal(card.dataset.reviewMode,source?'source':'preview');
    assert.ok(card.preview.htmlOnce.includes('<h2>Updated</h2>'));
  }
  let sent;
  globalThis.post=async (path,payload)=>{sent={path,payload};return {}};
  globalThis.closeReviewDialog=()=>{};
  globalThis.toast=()=>{};
  globalThis.poll=async()=>{};
  card.note.value='';
  card.field.value='  '+edited+'  ';
  setReviewMode(card,false);
  await approvalAction({closest:()=>card,dataset:{approvalAction:'review'}});
  assert.equal(sent.path,'/api/review/a');
  assert.equal(sent.payload.message_text,edited); // Existing trim behavior.
  assert.ok(!sent.payload.message_text.includes('<h2>'));
  card.field.value='  ';
  await approvalAction({closest:()=>card,dataset:{approvalAction:'review'}});
  assert.equal(Object.hasOwn(sent.payload,'message_text'),false);
})().catch(error=>{console.error(error);globalThis.failed=true});
`, context);
// Async approvalAction runs through a few resolved promises.
setImmediate(() => { if (context.failed) process.exitCode = 1; });
