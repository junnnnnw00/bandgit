// BandGitHUD.swift — Native macOS Menu Bar + GarageBand-attached Floating HUD Companion
//
// Because GarageBand is Apple-signed with Hardened Runtime, injecting code into its
// process is neither safe nor distributable. Instead, BandGitHUD runs as a lightweight
// native AppKit + WKWebView floating drawer + macOS menu bar app that:
//   - Automatically follows GarageBand focus (appears cleanly docked at the right edge
//     when GarageBand is active, hides when you switch to other apps unless pinned).
//   - Provides one-click Snapshot, History, Track Diff, A/B Bounce Player, Restore, and
//     Lock/Unlock right alongside your GarageBand window.
//
// Build: swiftc -O -framework Cocoa -framework WebKit BandGitHUD.swift -o BandGitHUD

import Cocoa
import WebKit

final class BandGitHUDDelegate: NSObject, NSApplicationDelegate {
    let urlString: String
    let projectName: String

    var statusItem: NSStatusItem!
    var panel: NSPanel!
    var webView: WKWebView!
    var followGarageBand: Bool = true
    var pinnedAlwaysOnTop: Bool = false

    init(urlString: String, projectName: String) {
        self.urlString = urlString
        self.projectName = projectName
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        setupMenuBar()
        setupFloatingPanel()
        observeGarageBandFocus()

        // Show immediately on launch so the user sees it right away
        panel.orderFront(nil)
    }

    private func setupMenuBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let btn = statusItem.button {
            btn.title = "🎸 \(projectName)"
            btn.font = NSFont.systemFont(ofSize: 12, weight: .semibold)
        }

        let menu = NSMenu()
        menu.addItem(withTitle: "Toggle BandGit HUD", action: #selector(togglePanel), keyEquivalent: "b")
        menu.addItem(withTitle: "Reload UI", action: #selector(reloadWeb), keyEquivalent: "r")
        menu.addItem(NSMenuItem.separator())

        let followItem = NSMenuItem(title: "Auto-follow GarageBand Focus", action: #selector(toggleFollow(_:)), keyEquivalent: "")
        followItem.state = .on
        menu.addItem(followItem)

        let pinItem = NSMenuItem(title: "Pin Always On Top", action: #selector(togglePin(_:)), keyEquivalent: "p")
        pinItem.state = .off
        menu.addItem(pinItem)

        menu.addItem(NSMenuItem.separator())
        menu.addItem(withTitle: "Open Full Web UI in Browser", action: #selector(openInBrowser), keyEquivalent: "o")
        menu.addItem(NSMenuItem.separator())
        menu.addItem(withTitle: "Quit BandGit HUD", action: #selector(quitApp), keyEquivalent: "q")

        statusItem.menu = menu
    }

    private func setupFloatingPanel() {
        let screenFrame = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 850)
        let width: CGFloat = 410
        let height: CGFloat = min(740, screenFrame.height - 40)
        let rect = NSRect(
            x: screenFrame.maxX - width - 14,
            y: screenFrame.maxY - height - 14,
            width: width,
            height: height
        )

        panel = NSPanel(
            contentRect: rect,
            styleMask: [.titled, .closable, .resizable, .utilityWindow, .hudWindow],
            backing: .buffered,
            defer: false
        )
        panel.title = "🎸 bandgit — \(projectName)"
        panel.isFloatingPanel = true
        panel.level = .floating
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.alphaValue = 0.97

        let config = WKWebViewConfiguration()
        config.preferences.setValue(true, forKey: "developerExtrasEnabled")
        webView = WKWebView(frame: panel.contentView!.bounds, configuration: config)
        webView.autoresizingMask = [.width, .height]
        if let url = URL(string: urlString) {
            webView.load(URLRequest(url: url))
        }
        panel.contentView?.addSubview(webView)
    }

    private func observeGarageBandFocus() {
        let nc = NSWorkspace.shared.notificationCenter
        nc.addObserver(
            self,
            selector: #selector(activeAppChanged(_:)),
            name: NSWorkspace.didActivateApplicationNotification,
            object: nil
        )
    }

    @objc private func activeAppChanged(_ note: Notification) {
        guard followGarageBand, !pinnedAlwaysOnTop else { return }
        guard let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication else { return }
        let bundleId = app.bundleIdentifier ?? ""
        let selfPid = ProcessInfo.processInfo.processIdentifier

        if bundleId == "com.apple.garageband10" || app.localizedName == "GarageBand" {
            panel.orderFront(nil)
            webView.evaluateJavaScript("if (window.refreshAll) window.refreshAll();", completionHandler: nil)
        } else if app.processIdentifier != selfPid {
            panel.orderOut(nil)
        }
    }

    @objc private func togglePanel() {
        if panel.isVisible {
            panel.orderOut(nil)
        } else {
            panel.orderFront(nil)
            panel.makeKey()
        }
    }

    @objc private func reloadWeb() {
        webView.reload()
    }

    @objc private func toggleFollow(_ sender: NSMenuItem) {
        followGarageBand.toggle()
        sender.state = followGarageBand ? .on : .off
    }

    @objc private func togglePin(_ sender: NSMenuItem) {
        pinnedAlwaysOnTop.toggle()
        sender.state = pinnedAlwaysOnTop ? .on : .off
        if pinnedAlwaysOnTop {
            panel.orderFront(nil)
        }
    }

    @objc private func openInBrowser() {
        let fullUrl = urlString.replacingOccurrences(of: "?hud=1", with: "")
        if let url = URL(string: fullUrl) {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func quitApp() {
        NSApp.terminate(nil)
    }
}

let args = CommandLine.arguments
let targetUrl = args.count > 1 ? args[1] : "http://127.0.0.1:8765/?hud=1"
let projName = args.count > 2 ? args[2] : "GarageBand"

let app = NSApplication.shared
let delegate = BandGitHUDDelegate(urlString: targetUrl, projectName: projName)
app.delegate = delegate
app.run()
