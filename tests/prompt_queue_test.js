'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const queue = html.slice(html.lastIndexOf('// ---------- Prompt Queue ----------'));
function extract(name) {
  const start = queue.indexOf('  function ' + name + '(');
  assert(start >= 0, name);
  const end = queue.indexOf('\n  }', start);
  return queue.slice(start, end + 4);
}
const storage = new Map();
// A page is one browser tab: its own memory over the shared storage.
let clock = 1e12;
function openTab() {
  const context = vm.createContext({
    now: () => clock += 1,
    localStorage: {
      getItem: key => storage.get(key) ?? null,
      setItem(key, value) {
        if (context.refuse?.includes(key)) throw Error('Synthetic quota failure');
        storage.set(key, value);
      },
    },
    toast() {}, updateSelection() {}, updateControls() {}, render() {},
    copyText(text) { context.copied = text; },
  });
  vm.runInContext(`const STORAGE_KEY = 'qq.items'; const FOLDS_KEY = 'qq.folds'; const META_KEY = 'qq.meta'; const SORT_KEY = 'qq.sort';
let selectionStart = null; let selecting = true; const selected = new Set(); Date.now = () => now();`, context);
  for (const name of ['textSignature', 'loadFoldedPositions', 'loadMeta', 'latestFirst', 'loadItems', 'storedState', 'saveMeta', 'saveItems',
    'syncItems', 'nextTime', 'commitEdit', 'newId', 'change', 'selectItem', 'copySelected']) {
    vm.runInContext(extract(name), context);
  }
  // The start-up lines themselves: the remembered order, and times for untimed snippets.
  const boot = queue.slice(queue.indexOf("  let sortBy = 'modified';"), queue.indexOf('  const selected = new Set();'));
  vm.runInContext(boot, context);
  const run = code => vm.runInContext(code, context);
  return {
    context, run,
    plain: code => JSON.parse(JSON.stringify(run(code))),
    texts: () => run('items.map(item => item.text).join("|")'),
    // Values go in as variables, never spliced into the code.
    signature(raw) { context.input = {raw}; return run('textSignature(input.raw)'); },
    add(text) {
      context.input = {text};
      return run(`change(() => { const time = nextTime();
        items.push({id: newId(), text: input.text, collapsed: false, created: time, modified: time}); })`);
    },
    edit(from, to) {
      context.input = {from, to};
      run(`{ const item = items.find(entry => entry.text === input.from);
        change(() => { item.text = input.to; });
        change(() => { commitEdit(item, input.from); }); }`);
    },
  };
}
const saved = () => JSON.parse(storage.get('qq.items'));

// A list from before times were kept: newest (last added) first. Its times are one second
// apart, end at the moment of migration, and are marked as guesses.
const legacy = ['First', 'Second\nLine', 'Third', '   '];
storage.set('qq.items', JSON.stringify(legacy));
const signature = openTab().signature(JSON.stringify(legacy));
storage.set('qq.folds', JSON.stringify({signature, positions: [1]}));
let tab = openTab();
assert.deepEqual(tab.plain('items.map(item => item.text)'), [...legacy].reverse());
assert.deepEqual(tab.plain('items.map(item => item.collapsed)'), [false, false, true, false]);
const born = tab.plain('items.map(item => [item.created, item.modified, item.guessed])');
assert(born[0][0] <= clock, 'no time in the future');
born.forEach(([created, modified, guessed], i) => {
  assert.equal(created, born[0][0] - i * 1000);
  assert.equal(modified, created);
  assert.equal(guessed, true);
});
assert.deepEqual(saved(), legacy, 'migration does not touch the texts');
// The migration happens once: later loads find the same times.
clock += 1e6;
assert.deepEqual(openTab().plain('items.map(item => [item.created, item.modified, item.guessed])'), born);

// Saving and reloading, however often, keeps every text, the stored order and the shown order.
for (let i = 0; i < 3; i++) {
  tab.run('change(() => {})');
  tab = openTab();
  assert.deepEqual(saved(), legacy);
  assert.deepEqual(tab.plain('items.map(item => item.text)'), [...legacy].reverse());
}

// Folding is not an edit: same order, same times.
tab.run('change(() => { items[1].collapsed = true; })');
tab = openTab();
assert.equal(tab.texts(), '   |Third|Second\nLine|First');
assert.deepEqual(tab.plain('items.map(item => item.collapsed)'), [false, true, true, false]);
assert.deepEqual(tab.plain('items.map(item => [item.created, item.modified, item.guessed])'), born);

