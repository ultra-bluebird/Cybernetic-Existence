import WebKit

final class WeakScriptMessageHandler: NSObject, WKScriptMessageHandler {
    private weak var target: WKScriptMessageHandler?

    init(target: WKScriptMessageHandler) {
        self.target = target
        super.init()
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        target?.userContentController(controller, didReceive: message)
    }
}

final class BridgeHandler: NSObject, WKScriptMessageHandler {
    static let handlerName = "cybBridge"
    static let maxBodyBytes = 16_384
    static let allowedTypes: Set<String> = ["openKeplrBrowser", "showAddress"]

    private let allowedHost: String
    private let onMessage: (String, [String: String]) -> Void

    init(allowedHost: String, onMessage: @escaping (String, [String: String]) -> Void) {
        self.allowedHost = allowedHost
        self.onMessage = onMessage
        super.init()
    }

    func install(in webView: WKWebView) {
        let controller = webView.configuration.userContentController
        controller.add(WeakScriptMessageHandler(target: self), contentWorld: .page, name: Self.handlerName)
    }

    func uninstall(from webView: WKWebView) {
        webView.configuration.userContentController.removeScriptMessageHandler(forName: Self.handlerName, contentWorld: .page)
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.frameInfo.isMainFrame,
              message.frameInfo.securityOrigin.protocol == "https",
              message.frameInfo.securityOrigin.host == allowedHost else { return }
        guard let body = message.body as? [String: Any],
              let type = body["type"] as? String,
              Self.allowedTypes.contains(type),
              let payload = body["payload"] as? [String: String],
              let data = try? JSONSerialization.data(withJSONObject: body),
              data.count <= Self.maxBodyBytes else { return }
        onMessage(type, payload)
    }
}
