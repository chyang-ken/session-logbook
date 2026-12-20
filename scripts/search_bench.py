#!/usr/bin/env python3
"""Search performance benchmark: fixed queries, every search path, and a kept history.

Search is this product's primary capability, and its speed is the first thing to protect.
This script measures it the same way every time, so a change can be compared with the
build before it, and this week with last month.

Queries: scripts/search_bench_queries.json (public, generic) plus, when present,
_private/search-bench/queries.local.json (same shape, for this machine's own phrases).

Scenarios
  first-page  dashboard: the first page of results (`/api/search?limit=20`), what a person waits for
  full        dashboard: every page, i.e. the whole library searched
  cli         Agent CLI: `session_logbook_cli.py search`, a fresh process per query, as agents run it
  browser-*   in the page: typing to first card, and reader find on the longest conversation.
              Measured by scripts/search_bench_browser.js in the session's browser tool, then
              stored with `record` (see that file)

Commands
  compare [--baseline REF] [--candidate REF] [--quick] [--reps N] [--allow-result-changes]
      Both builds on their own copy of this machine's state (never ~/.session-logbook), each
      kept warm in its own process, queries interleaved so that machine load hits both alike.
      Prints medians, the candidate/baseline ratio and whether the results are identical.
      Exit 1 on a regression (see THRESHOLDS) or a result change not explained by a session
      that was being written at the time.
  live [--url URL] [--quick] [--label LABEL]
      The running service over HTTP, plus the CLI from this checkout: after a deploy.
  browser-config [--quick]
      Print the JavaScript that configures the browser probe (queries, longest session).
  record FILE --label LABEL
      Append a browser probe result (JSON saved from the probe) to the history.
  report [--last N]
      The history as a table: how each scenario and query moved over time.

Every run appends one line to _private/search-bench/history.jsonl and writes its raw numbers
to _private/search-bench/runs/. Both are git-ignored: numbers and hit counts come from real
sessions. Python 3.9+, standard library only.
"""
import argparse
import hashlib
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
QUERIES = REPO / "scripts" / "search_bench_queries.json"


def _main_checkout():
    """The repository's main checkout, also from a worktree: one history, not one per worktree."""
    r = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                       cwd=REPO, capture_output=True, text=True)
    common = Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None
    return common.parent if common and common.name == ".git" else REPO


BENCH_DIR = _main_checkout() / "_private" / "search-bench"
LOCAL_QUERIES = BENCH_DIR / "queries.local.json"
HISTORY = BENCH_DIR / "history.jsonl"
HOME_STATE = Path.home() / ".session-logbook"
STATE_FILES = ("state.json", "scan-cache.json", "scan-cache.sqlite3", "history-index.sqlite3",
               "codex-heads.sqlite3")

# A candidate fails when, in any scenario, the typical query (median of the per-query
# candidate/baseline ratios) is more than TYPICAL slower, or any one query is more than
# SINGLE slower and that costs at least SINGLE_MIN_S. Between WARN and TYPICAL it is reported.
# The first page is the median of several runs; a whole-library search and a CLI search are
# the best of two (one run of a minute-long search is mostly the machine's load), and a query
# that fails is measured once more on both builds before it counts.
THRESHOLDS = {"typical": 1.20, "warn": 1.10, "single": 1.50, "single_min_s": 0.5}
# A result difference in a session written this recently is the library moving, not the build.
LIVE_WINDOW_S = 1800

