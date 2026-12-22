#!/usr/bin/env python3
"""Tests of tools/start_check.py: python3 tools/start_check_test.py

With chromedriver (GitHub's runners have it) small pages that work and that break in every way are opened too.
"""
import concurrent.futures, contextlib, io, os, shutil, struct, subprocess, sys, tempfile, unittest, zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import start_check  # noqa: E402

DRIVER = os.environ.get("CHROMEWEBDRIVER") or shutil.which("chromedriver")
if os.environ.get("GITHUB_ACTIONS") == "true" and not DRIVER:
    sys.exit("chromedriver is missing: the start check could not run either")


def png(rows, methods=(0, 1, 2, 3, 4)):
    """An RGB PNG of these rows of bytes, with the filters used in turn."""
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    raw, above = b"", bytes(len(rows[0]))
    for y, row in enumerate(rows):
        method = methods[y % len(methods)]
        raw += bytes([method])
        for x, value in enumerate(row):
            left = row[x - 3] if x >= 3 else 0
            corner = above[x - 3] if x >= 3 else 0
            up = above[x]
            guess = left + up - corner
            paeth = min((left, up, corner), key=lambda v: abs(guess - v))
            raw += bytes([(value - (0, left, up, (left + up) // 2, paeth)[method]) & 255])
        above = row
    head = struct.pack(">IIBBBBB", len(rows[0]) // 3, len(rows), 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class Picture(unittest.TestCase):
    rows = [bytes((x * y * 7 + x) & 255 for x in range(90)) for y in range(40)]

    def test_every_filter_is_read(self):
        self.assertEqual([bytes(row) for row in start_check.pixels(png(self.rows))[1]], self.rows)

    def test_a_flat_picture_is_not_a_picture(self):
        self.assertTrue(start_check.has_picture(png(self.rows)))
        self.assertFalse(start_check.has_picture(png([bytes([30] * 90)] * 40)))


class Log(unittest.TestCase):
    def test_only_real_breakage_counts(self):
        icon = {"level": "SEVERE", "source": "network", "message": "favicon.ico 404 (Not Found)"}
        panic = {"level": "SEVERE", "source": "console-api", "message": "panicked at src/lib.rs:1:1"}
        thrown = {"level": "SEVERE", "source": "javascript", "message": "TypeError: x"}
        self.assertEqual(start_check.crashes([icon]), [])
        self.assertEqual(len(start_check.crashes([icon, panic, thrown])), 2)


# An app's page: a canvas, a loading screen, and a "stopped" screen. {script} is what differs.
PAGE = """<!doctype html><style>body {{ margin: 0 }} canvas {{ position: absolute; width: 100vw; height: 100vh }}</style>
<canvas id="a_canvas" width="800" height="500"></canvas><div id="a_loading">Loading</div>
<div id="a_stopped" hidden>It stopped</div>
<script>
const canvas = document.querySelector("canvas");
function draw() {{
  const c = canvas.getContext("2d");
  for (let n = 0; n < 60; n++) {{ c.fillStyle = `hsl(${{n * 6}} 70% 50%)`; c.fillRect(n * 13, 0, 13, 500); }}
}}
function loaded() {{ document.getElementById("a_loading").remove(); }}
{script}
</script>"""


@unittest.skipUnless(DRIVER, "needs chromedriver")
class Pages(unittest.TestCase):
    def problem(self, script):
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "index.html"), "w") as f:
                f.write(PAGE.format(script=script))
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                found = start_check.check_folder(folder, lambda step, png: None, seconds=6, run_seconds=3)
            print(f"{self._testMethodName}: {found}\n{printed.getvalue()}")
            return found

    def test_a_working_app_passes(self):
        self.assertIsNone(self.problem("draw(); loaded();"))

    def test_a_missing_script(self):
        self.assertEqual(self.problem("import('./gone.js').then(loaded).catch(() => {}); draw();"), "loading")

    def test_an_empty_window(self):
        self.assertEqual(self.problem("loaded();"), "blank")

    def test_a_window_that_goes_empty_when_used(self):
        self.assertEqual(self.problem("draw(); loaded(); addEventListener('mousedown', () => canvas.remove());"), "blank")

    def test_a_crash_while_loading(self):
        self.assertEqual(self.problem("draw(); throw new Error('no');"), "stopped")

    def test_a_crash_when_used(self):
        self.assertEqual(self.problem("draw(); loaded(); addEventListener('keydown', () => { throw new Error('no'); });"), "stopped")

    def test_a_panic_that_is_only_logged(self):
        self.assertEqual(self.problem("draw(); loaded(); setTimeout(() => console.error('panicked at x.rs'), 1500);"), "stopped")

    def test_a_crash_in_a_new_document(self):
        self.assertEqual(self.problem("draw(); loaded(); addEventListener('keydown', (e) => "
                                      "{ if (e.ctrlKey && e.key === 'n') throw new Error('no'); });"), "stopped")

    def test_saved_work_that_stops_the_next_start(self):
        self.assertEqual(self.problem("draw(); if (!localStorage.saved) loaded(); localStorage.saved = 1;"), "loading")

    def test_the_stopped_screen(self):
        self.assertEqual(self.problem("draw(); loaded(); setTimeout(() => { a_stopped.hidden = false; }, 1500);"), "stopped")

    def test_something_the_live_site_forbids(self):
        self.assertEqual(self.problem("draw(); new Function('loaded()')();"), "stopped")


def run_alone(name):
    """Runs one test in a process of its own; (passed, output)."""
    done = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), name],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    return done.returncode == 0, done.stdout


def run_side_by_side():
    """The pages mostly wait, and every app's build waits for them, so four are open at a time. The number that failed."""
    names = [f"{case.__name__}.{name}" for case in (Picture, Log, Pages)
             for name in unittest.defaultTestLoader.getTestCaseNames(case)]
    failed = []
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for name, (passed, output) in zip(names, pool.map(run_alone, names)):
            print(output, flush=True)
            if not passed:
                failed.append(name)
    print(f"{len(names)} tests, {len(failed)} failed: {', '.join(failed) or 'none'}")
    return len(failed)


if __name__ == "__main__":
    if DRIVER and len(sys.argv) == 1:
        sys.exit(1 if run_side_by_side() else 0)
    unittest.main()
