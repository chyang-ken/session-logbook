// Exercise the shipped paged search loop from index.html, without a browser.
// A search that arrives in many pages must not redraw the whole list for every page:
// redrawing hundreds of cards froze the page for up to a second each time. It draws while
// the first screenful (TIMELINE_BATCH cards; 3 here) fills, and says how far it has got.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(require('node:path').join(__dirname, '../index.html'), 'utf8');
const from = html.indexOf('function applySearchHits(hits');
const to = html.indexOf('async function load(', from);
assert.ok(from !== -1 && to !== -1, 'paged search section not found');

const pages = [];
let renders = 0;
const hit = id => ({id, snippets: [{text: id, role: 'user', term: 'x'}]});
const context = vm.createContext({
  assert, console, TIMELINE_BATCH: 3,
  state: {searchHits: {}, searchPending: false, searchHasPage: false},
  $count: {textContent: ''},
  $searchWrap: {classList: {toggle() {}, add() {}, remove() {}}},
  $list: {cards: 0, querySelector(sel) { return sel === '.card' && this.cards ? {} : null; }},
  render() {
    renders += 1;
    context.$list.cards = Object.keys(context.state.searchHits).length;
    context.$count.textContent = context.$list.cards + ' / 100 sessions'
      + (context.state.searchPending ? ' · searching older…' : '');
  },
  fetch: async url => ({ok: true, json: async () => pages.shift()}),
  displayedItems: () => ({filtered: Object.keys(context.state.searchHits)}),
  setTimeout: (fn) => setImmediate(fn),
  sessionsSignature: items => items.map(m => m.id).join(','),
  setItems(items) { context.state.items = items; },
  markLive() {}, URLSearchParams, watchFeedFooters() {},
});
const feedCode = html.slice(html.indexOf('// ---------- Paged dashboard feed ----------'),
                            html.indexOf('function displayedItems()'));
vm.runInContext(feedCode + html.slice(from, to), context);
Object.assign(context.state, {viewMode: 'timeline', sourceFilter: 'all', recentDays: 7, hideOneshot: true});
const feedPage = (cards, revision = 'a', total = cards.length) => ({cards, revision, total, source_total: total,
  next: null, hidden_suspected: 0});


