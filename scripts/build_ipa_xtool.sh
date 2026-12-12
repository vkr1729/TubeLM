#!/usr/bin/env bash
# Build the TubeLM iOS app on Linux with xtool + the installed Xcode SDK
# (`xtool sdk install`) and write the unsigned IPA to dist_ios/TubeLM.ipa.
#
# Usage: scripts/build_ipa_xtool.sh [debug|release] [--install]   (default: release)
#   --install  Hand the IPA to DNS Guard (~/DNS, must be running on :8787), which
#              signs it with ~/.iphone-cert and opens its Wi-Fi install window;
#              then tap Install on the iPhone's DNS Guard Apps page.
# Env:   SWIFT_TOOLCHAIN_BIN  Swift toolchain bin dir matching the Xcode SDK
#                             (default: Swift 6.4.2 under ~/.local/share).
set -euo pipefail

CONFIGURATION="release"; INSTALL=0
for arg in "$@"; do
    case "$arg" in
        debug|release) CONFIGURATION="$arg" ;;
        --install) INSTALL=1 ;;
        *) echo "usage: $0 [debug|release] [--install]" >&2; exit 64 ;;
    esac
done
DNS_GUARD="${DNS_GUARD_URL:-http://127.0.0.1:8787}"
BUNDLE_ID="com.vkr1729.tubelm"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SWIFT_TOOLCHAIN_BIN="${SWIFT_TOOLCHAIN_BIN:-$HOME/.local/share/swift-6.4.2-RELEASE-ubuntu26.04/usr/bin}"

if [ ! -x "$SWIFT_TOOLCHAIN_BIN/swift" ]; then
    echo "error: Swift toolchain not found at $SWIFT_TOOLCHAIN_BIN (set SWIFT_TOOLCHAIN_BIN)" >&2
    exit 1
fi
command -v xtool >/dev/null || { echo "error: xtool is not on PATH" >&2; exit 1; }
export PATH="$SWIFT_TOOLCHAIN_BIN:$PATH"

# xtool's AppImage and the toolchain both print a harmless libxml2 notice.
quiet() { "$@" 2> >(grep -v 'libxml2.so.2: no version information' >&2); }

echo "== $(quiet swift --version | head -n1)"
echo "== SDK: $(cat "$HOME/.swiftpm/swift-sdks/darwin.artifactbundle/darwin-sdk-version.txt" 2>/dev/null || echo unknown)"
ls "$HOME/.swiftpm/swift-sdks/darwin.artifactbundle/Developer/Platforms/iPhoneOS.platform/Developer/SDKs/" 2>/dev/null \
    | grep -E 'iPhoneOS[0-9]' | sed 's/^/== /' || true

cd "$REPO_ROOT/ios"
quiet xtool dev build --configuration "$CONFIGURATION" --ipa

IPA="$REPO_ROOT/ios/xtool/TubeLM.ipa"
[ -s "$IPA" ] || { echo "error: xtool did not produce $IPA" >&2; exit 1; }

# Validate the bundle before publishing it.
python3 -I - "$IPA" <<'PY'
import plistlib, sys, zipfile
ipa = zipfile.ZipFile(sys.argv[1])
names = set(ipa.namelist())
app = "Payload/TubeLM.app/"
info = plistlib.loads(ipa.read(app + "Info.plist"))
binary = ipa.read(app + "TubeLM")
checks = {
    "arm64 Mach-O executable": binary[:4] == b"\xcf\xfa\xed\xfe" and binary[4:8] == b"\x0c\x00\x00\x01",
    "bundle id": info.get("CFBundleIdentifier") == "com.vkr1729.tubelm",
    "MinimumOSVersion 17.0": info.get("MinimumOSVersion") == "17.0",
    "background audio": "audio" in info.get("UIBackgroundModes", []),
    "seed feed resource": app + "TubeLM_TubeLMCore.bundle/data.json" in names,
    "app icons": all(app + f in names for f in (
        "AppIcon.png", "AppIcon60x60@2x.png", "AppIcon60x60@3x.png",
        "AppIcon76x76@2x.png", "AppIcon83.5x83.5@2x.png")),
}
for name, ok in checks.items():
    print(f"{'✓' if ok else '✗'} {name}")
sys.exit(0 if all(checks.values()) else 1)
PY

mkdir -p "$REPO_ROOT/dist_ios"
cp "$IPA" "$REPO_ROOT/dist_ios/TubeLM.ipa"
ls -lh "$REPO_ROOT/dist_ios/TubeLM.ipa"
echo "✓ dist_ios/TubeLM.ipa built (unsigned)"

[ "$INSTALL" = 1 ] || exit 0

# DNS Guard only accepts JSON posts from this machine (see ~/DNS/README.md).
dns_guard() {
    curl -sS -m 300 -X POST "$DNS_GUARD$1" -H 'Content-Type: application/json' -d "$2" |
        python3 -I -c 'import json, sys
d = json.load(sys.stdin)
if "error" in d:
    sys.exit("DNS Guard: " + d["error"])
print(d.get("install_page_url", ""))'
}
curl -sf -m 5 "$DNS_GUARD/api/health" >/dev/null || { echo "error: DNS Guard isn't running (~/DNS/launch.sh)" >&2; exit 69; }
dns_guard /api/apps/add "{\"path\": \"$REPO_ROOT/dist_ios/TubeLM.ipa\"}" >/dev/null
echo "✓ signed by DNS Guard with ~/.iphone-cert"
PAGE=$(dns_guard "/api/apps/$BUNDLE_ID/install" '{"device": "iphone"}')
echo "✓ install window open: on the iPhone open ${PAGE:-the DNS Guard Apps page} and tap Install"
