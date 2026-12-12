#if canImport(UIKit)
import UIKit

/// The app is portrait everywhere except the video player, which locks to
/// landscape while it is on screen (full-screen video on open).
@MainActor
enum OrientationController {
    private(set) static var mask: UIInterfaceOrientationMask = .portrait

    static func lockLandscape() { lock(.landscape, rotateTo: .landscapeRight) }
    static func lockPortrait() { lock(.portrait, rotateTo: .portrait) }

    private static func lock(_ newMask: UIInterfaceOrientationMask, rotateTo orientation: UIInterfaceOrientationMask) {
        mask = newMask
        let scenes = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }
        for scene in scenes {
            for window in scene.windows {
                var controller = window.rootViewController
                while let current = controller {
                    current.setNeedsUpdateOfSupportedInterfaceOrientations()
                    controller = current.presentedViewController
                }
            }
            // Rotates even with the system rotation lock on.
            scene.requestGeometryUpdate(.iOS(interfaceOrientations: orientation))
        }
    }
}

/// Supplies the orientation mask; Info.plist lists portrait and landscape so
/// the player is allowed to rotate.
final class AppDelegate: NSObject, UIApplicationDelegate {
    func application(_ application: UIApplication, supportedInterfaceOrientationsFor window: UIWindow?) -> UIInterfaceOrientationMask {
        OrientationController.mask
    }
}
#endif
