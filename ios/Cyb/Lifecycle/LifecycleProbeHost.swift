import UIKit
import SwiftUI
import QuartzCore
import Metal
import os

enum HostMode: String {
    case fullScreen = "fullscreen"
    case embedded = "embedded"
}

typealias SurfaceHandler = (CAMetalLayer, Bool) -> Void

struct LifecycleRecord: Codable {
    let seq: Int
    let uptimeMs: Int
    let event: String
    let detail: String
    let mode: String
    let scenario: String
    let availableMemoryBytes: Int
    let thermalState: String
    let safeAreaTop: Double
    let safeAreaBottom: Double
    let drawableWidth: Int
    let drawableHeight: Int
}

final class LifecycleProbe {
    static let shared = LifecycleProbe()

    let mode: HostMode
    let scenario: String
    var metalLayerProvider: (() -> CAMetalLayer?)?

    private let queue = DispatchQueue(label: "lifecycle.probe.writer")
    private let startUptime = ProcessInfo.processInfo.systemUptime
    private let encoder: JSONEncoder
    private var sequence = 0
    private var safeAreaTop = 0.0
    private var safeAreaBottom = 0.0
    private var drawableWidth = 0
    private var drawableHeight = 0
    private var fileHandle: FileHandle?
    private var observers: [NSObjectProtocol] = []
    private var started = false

    private init() {
        let defaults = UserDefaults.standard
        mode = HostMode(rawValue: defaults.string(forKey: "hostMode") ?? "") ?? .fullScreen
        let rawScenario = defaults.string(forKey: "scenario") ?? "unspecified"
        let cleaned = String(rawScenario.filter { $0.isLetter || $0.isNumber || $0 == "-" || $0 == "_" }.prefix(48))
        scenario = cleaned.isEmpty ? "unspecified" : cleaned
        let jsonEncoder = JSONEncoder()
        jsonEncoder.outputFormatting = [.sortedKeys]
        encoder = jsonEncoder
    }

    func start(sceneManifestPresent: Bool) {
        guard !started else { return }
        started = true
        openLogFile()
        registerObservers()
        UIDevice.current.beginGeneratingDeviceOrientationNotifications()
        let detail = "ios=\(UIDevice.current.systemVersion);machine=\(LifecycleProbe.machineIdentifier());legacy=\(!sceneManifestPresent)"
        record("probe.start", detail: detail)
    }

    func record(_ event: String, detail: String = "") {
        let uptimeMs = Int((ProcessInfo.processInfo.systemUptime - startUptime) * 1000)
        let memory = Int(os_proc_available_memory())
        let thermal = LifecycleProbe.thermalName(ProcessInfo.processInfo.thermalState)
        queue.async {
            self.sequence += 1
            let entry = LifecycleRecord(
                seq: self.sequence, uptimeMs: uptimeMs, event: event, detail: detail,
                mode: self.mode.rawValue, scenario: self.scenario,
                availableMemoryBytes: memory, thermalState: thermal,
                safeAreaTop: self.safeAreaTop, safeAreaBottom: self.safeAreaBottom,
                drawableWidth: self.drawableWidth, drawableHeight: self.drawableHeight)
            guard let data = try? self.encoder.encode(entry), let handle = self.fileHandle else { return }
            _ = try? handle.seekToEnd()
            try? handle.write(contentsOf: data)
            try? handle.write(contentsOf: Data([0x0a]))
        }
    }

    func updateSafeArea(top: Double, bottom: Double) {
        queue.async {
            self.safeAreaTop = top
            self.safeAreaBottom = bottom
        }
    }

    func updateDrawable(width: Int, height: Int) {
        queue.async {
            self.drawableWidth = width
            self.drawableHeight = height
        }
    }

    func probeDrawable(reason: String) {
        guard let layer = metalLayerProvider?() else {
            record("surface.nextDrawable", detail: "reason=\(reason);result=no_layer")
            return
        }
        let drawable = layer.nextDrawable()
        record("surface.nextDrawable", detail: "reason=\(reason);result=\(drawable == nil ? "nil" : "available")")
    }

