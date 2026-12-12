#if canImport(SwiftUI)
import SwiftUI
import TubeLMCore

public struct BriefingView: View {
    public let items: [FeedItem]
    public let runDate: String?
    public let lastChecked: Date?
    public let readIDs: Set<String>
    public let onMarkRead: (FeedItem) -> Void
    public let onPlayAudio: (FeedItem) -> Void
    public let onEnqueue: (FeedItem) -> Void
    public let onToggleBookmark: (FeedItem) -> Void
    public let isBookmarked: (String) -> Bool
    /// Opens a video in the in-app player (articles open externally).
    public let onOpen: (FeedItem) -> Void
    public let onPlayAll: () -> Void
    public let onRefresh: () async -> Void

    public init(
        items: [FeedItem],
        runDate: String?,
        lastChecked: Date?,
        readIDs: Set<String>,
        onMarkRead: @escaping (FeedItem) -> Void,
        onPlayAudio: @escaping (FeedItem) -> Void,
        onEnqueue: @escaping (FeedItem) -> Void,
        onToggleBookmark: @escaping (FeedItem) -> Void,
        isBookmarked: @escaping (String) -> Bool,
        onOpen: @escaping (FeedItem) -> Void,
        onPlayAll: @escaping () -> Void,
        onRefresh: @escaping () async -> Void
    ) {
        self.items = items
        self.runDate = runDate
        self.lastChecked = lastChecked
        self.readIDs = readIDs
        self.onMarkRead = onMarkRead
        self.onPlayAudio = onPlayAudio
        self.onEnqueue = onEnqueue
        self.onToggleBookmark = onToggleBookmark
        self.isBookmarked = isBookmarked
        self.onOpen = onOpen
        self.onPlayAll = onPlayAll
        self.onRefresh = onRefresh
    }

