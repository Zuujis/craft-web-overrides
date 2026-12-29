#!/usr/bin/env python3
"""Tests in a real browser what each of our fixes is for, on storytold's own release or on our build.

    tools/change_check.py original <app> <result dir>
    tools/change_check.py patched <app> <folder with result.json and the app's zip> <result dir>

overrides.json names the checks of every fix (`checks`). Each check does what a person would: edit, reload, close the
browser by force, save, open a second tab. Then it looks at the document.

`original` runs first, on the zip storytold released, before any of our code goes in. A fix whose checks all pass there,
twice, is not needed (tools/prepare.py leaves it out). It stops testing a fix once one of its checks has failed; --all
runs every check. Writes <result dir>/original.json: {app, tag, passed, failed}.

`patched` runs every check on our build, and tools/publish.py publishes it only when all of them passed. A check that fails
is tried once more. Writes <result dir>/changes.json: {app, id, sha256, passed, failed}.

Needs Chrome and chromedriver (GitHub's Ubuntu runners have them). The checks named safari_... need WebKitGTK and
Xvfb: tools/webkit.py opens the page in WebKit, the engine Safari uses.
"""
import base64, concurrent.futures, contextlib, functools, glob, hashlib, http.server, json, os, re, select, subprocess, sys
import tempfile, threading, time, traceback, urllib.request, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import prepare  # noqa: E402
import start_check  # noqa: E402
from start_check import CONTROL, ENTER, Problem  # noqa: E402

# How many checks run at the same time: a runner has four processors and each Chrome draws in software.
AT_ONCE = 3
# How long a document may take to come back after the app has started.
RETURN_SECONDS = 40
# WebKit's WebGPU refuses a shader function with more bytes of variables. Arrays that fill it leave no room for the others.
SHADER_BYTES = 8192

# A real BeforeUnloadEvent: our guard doesn't take another event for one.
ASKS = """
const leaving = document.createEvent("BeforeUnloadEvent");
leaving.initEvent("beforeunload", false, true);
dispatchEvent(leaving);
return leaving.defaultPrevented;
"""
# What a page sees when its tab is hidden.
HIDE = """
Object.defineProperty(document, "visibilityState", {configurable: true, get: () => "hidden"});
Object.defineProperty(document, "hidden", {configurable: true, get: () => true});
document.dispatchEvent(new Event("visibilitychange"));
"""
# The browser's own "Save as" dialog, which nobody could answer here: takes the name the app proposes, and gives a file in
# the browser's private storage. The apps write to it as they do to a file the user picked.
SAVE_DIALOG = """
delete window.showOpenFilePicker;
window.showSaveFilePicker = async (options) => {
  const folder = await (await navigator.storage.getDirectory()).getDirectoryHandle("saved-by-the-test", {create: true});
  return folder.getFileHandle((options && options.suggestedName) || "unnamed", {create: true});
};
"""
PICKED = """
const done = arguments[arguments.length - 1];
(async () => {
  const files = {}, root = await navigator.storage.getDirectory();
  const folder = await root.getDirectoryHandle("saved-by-the-test", {create: true});
  for await (const [name, handle] of folder.entries()) {
    const file = await handle.getFile();
    if (file.size) files[name] = [...new Uint8Array(await file.slice(0, 4).arrayBuffer())];
  }
  return files;
})().then(done, () => done({}));
"""
# Runs a page script without waiting for it. An idle page draws no frames, and PDFCraft answers only while it draws, so
# the mouse has to move in the meantime.
STARTED_ONLY = """
window.testAnswer = null;
(function () { %s })((answer) => { window.testAnswer = answer; });
"""
IN_DOCUMENT = "return JSON.stringify(await w.docInspect()).includes(m);"


class Failed(Exception):
    """The app does not do what the check asks for."""


class App:
    """How to work an app through the commands its page offers (window.<app>). `w` is that object, `x` runs a command and
    `m` is the text to put into the document."""

    # Whether its page answers only while it draws.
    sleeps = False

    def __init__(self, name, edit, find=IN_DOCUMENT, new="", query="", keep="", clicks=()):
        self.name = name
        self.scripts = {"edit": edit, "find": find, "new": new, "keep": keep}
        self.query = query
        # Where the recovery dialog may have its button, from the middle of the page.
        self.clicks = clicks

    def do(self, tab, step, marker=""):
        script = self.scripts[step]
        return self.ask(tab, script, marker) if script else None

    def ask(self, tab, script, marker=""):
        return tab.page(self.name, script, marker, moving=self.sleeps)

    def ready(self, tab):
        self.ask(tab, "await w.commands();")

    def new(self, tab):
        self.do(tab, "new")

    def edit(self, tab, marker):
        self.do(tab, "edit", marker)

    def has(self, tab, marker):
        try:
            return self.do(tab, "find", marker) is True
        except Failed as e:
            if "no document" in str(e).lower():
                return False
            raise

    def recover(self, tab, marker="Marker one"):
        """Answers the app's own recovery dialog, if it has one."""
        for x, y in self.clicks:
            tab.click_from_middle(x, y)
            if self.has(tab, marker):
                return

    def save(self, tab):
        tab.press(CONTROL, "s")

    def keep(self, tab):
        """Makes the app write its copy now, where its own interval is too long to wait for."""
        self.do(tab, "keep")