    private func openLogFile() {
        let manager = FileManager.default
        guard var directory = manager.urls(for: .applicationSupportDirectory, in: .userDomainMask).first?
            .appendingPathComponent("lifecycle-probe", isDirectory: true) else { return }
        try? manager.createDirectory(at: directory, withIntermediateDirectories: true)
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try? directory.setResourceValues(values)
        let stamp = ISO8601DateFormatter().string(from: Date()).replacingOccurrences(of: ":", with: "-")
        let file = directory.appendingPathComponent("\(mode.rawValue)-\(scenario)-\(stamp).jsonl")
        manager.createFile(atPath: file.path, contents: nil)
        queue.sync { self.fileHandle = try? FileHandle(forWritingTo: file) }
    }

    private func registerObservers() {
        let center = NotificationCenter.default
        let plain: [(Notification.Name, String)] = [
            (UIApplication.didBecomeActiveNotification, "notification.appDidBecomeActive"),
            (UIApplication.willResignActiveNotification, "notification.appWillResignActive"),
            (UIApplication.didEnterBackgroundNotification, "notification.appDidEnterBackground"),
            (UIApplication.willEnterForegroundNotification, "notification.appWillEnterForeground"),
            (UIApplication.didReceiveMemoryWarningNotification, "notification.appMemoryWarning"),
            (UIApplication.willTerminateNotification, "notification.appWillTerminate"),
            (UIApplication.protectedDataWillBecomeUnavailableNotification, "notification.protectedDataUnavailable"),
            (UIApplication.protectedDataDidBecomeAvailableNotification, "notification.protectedDataAvailable"),
            (UIScene.willConnectNotification, "notification.sceneWillConnect"),
            (UIScene.didDisconnectNotification, "notification.sceneDidDisconnect"),
            (UIScene.didActivateNotification, "notification.sceneDidActivate"),
            (UIScene.willDeactivateNotification, "notification.sceneWillDeactivate"),
            (UIScene.willEnterForegroundNotification, "notification.sceneWillEnterForeground"),
            (UIScene.didEnterBackgroundNotification, "notification.sceneDidEnterBackground"),
        ]
        for (name, label) in plain {
            observers.append(center.addObserver(forName: name, object: nil, queue: .main) { [weak self] _ in
                self?.record(label)
            })
        }
        observers.append(center.addObserver(forName: ProcessInfo.thermalStateDidChangeNotification, object: nil, queue: .main) { [weak self] _ in
            let state = LifecycleProbe.thermalName(ProcessInfo.processInfo.thermalState)
            self?.record("notification.thermalState", detail: "state=\(state)")
        })
        observers.append(center.addObserver(forName: Notification.Name.NSProcessInfoPowerStateDidChange, object: nil, queue: .main) { [weak self] _ in
            self?.record("notification.powerState", detail: "lowPower=\(ProcessInfo.processInfo.isLowPowerModeEnabled)")
        })
        observers.append(center.addObserver(forName: UIDevice.orientationDidChangeNotification, object: nil, queue: .main) { [weak self] _ in
            self?.record("notification.orientation", detail: "raw=\(UIDevice.current.orientation.rawValue)")
        })
    }

    private static func thermalName(_ state: ProcessInfo.ThermalState) -> String {
        switch state {
        case .nominal: return "nominal"
        case .fair: return "fair"
        case .serious: return "serious"
        case .critical: return "critical"
        @unknown default: return "unknown"
        }
    }

    private static func machineIdentifier() -> String {
        if let simulated = ProcessInfo.processInfo.environment["SIMULATOR_MODEL_IDENTIFIER"] {
            return simulated
        }
        var info = utsname()
        uname(&info)
        return withUnsafePointer(to: &info.machine) { pointer in
            pointer.withMemoryRebound(to: CChar.self, capacity: MemoryLayout.size(ofValue: info.machine)) {
                String(cString: $0)
            }
        }
    }
}

final class MetalHostView: UIView {
    override class var layerClass: AnyClass { CAMetalLayer.self }

