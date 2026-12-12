import XCTest
@testable import TubeLMCore

final class VideoSessionTests: XCTestCase {
    func testExtractsIdsFromCommonYouTubeURLs() {
        let id = "UWvObtGg6Rk"
        XCTAssertEqual(YouTubeID.extract(url: "https://www.youtube.com/watch?v=\(id)&t=42s"), id)
        XCTAssertEqual(YouTubeID.extract(url: "https://m.youtube.com/watch?v=\(id)"), id)
        XCTAssertEqual(YouTubeID.extract(url: "https://youtu.be/\(id)?si=abc"), id)
        XCTAssertEqual(YouTubeID.extract(url: "https://www.youtube.com/shorts/\(id)"), id)
        XCTAssertEqual(YouTubeID.extract(url: "https://www.youtube-nocookie.com/embed/\(id)"), id)
        XCTAssertEqual(YouTubeID.extract(url: "https://www.youtube.com/live/\(id)"), id)
        XCTAssertEqual(YouTubeID.extract(videoId: id, url: nil), id)
    }

    func testRejectsNonYouTubeAndUnsafeIds() {
        XCTAssertNil(YouTubeID.extract(url: "https://example.com/watch?v=UWvObtGg6Rk"))
        XCTAssertNil(YouTubeID.extract(url: "https://notyoutube.com/watch?v=UWvObtGg6Rk"))
        XCTAssertNil(YouTubeID.extract(url: "https://www.youtube.com/channel/UC123"))
        XCTAssertNil(YouTubeID.validated("abc"))
        XCTAssertNil(YouTubeID.validated("UWvObtGg6R'"))  // would break out of a JS string
        XCTAssertNil(YouTubeID.validated("UWvObtGg6Rk1"))
        // A bad explicit id falls back to the URL.
        XCTAssertEqual(YouTubeID.extract(videoId: "", url: "https://youtu.be/UWvObtGg6Rk"), "UWvObtGg6Rk")
    }

    func testEntriesSkipArticlesAndUnplayableItems() {
        let video = FeedItem(id: "a", videoId: "UWvObtGg6Rk", title: "V", url: "https://www.youtube.com/watch?v=UWvObtGg6Rk")
        let article = FeedItem(id: "b", title: "A", sourceType: "rss", url: "https://example.com/post")
        let noId = FeedItem(id: "c", title: "N", url: "https://www.youtube.com/channel/x")
        XCTAssertNotNil(VideoEntry(item: video))
        XCTAssertNil(VideoEntry(item: article))
        XCTAssertNil(VideoEntry(item: noId))
        XCTAssertTrue(VideoEntry(item: video)!.aliases.contains("a"))
    }

    func testSessionNavigation() {
        let entries = (1...3).map { VideoEntry(id: "id\($0)", videoId: "vvvvvvvvvv\($0)", title: "T\($0)", sourceName: "S") }
        XCTAssertNil(VideoSession(entries: []))
        var session = VideoSession(entries: entries, startAt: "id2")!
        XCTAssertEqual(session.current.id, "id2")
        XCTAssertEqual(session.positionLabel, "2 of 3")
        XCTAssertTrue(session.advance())
        XCTAssertFalse(session.advance())
        XCTAssertEqual(session.current.id, "id3")
        XCTAssertTrue(session.goBack())
        XCTAssertTrue(session.goBack())
        XCTAssertFalse(session.goBack())
        XCTAssertEqual(VideoSession(entries: entries, startAt: "missing")!.current.id, "id1")
    }

    func testTopItemsCapsAndOrdersByRank() {
        let items = (1...20).reversed().map { FeedItem(id: "i\($0)", rank: $0, title: "T\($0)") }
            + [FeedItem(id: "unranked", title: "U")]
        let feed = DigestFeed(runDate: "2026-11-28", top20: Top20Container(items: items), channels: [])
        let top = feed.topItems()
        XCTAssertEqual(top.count, 10)
        XCTAssertEqual(top.map(\.rank), Array(1...10))
        XCTAssertEqual(feed.topItems(limit: 30).last?.id, "unranked")
    }
}
