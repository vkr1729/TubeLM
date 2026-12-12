#if canImport(WebKit) && canImport(UIKit)
import Combine
import Network
import WebKit

/// Video quality ceiling: 1080p on mobile data (or a phone hotspot), the best
/// available (up to 4K and above) on Wi-Fi.
enum VideoQualityCap: String {
    case hd1080
    case highest = "highres"

    var label: String { self == .hd1080 ? "1080p" : "Max" }
}

/// Publishes whether the current connection is unmetered Wi-Fi.
@MainActor
final class NetworkMonitor: ObservableObject {
    static let shared = NetworkMonitor()

    /// Starts conservative (1080p) until the first path update arrives.
    @Published private(set) var isUnmeteredWiFi = false
    private let monitor = NWPathMonitor()

    private init() {
        monitor.pathUpdateHandler = { [weak self] path in
            let wifi = path.status == .satisfied && path.usesInterfaceType(.wifi) && !path.isExpensive
            Task { @MainActor in self?.isUnmeteredWiFi = wifi }
        }
        monitor.start(queue: DispatchQueue(label: "tubelm.network-monitor"))
    }

    var qualityCap: VideoQualityCap { isUnmeteredWiFi ? .highest : .hd1080 }
}

/// YouTube's embed API no longer lets apps choose quality (it picks from the
/// player size and bandwidth). This script runs inside the youtube.com embed
/// frame and pins the best available quality under the cap that the player
/// page posts to it, using the player's own (undocumented) quality setter. If
/// YouTube removes that setter, playback simply stays on automatic quality.
@MainActor
enum YouTubeQuality {
    static func userScript(parentOrigin: String) -> WKUserScript {
        WKUserScript(
            source: script.replacingOccurrences(of: "__PARENT_ORIGIN__", with: parentOrigin),
            injectionTime: .atDocumentStart,
            forMainFrameOnly: false
        )
    }

    private static let script = #"""
    (function () {
      if (window.top === window) { return; }
      if (!/(^|\.)youtube(-nocookie)?\.com$/.test(location.hostname) || location.pathname.indexOf("/embed/") !== 0) { return; }
      var ORDER = ["highres", "hd2880", "hd2160", "hd1440", "hd1080", "hd720", "large", "medium", "small", "tiny"];
      var cap = null;
      var applied = "";
      window.addEventListener("message", function (e) {
        if (e.origin !== "__PARENT_ORIGIN__") { return; }
        var d = e.data;
        if (d && typeof d === "object" && typeof d.tubelmQualityCap === "string" && d.tubelmQualityCap !== cap) {
          cap = d.tubelmQualityCap;
          applied = "";
          apply();
        }
      });
      function pick(levels) {
        var capIndex = Math.max(0, ORDER.indexOf(cap));
        for (var i = 0; i < levels.length; i++) {
          var index = ORDER.indexOf(levels[i]);
          if (index >= capIndex) { return levels[i]; }  // levels are listed best-first
        }
        return null;
      }
      function apply() {
        if (!cap) { return; }
        var p = document.getElementById("movie_player");
        if (!p || typeof p.getAvailableQualityLevels !== "function") { return; }
        var best = pick(p.getAvailableQualityLevels() || []);
        if (!best) { return; }
        var data = typeof p.getVideoData === "function" ? (p.getVideoData() || {}) : {};
        var key = (data.video_id || "") + ":" + best;
        var current = typeof p.getPlaybackQuality === "function" ? p.getPlaybackQuality() : "";
        if (key === applied && current === best) { return; }
        try {
          if (typeof p.setPlaybackQualityRange === "function") { p.setPlaybackQualityRange(best, best); }
          if (typeof p.setPlaybackQuality === "function") { p.setPlaybackQuality(best); }
          applied = key;
        } catch (err) {}
      }
      setInterval(apply, 1500);
    })();
    """#
}
#endif
