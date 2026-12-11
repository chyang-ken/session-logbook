// The page's Markdown-insensitive matching (index.html) against the shared case table, which
// tests/test_markdown_plain_frontend.py also runs through the Python matcher.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '../index.html'), 'utf8');
const from = html.indexOf('// ---------- Markdown-insensitive matching ----------');
const to = html.indexOf('function highlightTerms(', from);
assert.ok(from !== -1 && to !== -1, 'matching section not found');
const context = vm.createContext({});
vm.runInContext(html.slice(from, to), context);
const {cases} = JSON.parse(fs.readFileSync(path.join(__dirname, 'markdown_plain_cases.json'), 'utf8'));
for (const [text, needle, expected] of cases) {
  context.text = text; context.needle = needle;
  assert.equal(vm.runInContext('hasIgnoringMarkdown(text, needle)', context), expected, JSON.stringify([text, needle]));
  const spans = vm.runInContext('findIgnoringMarkdown(text, needle)', context);
  assert.equal(spans.length > 0, expected, 'find agrees with has: ' + JSON.stringify([text, needle]));
  for (const [a, z] of spans) {
    // A span starts and ends on a character of the needle, so marking it covers the phrase.
    assert.equal(text[a].toLowerCase(), needle[0], JSON.stringify([text, needle, a]));
    assert.equal(text[z - 1].toLowerCase(), needle[needle.length - 1], JSON.stringify([text, needle, z]));
  }
}
// Several matches in one text, as written and split, in order and without overlap.
context.text = 'ab a*b a**b ab'; context.needle = 'ab';
assert.deepEqual(JSON.parse(JSON.stringify(vm.runInContext('findIgnoringMarkdown(text, needle)', context))),
                 [[0, 2], [3, 6], [7, 11], [12, 14]]);
console.log('ok', cases.length, 'cases');
