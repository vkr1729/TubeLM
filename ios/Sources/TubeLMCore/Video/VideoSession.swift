import Foundation

/// Extracts the 11-character YouTube video id used by the in-app player.
public enum YouTubeID: Sendable {
    private static let allowed = Set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")

    /// A validated id: exactly 11 of `[A-Za-z0-9_-]`. The result is also safe to
    /// interpolate into the player page's HTML and JavaScript.
    public static func validated(_ raw: String?) -> String? {
        guard let id = raw?.trimmingCharacters(in: .whitespacesAndNewlines),
              id.count == 11, id.allSatisfy({ allowed.contains($0) }) else { return nil }
        return id
    }

    /// The id from an explicit `videoId`, else from a YouTube URL
    /// (`watch?v=`, `youtu.be/`, `/shorts/`, `/embed/`, `/live/`, `/v/`).
    public static func extract(videoId: String? = nil, url: String?) -> String? {
        if let id = validated(videoId) { return id }
        guard let raw = url?.trimmingCharacters(in: .whitespacesAndNewlines),
              let components = URLComponents(string: raw),
              let host = components.host?.lowercased() else { return nil }
        let isYouTube = host == "youtu.be" || host == "youtube.com" || host.hasSuffix(".youtube.com")
            || host == "youtube-nocookie.com" || host.hasSuffix(".youtube-nocookie.com")
        guard isYouTube else { return nil }
        if host == "youtu.be" {
            return validated(components.path.split(separator: "/").first.map(String.init))
        }
        if let v = components.queryItems?.first(where: { $0.name == "v" })?.value {
            return validated(v)
        }
        let parts = components.path.split(separator: "/").map(String.init)
        if parts.count >= 2, ["shorts", "embed", "live", "v"].contains(parts[0]) {
            return validated(parts[1])
        }
        return nil
    }
}

/// One playable video in an in-app viewing session.
public struct VideoEntry: Identifiable, Equatable, Sendable {
    public let id: String
    public let videoId: String
    public let title: String
    public let sourceName: String
    public let rank: Int?
    /// Read-state aliases, so watching marks the card watched (and syncs).
    public let aliases: Set<String>

    public init(id: String, videoId: String, title: String, sourceName: String, rank: Int? = nil, aliases: Set<String> = []) {
        self.id = id
        self.videoId = videoId
        self.title = title
        self.sourceName = sourceName
        self.rank = rank
        self.aliases = aliases
    }

    public init?(item: FeedItem) {
        guard !item.isArticle, let vid = YouTubeID.extract(videoId: item.videoId, url: item.url) else { return nil }
        self.init(id: item.id, videoId: vid, title: item.title, sourceName: item.sourceName, rank: item.rank, aliases: item.aliases)
    }

    public init?(video: VideoItem, sourceName: String) {
        guard !video.isArticle, let vid = YouTubeID.extract(videoId: video.videoId, url: video.url) else { return nil }
        self.init(id: video.id, videoId: vid, title: video.title, sourceName: sourceName, aliases: video.aliases)
    }

    public var watchURL: URL? { URL(string: "https://www.youtube.com/watch?v=\(videoId)") }
}

/// An ordered queue of videos with a current position (e.g. the weekly Top 10).
public struct VideoSession: Identifiable, Equatable, Sendable {
    public let id: UUID
    public private(set) var entries: [VideoEntry]
    public private(set) var index: Int

    /// Nil when there is nothing playable.
    public init?(entries: [VideoEntry], startAt startID: String? = nil) {
        guard !entries.isEmpty else { return nil }
        self.id = UUID()
        self.entries = entries
        self.index = startID.flatMap { id in entries.firstIndex(where: { $0.id == id }) } ?? 0
    }

    public var current: VideoEntry { entries[index] }
    public var hasNext: Bool { index + 1 < entries.count }
    public var hasPrevious: Bool { index > 0 }
    public var positionLabel: String { "\(index + 1) of \(entries.count)" }

    /// Moves to the next video; returns false at the end of the queue.
    @discardableResult
    public mutating func advance() -> Bool {
        guard hasNext else { return false }
        index += 1
        return true
    }

    @discardableResult
    public mutating func goBack() -> Bool {
        guard hasPrevious else { return false }
        index -= 1
        return true
    }
}
