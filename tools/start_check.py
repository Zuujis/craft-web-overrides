#!/usr/bin/env python3
"""Starts a built web app in a real browser and says whether it works.

    tools/start_check.py <app> <folder with result.json and the app's zip> <result dir>

The zip is unpacked and served from this machine under the same rules as the live site (its content security policy), and
opened in headless Chrome through chromedriver. The app passes when

- its loading screen goes away and its canvas shows a picture that is not one flat color,
- it still runs, answers and shows a picture after some mouse and keyboard input and in a new document,
- it starts again when the page is reloaded, with what it saved in the browser,
- it never shows its "stopped" screen, panics, or leaves an error uncaught.

Writes <result dir>/start.json, which tools/publish.py requires before it publishes, and a picture of each step:
started.png, used.png and reloaded.png.
Needs Chrome and chromedriver, which GitHub's Ubuntu runners have, and nothing else.
"""
import base64, collections, functools, glob, hashlib, http.server, json, os, re, shutil, socket, struct, subprocess, sys
import tempfile, threading, time, urllib.error, urllib.request, zipfile, zlib

# There is no graphics card on the runner, so Chrome draws in software and a large app takes a while.
START_SECONDS = 240
# How long the app runs after the input.
RUN_SECONDS = 15
SIZE = (1280, 800)
# The live site's policy. There the mirror moves inline scripts into files, so here they are allowed.
POLICY = ("default-src 'self'; script-src 'self' 'wasm-unsafe-eval' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
          "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; media-src 'self' data: blob:; "
          "worker-src 'self' blob:; object-src 'none'; base-uri 'self'; form-action 'self'")
# The names WebDriver has for these keys.
ESCAPE, CONTROL, ENTER = "\ue00c", "\ue009", "\ue007"
# What went wrong, as tools/publish.py words it.
LOADING, BLANK, STOPPED, FROZEN, BROWSER = "loading", "blank", "stopped", "frozen", "browser"

LOOK = """
const shown = (e) => !!e && e.getClientRects().length > 0 && getComputedStyle(e).visibility !== "hidden";
const text = (list) => [...list].filter(shown).map((e) => e.innerText.trim()).join(" ").slice(0, 500);
const canvas = [...document.querySelectorAll("canvas")].filter(shown).map((e) => e.getBoundingClientRect());
return {
  canvas: canvas.some((r) => r.width >= innerWidth / 2 && r.height >= innerHeight / 2),
  loading: [...document.querySelectorAll('#loading, [id$="_loading"]')].some(shown),
  stopped: text(document.querySelectorAll('#fatal, [id$="_stopped"], #status.err')),
};
"""
# Answers only when the page still draws frames.
FRAMES = "const done = arguments[0]; requestAnimationFrame(() => requestAnimationFrame(() => done(true)));"


class Problem(Exception):
    def __init__(self, kind, detail=""):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind


def crashes(entries):
    """The browser log messages that mean the app broke. A missing icon, for example, does not."""
    found = []
    for entry in entries:
        message = entry.get("message", "")
        uncaught = entry.get("source") == "javascript" and entry.get("level") == "SEVERE"
        if uncaught or re.search(r"panicked at|RuntimeError: |Uncaught ", message):
            found.append(message[:500])
    return found


