import AppKit

/// Exercises the same controls as the panel, entirely offscreen, on a fresh Mac.
final class LiveCheck {
    enum Stage {
        case boot, app, typing, selectAll, copy, move, paste, save, export
        case calculator, number, copied, editor, append, saved, exported, remove, finished
    }
    private(set) var stage = Stage.boot
    var complete: Bool { stage == .finished }
    private let text = "工作区-" + UUID().uuidString.prefix(8) + "|"

    func advance(_ event: [String: Any], _ desk: Desktop) {
        let kind = event["kind"] as? String
        let app = appNames[0].0
        let received = kind == "state" && event["detail"] as? String == "已送到独立桌面"
        func quit() { desk.sink(["op": "quit"]) }
        func key(_ key: String) { desk.surface.manual?("press " + key, desk.surface.frameID) }
        func menu(_ key: String) {
            guard
                let item = desk.surface.menu?.items.first(where: { $0.representedObject as? String == key }),
                item.isEnabled
            else {
                quit()
                return
            }
            desk.editorMenu(item)
        }
        if kind == "error" || desk.panel.isVisible || desk.panel.isKeyWindow {
            quit()
            return
        }
        switch stage {
        case .boot where desk.ready && desk.surface.image != nil:
            stage = .app
            guard let editor = NSWorkspace.shared.urlForApplication(withBundleIdentifier: app),
                desk.surface.receiveURL?(editor) == true
            else {
                quit()
                return
            }
        case .app where desk.active == app && kind == "state":
            stage = .typing
            desk.submitText(String(text))
        case .typing where received:
            stage = .selectAll
            menu("cmd+a")
        case .selectAll where received:
            stage = .copy
            menu("cmd+c")
        case .copy where received:
            stage = .move
            key("cmd+right")
        case .move where received:
            stage = .paste
            desk.pasteGuest()
        case .paste where received:
            stage = .save
            desk.saveGuest()
        case .save where received:
            stage = .export
            desk.exportGuest()
        case .export where kind == "export":
            guard let data = event["data"] as? String, Data(base64Encoded: data) == Data((text + text).utf8)
            else {
                quit()
                return
            }
            stage = .calculator
            desk.add("com.apple.calculator")
        case .calculator where desk.active == "com.apple.calculator" && kind == "state":
            stage = .number
            key("7")
        case .number where received:
            stage = .copied
            menu("cmd+c")
        case .copied where received:
            stage = .editor
            desk.add(app)
        case .editor where desk.active == app && kind == "state":
            stage = .append
            desk.pasteGuest()
        case .append where received:
            stage = .saved
            desk.saveGuest()
        case .saved where received:
            stage = .exported
            desk.exportGuest()
        case .exported where kind == "export":
            guard let data = event["data"] as? String,
                Data(base64Encoded: data) == Data((text + text + "7").utf8)
            else {
                quit()
                return
            }
            stage = .remove
            desk.zone.remove?(app)
        case .remove where desk.ready && desk.active.isEmpty && !desk.tiles[0].joined:
            desk.hide()
            stage = .finished
            quit()
        default:
            let detail = desk.status.stringValue
            if detail.hasPrefix("操作未完成") || detail.hasPrefix("画面已变化") {
                print("Verification stopped at \(stage) · \(detail)")
                quit()
            }
        }
    }
}
