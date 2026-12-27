import AppKit
@preconcurrency import WebKit

// A nonactivating browser for the native regression. Never reuse personal tabs.
final class Reader: NSObject, WKNavigationDelegate {
    static let sites: Set<String> = [
        "commons.wikimedia.org", "upload.wikimedia.org", "en.wikipedia.org",
        "zh.wikipedia.org", "unsplash.com", "images.unsplash.com", "www.pexels.com",
        "images.pexels.com", "pixabay.com",
    ]
    let bar = NSTextField(labelWithString: "about:blank")
    private var pending: WKNavigation?
    private var ok = false

    func request(_ url: URL, in view: WKWebView) {
        guard pending == nil else { exit(6) }
        ok = false
        pending = view.load(URLRequest(url: url))
        guard pending != nil else { exit(7) }
    }

    private func complete(_ navigation: WKNavigation?, success: Bool) {
        guard let pending, navigation === pending else { return }
        self.pending = nil
        print(success && ok ? "loaded" : "failed")
        fflush(stdout)
    }

    func webView(_ view: WKWebView, didFinish navigation: WKNavigation!) {
        complete(navigation, success: true)
    }

    func webView(_ view: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        complete(navigation, success: false)
    }

    func webView(
        _ view: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error
    ) {
        complete(navigation, success: false)
    }

    func webView(
        _ view: WKWebView, decidePolicyFor response: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        if response.isForMainFrame, let http = response.response as? HTTPURLResponse {
            ok = response.canShowMIMEType && (200..<300).contains(http.statusCode)
        }
        decisionHandler(response.canShowMIMEType ? .allow : .cancel)
    }

    func webView(
        _ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        guard let url = action.request.url,
            url.absoluteString == "about:blank"
                || (url.scheme == "https" && Reader.sites.contains(url.host ?? "") && url.port == nil
                    && url.user == nil && url.password == nil)
        else {
            decisionHandler(.cancel)
            return
        }
        if action.targetFrame?.isMainFrame == true { bar.stringValue = url.absoluteString }
        decisionHandler(.allow)
    }
}

final class BackgroundPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

let app = NSApplication.shared
if app.activationPolicy() != .prohibited { app.setActivationPolicy(.prohibited) }
guard app.activationPolicy() == .prohibited, !app.isActive else { exit(4) }
let display = UInt32(CommandLine.arguments[1])!
guard
    let s = NSScreen.screens.first(where: {
        ($0.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value == display
    }), s.localizedName == "MiniSkydive", display != CGMainDisplayID()
else { exit(2) }
let rect = NSRect(x: s.frame.minX + 80, y: s.frame.minY + 46, width: 1280, height: 800)
let panel = BackgroundPanel(
    contentRect: rect, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
panel.hidesOnDeactivate = false
panel.isFloatingPanel = false
panel.level = NSWindow.Level(rawValue: -1)
panel.isReleasedWhenClosed = false
let config = WKWebViewConfiguration()
config.websiteDataStore = .nonPersistent()
let browser = WKWebView(frame: NSRect(x: 0, y: 0, width: 1280, height: 756), configuration: config)
let reader = Reader()
browser.navigationDelegate = reader
reader.bar.frame = NSRect(x: 18, y: 765, width: 1220, height: 26)
panel.contentView!.addSubview(reader.bar)
panel.contentView!.addSubview(browser)
panel.setFrame(rect, display: true)
guard s.frame.contains(panel.frame) else { exit(3) }
panel.ignoresMouseEvents = true
panel.order(.above, relativeTo: 0)
guard !panel.isKeyWindow, !app.isActive, panel.isVisible else { exit(5) }
browser.load(URLRequest(url: URL(string: "about:blank")!))
print(panel.windowNumber)
fflush(stdout)
DispatchQueue.global().async {
    while let line = readLine() {
        if let url = URL(string: line) {
            DispatchQueue.main.async { reader.request(url, in: browser) }
        }
    }
    DispatchQueue.main.async {
        panel.orderOut(nil)
        exit(0)
    }
}
// Starting the standard NSApplication run loop can request activation.
RunLoop.main.run()
