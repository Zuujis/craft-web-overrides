#!/usr/bin/env python3
"""Tests of tools/publish.sh and tools/publish.py, without the network: python3 tools/publish_test.py"""
import json, os, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ["GITHUB_SERVER_URL"] = "https://github.com"
import publish  # noqa: E402

APPS = [f"app{n}" for n in range(6)]
ENTRY = {"dir": "1.0.0-z00000000", "version": "1.0.0", "id": "00000000", "url": "https://example.com/a.zip",
         "release": "https://example.com/a", "patches": []}


def git(folder, *args):
    return subprocess.run(["git", "-C", folder, "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          check=True, capture_output=True, text=True).stdout


def write(folder, name, value):
    with open(os.path.join(folder, name), "w") as f:
        json.dump(value, f)


class Together(unittest.TestCase):
    def test_apps_that_publish_at_once_all_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = os.path.join(tmp, "first")
            os.makedirs(os.path.join(first, "tools"))
            for name in ("publish.py", "publish.sh"):
                shutil.copy(os.path.join(HERE, name), os.path.join(first, "tools"))
            write(first, "overrides.json", {"apps": {app: {"patches": []} for app in APPS}})
            write(first, "manifest.json", {app: ENTRY for app in APPS})
            git(first, "init", "-q", "-b", "main")
            git(first, "add", "-A")
            git(first, "commit", "-q", "-m", "start")
            git(tmp, "clone", "-q", "--bare", first, "hub.git")
            # Even apps no longer need a fix, so they leave the manifest. Odd apps have no result, so they failed.
            running = []
            for n, app in enumerate(APPS):
                results = os.path.join(tmp, "results", app)
                os.makedirs(results)
                if n % 2 == 0:
                    write(results, "result.json", {"app": app, "tag": "v1.1.0", "version": "1.1.0", "id": "11111111",
                                                   "status": "upstream", "dropped": [], "applied": [], "build": False})
                git(tmp, "clone", "-q", "hub.git", app)
            for app in APPS:
                running.append(subprocess.Popen([os.path.join(tmp, app, "tools", "publish.sh"), os.path.join(tmp, "results", app), app],
                                                env={**os.environ, "GITHUB_ACTIONS": "true", "PUBLISH_WAIT": "2"},
                                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
            for process in running:
                output = process.communicate(timeout=120)[0]
                self.assertEqual(process.returncode, 0, output)
            show = lambda name: git(os.path.join(tmp, "hub.git"), "show", f"main:{name}")
            self.assertEqual(sorted(json.loads(show("manifest.json"))), APPS[1::2])
            self.assertEqual(sorted(json.loads(show("failing.json"))), APPS[1::2])
            self.assertEqual(sorted(json.loads(show("tried.json"))), APPS[0::2])
            for app in APPS:
                self.assertIn(f"| {app} |", show("STATUS.md"))
            self.assertEqual(len(git(os.path.join(tmp, "hub.git"), "log", "--format=%h", "main").split()), len(APPS) + 1)

    def test_it_refuses_to_reset_a_checkout_outside_a_workflow(self):
        env = {k: v for k, v in os.environ.items() if k != "GITHUB_ACTIONS"}
        r = subprocess.run([os.path.join(HERE, "publish.sh"), "/nonexistent", "app0"], env=env, capture_output=True)
        self.assertEqual(r.returncode, 1)


    def publish_with(self, failures):
        """Runs publish.sh with a publish.py that fails this many times first; (exit code, commits on main)."""
        with tempfile.TemporaryDirectory() as tmp:
            first = os.path.join(tmp, "first")
            os.makedirs(os.path.join(first, "tools"))
            shutil.copy(os.path.join(HERE, "publish.sh"), os.path.join(first, "tools"))
            count = os.path.join(tmp, "count")
            with open(os.path.join(first, "tools", "publish.py"), "w") as f:
                f.write(f"import sys\nopen({count!r}, 'a').write('x')\n"
                        f"if len(open({count!r}).read()) <= {failures}:\n    sys.exit('no')\n"
                        "for name in ('manifest.json', 'STATUS.md', 'tried.json', 'failing.json'):\n    open(name, 'w').write('new')\n")
            git(first, "init", "-q", "-b", "main")
            git(first, "add", "-A")
            git(first, "commit", "-q", "-m", "start")
            git(tmp, "clone", "-q", "--bare", first, "hub.git")
            git(tmp, "clone", "-q", "hub.git", "app")
            r = subprocess.run([os.path.join(tmp, "app", "tools", "publish.sh"), tmp, "app"], capture_output=True, timeout=60,
                               env={**os.environ, "GITHUB_ACTIONS": "true", "PUBLISH_WAIT": "1"})
            return r.returncode, len(git(os.path.join(tmp, "hub.git"), "log", "--format=%h", "main").split())

    def test_a_short_api_failure_is_tried_again(self):
        self.assertEqual(self.publish_with(2), (0, 2))

    def test_a_lasting_failure_fails_the_job(self):
        self.assertEqual(self.publish_with(9), (1, 1))


class TryAgain(unittest.TestCase):
    def test_a_failed_app_is_tried_for_a_few_days(self):
        day = lambda ago: (publish.today() - publish.datetime.timedelta(days=ago)).isoformat()
        self.assertTrue(publish.try_again("a", {"a": day(1)}))
        self.assertTrue(publish.try_again("a", {"a": day(publish.TRY_DAYS - 1)}))
        self.assertFalse(publish.try_again("a", {"a": day(publish.TRY_DAYS)}))
        self.assertFalse(publish.try_again("a", {}))


class Release(unittest.TestCase):
    def calls(self, digest, draft=False):
        """The kinds of API call that publishing a zip makes when the release has one with this digest."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a.zip")
            with open(path, "wb") as f:
                f.write(b"zip")
            seen = []

            def api(method, where, body=None, content_type=""):
                seen.append(method)
                if where.endswith("/assets"):
                    return [{"id": 2, "name": "a.zip", "digest": digest or f"sha256:{publish.sha256(path)}"}]
                return {"id": 1, "size": 3, "draft": draft}

            with mock.patch.object(publish, "gitea", api):
                publish.release("a-1", path, "a", "")
            return seen

    def test_the_same_zip_is_not_sent_twice(self):
        self.assertEqual(self.calls(None), ["GET", "GET"])

    def test_another_zip_replaces_it(self):
        self.assertEqual(self.calls("sha256:0"), ["GET", "GET", "DELETE", "POST", "PATCH"])

    def test_a_draft_is_finished(self):
        self.assertIn("PATCH", self.calls(None, draft=True))


class Tests(unittest.TestCase):
    def problem(self, **parts):
        with tempfile.TemporaryDirectory() as folder:
            for part, result in parts.items():
                with open(os.path.join(folder, f"tests-{part}.json"), "w") as f:
                    json.dump({"app": "a", "id": "1", "part": part, "passed": True, "failed": [], **result}, f)
            with mock.patch.dict(os.environ, {"TESTS_DIR": folder}):
                return publish.test_problem("a", "1")

    def test_every_part_must_have_passed_for_this_build(self):
        self.assertIsNone(self.problem(units={}, programs={}, app={}))
        self.assertIn("did not finish", self.problem(units={}, app={}))
        self.assertIn("another build", self.problem(units={}, programs={}, app={"id": "2"}))
        self.assertIn("another build", self.problem(units={}, programs={}, app={"part": "units"}))
        self.assertEqual(self.problem(units={"passed": False, "failed": ["x::y"]}, programs={}, app={}), "tests failed: x::y")
        self.assertIn("did not build", self.problem(units={}, programs={}, app={"passed": False}))


class Start(unittest.TestCase):
    def problem(self, **changes):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a.zip")
            with open(path, "wb") as f:
                f.write(b"zip")
            os.mkdir(os.path.join(tmp, "start-a"))
            start = {"app": "a", "id": "1", "sha256": publish.sha256(path), "passed": True, "problem": None, **changes}
            if not changes.get("missing"):
                write(tmp, "start-a/start.json", start)
            with mock.patch.dict(os.environ, {"START_DIR": tmp}):
                return publish.start_problem("a", "1", path)

    def test_only_the_very_build_that_started_is_published(self):
        self.assertIsNone(self.problem())
        self.assertIn("another build", self.problem(sha256="0"))
        self.assertIn("another build", self.problem(id="2"))
        self.assertIn("did not finish", self.problem(missing=True))
        self.assertEqual(self.problem(passed=False, problem="stopped"), "start check: it crashed")
        self.assertEqual(self.problem(passed="yes", problem="<b>"), "start check: it does not work")


class Changes(unittest.TestCase):
    PATCHES = [{"checks": ["one", "two"]}, {"checks": ["two", "three"]}]

    def problem(self, patches=PATCHES, missing=False, **changes):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a.zip")
            with open(path, "wb") as f:
                f.write(b"zip")
            os.mkdir(os.path.join(tmp, "changes-a"))
            report = {"app": "a", "id": "1", "sha256": publish.sha256(path), "passed": ["one", "three", "two"], "failed": [], **changes}
            if not missing:
                write(tmp, "changes-a/changes.json", report)
            with mock.patch.dict(os.environ, {"CHANGES_DIR": tmp}):
                return publish.change_problem("a", "1", path, patches)

    def test_every_check_of_this_very_build_must_have_passed(self):
        self.assertIsNone(self.problem())
        self.assertIn("another build", self.problem(sha256="0"))
        self.assertIn("another build", self.problem(id="2"))
        self.assertIn("another build", self.problem(app="b"))
        self.assertIn("did not finish", self.problem(missing=True))
        self.assertEqual(self.problem(passed=["one", "<b>"], failed=["<b>"]), "our fixes don't work: two, three")
        self.assertEqual(self.problem(passed="one two three"), "our fixes don't work: one, two, three")

    def test_a_fix_without_checks_is_not_published(self):
        self.assertIn("no checks", self.problem(patches=[{"checks": ["one"]}, {}]))


if __name__ == "__main__":
    unittest.main()
