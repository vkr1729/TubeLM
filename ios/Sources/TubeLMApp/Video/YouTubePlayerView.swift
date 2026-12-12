#if canImport(SwiftUI) && canImport(WebKit) && canImport(UIKit)
import SwiftUI
import TubeLMCore
import WebKit

enum YouTubePlayerEvent: Equatable {
    case ready
    case ended
    /// IFrame API error code: 2 bad id, 5 HTML5, 100 not found,
    /// 101/150 embedding disabled, 152/153 player configuration.
    case error(Int)
}

/// The official YouTube IFrame Player in a locked-down WKWebView: inline
/// playback at the preferred speed, no navigation out to youtube.com or the
/// YouTube app, built-in ad blocking, and the app's grayscale mode.
struct YouTubePlayerView: UIViewRepresentable {
    /// Must be a `YouTubeID.validated` id (it is interpolated into the page).
    let videoID: String
    let playbackRate: Double
    let grayscale: Bool
    let qualityCap: VideoQualityCap
    let onEvent: (YouTubePlayerEvent) -> Void

    /// The page's origin. YouTube requires a real https Referer/origin for
    /// embeds (else error 152/153); this is TubeLM's own GitHub Pages site.
    static let pageBaseURL = URL(string: "https://vkr1729.github.io/TubeLM/")!
    private static let pageOrigin = "https://vkr1729.github.io"
    private static let messageHandler = "tubelm"

    func makeCoordinator() -> Coordinator { Coordinator(onEvent: onEvent) }

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.allowsInlineMediaPlayback = true
        config.mediaTypesRequiringUserActionForPlayback = []
        config.allowsPictureInPictureMediaPlayback = true
        // Element fullscreen keeps the page's CSS (grayscale) in fullscreen.
        config.preferences.isElementFullscreenEnabled = true
        config.websiteDataStore = .default()
        let controller = config.userContentController
        controller.add(context.coordinator, name: Self.messageHandler)
        controller.addUserScript(YouTubeAdBlock.userScript)
        controller.addUserScript(YouTubeQuality.userScript(parentOrigin: Self.pageOrigin))

        let webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = context.coordinator
        webView.uiDelegate = context.coordinator
        webView.isOpaque = false
        webView.backgroundColor = .black
        webView.scrollView.isScrollEnabled = false
        webView.scrollView.contentInsetAdjustmentBehavior = .never

