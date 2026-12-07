// Run the real paging and refresh functions with synthetic cards and controlled replies.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');
const html = readFileSync(require('node:path').join(__dirname, '../index.html'), 'utf8');
const section = (from, to) => html.slice(html.indexOf(from), html.indexOf(to, html.indexOf(from)));
const calls = [], queue = [];
const state = {items: [], sourceFilter: 'all', viewMode: 'timeline', recentDays: 7, hideOneshot: true, q: ''};
let openGroups = [], renders = 0;
const context = vm.createContext({
  assert, URLSearchParams, state, window: {innerHeight: 800},
  $list: {querySelectorAll: () => openGroups},
  setItems(items) { state.items = items; }, render() { renders++; },
  fetch: async url => {
    assert.match(url, /^\/api\/session-feed\?/);
    calls.push(new URL(url, 'http://localhost').searchParams);
    assert.ok(queue.length, 'unexpected request: ' + url);
    const page = await queue.shift();
    return {ok: true, json: async () => page};
  },
});
vm.runInContext(section('// ---------- Paged dashboard feed ----------', 'function displayedItems()'), context);
const run = expr => vm.runInContext(expr, context);
const page = (ids, revision, fields={}) => ({cards: ids.map(id => ({id})), revision, next: 'cursor',
  removed: [], total: 100, source_total: 105, hidden_suspected: 5, ...fields});
const ids = () => Array.from(state.items, card => card.id);
const group = key => ({dataset: {groupKey: key},
  getBoundingClientRect: () => ({top: 40, bottom: 200, height: 160}),
  closest: () => ({getBoundingClientRect: () => ({top: 12, bottom: 800})})});

(async () => {
  const feed = run('currentFeed()');
  queue.push(page(['a','b'], 'v1'));
  await context.syncDashboard(feed);
  context.showFeed(feed);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].get('limit'), '50');
  assert.deepEqual(ids(), ['a','b']);
  queue.push(page(['b','c'], 'v1', {next:null}));
  await context.requestFeedCards(feed, feed.root);
  assert.equal(calls.at(-1).get('cursor'), 'cursor');
  assert.deepEqual(ids(), ['a','b','c']);
  assert.equal(renders, 1);

  queue.push(page([], 'v1-newclock', {next:null}));
  assert.equal(await context.syncDashboard(feed), false, 'a clock-only revision must not redraw');
  assert.equal(calls.at(-1).get('since'), 'v1');
  assert.equal(calls.at(-1).get('loaded'), '50');
  queue.push(page(['d'], 'v2', {removed:['b'],next:null}));
  assert.equal(await context.syncDashboard(feed), true);
  context.showFeed(feed);
  assert.deepEqual(ids(), ['a','c','d']);
  queue.push(page(['replacement'], 'v9', {reset:true,next:'fresh'}));
  await context.syncDashboard(feed);
  context.showFeed(feed);
  assert.deepEqual(ids(), ['replacement']);

  // A late reply for an old source never populates the new filter.
  let resolve;
  queue.push(new Promise(r => {resolve=r;}));
  const old = context.readFeedWindow(feed, feed.root, true);
  state.sourceFilter = 'pi';
  const next = run('currentFeed()');
  queue.push(page(['pi'], 'pi1'));
  await context.syncDashboard(next);
  resolve(page(['old'], 'v9'));
  assert.equal(await old, false);
  context.showFeed(next);
  assert.deepEqual(ids(), ['pi']);
  assert.equal(calls.at(-1).get('source'), 'pi');

  // Project mode gets only the directory. Only the open, visible project's window
  // gets polled. A title change in that group still arrives with an unchanged directory.
  state.viewMode='projects';
  const project = run('currentFeed()');
  const groups=[{scope:'recent',key:'A',count:8},{scope:'archived',key:'B',count:9}];
  queue.push(page([], 'g1', {next:null,groups}));
  await context.syncDashboard(project);
  assert.equal(calls.at(-1).get('limit'), '0');
  const a = context.groupWindow(project,'recent','A'), b = context.groupWindow(project,'archived','B');
  queue.push(page(['a'], 'a1'),page(['b'], 'b1'));
  await context.requestFeedCards(project,a);
  await context.requestFeedCards(project,b);
  const at = calls.length;
  openGroups=[group('recent:A')];
  queue.push(page([], 'g2', {next:null}),page([], 'a2'));
  assert.equal(await context.syncDashboard(project), false);
  assert.deepEqual(calls.slice(at).map(c=>c.get('project')), [null,'A']);
  queue.push(page([], 'g3', {next:null}),page(['a'], 'a3'));
  assert.equal(await context.syncDashboard(project), true);
  openGroups=[group('archived:B')];
  queue.push(page([], 'g4', {next:null}),page(['b-later'], 'b2'));
  await context.syncDashboard(project);
  assert.equal(calls.at(-1).get('since'), 'b1', 'reopening catches up the closed window');
  assert.equal(queue.length, 0);
  console.log('dashboard feed frontend: all assertions passed');
})().catch(e => {console.error(e);process.exitCode=1;});
