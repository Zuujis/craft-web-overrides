#!/usr/bin/env python3
"""Tests the parts of tools/change_check.py that need no browser, and how tools/prepare.py uses what it finds.

    python3 tools/change_check_test.py
"""
import inspect, json, os, sys, tempfile, threading, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import change_check  # noqa: E402
import prepare  # noqa: E402


class Overrides(unittest.TestCase):
    def test_every_fix_has_checks_that_exist(self):
        with open(os.path.join(change_check.ROOT, "overrides.json")) as f:
            apps = json.load(f)["apps"]
        for app in apps:
            self.assertIn(app, change_check.APPS)
            self.assertTrue(change_check.fixes_of(app))


class Browsers(unittest.TestCase):
    def test_both_browsers_take_the_same_calls(self):
        self.assertEqual(inspect.signature(change_check.Tab.page), inspect.signature(change_check.WebKit.page))


class RunChecks(unittest.TestCase):
    """`answers` says how each try of a check goes."""

    def run_them(self, fixes, answers, **how):
        tries, lock = {name: list(good) for name, good in answers.items()}, threading.Lock()
        self.ran = []

        def run(name):
            with lock:
                self.ran.append(name)
                return tries[name].pop(0)

        return change_check.run_checks(fixes, run, **how)

    def test_our_build_gets_a_second_try(self):
        answers = {"good": [True], "shaky": [False, True], "bad": [False, False]}
        self.assertEqual(self.run_them({"fix": list(answers)}, answers), (["good", "shaky"], ["bad"]))

    def test_the_original_must_pass_twice(self):
        answers = {"good": [True, True], "shaky": [True, False], "bad": [False]}
        self.assertEqual(self.run_them({"fix": list(answers)}, answers, twice=True), (["good"], ["bad", "shaky"]))

    def test_a_fix_already_known_to_be_needed_is_not_tested_further(self):
        names = [f"check{n}" for n in range(9)]
        passed, failed = self.run_them({"fix": names}, {name: [False] for name in names}, twice=True, stop_early=True)
        self.assertEqual(passed, [])
        self.assertTrue(1 <= len(failed) <= change_check.AT_ONCE)

    def test_another_fix_is_still_tested(self):
        passed, _ = self.run_them({"a": ["bad"], "b": ["good"]}, {"bad": [False], "good": [True, True]}, twice=True, stop_early=True)
        self.assertEqual(passed, ["good"])


class Needless(unittest.TestCase):
    def passed(self, report, folder=""):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, folder), exist_ok=True)
            with open(os.path.join(tmp, folder, "original.json"), "w") as f:
                f.write(report if isinstance(report, str) else json.dumps(report))
            return prepare.passed_without_us(tmp, "a", "v1.0.0")

    def test_only_a_report_about_this_release_counts(self):
        good = {"app": "a", "tag": "v1.0.0", "passed": ["one"]}
        self.assertEqual(self.passed(good), {"one"})
        self.assertEqual(self.passed(good, "original-a"), {"one"})
        for bad in ({**good, "tag": "v0.9.0"}, {**good, "app": "b"}, {**good, "passed": "one"}, {**good, "passed": [["one"]]}, [], "{"):
            self.assertEqual(self.passed(bad), set())
        self.assertEqual(prepare.passed_without_us("/nowhere", "a", "v1.0.0"), set())

    def test_a_fix_is_left_out_only_when_all_its_checks_passed(self):
        self.assertTrue(prepare.needless({"checks": ["one", "two"]}, {"one", "two", "three"}))
        self.assertFalse(prepare.needless({"checks": ["one", "two"]}, {"one"}))
        self.assertFalse(prepare.needless({"checks": []}, {"one"}))
        self.assertFalse(prepare.needless({}, {"one"}))


if __name__ == "__main__":
    unittest.main()