class PdfCraft(App):
    """Its documents hold no text we could search for, so the number of pages is the mark."""
    PAGES = {"Marker one": 2, "Marker two": 3}
    sleeps = True

    def has(self, tab, marker):
        pages = self.ask(tab, "return (await w.docInspect()).documents.map((d) => d.pages);")
        return self.PAGES[marker] in pages

    def recover(self, tab, marker="Marker one"):
        # "Recover unsaved documents?"
        tab.press(ENTER)


class VectorCraft(App):
    """Offers its copies in storytold's shared recovery dialog, one document at a time; Enter means Recover."""

    def recover(self, tab, marker="Marker one"):
        tab.press(ENTER)


class ByHand(App):
    """An app whose page offers no commands: worked with keyboard and mouse. Its only sign of an unsaved document is that
    it asks before leaving, so its checks can't tell one document from another."""

    def __init__(self, name, tool, wait=0, dialog=False, query=""):
        super().__init__(name, "", query=query)
        self.tool, self.wait, self.dialog = tool, wait, dialog

    def ready(self, tab):
        pass

    def new(self, tab):
        tab.press(CONTROL, "n")
        tab.press(ENTER)
        time.sleep(3)

    def edit(self, tab, marker):
        tab.press(self.tool)
        tab.drag((560, 340), (700, 440))

    def has(self, tab, marker):
        return tab.asks()

    def recover(self, tab, marker="Marker one"):
        if self.dialog:
            tab.press(ENTER)

    def keep(self, tab):
        time.sleep(self.wait)


APPS = {app.name: app for app in (
    App("gridcraft", "await x('cell.set', {cell: 'B2', input: m});",
        "return JSON.stringify(await x('cell.get', {cell: 'B2'})).includes(m);"),
    App("deckcraft", "await x('insert.textBox', {text: m});",
        "return JSON.stringify(await x('text.find', {text: m})).includes('\"slide');"),
    App("wordcraft", "await x('text.insert', {text: m});",
        "return JSON.stringify(await x('document.text', {})).includes(m);",
        new="await x('file.new', {});"),
    # "Recover" is right of "Discard", at the left end of the dialog: coming from the right reaches it first.
    App("soundcraft", "await x('markers.add', {name: m});", query="?empty", new="await x('session.new', {});",
        clicks=[(x, y) for y in (-42, -54, -30, -66, -78) for x in range(40, -101, -20)]),
    # "Open" in a list of one or two drawings; "Discard" is 60 to its right.
    App("cadcraft", "await x('text', {at: [1, 1], text: m});", clicks=[(31, -6), (31, -20), (31, 6)]),
    PdfCraft("pdfcraft", """
const open = (await w.docInspect()).documents.find((d) => d.active);
for (let pages = open.pages; pages < (m === "Marker two" ? 3 : 2); pages++) await x('page.insert_blank', {});
""", new="await x('create.blank', {});",
             query="?control=1"),
    VectorCraft("vectorcraft", """
await x('shape.rectangle', {x: 40, y: 40, width: 90, height: 60});
await x('layer.setProps', {name: m});
""", "return JSON.stringify([await w.docInspect(), await x('layer.list', {}).catch(() => 0)]).includes(m);",
        new="await x('file.new', {});", keep="await x('file.recovery.save', {});"),
    App("effectcraft", "await x('comp.new', {name: m, width: 320, height: 180, duration: 2});",
        "return JSON.stringify([await w.inspect(), await x('project.summary', {})]).includes(m);", keep="await w.flush();"),
    App("filmcraft", "await x('file.newBin', {name: m});", "return JSON.stringify(await x('project.inspect', {})).includes(m);"),
    ByHand("designcraft", "m"),
    # Its shortest wait before a copy, and the one it starts with, is ten minutes.
    ByHand("photocraft", "b", wait=640, dialog=True),
)}


