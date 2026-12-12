#if canImport(SwiftUI) && canImport(WebKit) && canImport(UIKit)
import SafariServices
import SwiftUI
import TubeLMCore

/// Full-screen in-app video player for a queue of videos (e.g. the weekly Top 10).
/// Opens in landscape with the video filling the screen and a slim control rail;
/// the rest of the app stays portrait.
struct VideoPlayerSheet: View {
    let session: VideoSession
    let onSelect: (VideoSession) -> Void
    let onClose: () -> Void

    @AppStorage(AppPreferenceKeys.videoSpeed) private var speed = VideoSpeed.defaultRate
    @AppStorage(AppPreferenceKeys.grayscale) private var grayscale = false
    @ObservedObject private var network = NetworkMonitor.shared
    @State private var errorCode: Int?
    @State private var safariPage: SafariPage?

    private var current: VideoEntry { session.current }

    var body: some View {
        GeometryReader { geo in
            let landscape = geo.size.width > geo.size.height
            // AnyLayout keeps the player's identity across rotations, so the
            // web view (and playback) isn't reloaded when the layout changes.
            let layout = landscape
                ? AnyLayout(HStackLayout(spacing: 0))
                : AnyLayout(VStackLayout(spacing: 0))
            layout {
                if !landscape {
                    portraitTopBar
                }
                playerArea
                    .frame(maxWidth: .infinity, maxHeight: landscape ? .infinity : nil)
                if landscape {
                    controlRail
                } else {
                    portraitDetails
                }
            }
            .frame(width: geo.size.width, height: geo.size.height)
        }
        .background(Color.black.ignoresSafeArea())
        .ignoresSafeArea(.container, edges: .vertical)
        .preferredColorScheme(.dark)
        .statusBarHidden(true)
        .persistentSystemOverlays(.hidden)
        .onAppear { OrientationController.lockLandscape() }
        .onDisappear { OrientationController.lockPortrait() }
        .onChange(of: current.id) { _, _ in errorCode = nil }
        .sheet(item: $safariPage) { page in
            SafariView(url: page.url).ignoresSafeArea()
        }
        .appGrayscale()
    }

    // MARK: - Player

    private var playerArea: some View {
        ZStack {
            YouTubePlayerView(
                videoID: current.videoId,
                playbackRate: speed,
                grayscale: grayscale,
                qualityCap: network.qualityCap,
                onEvent: handle
            )
            if let errorCode {
                fallbackBanner(code: errorCode)
                    .padding(24)
            }
        }
        .aspectRatio(16.0 / 9.0, contentMode: .fit)
        .background(Color.black)
    }

    // MARK: - Landscape controls

    private var controlRail: some View {
        VStack(spacing: 12) {
            railButton("xmark", label: "Close player", action: onClose)
            Text("\(session.index + 1)/\(session.entries.count)")
                .font(.system(size: 11, weight: .bold, design: .monospaced))
                .foregroundColor(.white.opacity(0.7))
            Spacer(minLength: 4)
            railButton("backward.end.fill", label: "Previous video", enabled: session.hasPrevious) { step(back: true) }
            railButton("forward.end.fill", label: "Next video", enabled: session.hasNext) { step(back: false) }
            speedMenu(compact: true)
            Spacer(minLength: 4)
            qualityBadge
        }
        .padding(.vertical, 14)
        .frame(width: 56)
        .foregroundColor(.white)
    }