        let coordinator = context.coordinator
        coordinator.webView = webView
        coordinator.desired = .init(videoID: videoID, rate: playbackRate, grayscale: grayscale, qualityCap: qualityCap)
        coordinator.applied = coordinator.desired
        let html = Self.page(videoID: videoID, rate: playbackRate, grayscale: grayscale, qualityCap: qualityCap)
        Task { @MainActor in
            if let rules = await YouTubeAdBlock.ruleList() {
                controller.add(rules)
            }
            webView.loadHTMLString(html, baseURL: Self.pageBaseURL)
        }
        return webView
    }

    func updateUIView(_ webView: WKWebView, context: Context) {
        context.coordinator.onEvent = onEvent
        context.coordinator.desired = .init(videoID: videoID, rate: playbackRate, grayscale: grayscale, qualityCap: qualityCap)
        context.coordinator.applyIfReady()
    }

    static func dismantleUIView(_ webView: WKWebView, coordinator: Coordinator) {
        // Breaks the controller → handler → web view retain cycle and stops audio.
        webView.configuration.userContentController.removeScriptMessageHandler(forName: messageHandler)
        webView.stopLoading()
        webView.loadHTMLString("", baseURL: nil)
    }

    static func page(videoID: String, rate: Double, grayscale: Bool, qualityCap: VideoQualityCap) -> String {
        #"""
        <!doctype html>
        <html><head>
        <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
        <style>
          html, body { margin: 0; height: 100%; background: #000; overflow: hidden; }
          #player { position: absolute; inset: 0; width: 100%; height: 100%; }
          body.gray #player, body.gray iframe, body.gray video { filter: grayscale(1); }
        </style>
        </head>
        <body class="\#(grayscale ? "gray" : "")">
        <div id="player"></div>
        <script>
          var rate = \#(rate);
          var qualityCap = "\#(qualityCap.rawValue)";
          var player = null;
          var rateApplied = false;
          function post(m) { try { window.webkit.messageHandlers.tubelm.postMessage(m); } catch (e) {} }
          function applyRate() { try { player.setPlaybackRate(rate); rateApplied = true; } catch (e) {} }
          // The embed frame's quality script (YouTubeQuality) pins quality under this cap.
          function sendQualityCap() {
            try {
              var frame = document.getElementById("player");
              if (frame && frame.contentWindow) {
                frame.contentWindow.postMessage({ tubelmQualityCap: qualityCap }, "https://www.youtube.com");
              }
            } catch (e) {}
          }
          window.tubelm = {
            load: function (id) { rateApplied = false; try { player.loadVideoById(id); } catch (e) {} },
            setRate: function (r) { rate = r; applyRate(); },
            setGray: function (on) { document.body.classList.toggle("gray", !!on); },
            setQualityCap: function (c) { qualityCap = c; sendQualityCap(); }
          };
          function onYouTubeIframeAPIReady() {
            player = new YT.Player("player", {
              videoId: "\#(videoID)",
              host: "https://www.youtube.com",
              playerVars: {
                playsinline: 1, rel: 0, iv_load_policy: 3, modestbranding: 1,
                autoplay: 1, fs: 1, origin: "\#(pageOrigin)"
              },
              events: {
                onReady: function (e) { applyRate(); sendQualityCap(); e.target.playVideo(); post({ type: "ready" }); },
                onStateChange: function (e) {
                  if (e.data === 1 || e.data === 3) { sendQualityCap(); }
                  // Each new video starts at 1x; apply the preferred speed once it plays.
                  if (e.data === 1 && !rateApplied) { applyRate(); }
                  if (e.data === 0) { post({ type: "ended" }); }
                },
                // Keep a speed the viewer picks in the player for the rest of the session.
                onPlaybackRateChange: function (e) { if (rateApplied) { rate = e.data; } },
                onError: function (e) { post({ type: "error", code: e.data }); }
              }
            });
          }
        </script>
        <script src="https://www.youtube.com/iframe_api"></script>
        </body></html>
        """#
    }

    @MainActor
    final class Coordinator: NSObject, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {
        struct State: Equatable {
            var videoID: String
            var rate: Double
            var grayscale: Bool
            var qualityCap: VideoQualityCap
        }

        var onEvent: (YouTubePlayerEvent) -> Void
        weak var webView: WKWebView?
        var desired = State(videoID: "", rate: 1, grayscale: false, qualityCap: .hd1080)
        var applied = State(videoID: "", rate: 1, grayscale: false, qualityCap: .hd1080)
        private var isReady = false

        init(onEvent: @escaping (YouTubePlayerEvent) -> Void) {
            self.onEvent = onEvent
        }

        func applyIfReady() {
            guard let webView else { return }
            // Grayscale is plain CSS, so it can change before the player is ready.
            if desired.grayscale != applied.grayscale {
                webView.evaluateJavaScript("window.tubelm && tubelm.setGray(\(desired.grayscale))")
                applied.grayscale = desired.grayscale
            }
            guard isReady else { return }
            if desired.videoID != applied.videoID, let id = YouTubeID.validated(desired.videoID) {
                webView.evaluateJavaScript("tubelm.load('\(id)')")
                applied.videoID = id
            }
            if desired.rate != applied.rate {
                webView.evaluateJavaScript("tubelm.setRate(\(desired.rate))")
                applied.rate = desired.rate
            }
            if desired.qualityCap != applied.qualityCap {
                webView.evaluateJavaScript("tubelm.setQualityCap('\(desired.qualityCap.rawValue)')")
                applied.qualityCap = desired.qualityCap
            }
        }

        func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
            guard let body = message.body as? [String: Any], let type = body["type"] as? String else { return }
            switch type {
            case "ready":
                isReady = true
                applyIfReady()
                onEvent(.ready)
            case "ended":
                onEvent(.ended)
            case "error":
                onEvent(.error((body["code"] as? Int) ?? -1))
            default:
                break
            }
        }

        // Only the player page and its embedded frames may load: taps on the
        // YouTube logo, title, or end screen go nowhere instead of to YouTube.
        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationAction: WKNavigationAction,
            decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void
        ) {
            let isMainFrame = navigationAction.targetFrame?.isMainFrame ?? true
            guard isMainFrame else { return decisionHandler(.allow) }
            let url = navigationAction.request.url
            let allowed = url == nil || url?.absoluteString == "about:blank"
                || url == YouTubePlayerView.pageBaseURL
            decisionHandler(allowed ? .allow : .cancel)
        }

        func webView(
            _ webView: WKWebView,
            createWebViewWith configuration: WKWebViewConfiguration,
            for navigationAction: WKNavigationAction,
            windowFeatures: WKWindowFeatures
        ) -> WKWebView? {
            nil  // no pop-ups / target=_blank links out of the player
        }

        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            isReady = false
            applied = desired  // the reloaded page starts from the desired state
            webView.loadHTMLString(
                YouTubePlayerView.page(
                    videoID: desired.videoID, rate: desired.rate,
                    grayscale: desired.grayscale, qualityCap: desired.qualityCap
                ),
                baseURL: YouTubePlayerView.pageBaseURL
            )
        }
    }
}
#endif
