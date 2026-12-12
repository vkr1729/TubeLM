#if canImport(WebKit) && canImport(UIKit)
import WebKit

/// Best-effort ad blocking for the in-app YouTube player.
///
/// Safari content blockers (e.g. AdGuard) do not apply inside an app's
/// WKWebView, so the player ships its own: a content rule list for ad and
/// ad-telemetry requests, plus a document-start script that strips the ad
/// schedule from the player's configuration before the player reads it.
/// YouTube changes its player often; if an ad slips through, the video still
/// plays normally.
@MainActor
enum YouTubeAdBlock {
    static let ruleListIdentifier = "tubelm.youtube.adblock.v1"

    // WebKit content-blocker regexes support no alternation, so one rule per pattern.
    private static let blockedURLPatterns = [
        "doubleclick\\.net",
        "googlesyndication\\.com",
        "googleadservices\\.com",
        "imasdk\\.googleapis\\.com",
        "youtube\\.com/pagead/",
        "youtube\\.com/api/stats/ads",
        "youtube\\.com/ptracking",
        "youtube\\.com/get_midroll_",
        "youtube\\.com/pcs/activeview",
    ]

    static var encodedRules: String {
        let rules = blockedURLPatterns.map { pattern in
            ["trigger": ["url-filter": pattern], "action": ["type": "block"]]
        }
        let data = (try? JSONSerialization.data(withJSONObject: rules)) ?? Data("[]".utf8)
        return String(decoding: data, as: UTF8.self)
    }

    /// Compiles (or reuses WebKit's cached copy of) the rule list.
    static func ruleList() async -> WKContentRuleList? {
        let store = WKContentRuleListStore.default()
        if let cached = try? await store?.contentRuleList(forIdentifier: ruleListIdentifier) {
            return cached
        }
        return try? await store?.compileContentRuleList(
            forIdentifier: ruleListIdentifier,
            encodedContentRuleList: encodedRules
        )
    }

    /// Runs in every frame (including the youtube.com embed iframe) before any
    /// page script, removing ad fields from player responses.
    static var userScript: WKUserScript {
        WKUserScript(source: pruneScript, injectionTime: .atDocumentStart, forMainFrameOnly: false)
    }

    private static let pruneScript = #"""
    (function () {
      if (window.__tubelmAdPrune) { return; }
      window.__tubelmAdPrune = true;
      var KEYS = ["adPlacements", "adSlots", "playerAds", "adBreakHeartbeatParams"];
      function prune(o) {
        if (!o || typeof o !== "object") { return o; }
        try {
          for (var i = 0; i < KEYS.length; i++) { if (KEYS[i] in o) { delete o[KEYS[i]]; } }
          if (o.playerResponse && typeof o.playerResponse === "object") { prune(o.playerResponse); }
        } catch (e) {}
        return o;
      }
      var nativeParse = JSON.parse;
      JSON.parse = function () { return prune(nativeParse.apply(this, arguments)); };
      var nativeFetch = window.fetch;
      if (typeof nativeFetch === "function") {
        window.fetch = function (input) {
          var url = typeof input === "string" ? input : ((input && input.url) || "");
          var pending = nativeFetch.apply(this, arguments);
          if (String(url).indexOf("/youtubei/v1/player") === -1) { return pending; }
          return pending.then(function (resp) {
            return resp.clone().json().then(function (data) {
              var headers = new Headers(resp.headers);
              headers.delete("content-length");
              return new Response(JSON.stringify(prune(data)), {
                status: resp.status, statusText: resp.statusText, headers: headers
              });
            }).catch(function () { return resp; });
          });
        };
      }
      var initial;
      try {
        Object.defineProperty(window, "ytInitialPlayerResponse", {
          configurable: true,
          get: function () { return initial; },
          set: function (v) { initial = prune(v); }
        });
      } catch (e) {}
    })();
    """#
}
#endif
