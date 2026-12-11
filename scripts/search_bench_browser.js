// Browser half of scripts/search_bench.py: what a person waits for in the page.
//
// Run it in the session's registered browser tool (Chrome DevTools), on the dashboard
// ("/") of the build being measured - the live service or a preview on a copied state:
//   1. evaluate the output of `python3 scripts/search_bench.py browser-config` in the page
//      (it sets window.__searchBench: the fixed queries and the longest session);
//   2. evaluate this file (evaluate_script with sourcePath), saving the result to a file;
//   3. `python3 scripts/search_bench.py record <file> --label <what was measured>`.
// The page and its search must be idle when it starts. It takes a few minutes.
//
// Scenarios it reports, per query id, in seconds:
//   browser-first-card  typing a query to the first result card (or the empty state) drawn
//   browser-done        typing a query to the search finishing (every page fetched)
//   reader-find         reader find on the longest conversation: the find itself, with marks
async () => {
  const config = window.__searchBench;
  if (!config || !Array.isArray(config.queries)) return {error: 'run search_bench.py browser-config in the page first'};
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const searching = () => document.querySelector('.search-wrap')?.classList.contains('searching');
  const input = document.querySelector('#search');
  const result = {scenarios: {'browser-first-card': {}, 'browser-done': {}, 'reader-find': {}},
                  context: {url: location.origin, cards: document.querySelectorAll('#list .card').length,
                            userAgent: navigator.userAgent.slice(0, 80)}};

  async function settle() {
    // Clear the box and wait for the normal list (search idle, no query).
    input.value = '';
    input.dispatchEvent(new Event('input', {bubbles: true}));
    for (let i = 0; i < 300 && (searching() || state.q); i++) await sleep(100);
    await sleep(500);
  }

  for (const {id, q} of config.queries) {
    await settle();
    input.value = q;
    const start = performance.now();
    input.dispatchEvent(new Event('input', {bubbles: true}));
    let first = null;
    for (let i = 0; i < 3000; i++) {
      await sleep(20);
      const empty = document.querySelector('#list .empty-title')?.textContent || '';
      const drawn = document.querySelector('#list .card') || (empty && !/^Searching/.test(empty));
      if (first === null && state.q === q && drawn) first = (performance.now() - start) / 1000;
      if (state.q === q && !searching() && i > 20) break;
    }
    const done = (performance.now() - start) / 1000;
    const matches = parseInt(document.getElementById('count')?.textContent || '0', 10);
    result.scenarios['browser-first-card'][id] = {s: first === null ? null : +first.toFixed(3), n: matches};
    result.scenarios['browser-done'][id] = {s: +done.toFixed(3), n: matches};
  }
  await settle();

  if (config.session && typeof openConversation === 'function') {
    openConversation(config.session);
    for (let i = 0; i < 600; i++) {
      await sleep(100);
      const findBox = document.querySelector('#conv-find');
      if (findBox && document.querySelectorAll('.conv-user').length) break;
    }
    await sleep(3000);  // previews and lazy drawing settle
    const findBox = document.querySelector('#conv-find');
    result.context.findTurns = document.querySelectorAll('.conv-user').length;
    for (const {id, q} of (config.findQueries || [])) {
      document.querySelector('#conv-find-clear')?.click();
      await sleep(300);
      const start = performance.now();
      let n;
      if (findBox.findNow) n = findBox.findNow(q.toLowerCase());
      else {
        // A build from before findNow: Enter on an empty result list searches at once.
        findBox.value = q;
        findBox.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
        n = parseInt(document.querySelector('.conv-find-pos .tot')?.textContent || '0', 10);
      }
      result.scenarios['reader-find'][id] = {s: +((performance.now() - start) / 1000).toFixed(3), n};
    }
    document.querySelector('#conv-find-clear')?.click();
    if (typeof closeConversation === 'function') closeConversation();
  }
  return result;
}