    var metalLayer: CAMetalLayer { layer as! CAMetalLayer }
    var onSurfaceChanged: SurfaceHandler?
    private var announcedSize = CGSize.zero

    override init(frame: CGRect) {
        super.init(frame: frame)
        configure()
    }

    required init?(coder: NSCoder) {
        super.init(coder: coder)
        configure()
    }

    private func configure() {
        metalLayer.device = MTLCreateSystemDefaultDevice()
        metalLayer.pixelFormat = .bgra8Unorm
        metalLayer.framebufferOnly = true
        metalLayer.allowsNextDrawableTimeout = true
        isOpaque = true
        backgroundColor = .black
    }

    override func didMoveToWindow() {
        super.didMoveToWindow()
        if window == nil {
            LifecycleProbe.shared.metalLayerProvider = nil
        } else {
            LifecycleProbe.shared.metalLayerProvider = { [weak self] in self?.metalLayer }
        }
        LifecycleProbe.shared.record("view.didMoveToWindow", detail: "attached=\(window != nil)")
        updateDrawableSize()
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        updateDrawableSize()
    }

    override func safeAreaInsetsDidChange() {
        super.safeAreaInsetsDidChange()
        LifecycleProbe.shared.updateSafeArea(top: safeAreaInsets.top, bottom: safeAreaInsets.bottom)
        LifecycleProbe.shared.record("view.safeAreaInsetsDidChange",
                                     detail: "top=\(safeAreaInsets.top);bottom=\(safeAreaInsets.bottom)")
    }

    private func updateDrawableSize() {
        guard let window = window else { return }
        let scale = window.windowScene?.screen.scale ?? window.screen.scale
        metalLayer.contentsScale = scale
        let size = CGSize(width: bounds.width * scale, height: bounds.height * scale)
        guard size.width > 0, size.height > 0 else { return }
        metalLayer.drawableSize = size
        LifecycleProbe.shared.updateDrawable(width: Int(size.width), height: Int(size.height))
        if size != announcedSize {
            let isFirst = announcedSize == .zero
            announcedSize = size
            LifecycleProbe.shared.record("surface.sizeChanged", detail: "size=\(Int(size.width))x\(Int(size.height));first=\(isFirst)")
            onSurfaceChanged?(metalLayer, isFirst)
        }
    }
}

struct MetalHostRepresentable: UIViewRepresentable {
    let onSurfaceChanged: SurfaceHandler?

    func makeUIView(context: Context) -> MetalHostView {
        let view = MetalHostView(frame: .zero)
        view.onSurfaceChanged = onSurfaceChanged
        return view
    }

    func updateUIView(_ uiView: MetalHostView, context: Context) {}
}

struct EmbeddedHostScreen: View {
    let onSurfaceChanged: SurfaceHandler?

    var body: some View {
        VStack(spacing: 0) {
            Text("probe host (embedded)")
                .font(.footnote)
                .frame(maxWidth: .infinity)
                .padding(8)
            MetalHostRepresentable(onSurfaceChanged: onSurfaceChanged)
        }
    }
}

final class HostViewController: UIViewController {
    private let mode: HostMode
    var onSurfaceChanged: SurfaceHandler?

    init(mode: HostMode) {
        self.mode = mode
        super.init(nibName: nil, bundle: nil)
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) is not supported")
    }

    override func loadView() {
        switch mode {
        case .fullScreen:
            let hostView = MetalHostView(frame: .zero)
            hostView.onSurfaceChanged = onSurfaceChanged
            view = hostView
        case .embedded:
            let container = UIView()
            container.backgroundColor = .black
            view = container
        }
    }

    override func viewDidLoad() {
        super.viewDidLoad()
        guard mode == .embedded else { return }
        let hosting = UIHostingController(rootView: EmbeddedHostScreen(onSurfaceChanged: onSurfaceChanged))
        addChild(hosting)
        hosting.view.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(hosting.view)
        NSLayoutConstraint.activate([
            hosting.view.topAnchor.constraint(equalTo: view.topAnchor),
            hosting.view.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            hosting.view.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            hosting.view.trailingAnchor.constraint(equalTo: view.trailingAnchor),
        ])
        hosting.didMove(toParent: self)
    }

    override func viewDidAppear(_ animated: Bool) {
        super.viewDidAppear(animated)
        LifecycleProbe.shared.record("vc.viewDidAppear", detail: "mode=\(mode.rawValue)")
    }

    override func viewDidDisappear(_ animated: Bool) {
        super.viewDidDisappear(animated)
        LifecycleProbe.shared.record("vc.viewDidDisappear", detail: "mode=\(mode.rawValue)")
    }

    override func viewWillTransition(to size: CGSize, with coordinator: UIViewControllerTransitionCoordinator) {
        super.viewWillTransition(to: size, with: coordinator)
        LifecycleProbe.shared.record("vc.viewWillTransition", detail: "size=\(Int(size.width))x\(Int(size.height))")
    }
}

