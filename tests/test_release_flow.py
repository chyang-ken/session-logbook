"""scripts/release_flow.py against a throwaway git remote.

Builds a bare "origin" plus a clone with `main` and `staging`, then drives the real commands
(`check`, `deploy`, `release`, `release --dry-run`) over it. Deploy tags are back-dated through
GIT_COMMITTER_DATE so the soak arithmetic can be exercised without waiting two weeks.
"""
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "release_flow.py"
spec = importlib.util.spec_from_file_location("release_flow", SCRIPT)
rf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rf)

ENV = {**os.environ, "GIT_AUTHOR_NAME": "Alice", "GIT_AUTHOR_EMAIL": "alice@example.com",
       "GIT_COMMITTER_NAME": "Alice", "GIT_COMMITTER_EMAIL": "alice@example.com"}


def sh(args, cwd, env=None):
    r = subprocess.run(args, cwd=cwd, env=env or ENV, capture_output=True, text=True)
    if r.returncode != 0:
        raise AssertionError(f"{' '.join(args)}: {r.stderr}")
    return r.stdout.strip()


class _OK(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


class _SlowOK(BaseHTTPRequestHandler):
    """Answers 200, but only after `delay` -- a service still scanning when first asked."""
    delay = 2.0

    def do_GET(self):
        time.sleep(self.delay)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


class ReleaseFlowTests(unittest.TestCase):
    def setUp(self):
        # The script's own git calls inherit the process environment; CI runners have no git
        # identity configured, and `git tag -a` refuses to write a tag without one.
        self._env = mock.patch.dict(os.environ, {k: v for k, v in ENV.items() if k.startswith("GIT_")})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin = root / "origin.git"
        self.clone = root / "clone"
        sh(["git", "init", "--bare", "--quiet", "-b", "main", str(self.origin)], cwd=root)
        sh(["git", "clone", "--quiet", str(self.origin), str(self.clone)], cwd=root)
        self.commit("base", "initial")
        sh(["git", "push", "--quiet", "origin", "main"], cwd=self.clone)
        sh(["git", "checkout", "--quiet", "-b", "staging"], cwd=self.clone)
        sh(["git", "push", "--quiet", "-u", "origin", "staging"], cwd=self.clone)
        (self.clone / "_private").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def commit(self, name, subject):
        (self.clone / f"{name}.txt").write_text(subject + "\n")
        sh(["git", "add", "."], cwd=self.clone)
        sh(["git", "commit", "--quiet", "-m", subject], cwd=self.clone)
        return sh(["git", "rev-parse", "HEAD"], cwd=self.clone)

    def push_staging(self):
        sh(["git", "push", "--quiet", "origin", "staging"], cwd=self.clone)

    def deployed_tag(self, commit, days_ago, label="a"):
        when = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        tag = f"deployed/{when[:10]}-{label}"
        sh(["git", "tag", "-a", tag, commit, "-m", "deployed"], cwd=self.clone,
           env={**ENV, "GIT_COMMITTER_DATE": when})
        sh(["git", "push", "--quiet", "origin", tag], cwd=self.clone)
        return tag

    def check(self, *extra):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = rf.main(["--repo", str(self.clone), "check", *extra])
        self.assertEqual(code, 0)
        return buf.getvalue()

    # ---- releasable() arithmetic ----
    def test_releasable_picks_newest_soaked_deploy(self):
        now = datetime(2026, 9, 20, tzinfo=timezone.utc)
        d = lambda days, c: rf.Deployed(f"t{days}", c, now - timedelta(days=days))
        self.assertIsNone(rf.releasable([d(3, "c3")], now))
        self.assertEqual(rf.releasable([d(30, "c30"), d(15, "c15"), d(3, "c3")], now).commit, "c15")
        self.assertEqual(rf.releasable([d(14, "c14")], now).commit, "c14")  # threshold is inclusive
        self.assertIsNone(rf.releasable([], now))

    # ---- check ----
    def test_check_reports_never_deployed(self):
        self.commit("f1", "feature one")
        self.push_staging()
        out = self.check()
        self.assertIn("never been deployed", out)
        self.assertNotIn("READY", out)

    def test_check_reports_ready_and_pending(self):
        f1 = self.commit("f1", "feature one")
        self.commit("f2", "feature two")
        self.push_staging()
        self.deployed_tag(f1, days_ago=20)
        out = self.check()
        self.assertIn("READY", out)
        self.assertIn("feature one", out)
        self.assertNotIn("    " + "feature two", out)  # f2 is not part of the promotion
        self.assertIn("1 commit(s) not yet deployed", out)

    def test_check_quiet_when_nothing_actionable(self):
        f1 = self.commit("f1", "feature one")
        self.push_staging()
        self.deployed_tag(f1, days_ago=3)
        self.assertIn("nothing has soaked", self.check())
        self.assertEqual(self.check("--quiet"), "")

    def test_check_knows_when_main_already_has_it(self):
        f1 = self.commit("f1", "feature one")
        self.push_staging()
        self.deployed_tag(f1, days_ago=20)
        sh(["git", "push", "--quiet", "origin", "staging:main"], cwd=self.clone)
        out = self.check()
        self.assertIn("already contains", out)
        self.assertNotIn("READY", out)

    def test_check_warns_when_main_bypassed_staging(self):
        sh(["git", "checkout", "--quiet", "main"], cwd=self.clone)
        self.commit("hot", "hotfix straight to main")
        sh(["git", "push", "--quiet", "origin", "main"], cwd=self.clone)
        sh(["git", "checkout", "--quiet", "staging"], cwd=self.clone)
        self.assertIn("not on origin/staging", self.check())

    def test_check_accepts_release_merge_commit_on_main(self):
        # A promotion lands on main as a merge commit (main is branch-protected, so the release
        # branch cannot be fast-forwarded). That commit is not on staging, but its content is.
        f1 = self.commit("f1", "feature one")
        self.commit("f2", "feature two")
        self.push_staging()
        self.deployed_tag(f1, days_ago=20)
        sh(["git", "checkout", "--quiet", "main"], cwd=self.clone)
        sh(["git", "merge", "--quiet", "--no-ff", "-m", "Merge release", f1], cwd=self.clone)
        sh(["git", "push", "--quiet", "origin", "main"], cwd=self.clone)
        sh(["git", "checkout", "--quiet", "staging"], cwd=self.clone)
        out = self.check()
        self.assertNotIn("WARNING", out)
        self.assertIn("already contains", out)

    # ---- deploy ----
    def _serve(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _OK)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}/api/stats"

    def _serve_slow(self, delay):
        handler = type("_Slow", (_SlowOK,), {"delay": delay})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}/api/stats"

    def _config(self, restart, url, timeout=None):
        cfg = {"restart": restart, "health_url": url}
        if timeout is not None:
            cfg["health_timeout_s"] = timeout
        (self.clone / "_private" / "deploy.json").write_text(json.dumps(cfg))
        sh(["git", "checkout", "--quiet", "--", "."], cwd=self.clone)
        # _private is untracked in this throwaway repo; ignore it so the clean-tree check passes
        (self.clone / ".git" / "info" / "exclude").write_text("_private/\n")

    def test_deploy_fast_forwards_restarts_and_tags(self):
        self.commit("f1", "feature one")
        self.push_staging()
        sh(["git", "reset", "--quiet", "--hard", "HEAD~1"], cwd=self.clone)  # local checkout lags origin
        marker = self.clone / "_private" / "restarted"
        self._config(["sh", "-c", f"touch {marker}"], self._serve())
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = rf.main(["--repo", str(self.clone), "deploy"])
        self.assertEqual(code, 0)
        self.assertTrue(marker.exists(), "restart command ran")
        head = sh(["git", "rev-parse", "HEAD"], cwd=self.clone)
        self.assertEqual(head, sh(["git", "rev-parse", "origin/staging"], cwd=self.clone))
        tags = sh(["git", "ls-remote", "--tags", "origin"], cwd=self.clone)
        self.assertIn("refs/tags/deployed/", tags)
        self.assertEqual(len(rf.list_deployed(self.clone)), 1)
        # Deploying the same commit again restarts but does not add a second clock
        with redirect_stdout(io.StringIO()):
            rf.main(["--repo", str(self.clone), "deploy"])
        self.assertEqual(len(rf.list_deployed(self.clone)), 1)

    def test_after_deploy_runs_once_per_new_deploy_and_never_fails_it(self):
        self.commit("f1", "feature one")
        self.push_staging()
        log = self.clone / "_private" / "after.log"
        self._config(["true"], self._serve())
        cfg_path = self.clone / "_private" / "deploy.json"
        cfg = json.loads(cfg_path.read_text())
        cfg["after_deploy"] = ["sh", "-c", f"echo {{tag}} {{commit}} >> {log}; exit 3"]
        cfg_path.write_text(json.dumps(cfg))
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(rf.main(["--repo", str(self.clone), "deploy"]), 0)
        tag = rf.list_deployed(self.clone)[0].tag
        self.assertEqual(log.read_text().split(), [tag, tag.rsplit("-", 1)[1]])
        self.assertIn("after-deploy command exited 3; the deploy stands", buf.getvalue())
        # The same commit again: no new deploy, so no second run.
        with redirect_stdout(io.StringIO()):
            rf.main(["--repo", str(self.clone), "deploy"])
        self.assertEqual(len(log.read_text().splitlines()), 1)
        cfg["after_deploy"] = "not a list"
        cfg_path.write_text(json.dumps(cfg))
        with self.assertRaises(SystemExit):
            rf.load_config(self.clone, None)

    def test_deploy_runs_the_restart_command_with_stdin_closed(self):
        self.commit("f1", "feature one")
        self.push_staging()
        restart = ["sh", "-c", "true"]
        self._config(restart, self._serve())
        real_run = subprocess.run
        seen = []

        def spy(args, *a, **kw):
            if args == restart:
                seen.append(kw.get("stdin"))
            return real_run(args, *a, **kw)

        with mock.patch.object(rf.subprocess, "run", side_effect=spy), redirect_stdout(io.StringIO()):
            self.assertEqual(rf.main(["--repo", str(self.clone), "deploy"]), 0)
        self.assertEqual(seen, [subprocess.DEVNULL])

    def test_deploy_refuses_when_service_stays_down(self):
        self.commit("f1", "feature one")
        self.push_staging()
        # A tiny configured limit keeps the test instant; the refusal path is the same one.
        self._config(["true"], "http://127.0.0.1:9/never", timeout=0.01)
        with self.assertRaises(SystemExit) as raised, redirect_stdout(io.StringIO()):
            rf.main(["--repo", str(self.clone), "deploy"])
        self.assertEqual(rf.list_deployed(self.clone), [])
        # The refusal has to name the usual cause and say that repeating deploy is safe,
        # or the reader concludes the deploy itself broke.
        message = str(raised.exception)
        self.assertIn("scan-cache schema", message)
        self.assertIn("run `deploy` again", message)
        self.assertIn("health_timeout_s", message)

    def test_the_health_wait_is_long_enough_for_a_cold_rescan(self):
        # A schema bump makes the restarted service re-read the whole library before it answers;
        # that took between 60 and 120 s on the maintainer's history and used to be refused at 30.
        self.assertGreaterEqual(rf.HEALTH_TIMEOUT_S, 120.0)

    def test_the_deploy_config_can_override_the_health_wait(self):
        self._config(["true"], "http://127.0.0.1:9/never")
        self.assertEqual(rf.load_config(self.clone, None)["health_timeout_s"], rf.HEALTH_TIMEOUT_S)
        self._config(["true"], "http://127.0.0.1:9/never", timeout=45)
        self.assertEqual(rf.load_config(self.clone, None)["health_timeout_s"], 45.0)
        for bad in (0, -1, "soon", True):
            self._config(["true"], "http://127.0.0.1:9/never", timeout=bad)
            with self.assertRaises(SystemExit):
                rf.load_config(self.clone, None)
        # An explicit null is a malformed value, not an omission: it must not read as the default.
        (self.clone / "_private" / "deploy.json").write_text(json.dumps(
            {"restart": ["true"], "health_url": "http://127.0.0.1:9/never",
             "health_timeout_s": None}))
        with self.assertRaises(SystemExit):
            rf.load_config(self.clone, None)

    def test_each_attempt_is_given_the_whole_remaining_budget(self):
        # The bug this covers: a fixed per-attempt slice silently caps how slow a *healthy*
        # answer may be, and no health_timeout_s can lift that cap -- it only buys more
        # attempts, each cut off at the same place. On the maintainer's machine /api/stats
        # needed ~18 s over ~4800 sessions against a 3 s slice, so deploy could never tag.
        # Asserting the timeout passed to each attempt, rather than a delay some fixed slice
        # happens to exceed, is what makes this fail for any such cap rather than only for 3 s.
        seen = []

        def refuse(url, timeout):
            seen.append(timeout)
            raise OSError("connection refused")

        with mock.patch.object(rf.urllib.request, "urlopen", refuse):
            self.assertFalse(rf.wait_healthy("http://127.0.0.1:9/never", 5.0))
        self.assertTrue(seen)
        self.assertGreater(seen[0], 3.5, f"first attempt was capped at {seen[0]}s")
        # And never so small that an attempt cannot even open a connection.
        self.assertTrue(all(t >= 1.0 for t in seen), seen)

    def test_a_slow_but_healthy_service_is_waited_for(self):
        # End to end over real HTTP, with a delay longer than the slice that used to be
        # hardcoded, so the whole path -- not just the timeout arithmetic -- is covered.
        started = time.time()
        self.assertTrue(rf.wait_healthy(self._serve_slow(4.0), 30.0))
        self.assertGreaterEqual(time.time() - started, 4.0)

    def test_an_answer_slower_than_the_budget_still_gives_up_on_time(self):
        # Waiting longer per attempt must not become waiting forever.
        started = time.time()
        self.assertFalse(rf.wait_healthy(self._serve_slow(30.0), 2.0))
        self.assertLess(time.time() - started, 15.0)

    def test_deploy_waits_for_the_configured_limit(self):
        self.commit("f1", "feature one")
        self.push_staging()
        self._config(["true"], "http://127.0.0.1:9/never", timeout=45)
        seen = []
        with mock.patch.object(rf, "wait_healthy",
                               lambda url, timeout_s=None: seen.append(timeout_s) or True):
            with redirect_stdout(io.StringIO()):
                rf.main(["--repo", str(self.clone), "deploy"])
        self.assertEqual(seen, [45.0])

    def test_the_health_wait_stops_at_its_deadline(self):
        started = time.monotonic()
        self.assertFalse(rf.wait_healthy("http://127.0.0.1:9/never", 0.05))
        # The poll used to sleep a whole second after the deadline had passed.
        self.assertLess(time.monotonic() - started, 0.9)

    def test_deploy_refuses_dirty_tree(self):
        self._config(["true"], "http://127.0.0.1:9/never")
        (self.clone / "base.txt").write_text("edited\n")
        with self.assertRaises(SystemExit):
            rf.main(["--repo", str(self.clone), "deploy"])

    # ---- release ----
    def all_refs(self):
        """Every ref in the clone and in the bare origin, as ({name: sha}, {name: sha})."""
        def refs(repo):
            out = sh(["git", "for-each-ref", "--format=%(refname) %(objectname)"], cwd=repo)
            return dict(line.split(" ", 1) for line in out.splitlines() if line.strip())
        return refs(self.clone), refs(self.origin)

    def fake_gh(self):
        """Put a `gh` first on PATH that records its arguments and prints a PR URL."""
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir()
        log = Path(self.tmp.name) / "gh-args"
        gh = bindir / "gh"
        gh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{log}"\necho https://example.com/pull/1\n')
        gh.chmod(0o755)
        path = mock.patch.dict(os.environ, {"PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"})
        path.start()
        self.addCleanup(path.stop)
        return log

    def test_release_dry_run_creates_and_pushes_nothing(self):
        # A dry run once created and pushed release/<date>, so the real run that followed
        # refused with "already exists on origin" and the PR had to be opened by hand.
        f1 = self.commit("f1", "feature one")
        self.commit("f2", "feature two")
        self.push_staging()
        self.deployed_tag(f1, days_ago=20)
        # Settle remote-tracking refs first, so the dry run's own fetch has nothing to add.
        sh(["git", "fetch", "--quiet", "--tags", "origin"], cwd=self.clone)
        before = self.all_refs()
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = rf.main(["--repo", str(self.clone), "release", "--dry-run"])
        self.assertEqual(code, 0)
        local, remote = self.all_refs()
        self.assertEqual(local, before[0], "dry run changed a local ref")
        self.assertEqual(remote, before[1], "dry run changed a ref on origin")
        out = buf.getvalue()
        self.assertRegex(out, r"release/\d{4}-\d{2}-\d{2}")
        self.assertIn("Release: staging as of", out)
        self.assertIn("feature one", out)
        self.assertNotIn("feature two", out)

    def test_release_pushes_the_branch_opens_the_pr_and_refuses_a_rerun(self):
        f1 = self.commit("f1", "feature one")
        self.commit("f2", "feature two")
        self.push_staging()
        self.deployed_tag(f1, days_ago=20)
        log = self.fake_gh()
        with redirect_stdout(io.StringIO()):
            code = rf.main(["--repo", str(self.clone), "release"])
        self.assertEqual(code, 0)
        heads = sh(["git", "ls-remote", "--heads", "origin", "release/*"], cwd=self.clone)
        self.assertIn(f1, heads)
        args = log.read_text().splitlines()
        self.assertEqual(args[:5], ["pr", "create", "--base", "main", "--head"])
        self.assertRegex(args[5], r"^release/\d{4}-\d{2}-\d{2}$")
        self.assertIn(args[5], heads)
        # The branch is on origin now: running again, for real or dry, refuses instead of reusing it.
        for extra in ([], ["--dry-run"]):
            with self.assertRaises(SystemExit) as raised, redirect_stdout(io.StringIO()):
                rf.main(["--repo", str(self.clone), "release", *extra])
            self.assertIn("already exists on origin", str(raised.exception))

    def test_release_refuses_when_nothing_soaked(self):
        f1 = self.commit("f1", "feature one")
        self.push_staging()
        self.deployed_tag(f1, days_ago=2)
        with self.assertRaises(SystemExit):
            rf.main(["--repo", str(self.clone), "release", "--dry-run"])


if __name__ == "__main__":
    unittest.main()