// New goes on top; an edited snippet goes on top once the edit is finished.
tab.add('Fourth');
assert.equal(tab.texts(), 'Fourth|   |Third|Second\nLine|First');
tab.edit('First', 'First, edited');
assert.equal(tab.texts(), 'First, edited|Fourth|   |Third|Second\nLine');
tab = openTab();
assert.equal(tab.texts(), 'First, edited|Fourth|   |Third|Second\nLine');
assert.deepEqual(tab.plain('items.slice(0, 2).map(item => [item.modified > item.created, item.guessed])'), [[true, true], [false, false]]);
// Changed and changed back, or left blank: stays where it was.
assert.equal(tab.run('commitEdit(items[3], items[3].text)'), false);
assert.equal(tab.run('commitEdit(items[2], "was something")'), false);
assert.equal(tab.texts(), 'First, edited|Fourth|   |Third|Second\nLine');

// By time added, an edit moves nothing and a new snippet is still first. The choice is
// remembered, and what older builds read stays in order of last change.
storage.set('qq.sort', 'created');
tab = openTab();
assert.equal(tab.texts(), 'Fourth|   |Third|Second\nLine|First, edited');
tab.edit('Third', 'Third!');
assert.equal(tab.texts(), 'Fourth|   |Third!|Second\nLine|First, edited');
assert.deepEqual(saved(), ['Second\nLine', '   ', 'Fourth', 'First, edited', 'Third!']);
tab.add('Fifth');
assert.equal(openTab().texts(), 'Fifth|Fourth|   |Third!|Second\nLine|First, edited');
storage.set('qq.sort', 'modified');
tab = openTab();
assert.equal(tab.texts(), 'Fifth|Third!|First, edited|Fourth|   |Second\nLine');
tab.run('change(() => { items.splice(0, 1); })');
tab.edit('Third!', 'Third');
tab.edit('First, edited', 'First, edited again');
tab.edit('First, edited again', 'First, edited');

// Rolled back: an older build reads a plain list, newest last, with its folds. Coming
// forward again finds the times by text, and what it appended is the newest.
assert.deepEqual(saved(), ['Second\nLine', '   ', 'Fourth', 'Third', 'First, edited']);
const folds = JSON.parse(storage.get('qq.folds'));
assert.equal(folds.signature, tab.signature(storage.get('qq.items')));
assert.deepEqual(folds.positions, [0, 3]);
storage.set('qq.items', JSON.stringify(['Third', 'First, edited', 'Second\nLine', 'Fourth', 'From old build']));
tab = openTab();
assert.equal(tab.texts(), 'From old build|First, edited|Third|Fourth|Second\nLine');
assert.equal(tab.run('items.some(item => item.collapsed)'), false, 'stale fold positions are ignored');
assert.deepEqual(tab.plain('items.map(item => item.guessed)'), [true, true, true, false, true]);

// Two tabs, neither reloaded: each change lands on top of the other's instead of replacing it.
const [a, b] = [openTab(), openTab()];
a.add('From tab A');
b.add('From tab B');
b.edit('Third', 'Third, edited in B');
a.run('change(() => { items.splice(items.findIndex(item => item.text === "Fourth"), 1); })');
assert.equal(a.texts(), 'Third, edited in B|From tab B|From tab A|From old build|First, edited|Second\nLine');
assert.equal(openTab().texts(), a.texts());
b.run('syncItems()');
assert.equal(b.texts(), a.texts());
// Identical texts stay two snippets with their own identity.
a.add('Twin'); a.add('Twin');
assert.equal(new Set(openTab().plain('items.map(item => item.id)')).size, 8);

// References are numbered in the order picked, and a range runs from the first pick.
storage.clear();
storage.set('qq.items', JSON.stringify(['First', 'Second\nLine', '  ', 'Third']));
tab = openTab();
tab.run('selectItem(items[3], true, false); selectItem(items[0], true, true); copySelected()');
assert.equal(tab.context.copied, '<ref1>\nFirst\n</ref1>\n\n<ref2>\nSecond\nLine\n</ref2>\n\n<ref3>\nThird\n</ref3>');
tab.run('selected.clear(); selectItem(items[2], true, false); selectItem(items[0], true, false); copySelected()');
assert.equal(tab.context.copied, '<ref1>\nSecond\nLine\n</ref1>\n\n<ref2>\nThird\n</ref2>');
tab.run('selecting = false');
tab.context.copied = null;
tab.run('copySelected()');
assert.equal(tab.context.copied, null);

// Failing to save folds or times must not lose text that was saved.
tab.context.refuse = ['qq.folds', 'qq.meta'];
assert.equal(tab.add('Kept'), true);
assert.equal(saved().at(-1), 'Kept');
tab.context.refuse = [];
tab.run('change(() => {})');
// Text that could not be saved stays on screen when another tab saves something.
tab.context.refuse = ['qq.items'];
assert.equal(tab.run('change(() => { items[0].text = "Kept, longer"; items[0].unsaved = true; })'), false);
openTab().add('Elsewhere');
tab.run('syncItems()');
assert.equal(tab.texts(), 'Elsewhere|Kept, longer|Third|  |Second\nLine|First');
console.log('Prompt Queue order, storage compatibility, tabs, selection, and copy passed');
