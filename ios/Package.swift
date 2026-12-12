// swift-tools-version: 6.0
import PackageDescription

// Built for iOS with xtool (see xtool.yml and scripts/build_ipa_xtool.sh): the
// app is the single `TubeLM` library product whose target holds the @main App.
// App sources are wrapped in `#if canImport(SwiftUI)`, so `swift test` of
// TubeLMCore still works on Linux.
let package = Package(
    name: "TubeLM",
    platforms: [
        .iOS(.v17),
        .macOS(.v14)
    ],
    products: [
        .library(name: "TubeLM", targets: ["TubeLMApp"]),
    ],
    targets: [
        .target(
            name: "TubeLMCore",
            dependencies: [],
            path: "Sources/TubeLMCore",
            resources: [
                .copy("Resources/data.json")
            ]
        ),
        .target(
            name: "TubeLMApp",
            dependencies: ["TubeLMCore"],
            path: "Sources/TubeLMApp"
        ),
        .testTarget(
            name: "TubeLMCoreTests",
            dependencies: ["TubeLMCore"],
            path: "Tests/TubeLMCoreTests",
            resources: [
                .copy("Resources/mock_data.json")
            ]
        ),
    ]
)
