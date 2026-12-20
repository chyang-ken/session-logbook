// Run the dashboard's real card label rule (cardProjectLabel in index.html) over synthetic paths.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');
const html = readFileSync(require('node:path').join(__dirname, '../index.html'), 'utf8');
const section = (from, to) => html.slice(html.indexOf(from), html.indexOf(to, html.indexOf(from)));
const context = vm.createContext({});
vm.runInContext(section('function stripWorktree(p) {', 'let _toastTimer = null;'), context);
const label = p => vm.runInContext('cardProjectLabel', context)(p);
const key = p => vm.runInContext('projectKey', context)(p);

const cases = [
  // A project directly under home is named by its folder.
  ['/Users/alice/my-app', 'my-app'],
  ['/home/alice/my-app', 'my-app'],
  // Deeper folders keep the project, then the last two folders below it.
  ['/Users/alice/my-app/packages', 'my-app · packages'],
  ['/Users/alice/my-app/packages/web/src', 'my-app · web/src'],
  ['/Users/alice/work/apps/packages/api', 'work · packages/api'],
  // Worktrees fold into the checkout they belong to, wherever the client keeps them.
  ['/Users/alice/my-app/.claude/worktrees/fix-login', 'my-app'],
  ['/Users/alice/my-app/.worktrees/T0001/tools/cli', 'my-app'],
  ['/Users/alice/work/team/.claude/worktrees/x/team/sub', 'work · team'],
  ['/Users/alice/.gemini/antigravity/worktrees/my-app/feature-x', 'my-app'],
  // Temporary folders say so and keep the folder's own name.
  ['/tmp', 'Temporary folder'],
  ['/private/tmp', 'Temporary folder'],
  ['/private/tmp/scratch-1', 'Temporary · scratch-1'],
  ['/tmp/probe/run-2', 'Temporary · run-2'],
  ['/private/var/folders/ab/cdef/T', 'Temporary folder'],
  ['/private/var/folders/ab/cdef/T/job-42', 'Temporary · job-42'],
  ['/var/folders/ab/cdef/T/tmp.x1y2', 'Temporary · tmp.x1y2'],
  // Hidden folders, home itself, paths outside home and no path at all.
  ['/Users/alice/.codex', '.codex'],
  ['/Users/alice', 'Home folder'],
  ['/', '(root)'],
  ['/opt/tools/runner', 'tools/runner'],
  ['', 'No workspace'],
  [null, 'No workspace'],
  [undefined, 'No workspace'],
];
for (const [path, expected] of cases) assert.equal(label(path), expected, String(path));

// projectKey still groups folders for the Files dialog, unchanged by the new label.
assert.equal(key('/Users/alice/my-app/.claude/worktrees/fix-login'), key('/Users/alice/my-app'));
assert.equal(key('/Users/alice/work/apps/packages/api'), 'packages/api');
console.log('card project label: all assertions passed');