def pixels(png):
    """The rows of an 8-bit PNG without interlacing, as Chrome makes them: (bytes per pixel, rows)."""
    if png[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    at, data, header = 8, b"", None
    while at < len(png):
        length, kind = struct.unpack(">I4s", png[at:at + 8])
        body = png[at + 8:at + 8 + length]
        at += length + 12
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            data += body
    width, height, depth, color, _, _, interlace = header
    if depth != 8 or color not in (2, 6) or interlace:
        raise ValueError("unexpected kind of PNG")
    step = 3 if color == 2 else 4
    stride = width * step
    raw = zlib.decompress(data)
    rows, above = [], bytearray(stride)
    for y in range(height):
        start = y * (stride + 1)
        method = raw[start]
        row = bytearray(raw[start + 1:start + 1 + stride])
        for x in range(stride if method else 0):
            left = row[x - step] if x >= step else 0
            up = above[x]
            if method == 1:
                add = left
            elif method == 2:
                add = up
            elif method == 3:
                add = (left + up) // 2
            else:
                corner = above[x - step] if x >= step else 0
                guess = left + up - corner
                add = min((abs(guess - left), 0, left), (abs(guess - up), 1, up), (abs(guess - corner), 2, corner))[2]
            row[x] = (row[x] + add) & 255
        rows.append(row)
        above = row
    return step, rows


def has_picture(png):
    """Whether the picture shows something: many colors, and no single one nearly everywhere."""
    step, rows = pixels(png)
    colors = collections.Counter(bytes(row[x:x + 3]) for row in rows[::2] for x in range(0, len(row), step * 2))
    return len(colors) >= 24 and colors.most_common(1)[0][1] < 0.985 * sum(colors.values())


class Files(http.server.SimpleHTTPRequestHandler):
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                      ".wasm": "application/wasm", ".js": "text/javascript", ".mjs": "text/javascript"}

    def end_headers(self):
        self.send_header("Content-Security-Policy", POLICY)
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.path.split("?")[0].endswith(("/", ".html")):
            # The page names its build's files. A kept page of another release would ask for files this one lacks.
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, *args):
        pass