    private func railButton(_ icon: String, label: String, enabled: Bool = true, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: icon)
                .font(.system(size: 14, weight: .bold))
                .frame(width: 38, height: 38)
                .background(Color.white.opacity(enabled ? 0.14 : 0.05))
                .foregroundColor(.white.opacity(enabled ? 1 : 0.35))
                .clipShape(Circle())
        }
        .disabled(!enabled)
        .accessibilityLabel(label)
    }

    private var qualityBadge: some View {
        VStack(spacing: 2) {
            Image(systemName: network.isUnmeteredWiFi ? "wifi" : "antenna.radiowaves.left.and.right")
                .font(.system(size: 11, weight: .semibold))
            Text(network.qualityCap.label)
                .font(.system(size: 9, weight: .bold))
        }
        .foregroundColor(.white.opacity(0.6))
        .accessibilityElement(children: .combine)
        .accessibilityLabel(network.isUnmeteredWiFi ? "Wi-Fi, best quality" : "Mobile data, up to 1080p")
    }

    // MARK: - Portrait fallback (shown while rotating, or if rotation isn't possible)

    private var portraitTopBar: some View {
        HStack {
            railButton("xmark", label: "Close player", action: onClose)
            Spacer()
            Text(session.positionLabel)
                .font(.system(size: 12, weight: .bold))
                .foregroundColor(.white.opacity(0.7))
            Spacer()
            speedMenu(compact: false)
        }
        .foregroundColor(.white)
        .padding(.horizontal, 16)
        .padding(.top, 54)
        .padding(.bottom, 10)
    }

    private var portraitDetails: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 6) {
                if let rank = current.rank {
                    Text("#\(rank)")
                        .font(AppTheme.rankBadge)
                        .padding(.horizontal, 7)
                        .padding(.vertical, 3)
                        .background(AppTheme.accentBadge)
                        .foregroundColor(AppTheme.accentBadgeText)
                        .cornerRadius(6)
                }
                Text(current.sourceName)
                    .font(AppTheme.meta)
                    .foregroundColor(.white.opacity(0.7))
                Spacer()
                qualityBadge
            }
            Text(current.title)
                .font(AppTheme.title)
                .foregroundColor(.white)
                .lineLimit(3)
            HStack(spacing: 14) {
                railButton("backward.end.fill", label: "Previous video", enabled: session.hasPrevious) { step(back: true) }
                railButton("forward.end.fill", label: "Next video", enabled: session.hasNext) { step(back: false) }
            }
            Spacer()
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(16)
    }

    // MARK: - Shared pieces

    private func speedMenu(compact: Bool) -> some View {
        Menu {
            ForEach(VideoSpeed.options, id: \.self) { option in
                Button(action: { speed = option }) {
                    if option == speed {
                        Label(VideoSpeed.label(option), systemImage: "checkmark")
                    } else {
                        Text(VideoSpeed.label(option))
                    }
                }
            }
        } label: {
            Text(VideoSpeed.label(speed))
                .font(.system(size: compact ? 11 : 13, weight: .bold))
                .frame(width: compact ? 38 : nil, height: 38)
                .padding(.horizontal, compact ? 0 : 10)
                .background(Color.white.opacity(0.14))
                .clipShape(Capsule())
                .foregroundColor(.white)
        }
        .accessibilityLabel("Playback speed")
    }

    private func fallbackBanner(code: Int) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(code == 101 || code == 150
                 ? "The owner doesn't allow this video to play inside other apps."
                 : "This video couldn't play here (error \(code)).")
                .font(.system(size: 13, weight: .semibold))
                .foregroundColor(.white)
            HStack(spacing: 14) {
                Button("Open in Safari View") { safariPage = current.watchURL.map(SafariPage.init) }
                if session.hasNext {
                    Button("Skip") { step(back: false) }
                }
            }
            .font(.system(size: 13, weight: .bold))
            .foregroundColor(AppTheme.accentBadge)
        }
        .padding(14)
        .background(Color.black.opacity(0.85))
        .cornerRadius(12)
    }

    private func step(back: Bool) {
        var next = session
        if back ? next.goBack() : next.advance() { onSelect(next) }
    }

    private func handle(_ event: YouTubePlayerEvent) {
        switch event {
        case .ready:
            break
        case .ended:
            step(back: false)
        case .error(let code):
            errorCode = code
        }
    }
}

private struct SafariPage: Identifiable {
    let url: URL
    var id: String { url.absoluteString }
}

/// Fallback for videos whose owners block embedding. SFSafariViewController
/// applies Safari content blockers (e.g. AdGuard), and YouTube Premium works
/// there once signed in.
struct SafariView: UIViewControllerRepresentable {
    let url: URL

    func makeUIViewController(context: Context) -> SFSafariViewController {
        let config = SFSafariViewController.Configuration()
        config.entersReaderIfAvailable = false
        return SFSafariViewController(url: url, configuration: config)
    }

    func updateUIViewController(_ controller: SFSafariViewController, context: Context) {}
}
#endif
