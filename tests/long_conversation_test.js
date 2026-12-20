// The reader's long-conversation machinery, run from the shipped index.html against the
// vendored marked build: turn blocks, the blocks a live update keeps, raw-HTML detection, and
// what renderFoldableText draws now and leaves for later. All fixtures are invented.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const section = (start, end) => {
  const from = html.indexOf(start), to = html.indexOf(end, from);
  assert.ok(from !== -1 && to !== -1, 'section not found: ' + start);
  return html.slice(from, to);
};
const context = vm.createContext({
  assert, console,
  DOMPurify: {sanitize: s => 'SANITIZED:' + s},
  escapeHtml: s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;'),
  // The preview reads text out of a <template>; the test only needs to see which HTML it got.
  markdownPreviewText: html => 'PREVIEW(' + html + ')',
  renderConvTool: t => `<div class="conv-tool">${t.name}</div>`,
  renderConvTurn: t => t.type === 'unknown' ? '' : `<div class="conv-turn">${t.type}:${t.text}</div>`,
  _convRaw: false,
});
vm.runInContext(fs.readFileSync(path.join(root, 'vendor/marked.umd.js'), 'utf8'), context);
vm.runInContext(section('function strikethroughNeedsDoubleTilde(', 'function markdownPreviewText('), context);
vm.runInContext(section('// Folded texts not drawn yet,', '// From this many turns'), context);
vm.runInContext(section('function convTurnsHtml(', '// Redraw a single-file conversation'), context);
vm.runInContext(section('function renderFoldableText(', '// Fold thresholds per turn type'), context);
const run = s => vm.runInContext(s, context);

// Blocks: consecutive tools are one block; every block knows the turns it covers.
run(`
const turns = [{type:'user',text:'a'},{type:'tool',name:'t1'},{type:'tool',name:'t2'},
               {type:'assistant',text:'b'},{type:'unknown'},{type:'tool',name:'t3'}];
const blocks = convTurnBlocks(turns);
assert.deepEqual(blocks.map(b => [b.start, b.end]), [[0,1],[1,3],[3,4],[4,5],[5,6]]);
assert.equal(blocks[1].html, '<div class="conv-tools"><div class="conv-tool">t1</div><div class="conv-tool">t2</div></div>');
assert.equal(blocks[3].html, '', 'an unknown turn draws no element');
assert.equal(convTurnsHtml(turns), blocks.map(b => b.html).join(''));
assert.deepEqual(convTurnBlocks(turns.slice(3), 3).map(b => [b.start, b.end]), [[3,4],[4,5],[5,6]]);

// Runs of 3+ consecutive tool calls group into one expandable summary bar with error count.
const toolRun = [
  {type:'tool', name:'Bash'},
  {type:'tool', name:'Read'},
  {type:'tool', name:'Bash', is_error:true},
];
const groupedBlocks = convTurnBlocks(toolRun);
assert.equal(groupedBlocks.length, 1);
assert.ok(groupedBlocks[0].html.includes('conv-tools-grouped'));
assert.ok(groupedBlocks[0].html.includes('3 tool calls'));
assert.ok(groupedBlocks[0].html.includes('Bash ×2, Read ×1'));
assert.ok(groupedBlocks[0].html.includes('1 error'));

// A live update keeps every block before the one holding the turn before the first change.
const more = turns.concat([{type:'tool',name:'t4'}]);
assert.equal(convBlocksToKeep(blocks, turns, turns), 4, 'nothing changed: only the last block is redrawn');
assert.equal(convBlocksToKeep(blocks, turns, more), 4, 'the last tool group grows: it is redrawn');
assert.equal(convBlocksToKeep(blocks, turns, turns.concat([{type:'user',text:'c'}])), 4);
const edited = turns.map((t, i) => i === 3 ? {...t, text:'changed'} : t);
assert.equal(convBlocksToKeep(blocks, turns, edited), 1, 'a changed turn redraws from the block before it');
assert.equal(convBlocksToKeep(blocks, turns, [{type:'user',text:'other'}]), 0);
assert.ok(sameJson({a:[1,{b:2}]}, {a:[1,{b:2}]}));
assert.ok(!sameJson({a:[1,{b:2}]}, {a:[1,{b:3}]}));
assert.ok(!sameJson({a:1}, {a:1, b:undefined}));
`);

// Raw HTML anywhere in a message sends its preview through the sanitizer.
run(`
for (const text of ['plain **bold** and a [link](https://example.com)', '- item\\n- item two', '| a | b |\\n|---|---|\\n| 1 | 2 |'])
  assert.equal(markdownHasRawHtml(marked.lexer(text)), false, text);
for (const text of ['<div>block</div>', 'inline <b>bold</b> text', '- item with <i>tag</i>', '| a |\\n|---|\\n| <u>x</u> |'])
  assert.equal(markdownHasRawHtml(marked.lexer(text)), true, text);
// The lexer and parser together give exactly what marked.parse gives.
for (const text of ['# Title\\n\\npara ~~gone~~ 3~5', '1. one\\n2. two\\n\\n\\\`\\\`\\\`\\ncode\\n\\\`\\\`\\\`'])
  assert.equal(marked.parser(marked.lexer(text)), marked.parse(text));
assert.equal(lazyFoldPreview('**x**'), 'PREVIEW(' + marked.parse('**x**') + ')', 'no raw HTML: unsanitized parse');
assert.equal(lazyFoldPreview('<b>x</b>'), null, 'raw HTML: falls back to the sanitized path');
assert.equal(foldPreview('<b>x</b>'), 'PREVIEW(SANITIZED:' + marked.parse('<b>x</b>') + ')');
`);

// A short message is drawn in full; a long one draws its preview now and its full text later.
run(`
const long = 'word '.repeat(400);
assert.equal(renderFoldableText('short', 300, 300, true), '<div class="conv-text md">SANITIZED:' + marked.parse('short') + '</div>');
let out = renderFoldableText(long, 300, 300, true);
const id = out.match(/data-lazy-fold="(\\d+)"/)[1];
assert.equal(_lazyFolds.get(id), long, 'the full text waits until the fold opens');
assert.ok(out.includes('PREVIEW('), 'the exact preview is drawn now');
assert.ok(!out.includes('data-fold-summary'));
_deferFoldSummaries = true;
out = renderFoldableText(long, 300, 300, true);
_deferFoldSummaries = false;
const sid = out.match(/data-fold-summary="(\\d+)"/)[1];
assert.equal(_lazySummaries.get(sid), long, 'a very long conversation fills the preview in later');
assert.ok(out.includes('data-head="300" data-tail="300"'));
assert.ok(!out.includes('PREVIEW('));
_convRaw = true;
out = renderFoldableText(long, 300, 300, true);
_convRaw = false;
assert.ok(!out.includes('data-lazy-fold') && out.includes('conv-text raw fold-full'), 'source view is drawn whole');
assert.equal(foldSummaryInner('abcdef', 2, 2), 'ab<span class="fold-hint">⋯ 2 chars hidden · click to expand ⋯</span>ef');
`);
console.log('PASS: long conversation blocks, kept blocks, raw HTML detection, lazy folds');
