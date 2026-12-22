// Opens a page in WebKit, the engine of Safari, for tools/change_check.py. Unlike Safari's own test mode it keeps what
// a page stores, so a reload can be tested.
//
//     webkit <width> <height>
//
// Reads one JSON command per line and answers each with one JSON line, {"value": …} or {"error": "…"}:
//   {"open": "<address>"}      opens the address and waits until it has loaded
//   {"reload": true}           loads the page again and waits
//   {"run": "<script>"}        runs the script as the body of an async function and gives back what it returns
//   {"picture": true}          a PNG of the page, base64
import AppKit
import WebKit

final class Page: NSObject, WKNavigationDelegate, WKUIDelegate {
    let view: WKWebView
    let window: NSWindow
    private var loaded: CheckedContinuation<Void, Error>?

    init(size: NSSize) {
        let settings = WKWebViewConfiguration()
        settings.websiteDataStore = .default()
        settings.mediaTypesRequiringUserActionForPlayback = .all
        // The runner's screen may count as covered, and a covered page draws nothing.
        settings.preferences.inactiveSchedulingPolicy = .none
        view = WKWebView(frame: NSRect(origin: .zero, size: size), configuration: settings)
        window = NSWindow(contentRect: view.frame, styleMask: [.titled], backing: .buffered, defer: false)
        super.init()
        view.navigationDelegate = self
        view.uiDelegate = self
        window.contentView = view
        window.level = .floating
        window.makeKeyAndOrderFront(nil)
    }

    private func load(_ start: () -> WKNavigation?) async throws {
        try await withCheckedThrowingContinuation { continuation in
            loaded = continuation
            if start() == nil {
                finish(.failure(URLError(.badURL)))
            }
        }
    }

    private func finish(_ result: Result<Void, Error>) {
        loaded?.resume(with: result)
        loaded = nil
    }

    func webView(_ view: WKWebView, didFinish navigation: WKNavigation!) {
        finish(.success(()))
    }

    func webView(_ view: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        finish(.failure(error))
    }

    func webView(_ view: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        finish(.failure(error))
    }

    func webViewWebContentProcessDidTerminate(_ view: WKWebView) {
        finish(.failure(URLError(.networkConnectionLost)))
    }

    func answer(_ command: [String: Any]) async throws -> Any {
        if let address = command["open"] as? String, let url = URL(string: address) {
            try await load { view.load(URLRequest(url: url)) }
            return true
        }
        if command["reload"] != nil {
            try await load { view.reload() }
            return true
        }
        if let script = command["run"] as? String {
            // As text, so numbers and nulls inside come back as the page has them.
            let body = "return JSON.stringify((await (async () => {\(script)\n})()) ?? null)"
            let text = try await view.callAsyncJavaScript(body, arguments: [:], in: nil, contentWorld: .page) as? String
            return try JSONSerialization.jsonObject(with: Data((text ?? "null").utf8), options: .fragmentsAllowed)
        }
        if command["picture"] != nil {
            let image = try await view.takeSnapshot(configuration: nil)
            guard let tiff = image.tiffRepresentation,
                  let png = NSBitmapImageRep(data: tiff)?.representation(using: .png, properties: [:])
            else { throw URLError(.cannotDecodeContentData) }
            return png.base64EncodedString()
        }
        throw URLError(.unsupportedURL)
    }
}

func say(_ answer: [String: Any]) {
    guard var line = try? JSONSerialization.data(withJSONObject: answer, options: .fragmentsAllowed) else { return }
    line.append(0x0A)
    FileHandle.standardOutput.write(line)
}

let sizes = CommandLine.arguments.dropFirst().compactMap(Double.init)
guard sizes.count == 2 else {
    FileHandle.standardError.write(Data("usage: webkit <width> <height>\n".utf8))
    exit(2)
}
let app = NSApplication.shared
app.setActivationPolicy(.regular)
let page = Page(size: NSSize(width: sizes[0], height: sizes[1]))
app.activate(ignoringOtherApps: true)

@MainActor
@Sendable func obey(_ line: String) async {
    guard let command = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any] else {
        say(["error": "not a command"])
        return
    }
    do {
        say(["value": try await page.answer(command)])
    } catch {
        let details = (error as NSError).userInfo["WKJavaScriptExceptionMessage"] as? String
        say(["error": details ?? error.localizedDescription])
    }
}

// Reading waits for the next line, so it has a thread of its own; the page is only touched on the main one.
Thread.detachNewThread {
    while let line = readLine() {
        let answered = DispatchSemaphore(value: 0)
        Task { @MainActor in
            await obey(line)
            answered.signal()
        }
        answered.wait()
    }
    exit(0)
}
app.run()
