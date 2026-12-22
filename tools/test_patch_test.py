#!/usr/bin/env python3
"""Tests of tools/test_patch.py, with a stand-in for cargo: python3 tools/test_patch_test.py"""
import contextlib, io, json, os, subprocess, sys, tempfile, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_patch  # noqa: E402

FAILS = "failures:\n    a::one\n    a::two\n\ntest result: FAILED\nerror: test failed, to rerun pass `-p a`\n"
NO_BUILD = "error[E0425]: cannot find value\nerror: could not compile `a` (lib test)\n"


def git(folder, *args):
    return subprocess.run(["git", "-C", folder, "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def commit(folder, files, message):
    for name, text in files.items():
        os.makedirs(os.path.dirname(os.path.join(folder, name)), exist_ok=True)
        with open(os.path.join(folder, name), "w") as f:
            f.write(text)
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", message)
    return git(folder, "rev-parse", "HEAD")


class TestPatch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = tmp.name
        self.src = os.path.join(tmp.name, "src")
        self.lib = os.path.join(tmp.name, "libs", "craft-libs")
        for folder in (self.src, self.lib):
            os.makedirs(folder)
            git(folder, "init", "-q")
        crate = lambda name: f'[package]\nname = "{name}"\n'
        commit(self.src, {"crates/engine/Cargo.toml": crate("a-engine"), "crates/engine/src/lib.rs": "",
                          "crates/other/Cargo.toml": crate("a-other"), "apps/a-web/Cargo.toml": crate("a-web"),
                          "apps/a-web/src/main.rs": ""}, "release")
        git(self.src, "tag", "v1")
        self.head = commit(self.src, {"crates/engine/src/lib.rs": "// fix", "apps/a-web/src/main.rs": "// fix",
                                      "crates/other/README.md": "words"}, "fix")
        self.base = commit(self.lib, {"Cargo.lock": '[[package]]\nname = "wasm-bindgen"\nversion = "0.2.1"\n'}, "library")
        self.used = commit(self.lib, {"crates/keep/Cargo.toml": crate("keep") + "wasm-bindgen-test = 1\n"}, "ours")
        self.prepared = {"tag": "v1", "libs": [{"lib": "l", "branch": "Zuujis/craft-libs:x", "commit": self.used}]}
        with open(os.path.join(self.out, "overrides.json"), "w") as f:
            json.dump({"libs": {"l": {"base": self.base}}}, f)

    def run_with(self, answer):
        """The result when cargo answers (packages, patched?, options) with (passed, output)."""
        calls = []

        def cargo(src, packages, names=(), options=(), env=None):
            patched = git(src, "rev-parse", "HEAD") in (self.head, self.used)
            calls.append((packages, patched))
            return answer(packages, patched, options)

        with mock.patch.object(test_patch, "cargo_test", cargo), mock.patch.object(test_patch, "ROOT", self.out), \
                mock.patch.object(test_patch, "browser_test", lambda src, packages, tools: answer(["browser"], True, ())[0]), \
                contextlib.redirect_stdout(io.StringIO()):
            result = test_patch.test(self.src, self.out, self.prepared)
        self.assertEqual(git(self.src, "rev-parse", "HEAD"), self.head)
        return result, calls

    def test_everything_our_fixes_change_is_tested(self):
        result, calls = self.run_with(lambda *a: (True, ""))
        self.assertTrue(result["passed"])
        self.assertEqual(result["packages"], ["a-engine", "a-web", "keep"])
        self.assertEqual(len(calls), 3)

    def test_each_part_can_fail_the_app(self):
        for part in ("a-engine", "a-web", "keep", "browser"):
            result, _ = self.run_with(lambda packages, patched, _: (True, "") if part not in packages or not patched else (False, FAILS))
            self.assertFalse(result["passed"], part)

    def test_what_fails_without_the_patch_too_is_ignored(self):
        result, _ = self.run_with(lambda packages, patched, _: (False, FAILS) if "a-web" in packages else (True, ""))
        self.assertTrue(result["passed"])
        self.assertEqual(result["ignored"], ["a::one", "a::two"])

    def test_an_app_that_never_builds_here_is_ignored_but_not_a_library(self):
        for part, passed in (("a-web", True), ("a-engine", False)):
            result, _ = self.run_with(lambda packages, patched, _: (False, NO_BUILD) if part in packages else (True, ""))
            self.assertEqual(result["passed"], passed, part)

    def test_an_app_that_our_fix_stops_from_building_fails(self):
        result, _ = self.run_with(lambda packages, patched, _: (False, NO_BUILD) if "a-web" in packages and patched else (True, ""))
        self.assertFalse(result["passed"])


if __name__ == "__main__":
    unittest.main()
