"""Render trusted local status documents in a disposable native WebKit view.

The hidden fixture uses nonpersistent WebKit and a disposable loopback page.
External handoffs are recorded in memory and every external navigation must
be cancelled. No browser, provider, window or OS dialog is opened.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import threading

ROOT = Path(__file__).resolve().parents[1]


class Page(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        frame = '<iframe src="/frame"></iframe>' if self.path != "/frame" else ""
        body = ("<!doctype html><html><body>Disposable navigation fixture." + frame + "</body></html>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    source = (ROOT / "MacApp.swift").read_text()
    policy = source[source.index("    func webView(_ webView: WKWebView, decidePolicyFor"):source.index("    func webView(_ webView: WKWebView, createWebViewWith")]
    policy = policy.replace("func webView(_ webView: WKWebView, decidePolicyFor", "func productPolicy(_ webView: WKWebView, decidePolicyFor")
    policy = policy.replace("NSWorkspace.shared", "Workspace.shared")
    program = '''import AppKit
import WebKit
let app = NSApplication.shared
app.setActivationPolicy(.prohibited)
struct Runtime { var storeDistribution = true; var sampleMode = false }
final class Workspace {
    static let shared = Workspace()
    var opened: [String] = []
    func open(_ url: URL) { opened.append(url.absoluteString) }
}
final class Model: NSObject, WKNavigationDelegate {
    var runtime = Runtime()
    var startingCollector = true
    let boardURL = URL(string: CommandLine.arguments[1])!
    var finished = 0
    var externalActions = 0
    var afterLoad: (() -> Void)?
    func handleKoFiNavigation(_ action: WKNavigationAction) -> Bool {
        if action.request.url?.host == "ko-fi.com" {
            print("FAIL: storefront flow is outside the status-document fixture"); exit(1)
        }
        return false
    }
__POLICY__
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let url = action.request.url!
        let external = url.absoluteString != "about:blank"
            && !(url.scheme == boardURL.scheme && url.host == boardURL.host && url.port == boardURL.port)
        productPolicy(webView, decidePolicyFor: action) { result in
            if external {
                if result != .cancel { print("FAIL: external navigation escaped the native boundary"); exit(1) }
                self.externalActions += 1
            }
            decisionHandler(result)
        }
    }
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        finished += 1
        let next = afterLoad; afterLoad = nil; next?()
    }
}
let model = Model()
let supportCases: [(String, Bool)] = [
    ("mailto:Spacelydigital@gmail.com", true),
    ("mailto:spacelydigital@gmail.com?body=private", false),
    ("mailto:spacelydigital@gmail.com?attachment=/private/file", false),
    ("mailto:another@example.com", false),
    ("https://ko-fi.com/spacelydigital", false),
    ("https://example.com", false)
]
for (address, expected) in supportCases {
    if model.isSupportURL(URL(string: address)!) != expected {
        print("FAIL: support destination policy"); exit(1)
    }
}
model.runtime.storeDistribution = false
if !model.isSupportURL(URL(string: "https://ko-fi.com/spacelydigital")!) {
    print("FAIL: direct-download support destination"); exit(1)
}
model.runtime.storeDistribution = true
let configuration = WKWebViewConfiguration()
configuration.websiteDataStore = .nonPersistent()
configuration.preferences.javaScriptCanOpenWindowsAutomatically = true
let web = WKWebView(frame: .zero, configuration: configuration)
web.navigationDelegate = model
struct UsageCase {
    let name: String, path: String, destination: String
    var store = false, sample = false, frame = false, scripted = false, allowed = false
}
let claude = "https://claude.ai/settings/usage"
let codex = "https://chatgpt.com/codex/settings/usage"
let cases: [UsageCase] = [
    UsageCase(name: "direct Claude root link", path: "/", destination: claude, allowed: true),
    UsageCase(name: "direct Codex index link", path: "/index.html", destination: codex, allowed: true),
    UsageCase(name: "Store Claude link", path: "/", destination: claude, store: true),
    UsageCase(name: "Store Codex link", path: "/", destination: codex, store: true),
    UsageCase(name: "sample Claude link", path: "/", destination: claude, sample: true),
    UsageCase(name: "sample Codex link", path: "/", destination: codex, sample: true),
    UsageCase(name: "About page cannot open account usage", path: "/about/", destination: claude),
    UsageCase(name: "iframe cannot open account usage", path: "/", destination: codex, frame: true),
    UsageCase(name: "usage query is rejected", path: "/", destination: claude + "?fixture=1"),
    UsageCase(name: "lookalike provider is rejected", path: "/", destination: "https://claude.ai.example.invalid/settings/usage"),
    UsageCase(name: "scripted navigation is not a link", path: "/", destination: codex, scripted: true)
]
func literal(_ value: String) -> String {
    let array = String(data: try! JSONSerialization.data(withJSONObject: [value]), encoding: .utf8)!
    return String(array.dropFirst().dropLast())
}
func runCase(_ index: Int) {
    if index == cases.count {
        print("PASS: starting/stopped documents and 11 real WebKit usage-link policy cases; no external handoffs")
        exit(0)
    }
    let test = cases[index]
    model.runtime.storeDistribution = test.store
    model.runtime.sampleMode = test.sample
    Workspace.shared.opened.removeAll()
    model.afterLoad = {
        let before = model.externalActions
        let targetDocument = test.frame ? "document.querySelector('iframe').contentDocument" : "document"
        let script = test.scripted ? "location.href = " + literal(test.destination) :
            "const targetDocument = " + targetDocument + "; const link = targetDocument.createElement('a'); link.href = "
            + literal(test.destination) + "; link.target = '_blank'; targetDocument.body.appendChild(link); link.click();"
        web.evaluateJavaScript(script) { _, error in
            if error != nil { print("FAIL: disposable link did not execute: " + test.name); exit(1) }
        }
        let deadline = Date().addingTimeInterval(3)
        func verify() {
            if model.externalActions == before {
                if Date() >= deadline { print("FAIL: native policy did not observe " + test.name); exit(1) }
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.02, execute: verify)
                return
            }
            let expected = test.allowed ? [test.destination] : []
            if model.externalActions != before + 1 || Workspace.shared.opened != expected {
                print("FAIL: incorrect native handoff: " + test.name); exit(1)
            }
            runCase(index + 1)
        }
        verify()
    }
    web.load(URLRequest(url: model.boardURL.appendingPathComponent(test.path)))
}
web.loadHTMLString("<!doctype html><html><body>Starting fixture.</body></html>", baseURL: nil)
DispatchQueue.main.asyncAfter(deadline: .now() + 2) {
    if model.finished != 1 { print("FAIL: starting local status document was blocked"); exit(1) }
    model.startingCollector = false
    web.loadHTMLString("<!doctype html><html><body>Stopped fixture.</body></html>", baseURL: nil)
}
DispatchQueue.main.asyncAfter(deadline: .now() + 4) {
    if model.finished != 2 { print("FAIL: unexpected-exit local status document was blocked"); exit(1) }
    web.evaluateJavaScript("document.body.textContent") { value, error in
        if error != nil || value as? String != "Stopped fixture." { print("FAIL: stale dashboard was not replaced"); exit(1) }
        runCase(0)
    }
}
DispatchQueue.main.asyncAfter(deadline: .now() + 25) { print("FAIL: native navigation fixture timed out"); exit(1) }
RunLoop.main.run()
'''.replace("__POLICY__", policy)
    qa = ROOT / ".local/native-navigation-qa"
    qa.mkdir(parents=True, exist_ok=True)
    path, binary = qa / "main.swift", qa / "native-navigation-smoke"
    path.write_text(program)
    subprocess.run(["/usr/bin/swiftc", "-module-cache-path", str(ROOT / "build/swift-cache"), str(path), "-o", str(binary)], check=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        subprocess.run([str(binary), f"http://127.0.0.1:{server.server_port}/"], check=True, timeout=30)
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)


if __name__ == "__main__":
    main()
