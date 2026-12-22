"""Opens a page in WebKitGTK, the engine of Safari on Linux, for tools/change_check.py.

    webkit.py <width> <height>

Needs a display and the packages gir1.2-webkit2-4.1 and python3-gi. Reads one JSON command per line and answers each with
one JSON line, {"value": …} or {"error": "…"}:
  {"open": "<address>"}      opens the address and waits until it has loaded
  {"reload": true}           loads the page again and waits
  {"run": "<script>"}        runs the script as the body of an async function and gives back what it returns
"""

import json
import sys
import threading

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import GLib, Gtk, WebKit2  # noqa: E402

# The pages' own file storage. Safari has it; WebKitGTK does too, but turned off.
FILE_STORAGE = {"StorageAPI", "FileSystem", "FileSystemWritableStream", "AccessHandle"}


def say(**answer):
    print(json.dumps(answer), flush=True)


class Page:
    def __init__(self, width, height):
        self.loading = False
        self.view = WebKit2.WebView()
        settings = self.view.get_settings()
        settings.set_enable_webgl(True)
        settings.set_hardware_acceleration_policy(WebKit2.HardwareAccelerationPolicy.ALWAYS)
        features = WebKit2.Settings.get_all_features()
        for index in range(features.get_length()):
            feature = features.get(index)
            if feature.get_identifier() in FILE_STORAGE:
                settings.set_feature_enabled(feature, True)
        self.view.connect("load-changed", self.load_changed)
        self.view.connect("load-failed", self.load_failed)
        self.view.connect("web-process-terminated", self.ended)
        window = Gtk.Window()
        window.set_default_size(width, height)
        window.add(self.view)
        window.show_all()

    def load_changed(self, _, event):
        if event == WebKit2.LoadEvent.FINISHED and self.loading:
            self.loading = False
            say(value=True)

    def load_failed(self, _view, _event, address, error):
        if self.loading:
            self.loading = False
            say(error=f"{address} did not load: {error.message}")
        return True

    def ended(self, *_):
        # Nothing can be asked of the page any more.
        print("the page's process ended", file=sys.stderr, flush=True)
        Gtk.main_quit()

    def ran(self, _, result):
        try:
            say(value=json.loads(self.view.call_async_javascript_function_finish(result).to_string()))
        except GLib.Error as e:
            say(error=e.message)

    def obey(self, command):
        if "open" in command:
            self.loading = True
            self.view.load_uri(command["open"])
        elif "reload" in command:
            self.loading = True
            self.view.reload()
        elif "run" in command:
            # As text, so numbers and nulls inside come back as the page has them.
            body = f"return JSON.stringify((await (async () => {{{command['run']}\n}})()) ?? null)"
            self.view.call_async_javascript_function(body, -1, None, None, None, None, self.ran)
        else:
            say(error="not a command")
        return False


def read(page):
    for line in sys.stdin:
        GLib.idle_add(page.obey, json.loads(line))
    GLib.idle_add(Gtk.main_quit)


if __name__ == "__main__":
    # Reading waits for the next line, so it has a thread of its own; the page is only touched on the main one.
    threading.Thread(target=read, args=[Page(int(sys.argv[1]), int(sys.argv[2]))], daemon=True).start()
    Gtk.main()
