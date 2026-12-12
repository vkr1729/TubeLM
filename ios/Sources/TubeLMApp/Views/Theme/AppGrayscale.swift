#if canImport(SwiftUI)
import SwiftUI

/// UserDefaults keys for app preferences set in Settings.
enum AppPreferenceKeys {
    static let grayscale = "tubelm.grayscale"
    static let videoSpeed = "tubelm.videoSpeed"
}

enum VideoSpeed {
    static let defaultRate = 1.25
    static let options: [Double] = [1.0, 1.25, 1.5, 1.75, 2.0]

    static func label(_ rate: Double) -> String {
        rate == rate.rounded() ? String(format: "%.0f×", rate) : String(format: "%g×", rate)
    }
}

/// Opt-in grayscale mode (off by default). Sheets and full-screen covers are
/// separate view trees, so each applies this modifier itself; the video player
/// also mirrors the setting into its web page (see YouTubePlayerView).
private struct AppGrayscale: ViewModifier {
    @AppStorage(AppPreferenceKeys.grayscale) private var grayscale = false

    func body(content: Content) -> some View {
        content.grayscale(grayscale ? 1 : 0)
    }
}

extension View {
    func appGrayscale() -> some View { modifier(AppGrayscale()) }
}
#endif