class Tab(start_check.Browser):
    """A Chrome with a profile of its own, which outlives it."""

    def __init__(self, profile, downloads):
        self.profile, self.downloads = profile, downloads

    def options(self):
        options = super().options()
        options["args"].append(f"--user-data-dir={self.profile}")
        options["prefs"] = {"download.default_directory": self.downloads, "download.prompt_for_download": False,
                            "profile.default_content_setting_values.automatic_downloads": 1}
        return options

    def open(self):
        super().open()
        self.call("POST", "/goog/cdp/execute", {"cmd": "Page.addScriptToEvaluateOnNewDocument",
                                                 "params": {"source": SAVE_DIALOG}})

    def page(self, app, script, marker="", moving=False):
        text = f"""
const done = arguments[arguments.length - 1];
(async () => {{
  const w = window[{json.dumps(app)}], m = {json.dumps(marker)}, x = (command, params) => w.execute(command, params);
  {script}
}})().then((value) => done({{value: value === undefined ? null : value}}), (e) => done({{error: String(e && e.message || e)}}));
"""
        answer = self.run_moving(text) if moving else self.run(text, wait=True)
        if "error" in answer:
            raise Failed(f"{app} answered: {answer['error'][:400]}")
        return answer["value"]

    def run_moving(self, text):
        """Runs an asynchronous script and moves the mouse until it is done, which keeps the app drawing."""
        self.run(STARTED_ONLY % text)
        begin = time.monotonic()
        x = 300
        while time.monotonic() - begin < 40:
            x = 700 - x
            move = {"type": "pointerMove", "duration": 50, "x": x, "y": 300}
            self.call("POST", "/actions", {"actions": [{"type": "pointer", "id": "mouse", "actions": [move]}]})
            answer = self.run("return window.testAnswer;")
            if answer:
                return answer
        raise Failed("the page gave no answer within 40 s, although the mouse moved")

    def asks(self):
        return self.run(ASKS) is True

    def drag(self, start, end):
        def move(at):
            return {"type": "pointerMove", "duration": 200, "x": at[0], "y": at[1]}

        middle = ((start[0] + end[0]) // 2, (start[1] + end[1]) // 2)
        actions = [move(start), {"type": "pointerDown", "button": 0}, move(middle), move(end), {"type": "pointerUp", "button": 0}]
        self.call("POST", "/actions", {"actions": [{"type": "pointer", "id": "mouse", "actions": actions}]})
        time.sleep(1)

    def click_from_middle(self, x, y):
        width, height = self.run("return [innerWidth, innerHeight];")
        at = {"type": "pointerMove", "duration": 100, "x": width // 2 + x, "y": height // 2 + y}
        actions = [at, {"type": "pause", "duration": 100}, {"type": "pointerDown", "button": 0},
                   {"type": "pause", "duration": 80}, {"type": "pointerUp", "button": 0}]
        self.call("POST", "/actions", {"actions": [{"type": "pointer", "id": "mouse", "actions": actions}]})
        time.sleep(0.4)

    def kill(self):
        """Ends Chrome at once, as a crash or an empty battery does."""
        subprocess.run(["pkill", "-KILL", "-f", f"user-data-dir={self.profile}"], check=False)
        self.process.kill()
        self.process.wait()
        for name in glob.glob(os.path.join(glob.escape(self.profile), "Singleton*")):
            os.unlink(name)


class Bench:
    """One check's own server, browser profile and folder, so that no check sees another one's work."""

    def __init__(self, app, folder, original, work, note):
        self.app, self.folder, self.original, self.note = app, folder, original, note
        self.profile, self.downloads = os.path.join(work, "profile"), os.path.join(work, "downloads")
        os.makedirs(self.downloads)
        self.server = None

    def serve(self, folder):
        """Serves the folder. The address stays the same, so the page keeps what it saved in the browser."""
        handler = functools.partial(start_check.Files, directory=folder)
        if self.server:
            self.server.RequestHandlerClass = handler
            return
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}/{self.app.query}"

    def browser(self):
        return Tab(self.profile, self.downloads)

    def open(self, tab):
        tab.call("POST", "/url", {"url": self.url})
        self.started(tab)

    def refresh(self, tab):
        tab.call("POST", "/refresh", {})
        self.started(tab)

    def started(self, tab):
        log, begin = [], time.monotonic()
        while True:
            state = start_check.look(tab, log)
            if state["canvas"] and not state["loading"]:
                break
            if time.monotonic() - begin > start_check.START_SECONDS:
                raise Problem(start_check.LOADING, "the page did not start")
            time.sleep(1)
        begin = time.monotonic()
        while True:
            try:
                self.app.ready(tab)
                break
            except (Failed, Problem) as e:
                if time.monotonic() - begin > 60:
                    raise Failed(f"the page's commands never answered: {e}") from None
                time.sleep(1)
        time.sleep(3)

    def edited(self, tab, marker="Marker one"):
        """Edits, and makes sure that the edit is there: otherwise the check would say nothing about our fix."""
        self.app.edit(tab, marker)
        time.sleep(1)
        if not self.app.has(tab, marker):
            raise Failed(f"the edit {marker!r} did not land in the document")

    def returns(self, tab, marker="Marker one"):
        """Waits for the document to come back by itself, or from the app's own recovery dialog."""
        begin = time.monotonic()
        while time.monotonic() - begin < RETURN_SECONDS:
            if self.app.has(tab, marker):
                return
            try:
                self.app.recover(tab, marker)
            except Failed as e:
                self.note(f"recovering: {e}")
            time.sleep(2)
        if not self.app.has(tab, marker):
            raise Failed(f"the unsaved work ({marker!r}) did not come back")

    def picture(self, tab, name):
        with contextlib.suppress(OSError, ValueError, Problem):
            self.note.picture(name, tab.picture())


def until(what, seconds, message):
    begin = time.monotonic()
    while not what():
        if time.monotonic() - begin > seconds:
            raise Failed(message)
        time.sleep(1)


def asks_before_leaving(bench, tab):
    """Leaving asks when there is unsaved work, and only then, also in a browser that has opened the app before."""
    bench.open(tab)
    if tab.asks():
        raise Failed("it asks before leaving although nothing was edited")
    bench.refresh(tab)
    if tab.asks():
        raise Failed("it asks before leaving although nothing was edited, the second time it is opened")
    bench.app.new(tab)
    bench.app.edit(tab, "Marker one")
    until(tab.asks, 15, "it does not ask before leaving with unsaved work")


def survives_refresh(bench, tab):
    """Unsaved work is back after the page is reloaded."""
    bench.open(tab)
    bench.app.new(tab)
    bench.edited(tab)
    bench.app.keep(tab)
    time.sleep(15)
    bench.refresh(tab)
    bench.returns(tab)


def survives_crash(bench, tab):
    """Unsaved work is back after the browser was ended by force."""
    bench.open(tab)
    bench.app.new(tab)
    bench.edited(tab)
    bench.app.keep(tab)
    time.sleep(15)
    tab.kill()
    tab.__enter__()
    bench.open(tab)
    bench.returns(tab)


def saves_when_hidden(bench, tab):
    """An edit made just before the tab is hidden is kept at once, without waiting for the next regular copy."""
    bench.open(tab)
    bench.app.new(tab)
    bench.edited(tab)
    time.sleep(2)
    bench.app.edit(tab, "Marker two")
    tab.run(HIDE)
    time.sleep(3)
    tab.kill()
    tab.__enter__()
    bench.open(tab)
    bench.returns(tab, "Marker two")


def second_tab(bench, tab):
    """A second tab leaves the first one's work alone: it does not take it over, and does not overwrite it."""
    bench.open(tab)
    bench.app.new(tab)
    bench.edited(tab)
    bench.app.keep(tab)
    time.sleep(12)
    first = tab.call("GET", "/window")
    second = tab.call("POST", "/window/new", {"type": "window"})["handle"]
    tab.call("POST", "/window", {"handle": second})
    bench.open(tab)
    time.sleep(8)
    if bench.app.has(tab, "Marker one"):
        raise Failed("the second tab took over the document that the first tab has open")
    bench.app.new(tab)
    bench.app.edit(tab, "Marker two")
    bench.app.keep(tab)
    time.sleep(12)
    # The second tab stays open: once it is closed, the first one may rightly take its work too.
    tab.call("POST", "/window", {"handle": first})
    if not bench.app.has(tab, "Marker one"):
        raise Failed("the first tab lost its document")
    bench.refresh(tab)
    bench.returns(tab)
    tab.call("POST", "/window", {"handle": second})
    if not bench.app.has(tab, "Marker two"):
        raise Failed("the second tab lost its document when the first one was reloaded")


def saved_files(bench, tab):
    """{name: its first four bytes} of every file the app wrote: through the save dialog, or as a download."""
    files = {name: bytes(head) for name, head in tab.run(PICKED, wait=True).items()}
    for name in os.listdir(bench.downloads):
        path = os.path.join(bench.downloads, name)
        if name.startswith(".") or name.endswith((".crdownload", ".tmp")) or not os.path.getsize(path):
            continue
        with open(path, "rb") as f:
            files[name] = f.read(4)
    return files


def save(bench, tab):
    """Saves as a person does, with Ctrl+S and the button of the app's own dialog if it opens one. Returns the files."""
    bench.app.save(tab)
    for attempt in range(2):
        begin = time.monotonic()
        while time.monotonic() - begin < 12:
            files = saved_files(bench, tab)
            if files:
                return files
            time.sleep(1)
        if attempt == 0:
            tab.press(ENTER)
    raise Failed("saving gave no file")


def forgotten_after_save(bench, tab):
    """Saving gives a file, and the copy is gone: a saved document does not come back as unsaved work."""
    bench.open(tab)
    bench.app.new(tab)
    bench.edited(tab)
    time.sleep(12)
    save(bench, tab)
    until(lambda: not tab.asks(), 15, "it still asks before leaving after saving")
    time.sleep(3)
    bench.refresh(tab)
    time.sleep(8)
    bench.app.recover(tab)
    time.sleep(2)
    if bench.app.has(tab, "Marker one"):
        raise Failed("the saved document came back as unsaved work")


def keeps_older_copies(bench, tab):
    """Work that storytold's own release kept in this browser is back in this one, which keeps its copies elsewhere."""
    bench.serve(bench.original)
    bench.open(tab)
    bench.app.new(tab)
    bench.edited(tab)
    bench.app.keep(tab)
    time.sleep(5)
    bench.serve(bench.folder)
    bench.refresh(tab)
    bench.returns(tab)


def opens_dwg(bench, tab):
    """A DWG drawing opens, and Save writes it back under its own name and as a DWG."""
    bench.open(tab)
    bench.edited(tab)
    made = tab.page("cadcraft", "return (await x('document.bytes', {format: 'dwg'})).data;")
    if not base64.b64decode(made).startswith(b"AC10"):
        raise Failed("it did not write a DWG file")
    bench.refresh(tab)
    tab.page("cadcraft", f"await x('new', {{}}); await x('open', {{data: {json.dumps(made)}, name: 'plan.dwg'}});")
    if not bench.app.has(tab, "Marker one"):
        raise Failed("the DWG drawing opened without its text")
    bench.app.edit(tab, "Marker two")
    files = save(bench, tab)
    if files != {"plan.dwg": b"AC10"}:
        raise Failed(f"plan.dwg was saved as {files}")


def starts(bench, tab):
    """The page finishes loading and shows the app."""
    bench.open(tab)


def shader_sizes(code):
    """{function: bytes of its array variables} for the WGSL source in these bytes."""
    widths = {b"u32": 4, b"i32": 4, b"f32": 4, b"vec2<f32>": 8, b"vec2<u32>": 8, b"vec4<f32>": 16, b"vec4<u32>": 16, b"vec3<f32>": 16}
    sizes = {}
    found = list(re.finditer(rb"\bfn ([a-z][A-Za-z0-9_]*)\s*\(", code))
    for this, after in zip(found, found[1:] + [None]):
        body = code[this.end():min(after.start() if after else len(code), this.end() + 20000)]
        arrays = re.findall(rb"\bvar(?:<function>)? [A-Za-z0-9_]+: array<([a-z0-9<>]+), (\d+)u?>;", body)
        total = sum(widths.get(kind, 4) * int(count) for kind, count in arrays)
        name = this.group(1).decode()
        sizes[name] = max(sizes.get(name, 0), total)
    return sizes


def shaders_fit_safari(bench, _):
    """No shader function has more variables than WebKit takes. One that has stops the whole compositor in Safari, and
    WebKitGTK has no WebGPU to try it on."""
    sizes = {}
    for path in glob.glob(os.path.join(glob.escape(bench.folder), "**", "*.wasm"), recursive=True):
        with open(path, "rb") as f:
            for name, size in shader_sizes(f.read()).items():
                sizes[name] = max(sizes.get(name, 0), size)
    if not sizes.get("fxn_median_huang"):
        raise Failed("the median shader is not in the app")
    large = {name: size for name, size in sizes.items() if size >= SHADER_BYTES}
    if large:
        raise Failed(f"too large for Safari: {large}")
    bench.note(f"the largest of {len(sizes)} shader functions has {max(sizes.values())} bytes of arrays")


class WebKit:
    """A page in WebKit (tools/webkit.py), on a screen of its own. What the page stores goes into the folder."""

    def __init__(self, folder):
        reader, writer = os.pipe()
        self.screen = subprocess.Popen(["Xvfb", "-displayfd", str(writer), "-screen", "0", "1280x800x24"],
                                       pass_fds=[writer], stderr=subprocess.DEVNULL)
        os.close(writer)
        with os.fdopen(reader) as f:
            display = f.readline().strip()
        if not display:
            raise Problem(start_check.BROWSER, "Xvfb did not start")
        environment = dict(os.environ, DISPLAY=f":{display}", GDK_BACKEND="x11", LIBGL_ALWAYS_SOFTWARE="1", NO_AT_BRIDGE="1",
                           XDG_DATA_HOME=os.path.join(folder, "data"), XDG_CACHE_HOME=os.path.join(folder, "cache"))
        # Ubuntu's own Python: only that one has the bindings.
        self.process = subprocess.Popen(["/usr/bin/python3", "-I", os.path.join(HERE, "webkit.py"), "1280", "800"],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=environment)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        for process in (self.process, self.screen):
            process.kill()
            process.wait()

    def tell(self, seconds=120, **command):
        self.process.stdin.write(json.dumps(command) + "\n")
        self.process.stdin.flush()
        if not select.select([self.process.stdout], [], [], seconds)[0]:
            raise Problem(start_check.FROZEN, "WebKit does not answer")
        line = self.process.stdout.readline()
        if not line:
            raise Problem(start_check.BROWSER, "WebKit ended")
        answer = json.loads(line)
        if "error" in answer:
            raise Failed(str(answer["error"])[:400])
        return answer.get("value")

    def page(self, app, script, marker="", moving=False):
        """Takes what Tab.page takes. Nothing is moved: the app tested here keeps drawing by itself."""
        del moving
        return self.tell(run=f"const w = window[{json.dumps(app)}], m = {json.dumps(marker)}, "
                             f"x = (command, params) => w.execute(command, params);\n{script}")

    def started(self, app):
        begin = time.monotonic()
        while True:
            try:
                self.page(app, "await w.commands();")
                time.sleep(3)
                return
            except Failed as e:
                if time.monotonic() - begin > start_check.START_SECONDS:
                    raise Failed(f"the app did not start: {e}") from None
                time.sleep(1)


def safari_survives_refresh(bench, _):
    """Unsaved work is back after a reload in WebKit, whose file storage writes something else than Chrome's."""
    with WebKit(os.path.join(os.path.dirname(bench.profile), "webkit")) as page:
        page.tell(open=bench.url)
        if not page.tell(run="return !!navigator.storage?.getDirectory && 'createWritable' in FileSystemFileHandle.prototype;"):
            raise Problem(start_check.BROWSER, "this WebKit has no file storage, so nothing can be said about ours")
        page.started(bench.app.name)
        bench.edited(page)
        time.sleep(20)
        page.tell(reload=True)
        time.sleep(2)
        page.started(bench.app.name)
        bench.returns(page)


# A page of the same address that frames the app, as Zuujis Files does through craft.zuujis.com: it keeps the messages
# of the app, and gives the app a file. Files travel through WebDriver as base64.
FRAME = """
document.documentElement.innerHTML = "<body style='margin:0'></body>";
window.heard = [];
if (!window.listens) addEventListener("message", ({data}) => {
  if (typeof data?.type !== "string") return;
  const bytes = data.bytes && new Uint8Array(data.bytes.buffer ?? data.bytes, data.bytes.byteOffset ?? 0, data.bytes.byteLength);
  let text = "";
  if (bytes) for (let at = 0; at < bytes.length; at += 32768) text += String.fromCharCode(...bytes.subarray(at, at + 32768));
  window.heard.push({kind: data.type.split(":")[1], name: data.name, dirty: data.dirty, saveAs: data.saveAs, error: data.error, file: btoa(text)});
});
window.listens = true;
const frame = document.createElement("iframe");
frame.src = "/?host=parent";
frame.style = "border:0;width:100vw;height:100vh;display:block";
document.body.append(frame);
"""


class Framed:
    """The app in a page that hosts it. Used as a context, it works the app itself; outside it, the page around it."""

    def __init__(self, bench, tab):
        self.bench, self.tab = bench, tab
        # Any page of this address does; one that isn't there is the lightest.
        tab.call("POST", "/url", {"url": f"http://127.0.0.1:{bench.server.server_port}/no-such-page"})
        tab.run(FRAME)
        self.wait("ready", start_check.START_SECONDS)

    def __enter__(self):
        frame = self.tab.call("POST", "/element", {"using": "css selector", "value": "iframe"})
        self.tab.call("POST", "/frame", {"id": frame})

    def __exit__(self, *_):
        self.tab.call("POST", "/frame", {"id": None})

    def heard(self, kind, **fields):
        """The newest message of this kind with these fields, or None."""
        messages = [m for m in self.tab.run("return window.heard;") if m["kind"] == kind]
        return next((m for m in reversed(messages) if all(m.get(key) == value for key, value in fields.items())), None)

    def wait(self, kind, seconds=20, **fields):
        begin = time.monotonic()
        while time.monotonic() - begin < seconds:
            message = self.heard(kind, **fields)
            if message:
                return message
            time.sleep(1)
        raise Failed(f"the page around the app never heard {kind!r} {fields or ''}")

    def forget(self):
        self.tab.run("window.heard = [];")

    def open(self, name, file):
        self.tab.run(f"""
const bytes = Uint8Array.from(atob({json.dumps(file)}), (c) => c.charCodeAt(0));
frames[0].postMessage({{type: {json.dumps(self.bench.app.name + ":open")}, name: {json.dumps(name)}, bytes: bytes.buffer}}, location.origin, [bytes.buffer]);
""")

    def edit(self, marker):
        with self:
            self.bench.app.edit(self.tab, marker)
        self.wait("dirty", dirty=True)

    def save(self):
        """Saves as a person does. Enter is for the dialog some apps show first; EffectCraft asks for a new project's name
        in the browser's own prompt, where OK takes the name it proposes."""
        with self:
            self.bench.app.save(self.tab)
            with contextlib.suppress(Problem):
                self.tab.call("POST", "/alert/accept", {})
        for last in (False, True):
            try:
                return self.wait("save", 12)
            except Failed:
                if last:
                    raise
                with self:
                    self.tab.press(ENTER)


def works_in_a_page(bench, tab):
    """A page that frames the app gets what it saves, and the app opens the file again and saves it under its own name."""
    app = bench.app
    page = Framed(bench, tab)
    time.sleep(3)
    with page:
        app.new(tab)
    page.edit("Marker one")
    first = page.save()
    if not first["file"]:
        raise Failed(f"{first['name']} was saved empty")
    page.wait("dirty", dirty=False)
    if any(not name.startswith(".") for name in os.listdir(bench.downloads)):
        raise Failed("the browser downloaded the file as well")
    bench.picture(tab, "saved")

    page = Framed(bench, tab)
    time.sleep(3)
    name = "From the page." + first["name"].rsplit(".", 1)[-1]
    page.open(name, first["file"])
    if not isinstance(app, ByHand):
        def there():
            with page:
                return app.has(tab, "Marker one")
        until(there, 30, "the file from the page did not open")
    time.sleep(3)
    refused = page.heard("failed")
    if refused:
        raise Failed(f"the app refused its own file: {refused['error']}")
    bench.picture(tab, "opened")
    page.forget()
    page.edit("Marker two")
    second = page.save()
    if second["name"] != name or second["saveAs"]:
        raise Failed(f"{name} was saved as {second['name']!r} (saveAs {second['saveAs']})")


CHECKS = {check.__name__: check for check in (
    asks_before_leaving, survives_refresh, survives_crash, saves_when_hidden, second_tab, forgotten_after_save, keeps_older_copies,
    opens_dwg, works_in_a_page, starts, shaders_fit_safari, safari_survives_refresh)}
WITHOUT_CHROME = {shaders_fit_safari, safari_survives_refresh}


class Notes:
    """What one check has to say. Printed in one piece, since checks run side by side."""

    def __init__(self, folder, name):
        self.folder, self.name, self.lines = folder, name, []

    def __call__(self, line):
        self.lines.append(line)

    def picture(self, name, png):
        with open(os.path.join(self.folder, f"{self.name}-{name}.png"), "wb") as f:
            f.write(png)


def run_check(name, app, folder, original, out):
    """Runs one check. Returns whether it passed."""
    check, note, begin = CHECKS[name], Notes(out, name), time.monotonic()
    problem = None
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
        bench = Bench(APPS[app], folder, original, work, note)
        bench.serve(folder)
        try:
            if check in WITHOUT_CHROME:
                check(bench, None)
            else:
                with bench.browser() as tab:
                    try:
                        check(bench, tab)
                    except (Failed, Problem):
                        bench.picture(tab, "failed")
                        raise
        except (Failed, Problem) as e:
            problem = str(e)
        except Exception as e:  # noqa: BLE001 A check that breaks has not passed.
            problem = f"the check broke: {e!r}\n{traceback.format_exc()[-1500:]}"
        finally:
            bench.server.shutdown()
            bench.server.server_close()
    lines = [f"{'ok    ' if problem is None else 'FAILED'} {name} ({time.monotonic() - begin:.0f} s)"]
    lines += [f"       {line}" for line in ([problem] if problem else []) + note.lines[-5:]]
    print("\n".join(lines), flush=True)
    return problem is None


def run_checks(fixes, run, twice=False, stop_early=False):
    """Runs every check of the fixes ({fix: [check, ...]}): (names that passed, names that failed).
    `twice`: a check passes only if it passes two times. Otherwise it passes if one of two tries does.
    `stop_early`: a check is left out when all fixes that name it have already failed one."""
    names = list(dict.fromkeys(name for checks in fixes.values() for name in checks))
    lost, passed, failed, lock = set(), [], [], threading.Lock()

    def one(name):
        def needless():
            with lock:
                return stop_early and all(fix in lost for fix, checks in fixes.items() if name in checks)

        if needless():
            return
        good = run(name)
        if good == twice and not needless():
            good = run(name)
        with lock:
            (passed if good else failed).append(name)
            if not good:
                lost.update(fix for fix, checks in fixes.items() if name in checks)

    with concurrent.futures.ThreadPoolExecutor(AT_ONCE) as pool:
        list(pool.map(one, names))
    return sorted(passed), sorted(failed)


def fixes_of(app):
    """{fix: its checks}, as overrides.json names them."""
    with open(os.path.join(ROOT, "overrides.json")) as f:
        patches = json.load(f)["apps"][app]["patches"]
    fixes = {str(p.get("patch") or p.get("rules") or p.get("pr")): p["checks"] for p in patches}
    unknown = {name for checks in fixes.values() for name in checks} - set(CHECKS)
    if unknown or not all(fixes.values()):
        sys.exit(f"{app}: every fix needs checks that exist ({', '.join(sorted(unknown)) or 'one has none'})")
    return fixes


def unpack(path, folder):
    with zipfile.ZipFile(path) as z:
        z.extractall(folder)
    page = start_check.page_folder(folder)
    if not page:
        sys.exit(f"{os.path.basename(path)} holds no index.html")
    return page


def fetch_original(app, tag, folder):
    """Downloads and unpacks the web app storytold released."""
    version = tag.removeprefix("v")
    if not prepare.VERSION.fullmatch(version):
        sys.exit(f"{app}: release tag {tag!r} doesn't look like a version")
    os.makedirs(folder)
    path = os.path.join(folder, "original.zip")
    url = f"https://github.com/{prepare.UPSTREAM}/{app}/releases/download/{tag}/{app}-web-{version}.zip"
    with urllib.request.urlopen(url, timeout=300) as r, open(path, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
    return unpack(path, os.path.join(folder, "app"))


def main():
    args = [arg for arg in sys.argv[1:] if arg != "--all"]
    if len(args) not in (3, 4) or args[0] != ("original" if len(args) == 3 else "patched") or args[1] not in APPS:
        sys.exit(__doc__)
    app, out = args[1], args[-1]
    fixes = fixes_of(app)
    os.makedirs(out, exist_ok=True)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        if args[0] == "original":
            tag = prepare.latest_release(app)
            folder = original = fetch_original(app, tag, os.path.join(tmp, "original"))
            report, name = {"app": app, "tag": tag}, "original.json"
            print(f"storytold's own {app} {tag}, without our code:", flush=True)
        else:
            zips = glob.glob(os.path.join(glob.escape(args[2]), f"{app}-web-*.zip"))
            if len(zips) != 1:
                print(f"{len(zips)} zips: nothing to test")
                return
            with open(os.path.join(args[2], "result.json")) as f:
                result = json.load(f)
            with open(zips[0], "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()
            folder = unpack(zips[0], os.path.join(tmp, "app"))
            original = fetch_original(app, result["tag"], os.path.join(tmp, "original"))
            report, name = {"app": app, "id": result.get("id"), "sha256": digest}, "changes.json"
            print(f"{app} {result['tag']} with our fixes:", flush=True)
        first = args[0] == "original"
        report["passed"], report["failed"] = run_checks(
            fixes, lambda check: run_check(check, app, folder, original, out), twice=first, stop_early=first and "--all" not in sys.argv)
    with open(os.path.join(out, name), "w") as f:
        json.dump(report, f, indent=2)
    print(f"passed: {', '.join(report['passed']) or 'none'}")
    print(f"failed: {', '.join(report['failed']) or 'none'}")
    if first:
        for fix, checks in fixes.items():
            print(f"{fix}: {'not needed' if set(checks) <= set(report['passed']) else 'still needed'}")
    elif report["failed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