    private static let runDateParser: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = TimeZone(identifier: "UTC")
        f.dateFormat = "yyyy-MM-dd"
        return f
    }()

    private static let weekFormatter: DateFormatter = {
        let f = DateFormatter()
        f.timeZone = TimeZone(identifier: "UTC")
        f.setLocalizedDateFormatFromTemplate("MMMd")
        return f
    }()

    private var weekLabel: String {
        guard let runDate, let date = Self.runDateParser.date(from: runDate) else { return "Weekly Top \(items.count)" }
        return "Week of " + Self.weekFormatter.string(from: date)
    }

    private var header: some View {
        HStack(alignment: .center, spacing: 10) {
            VStack(alignment: .leading, spacing: 2) {
                Text(weekLabel)
                    .font(.system(size: 14, weight: .bold))
                    .foregroundColor(.primary)
                Text(lastChecked.map { "Checked " + $0.formatted(.relative(presentation: .named)) } ?? "Pull down to refresh")
                    .font(.system(size: 11))
                    .foregroundColor(.secondary)
            }
            Spacer()
            if items.contains(where: { VideoEntry(item: $0) != nil }) {
                Button(action: onPlayAll) {
                    HStack(spacing: 5) {
                        Image(systemName: "play.rectangle.fill")
                            .font(.system(size: 12))
                        Text("Play Top \(items.count)")
                            .font(.system(size: 12, weight: .bold))
                    }
                    .padding(.horizontal, 12)
                    .padding(.vertical, 7)
                    .background(AppTheme.accentBadge)
                    .foregroundColor(AppTheme.accentBadgeText)
                    .clipShape(Capsule())
                }
                .accessibilityHint("Plays the unwatched videos first, inside TubeLM")
            }
        }
        .padding(.horizontal, 16)
    }

    public var body: some View {
        ScrollView {
            LazyVStack(spacing: 12) {
                header
                if items.isEmpty {
                VStack(spacing: 12) {
                    Image(systemName: "newspaper")
                        .font(.system(size: 40))
                        .foregroundColor(.secondary)
                    Text("No Briefing Yet")
                        .font(.system(size: 16, weight: .bold))
                        .foregroundColor(.primary)
                    Text("Pull down to refresh the weekly digest. Your saved state stays on this device.")
                        .font(.system(size: 13))
                        .foregroundColor(.secondary)
                        .multilineTextAlignment(.center)
                }
                .frame(maxWidth: .infinity)
                .padding(.top, 80)
                .padding(.horizontal)
            } else {
                let topItems = Array(items)
                let partitioned = FeedPartition.unreadFirst(items: topItems) { item in
                    !item.aliases.intersection(readIDs).isEmpty
                }

                        ForEach(partitioned, id: \.id) { item in
                            let rank = itemRank(item, in: topItems)
                            let isRead = !item.aliases.intersection(readIDs).isEmpty
                            let bookmarked = isBookmarked(item.id)

                            VStack(alignment: .leading, spacing: 10) {
                                // Card Top Line
                                HStack {
                                    Text("#\(rank)")
                                        .font(AppTheme.rankBadge)
                                        .padding(.horizontal, 7)
                                        .padding(.vertical, 3)
                                        .background(isRead ? AppTheme.secondarySystemBackground : AppTheme.accentBadge)
                                        .foregroundColor(isRead ? .secondary : AppTheme.accentBadgeText)
                                        .cornerRadius(6)

                                    if isRead {
                                        Text("✓ Watched")
                                            .font(.system(size: 10, weight: .bold))
                                            .foregroundColor(AppTheme.accent)
                                            .padding(.horizontal, 6)
                                            .padding(.vertical, 2)
                                            .background(AppTheme.accent.opacity(0.12))
                                            .clipShape(Capsule())
                                    }

                                    Spacer()

                                    HStack(spacing: 6) {
                                        Text(item.sourceName)
                                        if let duration = item.duration, !duration.isEmpty {
                                            Text("·")
                                            Text(duration)
                                        }
                                    }
                                    .font(AppTheme.meta)
                                    .foregroundColor(.secondary)
                                }

                                // Title (Tap opens link and auto-marks watched)
                                Text(item.title)
                                    .font(AppTheme.title)
                                    .foregroundColor(.primary)
                                    .lineLimit(3)
                                    .onTapGesture {
                                        openLink(item)
                                    }

                                // Why It Matters Box
                                if let why = item.whyItMatters, !why.isEmpty {
                                    VStack(alignment: .leading, spacing: 3) {
                                        Text("WHY IT MATTERS")
                                            .font(.system(size: 10, weight: .bold))
                                            .foregroundColor(AppTheme.accent)
                                        Text(why)
                                            .font(AppTheme.whyText)
                                            .foregroundColor(.primary)
                                    }
                                    .padding(10)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .background(AppTheme.whyBackgroundLight)
                                    .overlay(
                                        Rectangle()
                                            .frame(width: 3)
                                            .foregroundColor(AppTheme.whyBorder),
                                        alignment: .leading
                                    )
                                    .cornerRadius(8)
                                }

                                // Actions
                                HStack {
                                    Button(action: {
                                        withAnimation(.easeInOut(duration: 0.25)) {
                                            onMarkRead(item)
                                        }
                                        onPlayAudio(item)
                                    }) {
                                        HStack(spacing: 5) {
                                            Image(systemName: "play.fill")
                                                .font(.system(size: 10))
                                            Text("Play")
                                                .font(.system(size: 12, weight: .bold))
                                        }
                                        .padding(.horizontal, 14)
                                        .padding(.vertical, 6)
                                        .background(AppTheme.accent.opacity(0.12))
                                        .foregroundColor(AppTheme.accent)
                                        .clipShape(Capsule())
                                    }

                                    Spacer()

                                    HStack(spacing: 8) {
                                        Button(action: { openLink(item) }) {
                                            HStack(spacing: 4) {
                                                Image(systemName: item.isArticle ? "doc.text" : "play.rectangle")
                                                Text(item.actionLabel)
                                            }
                                            .font(AppTheme.actionButton)
                                            .padding(.horizontal, 10)
                                            .padding(.vertical, 6)
                                            .background(AppTheme.secondarySystemBackground)
                                            .foregroundColor(.primary)
                                            .cornerRadius(8)
                                        }

                                        Button(action: { onEnqueue(item) }) {
                                            Text("+ Queue")
                                                .font(AppTheme.actionButton)
                                                .padding(.horizontal, 10)
                                                .padding(.vertical, 6)
                                                .background(AppTheme.secondarySystemBackground)
                                                .foregroundColor(.primary)
                                                .cornerRadius(8)
                                        }

                                        Button(action: { onToggleBookmark(item) }) {
                                            Image(systemName: bookmarked ? "bookmark.fill" : "bookmark")
                                                .font(.system(size: 12))
                                                .padding(8)
                                                .background(AppTheme.secondarySystemBackground)
                                                .foregroundColor(bookmarked ? AppTheme.accent : .primary)
                                                .cornerRadius(8)
                                        }
                                    }
                                }
                                .padding(.top, 4)
                            }
                            .padding(16)
                            .background(AppTheme.systemBackground)
                            .cornerRadius(18)
                            .shadow(color: Color.black.opacity(0.04), radius: 6, x: 0, y: 2)
                            .opacity(isRead ? 0.45 : 1.0)
                            .padding(.horizontal, 16)
                        }
            }
            }
            .padding(.top, 12)
            .padding(.bottom, 120) // Space for sticky mini-player
        }
        .refreshable { await onRefresh() }
    }

    private func openLink(_ item: FeedItem) {
        withAnimation(.easeInOut(duration: 0.25)) {
            onMarkRead(item)
        }
        onOpen(item)
    }

    private func itemRank(_ item: FeedItem, in items: [FeedItem]) -> Int {
        if let r = item.rank { return r }
        if let idx = items.firstIndex(where: { $0.id == item.id }) {
            return idx + 1
        }
        return 1
    }
}
#endif