class Browser:
    """A headless Chrome."""

    def __enter__(self):
        folder = os.environ.get("CHROMEWEBDRIVER", "")
        driver = os.path.join(folder, "chromedriver") if folder else shutil.which("chromedriver")
        if not driver or not os.path.exists(driver):
            sys.exit("chromedriver is not installed")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        self.process = subprocess.Popen([driver, f"--port={port}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.open()
        except BaseException:
            self.process.kill()
            raise
        return self

    def options(self):
        return {"args": ["--headless=new", f"--window-size={SIZE[0]},{SIZE[1]}", "--mute-audio", "--no-first-run",
                         "--ignore-gpu-blocklist", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"]}

    def open(self):
        for _ in range(50):
            try:
                self.call("GET", "/status")
                break
            except OSError:
                time.sleep(0.2)
        asked = {"capabilities": {"alwaysMatch": {"browserName": "chrome", "goog:chromeOptions": self.options(),
                                                  "goog:loggingPrefs": {"browser": "ALL"},
                                                  "timeouts": {"script": 60000, "pageLoad": 120000}}}}
        self.base += "/session/" + self.call("POST", "/session", asked)["sessionId"]

    def __exit__(self, *_):
        try:
            self.call("DELETE", "")
        except (OSError, Problem):
            pass
        self.process.kill()
        self.process.wait()

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, method=method, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=150) as r:
                return json.load(r)["value"]
        except urllib.error.HTTPError as e:
            value = json.load(e)["value"]
            kind = FROZEN if "timeout" in value["error"] else BROWSER
            raise Problem(kind, f"{value['error']}: {value['message'][:300]}") from None
        except TimeoutError:
            raise Problem(FROZEN, "the browser does not answer") from None

    def run(self, script, wait=False):
        return self.call("POST", "/execute/async" if wait else "/execute/sync", {"script": script, "args": []})

    def picture(self):
        return base64.b64decode(self.call("GET", "/screenshot"))

    def log(self):
        return self.call("POST", "/se/log", {"type": "browser"})

    def press(self, *keys):
        """Presses the keys together, then lets them go."""
        down = [{"type": "keyDown", "value": key} for key in keys]
        up = [{"type": "keyUp", "value": key} for key in reversed(keys)]
        self.call("POST", "/actions", {"actions": [{"type": "key", "id": "keys", "actions": down + up}]})
        time.sleep(1)

    def use(self):
        """Clicks and types, opens a new document (Ctrl+N, and Enter for its dialog), then drags and types in it."""
        def move(x, y):
            return {"type": "pointerMove", "duration": 200, "x": x, "y": y}

        middle = (SIZE[0] // 2, SIZE[1] // 2 - 60)
        down, up = {"type": "pointerDown", "button": 0}, {"type": "pointerUp", "button": 0}

        def mouse(*actions):
            self.call("POST", "/actions", {"actions": [{"type": "pointer", "id": "mouse", "actions": list(actions)}]})
            time.sleep(1)

        mouse(move(200, 20), move(60, 300), move(*middle), down, up, move(middle[0] + 90, middle[1] + 40))
        self.press("a")
        self.press(ESCAPE)
        self.press(CONTROL, "n")
        self.press(ENTER)
        time.sleep(3)
        mouse(move(*middle), down, move(middle[0] + 90, middle[1] + 60), up)
        self.press("a")


def look(browser, log):
    """The state of the page. Raises when the app has stopped."""
    log += browser.log()
    broken = crashes(log)
    if broken:
        raise Problem(STOPPED, broken[0])
    state = browser.run(LOOK)
    if state["stopped"]:
        raise Problem(STOPPED, state["stopped"])
    return state


def check(browser, url, save, seconds=START_SECONDS, run_seconds=RUN_SECONDS):
    """Raises a Problem when the app at the address does not work. `save` gets every picture and the step it shows."""
    log = []

    def painted(step):
        png = browser.picture()
        save(step, png)
        return has_picture(png)

    def wait_for_start(step):
        begin = time.monotonic()
        while True:
            state = look(browser, log)
            ready = state["canvas"] and not state["loading"]
            if ready and painted(step):
                print(f"{step} after {time.monotonic() - begin:.0f} seconds", flush=True)
                return
            if time.monotonic() - begin > seconds:
                painted(step)
                raise Problem(BLANK if ready else LOADING, f"not {step} after {seconds} seconds: {state}")
            time.sleep(1)

    def still_runs(step):
        browser.run(FRAMES, wait=True)
        state = look(browser, log)
        if not state["canvas"] or state["loading"] or not painted(step):
            raise Problem(BLANK, f"{step}: {state}")

    try:
        browser.call("POST", "/url", {"url": url})
        wait_for_start("started")
        browser.use()
        time.sleep(run_seconds)
        still_runs("used")
        browser.call("POST", "/refresh", {})
        wait_for_start("reloaded")
        time.sleep(min(run_seconds, 5))
        still_runs("reloaded")
    finally:
        for entry in log[:60]:
            print(f"  {entry.get('level')} {entry.get('message', '')[:300]}")


def page_folder(root):
    """The folder of the unpacked zip that holds index.html."""
    found = [root] + sorted(glob.glob(os.path.join(root, "*/")))
    return next((folder for folder in found if os.path.exists(os.path.join(folder, "index.html"))), None)


def check_folder(folder, save, **limits):
    """The kind of problem the app in the folder has, or None. A slow start or a browser error is tried once more."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Files, directory=folder))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    problem = None
    try:
        for _ in range(2):
            try:
                with Browser() as browser:
                    check(browser, f"http://127.0.0.1:{server.server_port}/", save, **limits)
                return None
            except Problem as e:
                print(f"problem: {e}", flush=True)
                problem = e.kind
            except (OSError, ValueError) as e:
                print(f"problem with the browser: {e}", flush=True)
                problem = BROWSER
            if problem in (STOPPED, BLANK):
                break
        return problem
    finally:
        server.shutdown()
        server.server_close()


def main():
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    app, built, out = sys.argv[1:]
    os.makedirs(out, exist_ok=True)
    zips = glob.glob(os.path.join(glob.escape(built), f"{app}-web-*.zip"))
    if len(zips) != 1:
        print(f"{len(zips)} zips: nothing to start")
        return
    with open(os.path.join(built, "result.json")) as f:
        ident = json.load(f).get("id")
    with open(zips[0], "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()

    def save(step, png):
        with open(os.path.join(out, f"{step}.png"), "wb") as f:
            f.write(png)

    with tempfile.TemporaryDirectory() as root:
        with zipfile.ZipFile(zips[0]) as z:
            z.extractall(root)
        folder = page_folder(root)
        problem = check_folder(folder, save) if folder else LOADING
    with open(os.path.join(out, "start.json"), "w") as f:
        json.dump({"app": app, "id": ident, "sha256": digest, "passed": problem is None, "problem": problem}, f, indent=2)
    if problem:
        sys.exit(f"{app} does not work: {problem}")
    print(f"{app} starts and runs")


if __name__ == "__main__":
    main()
