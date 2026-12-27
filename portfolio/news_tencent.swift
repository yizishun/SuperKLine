// Render one public Tencent article without Safari cookies, storage or UI.
import AppKit
import WebKit

// Allow only the document, its app bundle and its public in-page article query.
// This also blocks subresources on localhost, trackers, images and downloads.
let rules = #"""
[
  {"trigger":{"url-filter":".*"},"action":{"type":"block"}},
  {"trigger":{"url-filter":"^https://gu[.]qq[.]com/resources/shy/news/detail-v2/index[.]html","resource-type":["document"]},"action":{"type":"ignore-previous-rules"}},
  {"trigger":{"url-filter":"^https://wzq[.]gtimg[.]com/resources/shy/news/detail-v2/","resource-type":["script","style-sheet"]},"action":{"type":"ignore-previous-rules"}},
  {"trigger":{"url-filter":"^https://snp[.]tenpay[.]com/zxg/news/graphql","resource-type":["raw"]},"action":{"type":"ignore-previous-rules"}}
]
"""#

// The public financing template has two paragraphs, an HTML table, then a
// closing risk note. Never include app recommendations or an invisible teaser.
let extract = """
(() => {
  const visible = node => node && node.offsetHeight > 0 && node.offsetWidth > 0 &&
      getComputedStyle(node).visibility === 'visible' && getComputedStyle(node).opacity !== '0';
  const titles = document.querySelectorAll('.news_title');
  const bodies = document.querySelectorAll('.news-text');
  const body = bodies[0];
  if (titles.length !== 1 || bodies.length !== 1 || !visible(titles[0]) || !visible(body) ||
      !visible(body.parentElement.querySelector('.footer-note'))) return null;
  const parts = Array.from(body.children).filter(e => visible(e) && e.innerText.trim());
  if (parts.length !== 4 || !parts[2].matches('.news-snptb') ||
      parts.some((node,i) => i !== 2 && !node.matches('p.news-normal'))) return null;
  const tables = parts[2].querySelectorAll('table');
  if (tables.length !== 1 || !visible(tables[0]) || tables[0].rows.length !== 12) return null;
  const rows = Array.from(tables[0].rows, row => Array.from(row.cells, cell =>
      visible(cell) ? cell.innerText.trim().replace(/\\s+/g,' ') : ''));
  return JSON.stringify({title:titles[0].innerText.trim(), rows,
      paragraphs:[parts[0],parts[1],parts[3]].map(e => e.innerText.trim())});
})()
"""

final class Reader: NSObject, WKNavigationDelegate {
    let url: URL
    let view: WKWebView
    var previous: String?

    init(_ id: String) {
        let prefix = "https://gu.qq.com/resources/shy/news/detail-v2/index.html#/index?id="
        url = URL(string: prefix + id + "&s=b")!
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.preferences.javaScriptCanOpenWindowsAutomatically = false
        view = WKWebView(frame: NSRect(x: 0, y: 0, width: 556, height: 960), configuration: config)
        super.init()
        view.navigationDelegate = self
    }

    func start() {
        DispatchQueue.main.asyncAfter(deadline: .now() + 32) { exit(124) }
        WKContentRuleListStore.default().compileContentRuleList(
            forIdentifier: "superkline-tencent", encodedContentRuleList: rules
        ) { list, _ in
            guard let list else { exit(1) }
            self.view.configuration.userContentController.add(list)
            self.view.load(URLRequest(url: self.url, timeoutInterval: 24))
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let allowed = action.targetFrame?.isMainFrame == true && action.request.url == url
        decisionHandler(allowed ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        guard response.isForMainFrame, let http = response.response as? HTTPURLResponse,
              http.statusCode == 200, http.mimeType == "text/html",
              http.url?.absoluteString.split(separator: "#").first == url.absoluteString.split(separator: "#").first
        else { decisionHandler(.cancel); exit(1) }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, didReceiveServerRedirectForProvisionalNavigation nav: WKNavigation!) {
        exit(1)
    }

    func webView(_ webView: WKWebView, didCommit nav: WKNavigation!) { poll() }

    func poll() {
        view.evaluateJavaScript(extract, in: nil, in: .defaultClient) { result in
            guard self.view.url == self.url else { exit(1) }
            if case .success(let raw) = result, let text = raw as? String {
                guard text.utf8.count < 32_768 else { exit(1) }
                if text == self.previous { print(text); exit(0) }
                self.previous = text
            } else { self.previous = nil }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { self.poll() }
        }
    }
}

guard CommandLine.arguments.count == 2,
      CommandLine.arguments[1].range(of: "^nesSN[0-9]{14}[a-f0-9]{8}$", options: .regularExpression) != nil
else { exit(1) }
let app = NSApplication.shared
app.setActivationPolicy(.prohibited)
let reader = Reader(CommandLine.arguments[1])
reader.start()
app.run()