final class HostSceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options connectionOptions: UIScene.ConnectionOptions) {
        guard let windowScene = scene as? UIWindowScene else { return }
        let probe = LifecycleProbe.shared
        probe.record("delegate.willConnect", detail: "urlContexts=\(connectionOptions.urlContexts.count)")
        let controller = HostViewController(mode: probe.mode)
        // Attachment point: a renderer integration would take over the CAMetalLayer here.
        controller.onSurfaceChanged = { _, isFirst in
            LifecycleProbe.shared.record("surface.attachPoint", detail: "first=\(isFirst)")
        }
        let newWindow = UIWindow(windowScene: windowScene)
        newWindow.rootViewController = controller
        newWindow.makeKeyAndVisible()
        window = newWindow
    }

    func sceneDidDisconnect(_ scene: UIScene) {
        LifecycleProbe.shared.record("delegate.sceneDidDisconnect")
    }

    func sceneDidBecomeActive(_ scene: UIScene) {
        LifecycleProbe.shared.record("delegate.sceneDidBecomeActive")
        LifecycleProbe.shared.probeDrawable(reason: "sceneDidBecomeActive")
    }

    func sceneWillResignActive(_ scene: UIScene) {
        LifecycleProbe.shared.record("delegate.sceneWillResignActive")
    }

    func sceneWillEnterForeground(_ scene: UIScene) {
        LifecycleProbe.shared.record("delegate.sceneWillEnterForeground")
    }

    func sceneDidEnterBackground(_ scene: UIScene) {
        LifecycleProbe.shared.record("delegate.sceneDidEnterBackground")
    }

    func scene(_ scene: UIScene, openURLContexts URLContexts: Set<UIOpenURLContext>) {
        let schemes = Set(URLContexts.compactMap { $0.url.scheme }).sorted().joined(separator: ",")
        LifecycleProbe.shared.record("delegate.openURLContexts", detail: "schemes=\(schemes)")
    }
}

@main
final class HostAppDelegate: UIResponder, UIApplicationDelegate {
    var window: UIWindow?

    static var hasSceneManifest: Bool {
        Bundle.main.object(forInfoDictionaryKey: "UIApplicationSceneManifest") != nil
    }

    func application(_ application: UIApplication,
                     didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
        let probe = LifecycleProbe.shared
        probe.start(sceneManifestPresent: HostAppDelegate.hasSceneManifest)
        probe.record("delegate.didFinishLaunching", detail: "sceneManifest=\(HostAppDelegate.hasSceneManifest)")
        if !HostAppDelegate.hasSceneManifest {
            let legacyWindow = UIWindow(frame: UIScreen.main.bounds)
            legacyWindow.rootViewController = HostViewController(mode: probe.mode)
            legacyWindow.makeKeyAndVisible()
            window = legacyWindow
            probe.record("legacy.windowCreated")
        }
        return true
    }

    func application(_ application: UIApplication,
                     configurationForConnecting connectingSceneSession: UISceneSession,
                     options: UIScene.ConnectionOptions) -> UISceneConfiguration {
        let configuration = UISceneConfiguration(name: "Default Configuration", sessionRole: connectingSceneSession.role)
        configuration.delegateClass = HostSceneDelegate.self
        return configuration
    }
}
