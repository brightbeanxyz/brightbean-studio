const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const root = process.argv[2];
const template = fs.readFileSync(root + '/templates/inbox/feed.html', 'utf8');
const filter = fs.readFileSync(root + '/templates/inbox/partials/_filter_bar.html', 'utf8');
const source = template.split('function inboxController() {')[1].split('</script>')[0]
  .replace('{{ sla_config.target_response_minutes|default:"0" }}', '0')
  .replace('{% url "inbox:bulk_action" workspace_id=workspace.id %}', '/bulk/');
let current = 'all', ids = ['a','b'], listeners = {}, requests = [];
const field = {value: 'all'};
const status = {value: 'open', disabled: false};
const tabs = ['all','mine','unassigned','archive'].map(view => ({
  dataset: {inboxView: view}, active: false, aria: null,
  classList: {toggle(name, state) { assert.equal(name,'active'); this.owner.active=state; }},
  setAttribute(key, val) { assert.equal(key,'aria-current'); this.aria=val; },
  removeAttribute(key) { assert.equal(key,'aria-current'); this.aria=null; }
}));
tabs.forEach(tab => tab.classList.owner=tab);
const window = {location:{origin:'https://studio.example',pathname:'/inbox/',search:''}};
const document = {
  querySelector: selector => selector.includes('data-current-inbox-view') ? {dataset:{currentInboxView:current}} : selector.includes('status') ? status : field,
  querySelectorAll: selector => selector.includes('inbox-tab') ? tabs : ids.map(id=>({id:'msg-'+id})),
  body:{addEventListener:(n,f)=>listeners[n]=f,removeEventListener:(n)=>delete listeners[n]}
};
const c=vm.runInNewContext('function inboxController() {'+source+'\ninboxController()', {
  URL, Set, Date, console, window, document, htmx:{ajax:(...args)=>{requests.push(args);return Promise.resolve();}}
});
function active(view) {
  assert.deepEqual(tabs.filter(tab=>tab.active).map(tab=>tab.dataset.inboxView),[view]);
  assert.deepEqual(tabs.filter(tab=>tab.aria==='page').map(tab=>tab.dataset.inboxView),[view]);
  assert.equal(field.value,view);
}
function event(url) {return {detail:{target:{id:'inbox-message-list'},requestConfig:{verb:'get'},xhr:{responseURL:url}}};}
c.init(); active('all');
c.toggleAll(true); assert.equal(c.selectedCount,2);
listeners['htmx:beforeRequest'](event('https://studio.example/inbox/?view=mine&type=comment'));
assert.equal(c.selectedCount,0); assert.equal(c.listBusy,true); active('all');
current='mine'; ids=[];
listeners['htmx:afterSwap'](event('https://studio.example/inbox/?view=mine&type=comment'));
listeners['htmx:afterRequest'](event('https://studio.example/inbox/?view=mine&type=comment'));
active('mine'); assert.equal(c.visibleIds.length,0); assert.equal(c.listBusy,false);
c.refreshList(); assert.equal(requests[0][1],'/inbox/?view=mine&type=comment');
current='unassigned'; ids=['c'];
listeners['htmx:afterSwap'](event('https://studio.example/inbox/?view=unassigned&q=hello'));
active('unassigned'); c.toggleAll(true); assert.equal(c.selectedCount,1);
current='archive'; ids=['d'];
listeners['htmx:afterSwap'](event('https://studio.example/inbox/?view=archive'));
active('archive'); assert.equal(status.disabled,true); assert.equal(status.value,'');
c.toggleAll(true); assert.equal(c.selectedCount,1);
current='all'; window.location.search='?view=all';
listeners['htmx:historyRestore'](); active('all'); assert.equal(c.selectedCount,0); assert.equal(status.disabled,false);
assert.equal(c.lastFeedUrl,'/inbox/?view=all');
assert.equal((template.match(/hx-include="#inbox-filters input:not\(\[name='view'\]\),#inbox-filters select"/g)||[]).length,3);
assert.equal((filter.match(/hx-include="#inbox-filters"/g)||[]).length,5);
assert.ok(filter.includes('name="view" value="{{ current_view }}"'));
assert.equal((filter.match(/hx-push-url="true"/g)||[]).length,5);
async function testAdvance() {
  c.activeMessageId='b'; c.visibleIds=['a','b','c'];
  c.refreshList=async()=>{c.visibleIds=['a','c'];};
  c.clearDetail=()=>{c.activeMessageId=null;};
  document.getElementById=id=>({dataset:{detailUrl:'/detail/'+id}});
  c.selectMessage=(id,url)=>{assert.equal(url,'/detail/msg-'+id); c.activeMessageId=id;};
  await c.refreshAfterStatus(true); assert.equal(c.activeMessageId,'c');
  c.activeMessageId='c'; c.refreshList=async()=>{c.visibleIds=[];};
  await c.refreshAfterStatus(true); assert.equal(c.activeMessageId,null);
  c.activeMessageId='a'; c.visibleIds=['a','b'];
  c.refreshList=async()=>{c.visibleIds=['b'];};
  await c.refreshAfterStatus(false); assert.equal(c.activeMessageId,null);
  c.destroy(); assert.equal(Object.keys(listeners).length,0);
  console.log('Queue selection, archive, restore, history and Archive & next passed');
}
testAdvance().catch(error=>{console.error(error); process.exitCode=1;});