(async () => {
  // Five pages, each with hits: drawn while the first screenful fills, then at the end only.
  pages.push(...[1, 2, 3, 4, 5].map(n => ({hits: [hit('s' + n)], next: n < 5 ? 'c' + n : null,
                                          searched: n * 20, total: 100})));
  const counts = [];
  const origFetch = context.fetch;
  context.fetch = async url => { counts.push(context.searchCountText(Object.keys(context.state.searchHits).length)); return origFetch(url); };
  await vm.runInContext('runPagedSearch("x", () => false)', context);
  assert.equal(renders, 4, 'three pages fill the screenful, the fourth only counts, the last draws');
  assert.equal(Object.keys(context.state.searchHits).length, 5, 'every page is kept');
  assert.equal(context.state.searchPending, false);
  // searchCountText reports matches found so far and how much of the library has been searched.
  assert.ok(counts.includes('4 matches · searching… 80%'), counts.join('\n'));
  assert.deepEqual({...context.state.searchProgress}, {searched: 100, total: 100});
  assert.equal(vm.runInContext('SEARCH_DEBOUNCE_MS', context), 450);

  // While nothing is on screen yet (an empty first page), each page redraws until a match shows.
  renders = 0; context.$list.cards = 0; context.state.searchHits = {};
  pages.push({hits: [], next: 'a'}, {hits: [], next: 'b'}, {hits: [hit('late')], next: 'c'},
             {hits: [hit('later')], next: null});
  await vm.runInContext('runPagedSearch("x", () => false)', context);
  assert.equal(renders, 4, 'empty pages redraw so the first match appears at once; then the end');

  // A newer search takes over: the old one stops without drawing.
  renders = 0;
  pages.push({hits: [hit('old')], next: 'z'});
  await vm.runInContext('runPagedSearch("x", () => true)', context);
  assert.equal(renders, 0);
  assert.equal(pages.length, 1, 'a stale search does not even send its request');
  pages.length = 0;

  // A page that fails once is tried again; the search goes on as if nothing happened.
  renders = 0; context.state.searchHits = {};
  let failures = 1;
  context.fetch = async url => {
    if (failures-- > 0) throw new TypeError('Failed to fetch');
    return {ok: true, json: async () => pages.shift()};
  };
  pages.push({hits: [hit('r1')], next: null});
  assert.equal(await vm.runInContext('runPagedSearch("x", () => false)', context), true);
  assert.equal(context.state.searchError, null);
  assert.deepEqual(Object.keys(context.state.searchHits), ['r1']);

  // A first page that fails twice: nothing to show, and the search says it failed.
  context.fetch = async () => ({ok: false, status: 500, json: async () => ({})});
  context.state.searchHits = {stale: []};
  assert.equal(await vm.runInContext('runPagedSearch("x", () => false)', context), false);
  assert.match(context.state.searchError, /500/);
  assert.equal(Object.keys(context.state.searchHits).length, 0, 'a failed first page leaves no stale matches');
  assert.equal(context.state.searchPending, false);

  // A later page that fails twice keeps the matches already drawn, and still says it failed.
  const later = [{hits: [hit('p1')], next: 'c'}];
  context.fetch = async () => later.length
    ? {ok: true, json: async () => later.shift()}
    : {ok: false, status: 503, json: async () => ({})};
  assert.equal(await vm.runInContext('runPagedSearch("x", () => false)', context), false);
  assert.deepEqual(Object.keys(context.state.searchHits), ['p1']);
  assert.match(context.state.searchError, /503/);

  // Starting a search clears the list before any request goes out, and does not wait for
  // the session list: the first request is the search itself.
  const urls = [];
  let shownAtFirstRequest = null;
  context.state.items = [{id: 'a'}];
  context.state.searchHits = {old: []};
  context.fetch = async url => {
    if (shownAtFirstRequest === null) shownAtFirstRequest = Object.keys(context.state.searchHits).length;
    urls.push(url);
    if (url.startsWith('/api/session-feed?')) return {ok: true, json: async () => feedPage(
      url.includes('since=') ? [] : [{id: 'a'}, {id: 'b'}], 'a', 2)};
    return {ok: true, json: async () => (urls.length === 1
      ? {hits: [hit('a')], next: null}
      : {hits: [hit('a'), hit('b')], next: null})};
  };
  renders = 0;
  await vm.runInContext('startSearch("x")', context);
  assert.equal(shownAtFirstRequest, 0, 'the old matches were cleared before searching');
  assert.ok(urls[0].startsWith('/api/search?'), urls.join('\n'));
  // Then the list refresh found a new session, so the newest page ran again and only the
  // new match was added (no duplicate snippet for "a").
  assert.ok(urls[1].startsWith('/api/session-feed?'), urls.join('\n'));
  assert.ok(urls[2].startsWith('/api/search?'), urls.join('\n'));
  assert.deepEqual(Object.keys(context.state.searchHits).sort(), ['a', 'b']);
  assert.equal(context.state.searchHits.a.length, 1);

  // With no new session the refresh adds no request and no redraw.
  urls.length = 0; context.state.items = [{id: 'a'}, {id: 'b'}];
  renders = 0;
  await vm.runInContext('startSearch("x")', context);
  assert.equal(urls.length, 2, urls.join('\n'));
  assert.equal(renders, 2, 'one clear, one result draw');

  // On a fresh URL, the shipped boot path starts the query before fetching the library.
  // The first card must already resolve in the item index while the full list is held.
  vm.runInContext('dashboardFeed = null', context);
  context.state.items = [];
  context.markLive = () => {};
  context.pruneCardCollapsed = () => {};
  context.state.q = 'fresh';
  const calls = [];
  let releaseFullList;
  const fullList = new Promise(resolve => { releaseFullList = resolve; });
  context.fetch = async url => {
    calls.push(url);
    if (url.startsWith('/api/session-feed?')) return fullList;
    return {ok: true, json: async () => ({hits: [hit('s')], cards: [{id: 's'}], next: null})};
  };
  const boot = html.slice(html.indexOf('// Initial load —'), html.indexOf('// ---------- Note modal'));
  Object.assign(context, {applyColLeftPct() {}, URLSearchParams, location: {search: '?q=fresh'},
                          scheduleLive() {}});
  vm.runInContext(boot, context);
  await new Promise(resolve => setImmediate(resolve));
  assert.match(calls[0], /^\/api\/search\?q=fresh&limit=20&include_cards=1$/);
  assert.equal(calls.length, 2);
  assert.ok(calls[1].startsWith('/api/session-feed?'));
  assert.equal(context.state.items[0].id, 's');
  assert.ok(context.$list.cards, 'a usable match is drawn before the full list resolves');
  releaseFullList({ok: true, json: async () => feedPage([{id: 's'}])});
  await new Promise(resolve => setImmediate(resolve));

  // Clearing a cold query while its first page is pending starts the normal list and
  // invalidates the late page. A partial set of cards must never stand in for that list.
  vm.runInContext('dashboardFeed = null', context);
  context.state.q = 'old';
  context.state.sectionClosed = new Set();
  context.state.items = [{id: 'earlier-partial'}];
  let releaseOldPage, onInput;
  const oldPage = new Promise(resolve => { releaseOldPage = resolve; });
  context.fetch = async url => url.startsWith('/api/session-feed?')
    ? {ok: true, json: async () => feedPage([{id: 'full'}])}
    : oldPage;
  context.$search = {value: '', addEventListener(name, fn) { onInput = fn; }};
  context.$searchClear = {addEventListener() {}};
  context.clearTimeout = () => {};
  context.saveUIState = () => {};
  vm.runInContext(html.slice(to, html.indexOf('// Both URL and saved queries')), context);
  const oldSearch = vm.runInContext('startSearch("old")', context);
  onInput();
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(context.state.q, '');
  assert.deepEqual(Array.from(context.state.items, item => item.id), ['full']);
  releaseOldPage({ok: true, json: async () => ({cards: [{id: 'stale'}], hits: [hit('stale')], next: null})});
  await oldSearch;
  assert.deepEqual(Array.from(context.state.items, item => item.id), ['full']);
  assert.equal(Object.keys(context.state.searchHits).length, 0);

  // Two records of one conversation that share history show a shared snippet once.
  vm.runInContext(`applySearchHits([
    {id: 'cur', conversation_current_id: 'cur', snippets: [{text: 'same words', role: 'you', term: 'x'}]},
    {id: 'old', conversation_current_id: 'cur', snippets: [{text: 'same words', role: 'you', term: 'x'},
                                                         {text: 'only here', role: 'you', term: 'x'}]}])`, context);
  assert.deepEqual(Array.from(context.state.searchHits.cur, s => s.text), ['same words', 'only here']);
  assert.equal(context.state.searchHits.cur[1].from_older_record, true);

  // Stopping a search keeps drawn matches and the cursor; resuming continues from that cursor.
  context.state.searchHits = {};
  context.state.items = [];
  context.state.q = 'keep';
  const resumeUrls = [];
  let releaseSecond;
  const secondPage = new Promise(resolve => { releaseSecond = resolve; });
  context.fetch = async url => {
    resumeUrls.push(url);
    if (resumeUrls.length === 1) {
      return {ok: true, json: async () => ({hits: [hit('k1')], next: 'cur1', searched: 20, total: 100})};
    }
    if (resumeUrls.length === 2) return secondPage;
    if (url.startsWith('/api/session-feed?')) return {ok: true, json: async () => feedPage([{id: 'k1'}, {id: 'k2'}])};
    return {ok: true, json: async () => ({hits: [hit('k2')], next: null, searched: 100, total: 100})};
  };
  const stoppedRun = vm.runInContext('(() => { const s = ++searchSeq; return runPagedSearch("keep", () => s !== searchSeq); })()', context);
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
  vm.runInContext('stopSearch()', context);
  assert.equal(context.state.searchPending, false);
  assert.equal(context.state.searchStopped, true);
  assert.equal(context.state.searchCursor, 'cur1');
  assert.deepEqual(Object.keys(context.state.searchHits), ['k1']);
  releaseSecond({ok: true, json: async () => ({hits: [hit('stale-k')], next: null})});
  assert.equal(await stoppedRun, false);
  assert.deepEqual(Object.keys(context.state.searchHits), ['k1']);
  await vm.runInContext('resumeSearch()', context);
  assert.ok(resumeUrls[2].includes('cursor=cur1'), resumeUrls.join('\n'));
  assert.deepEqual(Object.keys(context.state.searchHits).sort(), ['k1', 'k2']);
  assert.equal(context.state.searchStopped, false);
  assert.equal(context.state.searchPending, false);

  console.log('search paging frontend: all assertions passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
