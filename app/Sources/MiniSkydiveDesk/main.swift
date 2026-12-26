import AppKit

final class Delegate: NSObject, NSApplicationDelegate {
    let desk = Desktop()
    let service = Service()
    let arguments = Array(CommandLine.arguments.dropFirst())
    var verifying: Bool { arguments == ["--verify-live"] }
    var phase = 0
    var status: NSStatusItem!
    var menu = NSMenu()
    let interrupt = NSMenuItem(title: "打断当前任务", action: #selector(stop), keyEquivalent: "")
    var shuttingDown = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        desk.sink = { [weak self] in self?.service.send($0) }
        if !verifying { installMenu() }
        do {
            try service.launch(verifying ? [] : arguments.filter { $0 != "--hidden" }) { [weak self] event in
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
        } else if !arguments.contains("--hidden") {
            desk.show()
        }
    }

    func receive(_ event: [String: Any]?) {
        guard let event else {
            if verifying {
                print(
                    phase == 3
                        ? "Verified live preview, app selection, removal and teardown"
                        : "Workspace verification failed")
                exit(phase == 3 ? 0 : 1)
            } else if shuttingDown {
                NSApp.reply(toApplicationShouldTerminate: true)
            } else if !service.failed {
                desk.receive(["kind": "error", "detail": "工作区已断开，请退出后重试。"])
            }
            return
        }
        desk.receive(event)
        if event["kind"] as? String == "error" { service.failed = true }
        guard verifying else { return }
        switch phase {
        case 0 where desk.ready && desk.surface.image != nil:
            phase = 1
            guard let editor = NSWorkspace.shared.urlForApplication(withBundleIdentifier: appNames[0].0),
                desk.drop(editor)
            else {
                service.send(["op": "quit"])
                return
            }
        case 1 where desk.active == appNames[0].0:
            phase = 2
            desk.zone.remove?(appNames[0].0)
        case 2 where desk.ready && desk.active.isEmpty && !desk.tiles[0].joined:
            desk.hide()
            phase = 3
            service.send(["op": "quit"])
        default:
            if service.failed || desk.status.stringValue.hasPrefix("操作未完成") { service.send(["op": "quit"]) }
        }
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
        menu.addItem(withTitle: "结束临时桌面…", action: #selector(endSession), keyEquivalent: "").target = self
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
        warning.messageText = "结束临时桌面？"
        warning.informativeText = "离开后，来宾里的应用和未导出的文稿都会清除。仅想收起桌面可点“隐藏”。"
        warning.addButton(withTitle: "继续使用")
        warning.addButton(withTitle: "结束并清除")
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
if CommandLine.arguments.count == 3 && CommandLine.arguments[1] == "--verify-ui" {
    try verifyUI(URL(fileURLWithPath: CommandLine.arguments[2]))
} else {
    let delegate = Delegate()
    application.delegate = delegate
    withExtendedLifetime(delegate) { application.run() }
}