WORKER = r'''
import hashlib, json, os, sys, time
from pathlib import Path
sys.path.insert(0, os.getcwd())
import server
state = Path(sys.argv[1])
server.STATE_FILE = state / "state.json"
server.SCAN_CACHE_FILE = state / "scan-cache.json"
server.SCAN_CACHE_BACKUP_DIR = state / "scan-backups"
server.BACKUP_DIR = state / "backups"
if hasattr(server, "load_scan_cache"):
    server.load_scan_cache()
server.scan_sessions()
if hasattr(server, "build_search_text"):
    server.build_search_text()
print(json.dumps({"ready": True}), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    start = time.perf_counter()
    if req["op"] == "first":
        page = server.search_sessions_page(req["q"], 20)
        out = {"n": len(page["hits"])}
    else:
        hits = server.search_sessions(req["q"])
        out = {"n": len(hits)}
    out["s"] = time.perf_counter() - start
    if req["op"] == "full":
        paths = {m.get("id"): m.get("jsonl_path") for m in server._cache.values()}
        out["results"] = {h["id"]: hashlib.sha1(json.dumps(h, sort_keys=True, ensure_ascii=False)
                                                .encode()).hexdigest()[:12] for h in hits}
        out["mtimes"] = {}
        for sid in out["results"]:
            try:
                out["mtimes"][sid] = os.path.getmtime(paths.get(sid) or "")
            except OSError:
                out["mtimes"][sid] = None
    print(json.dumps(out), flush=True)
'''


# ---------- queries and statistics ----------

def load_queries(quick=False, subset=None):
    """The fixed queries (plus local ones); `quick` or `subset="cli"` picks a listed subset."""
    data = json.loads(QUERIES.read_text(encoding="utf-8"))
    queries = list(data["queries"])
    name = "quick" if quick else subset
    chosen = set(data.get(name, [])) if name else None
    if LOCAL_QUERIES.is_file():
        local = json.loads(LOCAL_QUERIES.read_text(encoding="utf-8"))
        queries += [dict(q, id="local:" + q["id"]) for q in local.get("queries", [])]
        if chosen is not None:
            chosen |= {"local:" + i for i in local.get(name, [])}
    ids = [q["id"] for q in queries]
    if len(ids) != len(set(ids)):
        raise SystemExit("search-bench: query ids must be unique")
    return queries if chosen is None else [q for q in queries if q["id"] in chosen]


def summarize(times):
    """Median, 90th percentile and best of a list of seconds (failed runs are None, skipped)."""
    ordered = sorted(t for t in times if t is not None)
    if not ordered:
        return {"median": None, "p90": None, "best": None}
    p90 = ordered[min(len(ordered) - 1, int(round(0.9 * (len(ordered) - 1))))]
    return {"median": round(statistics.median(ordered), 3), "p90": round(p90, 3),
            "best": round(ordered[0], 3)}


# Which statistic stands for a scenario: the first page is measured often enough for a
# median; a minute-long search is not, and its best run is the least disturbed one.
STATISTIC = {"first-page": "median", "full": "best", "cli": "best"}


def verdict(base, cand, thresholds=THRESHOLDS):
    """(status, reasons, typical ratio) for one scenario: per query {qid: seconds} in each build."""
    ratios, reasons = {}, []
    for qid, b in base.items():
        c = cand.get(qid)
        if b is None or c is None or b <= 0:
            continue
        ratios[qid] = c / b
        if c / b > thresholds["single"] and c - b >= thresholds["single_min_s"]:
            reasons.append(f"{qid} {b:.2f}s -> {c:.2f}s")
    if not ratios:
        return "n/a", ["no comparable queries"], None
    typical = statistics.median(ratios.values())
    if typical > thresholds["typical"]:
        reasons.insert(0, f"typical query {typical:.2f}x slower")
    if reasons:
        return "fail", reasons, typical
    return ("warn" if typical > thresholds["warn"] else "pass"), [], typical


def result_differences(base, cand, now, live_window_s=LIVE_WINDOW_S):
    """{"lost"|"gained"|"changed": {"moving": [...], "unexplained": [...]}} for one query.

    `base` / `cand` are worker answers for one full search: per session id, a digest of its
    hit (snippets included). A session written within the live window is the library
    changing between the two runs, not the build.
    """
    out = {kind: {"moving": [], "unexplained": []} for kind in ("lost", "gained", "changed")}
    for sid in sorted(set(base["results"]) | set(cand["results"])):
        b, c = base["results"].get(sid), cand["results"].get(sid)
        if b == c:
            continue
        kind = "lost" if c is None else "gained" if b is None else "changed"
        mtime = cand["mtimes"].get(sid) or base["mtimes"].get(sid)
        out[kind]["moving" if mtime and now - mtime < live_window_s else "unexplained"].append(sid)
    return {kind: v for kind, v in out.items() if v["moving"] or v["unexplained"]}


