import AppKit

final class Delegate: NSObject, NSApplicationDelegate {
    let desk = Desktop()
    let service = Service()
    let arguments = Array(CommandLine.arguments.dropFirst())
    var verifying: Bool { arguments == ["--vm", "--verify-live"] }
    let liveCheck = LiveCheck()
    var status: NSStatusItem!
    var menu = NSMenu()
    let interrupt = NSMenuItem(title: "打断当前任务", action: #selector(stop), keyEquivalent: "")
    var shuttingDown = false
    var focusWatcher: NSObjectProtocol?

    func applicationDidFinishLaunching(_ notification: Notification) {
        desk.sink = { [weak self] in self?.service.send($0) }
        if !verifying { installMenu() }
        if nativeDesk {
            focusWatcher = NSWorkspace.shared.notificationCenter.addObserver(
                forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main
            ) { [weak self] event in
                guard let self, self.desk.running,
                    let app = event.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
                    app.bundleIdentifier == self.desk.active
                else { return }
                self.desk.interrupt()
            }
        }
        do {
            try service.launch(verifying ? ["--vm"] : arguments.filter { $0 != "--hidden" }) {
                [weak self] event in
                self?.receive(event)
            }
        } catch {
            receive(["kind": "error", "detail": "启动失败，请从项目 app/build 中运行。"])
            receive(nil)
            return
        }
        if verifying {
            // Exercise the real pipe and live guest without raising any host window.
            desk.visible = true
            service.send(["op": "visible", "show": true])
            DispatchQueue.main.asyncAfter(deadline: .now() + 120) { [weak self] in
                self?.service.send(["op": "quit"])
            }
        } else if !arguments.contains("--hidden") {
            desk.show()
        }
    }

    func receive(_ event: [String: Any]?) {
        guard let event else {
            if verifying {
                print(
                    liveCheck.complete
                        ? "Verified live preview, guest clipboard, saved text, dropped apps, navigation, removal and teardown"
                        : "Workspace verification failed at \(liveCheck.stage)")
                exit(liveCheck.complete ? 0 : 1)
            } else if shuttingDown {
                NSApp.reply(toApplicationShouldTerminate: true)
            } else if !service.failed {
                desk.receive(["kind": "error", "detail": "工作区已断开，请退出后重试。"])
            }
            return
        }
        // Verification consumes its generated copy in memory, without a host file panel.
        if !verifying || event["kind"] as? String != "export" { desk.receive(event) }
        if event["kind"] as? String == "error" { service.failed = true }
        if verifying { liveCheck.advance(event, desk) }
    }

    func installMenu() {
        status = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        guard let button = status.button else {
            NSApp.terminate(nil)
            return
        }
        button.image = NSImage(
            systemSymbolName: "rectangle.on.rectangle", accessibilityDescription: "MiniSkydive 独立桌面")
        button.toolTip = "单击显示或隐藏独立桌面，右键打断或退出"
        button.target = self
        button.action = #selector(clicked)
        button.sendAction(on: [.leftMouseUp, .rightMouseUp])
        menu.autoenablesItems = false
        menu.addItem(withTitle: "显示或隐藏独立桌面", action: #selector(toggle), keyEquivalent: "").target = self
        interrupt.target = self
        menu.addItem(interrupt)
        menu.addItem(.separator())
        menu.addItem(
            withTitle: nativeDesk ? "结束本机工作区…" : "结束临时桌面…", action: #selector(endSession), keyEquivalent: ""
        ).target = self
        desk.didUpdate = { [weak self] in
            guard let self else { return }
            interrupt.isEnabled = desk.running
            status.button?.title = desk.running ? " ·" : ""
        }
        desk.applyControls()
    }

    @objc func clicked() {
        let e = NSApp.currentEvent
        if e?.type == .rightMouseUp || e?.modifierFlags.contains(.control) == true {
            status.menu = menu
            status.button?.performClick(nil)
            status.menu = nil
        } else {
            toggle()
        }
    }
    @objc func toggle() {
        if desk.visible { desk.hide() } else { desk.show() }
    }
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !verifying && !shuttingDown && !desk.visible { desk.show() }
        return true
    }
    @objc func stop() { desk.interrupt() }
    @objc func endSession() { NSApp.terminate(nil) }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if !service.process.isRunning { return .terminateNow }
        if shuttingDown { return .terminateLater }
        let warning = NSAlert()
        warning.messageText = nativeDesk ? "还原窗口并退出？" : "结束临时桌面？"
        warning.informativeText = nativeDesk ? "将窗口移回原来的位置，保留应用与文稿。" : "离开后，来宾里的应用和未导出的文稿都会清除。仅想收起桌面可点“隐藏”。"
        warning.addButton(withTitle: "继续使用")
        warning.addButton(withTitle: nativeDesk ? "还原并退出" : "结束并清除")
        guard warning.runModal() == .alertSecondButtonReturn else { return .terminateCancel }
        shuttingDown = true
        desk.hide()
        service.send(["op": "quit"])
        return .terminateLater
    }
}

// Render only the empty local shell for development. No guest connection or user window data.
func verifyUI(_ url: URL) throws {
    let desktop = Desktop()
    var events = [[String: Any]]()
    desktop.sink = { events.append($0) }
    desktop.receive([
        "kind": "state", "ready": true, "running": true, "hasFile": true,
        "active": "com.apple.TextEdit", "apps": ["com.apple.TextEdit"],
        "detail": "正在读取独立桌面的视频",
    ])
    precondition(desktop.stop.isEnabled && desktop.submit.isEnabled && !desktop.export.isEnabled)
    desktop.interrupt()
    precondition(events.last?["op"] as? String == "interrupt")
    let editor = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.apple.TextEdit")!
    precondition(desktop.drop(editor) && events.last?["bundle"] as? String == "com.apple.TextEdit")
    desktop.zone.remove?("com.apple.TextEdit")
    precondition(events.last?["op"] as? String == "remove")
    desktop.receive([
        "kind": "state", "ready": true, "running": false, "hasFile": true,
        "active": "com.apple.TextEdit", "apps": ["com.apple.TextEdit"], "detail": "等待指令",
    ])
    precondition(desktop.export.isEnabled && !desktop.stop.isEnabled)
    desktop.visible = true
    desktop.submitText("a\n\"b\"")
    precondition(events.last?["op"] as? String == "manual")
    precondition(events.last?["command"] as? String == "type \"a\\n\\\"b\\\"\"")
    desktop.undoGuest()
    precondition(events.last?["command"] as? String == "press cmd+z")
    desktop.hide()
    precondition(!desktop.visible && events.last?["show"] as? Bool == false)
    let view = desktop.base
    let rep = view.bitmapImageRepForCachingDisplay(in: view.bounds)!
    view.cacheDisplay(in: view.bounds, to: rep)
    try rep.representation(using: .png, properties: [:])!.write(to: url)
}

let application = NSApplication.shared
application.setActivationPolicy(.accessory)
if Array(CommandLine.arguments.dropFirst().dropLast())
    == (nativeDesk ? ["--verify-ui"] : ["--vm", "--verify-ui"])
{
    try verifyUI(URL(fileURLWithPath: CommandLine.arguments.last!))
} else {
    let delegate = Delegate()
    application.delegate = delegate
    withExtendedLifetime(delegate) { application.run() }
}