def result_failures(differences, allow_result_changes):
    """Query ids whose differences fail the run: any unexplained loss; with
    `allow_result_changes` unset, any unexplained gain or change too."""
    failing = []
    for qid, kinds in differences.items():
        for kind, v in kinds.items():
            if v["unexplained"] and (kind == "lost" or not allow_result_changes):
                failing.append(qid)
                break
    return failing


# ---------- history ----------

def append_history(entry):
    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    with HISTORY.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")


def save_run(entry, raw):
    runs = BENCH_DIR / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    path = runs / (entry["time"].replace(":", "").replace("-", "")[:15] + "-" + entry["mode"] + ".json")
    path.write_text(json.dumps({"summary": entry, "raw": raw}, ensure_ascii=False, indent=1),
                    encoding="utf-8")
    return path


def read_history():
    if not HISTORY.is_file():
        return []
    return [json.loads(line) for line in HISTORY.read_text(encoding="utf-8").splitlines() if line.strip()]


def git_short(ref, cwd=REPO):
    r = subprocess.run(["git", "rev-parse", "--short", ref], cwd=cwd, capture_output=True, text=True)
    return r.stdout.strip() or ref


def load_average():
    try:
        return [round(x, 1) for x in os.getloadavg()]
    except OSError:
        return None


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- compare ----------

class Build:
    """One checkout of the code, its own copy of the state, and a warm worker process."""

    def __init__(self, label, checkout, state):
        self.label, self.checkout, self.state = label, Path(checkout), Path(state)
        self.env = dict(os.environ, SESSION_LOGBOOK_HISTORY_INDEX=str(self.state / "history-index.sqlite3"),
                        SESSION_LOGBOOK_EVENTS=str(self.state / "events.sqlite3"),
                        SESSION_LOGBOOK_SEARCH_TEXT=str(self.state / "search-text"),
                        SESSION_LOGBOOK_CODEX_HEADS=str(self.state / "codex-heads.sqlite3"),
                        PYTHONDONTWRITEBYTECODE="1")
        self.proc = None

    def prepare(self):
        self.state.mkdir(parents=True)
        for name in STATE_FILES:
            if (HOME_STATE / name).exists():
                shutil.copy2(HOME_STATE / name, self.state / name)
        if (HOME_STATE / "search-text").is_dir():
            shutil.copytree(HOME_STATE / "search-text", self.state / "search-text")
        worker = self.state / "worker.py"
        worker.write_text(WORKER)
        self.proc = subprocess.Popen([sys.executable, "-B", str(worker), str(self.state)],
                                     cwd=self.checkout, env=self.env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

    def wait_ready(self):
        for line in self.proc.stdout:
            try:
                if json.loads(line).get("ready"):
                    return
            except ValueError:
                continue
        raise SystemExit(f"search-bench: the {self.label} build did not start")

    def ask(self, op, q):
        self.proc.stdin.write(json.dumps({"op": op, "q": q}, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise SystemExit(f"search-bench: the {self.label} build stopped answering")
            try:
                return json.loads(line)
            except ValueError:
                continue  # a stray print from the build, not an answer

    def cli(self, q):
        return run_cli(self.checkout, q, self.env, answer=True)

    def close(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.kill()


def cli_answer(hits):
    """The CLI's answer in the worker's shape: a digest per hit, and each file's mtime.

    The digest covers what a reader of the answer relies on: the session, its file and
    every snippet (text, role, line, file). Volatile fields (times, sizes) are left out.
    """
    results, mtimes = {}, {}
    for hit in hits:
        evidence = [(s.get("text"), s.get("role"), s.get("line"), s.get("source_path"))
                    for s in hit.get("snippets", [])]
        results[hit["id"]] = hashlib.sha1(json.dumps([hit.get("jsonl_path"), evidence], ensure_ascii=False)
                                          .encode()).hexdigest()[:12]
        try:
            mtimes[hit["id"]] = os.path.getmtime(hit.get("jsonl_path") or "")
        except OSError:
            mtimes[hit["id"]] = None
    return {"results": results, "mtimes": mtimes}


def run_cli(checkout, q, env=None, answer=False):
    """One Agent CLI search in a fresh process: (seconds, hits, error[, answer]). Retried once.

    A run that fails reports no time: a failure is not a fast search. With `answer`, the
    fourth value is cli_answer() of the hits, for comparing two builds' results.
    """
    error = None
    for _ in (1, 2):
        start = time.perf_counter()
        r = subprocess.run([sys.executable, "-B", "session_logbook_cli.py", "search", q, "--limit", "1000"],
                           cwd=checkout, env=env, capture_output=True, text=True)
        spent = time.perf_counter() - start
        if r.returncode == 0:
            try:
                hits = json.loads(r.stdout)
            except ValueError:
                error = "unreadable output"
                continue
            return (spent, len(hits), None, cli_answer(hits)) if answer else (spent, len(hits), None)
        error = (r.stderr or r.stdout)[-300:]
    return (None, None, error, None) if answer else (None, None, error)


def export_ref(ref, into):
    into.mkdir(parents=True)
    archive = subprocess.run(["git", "archive", ref], cwd=REPO, capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(into)], input=archive.stdout, check=True)
    return into


def cmd_compare(args):
    queries = load_queries(args.quick)
    cli_queries = [] if args.quick else load_queries(subset="cli")
    scenarios = ["first-page"] if args.quick else ["first-page", "full", "cli"]
    if args.scenarios:
        scenarios = [sc for sc in scenarios if sc in args.scenarios.split(",")]
    reps = {"first-page": args.reps or (3 if args.quick else 5), "full": 2, "cli": 2}
    started = time.time()
    raw, hits, differences = {}, {}, {}
    with tempfile.TemporaryDirectory(prefix="search-bench-") as tmp:
        tmp = Path(tmp)
        base = Build("baseline", export_ref(args.baseline, tmp / "baseline-code"), tmp / "baseline-state")
        cand_checkout = export_ref(args.candidate, tmp / "candidate-code") if args.candidate else REPO
        cand = Build("candidate", cand_checkout, tmp / "candidate-state")
        print(f"search-bench: copying state and warming both builds ({len(queries)} queries) ...", flush=True)

        def measure(sc, q, turn, first_round):
            """One interleaved measurement of query `q` in scenario `sc` on both builds.

            `turn` alternates which build goes first; the results of a whole-library search
            are compared on its first round.
            """
            order = (base, cand) if turn % 2 == 0 else (cand, base)
            answers = {}
            for build in order:
                if sc == "cli":
                    spent, n, error, answer = build.cli(q["q"])
                    answers[build.label] = {"s": spent, "n": n if error is None else "error", **(answer or {})}
                else:
                    answers[build.label] = build.ask("first" if sc == "first-page" else "full", q["q"])
                raw[sc][q["id"]][build.label].append(answers[build.label]["s"])
                hits[sc][q["id"]][build.label] = answers[build.label]["n"]
            if sc in ("full", "cli") and first_round and all("results" in a for a in answers.values()):
                found = result_differences(answers["baseline"], answers["candidate"], time.time())
                if found:
                    differences[q["id"] if sc == "full" else "cli:" + q["id"]] = found
            print(f"  {sc:10} {q['id']:18} " + "  ".join(
                f"{b.label} {fmt(answers[b.label]['s']):>8}" for b in (base, cand)), flush=True)

        try:
            # Inside the try: an interrupted run still stops both workers, and the temporary
            # copies of the state are removed.
            for build in (base, cand):
                build.prepare()
            for build in (base, cand):
                build.wait_ready()
            for sc in scenarios:
                sc_queries = cli_queries if sc == "cli" else queries
                raw[sc] = {q["id"]: {"baseline": [], "candidate": []} for q in sc_queries}
                hits[sc] = {q["id"]: {} for q in sc_queries}
                for rep in range(reps[sc]):
                    for i, q in enumerate(sc_queries):
                        measure(sc, q, rep + i, rep == 0)
                # A query that fails the single-query rule is measured once more on both
                # builds before it counts: one disturbed run is not a regression.
                stat = STATISTIC[sc]
                for q in sc_queries:
                    b = summarize(raw[sc][q["id"]]["baseline"])[stat]
                    c = summarize(raw[sc][q["id"]]["candidate"])[stat]
                    if verdict({q["id"]: b}, {q["id"]: c}, dict(THRESHOLDS, typical=float("inf")))[0] == "fail":
                        print(f"  {sc:10} {q['id']:18} slower once; measuring again", flush=True)
                        measure(sc, q, 1, False)
        finally:
            for build in (base, cand):
                build.close()

    entry = {"time": now_iso(), "mode": "compare", "label": args.label or "compare",
             "commit": git_short(args.candidate or "HEAD") + ("" if args.candidate else "+worktree"),
             "baseline": git_short(args.baseline), "load": load_average(),
             "minutes": round((time.time() - started) / 60, 1), "scenarios": {}, "baseline_scenarios": {},
             "verdicts": {}, "result_differences": differences, "statistic": STATISTIC}
    failed = False
    for sc in scenarios:
        stat = STATISTIC[sc]
        entry["baseline_scenarios"][sc] = {qid: {**summarize(v["baseline"]), "n": hits[sc][qid].get("baseline")}
                                           for qid, v in raw[sc].items()}
        entry["scenarios"][sc] = {qid: {**summarize(v["candidate"]), "n": hits[sc][qid].get("candidate")}
                                  for qid, v in raw[sc].items()}
        b = {qid: r[stat] for qid, r in entry["baseline_scenarios"][sc].items()}
        c = {qid: r[stat] for qid, r in entry["scenarios"][sc].items()}
        status, reasons, typical = verdict(b, c)
        inconclusive = [qid for qid in b if b[qid] is None or c[qid] is None]
        entry["verdicts"][sc] = {"status": status, "typical_ratio": typical and round(typical, 3),
                                 "reasons": reasons, "inconclusive": inconclusive}
        failed |= status == "fail"
    failing = result_failures(differences, args.allow_result_changes)
    entry["result_failures"] = failing
    failed |= bool(failing)
    entry["verdict"] = "fail" if failed else "pass"
    append_history(entry)
    path = save_run(entry, raw)
    print_compare(entry)
    print(f"search-bench: raw numbers {path}; history {HISTORY}")
    return 1 if failed else 0


def print_compare(entry):
    print(f"\nsearch-bench compare  candidate {entry['commit']}  baseline {entry['baseline']}  "
          f"load {entry['load']}  ({entry['minutes']} min)")
    for sc, rows in entry["scenarios"].items():
        v = entry["verdicts"][sc]
        stat = entry["statistic"][sc]
        print(f"\n  {sc} ({stat}): {v['status'].upper()}"
              + (f"  typical ratio {v['typical_ratio']:.2f}x" if v["typical_ratio"] else "")
              + ("  -- " + "; ".join(v["reasons"]) if v["reasons"] else "")
              + (f"  inconclusive: {', '.join(v['inconclusive'])}" if v["inconclusive"] else ""))
        print(f"    {'query':20} {'baseline':>9} {'candidate':>9} {'ratio':>6}  hits")
        for qid, row in rows.items():
            b = entry["baseline_scenarios"][sc][qid]
            ratio = (row[stat] / b[stat]) if row[stat] and b[stat] else None
            print(f"    {qid:20} {fmt(b[stat]):>9} {fmt(row[stat]):>9} "
                  f"{(f'{ratio:.2f}' if ratio else '-'):>6}  {b['n']} -> {row['n']}")
    if entry["result_differences"]:
        print("\n  result differences (moving = a session written in the last 30 min):")
        for qid, kinds in entry["result_differences"].items():
            print(f"    {qid}: " + "; ".join(f"{kind} {len(v['unexplained'])} unexplained, {len(v['moving'])} moving"
                                            for kind, v in kinds.items()))
    else:
        print("\n  results: identical for every query (whole-library search and CLI)")
    if entry["result_failures"]:
        print(f"  result changes that fail the run: {', '.join(entry['result_failures'])}")
    print(f"\n  verdict: {entry['verdict'].upper()}")


def fmt(seconds):
    return "-" if seconds is None else f"{seconds:.2f}s"


# ---------- live ----------

def http_json(url, timeout=300):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def live_search(base_url, q, every_page):
    """(seconds, hits) for the first page, or for every page as the dashboard fetches them."""
    start = time.perf_counter()
    cursor, hits, limit = None, 0, 20
    while True:
        url = f"{base_url}/api/search?q={urllib.parse.quote(q)}&limit={limit}"
        if cursor:
            url += "&cursor=" + urllib.parse.quote(cursor)
        page = http_json(url)
        hits += len(page["hits"])
        cursor = page.get("next")
        if not every_page or not cursor:
            return time.perf_counter() - start, hits
        limit = 100


def cmd_live(args):
    queries = load_queries(args.quick)
    scenarios = ["first-page"] if args.quick else ["first-page", "full", "cli"]
    per_scenario = {sc: (load_queries(subset="cli") if sc == "cli" else queries) for sc in scenarios}
    reps = {"first-page": args.reps or (2 if args.quick else 3), "full": 1, "cli": 1}
    url = args.url.rstrip("/")
    # One discarded round: a service just restarted (by a deploy) answers its first
    # searches from cold caches, which is not what a person meets an hour later.
    for q in queries:
        live_search(url, q["q"], False)
    raw = {sc: {q["id"]: [] for q in per_scenario[sc]} for sc in scenarios}
    hits = {sc: {} for sc in scenarios}
    started = time.time()
    for sc in scenarios:
        for _ in range(reps[sc]):
            for q in per_scenario[sc]:
                if sc == "cli":
                    spent, n, error = run_cli(REPO, q["q"])
                    hits[sc][q["id"]] = n if error is None else "error"
                else:
                    spent, n = live_search(url, q["q"], sc == "full")
                    hits[sc][q["id"]] = n
                raw[sc][q["id"]].append(spent)
    previous = next((run for run in reversed(read_history()) if run.get("mode") == "live"), None)
    entry = {"time": now_iso(), "mode": "live", "label": args.label or "live", "commit": git_short("HEAD"),
             "load": load_average(), "minutes": round((time.time() - started) / 60, 1),
             "scenarios": {sc: {qid: {**summarize(v), "n": hits[sc].get(qid)} for qid, v in raw[sc].items()}
                           for sc in scenarios}}
    append_history(entry)
    save_run(entry, raw)
    print(f"search-bench live  {entry['label']}  commit {entry['commit']}  load {entry['load']}"
          + (f"  (against {previous['label']}, {previous['time'][:10]})" if previous else ""))
    for sc, rows in entry["scenarios"].items():
        cells = []
        for qid, r in rows.items():
            before = ((previous or {}).get("scenarios", {}).get(sc, {}).get(qid) or {}).get("median")
            change = (f" ({r['median'] / before:.2f}x)" if before and r["median"] else "")
            cells.append(f"{qid} {fmt(r['median'])}{change}")
        print(f"  {sc:10} " + "  ".join(cells))
    return 0


# ---------- browser ----------

def longest_claude_session():
    sys.path.insert(0, str(REPO))
    import server
    best = None
    for project in server.PROJECTS_DIR.iterdir() if server.PROJECTS_DIR.is_dir() else []:
        for path in project.glob("*.jsonl"):
            size = path.stat().st_size
            if best is None or size > best[1]:
                best = (path.stem, size)
    return best


def cmd_browser_config(args):
    queries = load_queries(args.quick)
    session = longest_claude_session()
    config = {"queries": [{"id": q["id"], "q": q["q"]} for q in queries],
              "findQueries": [{"id": q["id"], "q": q["q"]} for q in queries if " " not in q["q"]],
              "session": session[0] if session else None}
    print("window.__searchBench = " + json.dumps(config, ensure_ascii=True) + ";")
    return 0


def cmd_record(args):
    probe = json.loads(Path(args.file).read_text(encoding="utf-8"))
    scenarios = {}
    for name, rows in (probe.get("scenarios") or {}).items():
        scenarios[name] = {qid: {"median": r.get("s"), "p90": r.get("s"), "n": r.get("n")} for qid, r in rows.items()}
    entry = {"time": now_iso(), "mode": "browser", "label": args.label, "commit": git_short("HEAD"),
             "load": load_average(), "scenarios": scenarios, "context": probe.get("context")}
    append_history(entry)
    print(f"search-bench: recorded browser run '{args.label}' ({', '.join(scenarios)})")
    return 0


# ---------- report ----------

def cmd_report(args):
    history = read_history()
    if not history:
        print(f"search-bench: no history yet ({HISTORY.relative_to(REPO)})")
        return 0
    runs = history[-args.last:]
    print("runs:")
    for i, run in enumerate(runs, 1):
        print(f"  [{i}] {run['time'][:16]}  {run['mode']:8} {run.get('label', ''):28} {run.get('commit', '')}"
              f"  load {run.get('load')}" + (f"  verdict {run['verdict']}" if run.get("verdict") else ""))
    names = []
    for run in runs:
        for sc, rows in run.get("scenarios", {}).items():
            for qid in rows:
                if (sc, qid) not in names:
                    names.append((sc, qid))
    print("\nmedian seconds per run (columns are the runs above):")
    print(f"  {'scenario':18} {'query':18} " + " ".join(f"{'[' + str(i) + ']':>7}" for i in range(1, len(runs) + 1)))
    for sc, qid in names:
        cells = []
        for run in runs:
            row = run.get("scenarios", {}).get(sc, {}).get(qid)
            cells.append(f"{row['median']:7.2f}" if row and row.get("median") is not None else f"{'':>7}")
        print(f"  {sc:18} {qid:18} " + " ".join(cells))
    return 0


def _interrupt(*_):
    raise KeyboardInterrupt


def main(argv=None):
    # A terminated run (kill, a closed terminal) unwinds like Ctrl-C: workers stopped,
    # temporary copies of the state removed.
    signal.signal(signal.SIGTERM, _interrupt)
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("compare", help="baseline vs candidate on a copy of this machine's state")
    p.add_argument("--baseline", default="origin/staging")
    p.add_argument("--candidate", help="git ref; default: the working tree")
    p.add_argument("--quick", action="store_true", help="first page only, the quick query subset")
    p.add_argument("--reps", type=int, help="repeats of the first-page measurement")
    p.add_argument("--scenarios", help="comma-separated subset of first-page,full,cli")
    p.add_argument("--label")
    p.add_argument("--allow-result-changes", action="store_true",
                   help="a change meant to alter results: report differences, do not fail on them")
    p.set_defaults(func=cmd_compare)
    p = sub.add_parser("live", help="the running service over HTTP, plus the CLI from this checkout")
    p.add_argument("--url", default="http://127.0.0.1:47821")
    p.add_argument("--quick", action="store_true")
    p.add_argument("--reps", type=int)
    p.add_argument("--label")
    p.set_defaults(func=cmd_live)
    p = sub.add_parser("browser-config", help="print the browser probe's configuration")
    p.add_argument("--quick", action="store_true")
    p.set_defaults(func=cmd_browser_config)
    p = sub.add_parser("record", help="append a browser probe result to the history")
    p.add_argument("file")
    p.add_argument("--label", required=True)
    p.set_defaults(func=cmd_record)
    p = sub.add_parser("report", help="the history as a table")
    p.add_argument("--last", type=int, default=8)
    p.set_defaults(func=cmd_report)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
