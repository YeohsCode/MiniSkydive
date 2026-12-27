import AppKit

final class DeskPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    var cancel: (() -> Void)?
    override func cancelOperation(_ sender: Any?) { cancel?() }
}

final class Desktop: NSObject, NSWindowDelegate {
    let panel = DeskPanel(
        contentRect: NSRect(x: 0, y: 0, width: 1032, height: 706),
        styleMask: [.titled, .closable, .miniaturizable, .fullSizeContentView, .nonactivatingPanel],
        backing: .buffered, defer: false)
    let base = DeskBackground(frame: NSRect(x: 0, y: 0, width: 1032, height: 706))
    let surface = Surface(frame: NSRect(x: 209, y: 68, width: 800, height: 500))
    let prompt = NSTextField()
    let status = NSTextField(labelWithString: "")
    let engine = NSTextField(labelWithString: "")
    let stop = NSButton()
    let submit = NSButton()
    let export = NSButton()
    let paste = NSButton()
    let save = NSButton()
    let insert = NSButton()
    let undoEdit = NSButton()
    let zone = ReturnZone(frame: NSRect(x: 18, y: 318, width: 168, height: 42))
    let tileScroll = NSScrollView(frame: NSRect(x: 18, y: 100, width: 168, height: 203))
    let tileList = Layer()
    var tiles: [AppTile] = []
    var ready = false
    var running = false
    var active = ""
    var visible = false
    var sink: ([String: Any]) -> Void = { _ in }
    var didUpdate: (() -> Void)?

    func label(
        _ location: NSRect, _ text: String, size: CGFloat = 13, weight: NSFont.Weight = .regular,
        color: NSColor = dark, existing: NSTextField? = nil
    ) {
        let field = existing ?? NSTextField(wrappingLabelWithString: text)
        field.stringValue = text
        field.frame = location
        field.font = .systemFont(ofSize: size, weight: weight)
        field.textColor = color
        field.isSelectable = false
        field.lineBreakMode = .byWordWrapping
        base.addSubview(field)
    }

    func button(
        _ b: NSButton, _ title: String, _ symbol: String, _ action: Selector, _ rect: NSRect,
        accent: NSColor? = nil
    ) {
        b.title = title
        b.image = NSImage(systemSymbolName: symbol, accessibilityDescription: title)
        b.imagePosition = .imageLeading
        b.imageHugsTitle = true
        b.bezelStyle = .rounded
        b.controlSize = .large
        b.font = .systemFont(ofSize: 13, weight: .medium)
        b.bezelColor = accent
        b.target = self
        b.action = action
        b.frame = rect
        base.addSubview(b)
    }

    override init() {
        super.init()
        panel.delegate = self
        panel.titleVisibility = .hidden
        panel.titlebarAppearsTransparent = true
        panel.title = "MiniSkydive 独立桌面"
        panel.isFloatingPanel = false
        panel.becomesKeyOnlyIfNeeded = true
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.isRestorable = false
        panel.collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
        panel.backgroundColor = paper
        panel.appearance = NSAppearance(named: .aqua)
        panel.contentView = base
        panel.cancel = { [weak self] in self?.interrupt() }
        panel.center()
        label(NSRect(x: 209, y: 21, width: 152, height: 32), "独立桌面", size: 22, weight: .semibold)
        label(
            NSRect(x: 323, y: 29, width: 444, height: 24), "本地工作区", size: 13, weight: .medium,
            color: teal, existing: engine)
        button(NSButton(), "隐藏", "eye.slash", #selector(hide), NSRect(x: 799, y: 16, width: 104, height: 40))
        button(
            stop, "打断", "stop.fill", #selector(interrupt), NSRect(x: 909, y: 16, width: 108, height: 40),
            accent: .systemRed)
        label(NSRect(x: 26, y: 70, width: 146, height: 21), "工作区应用", weight: .semibold, color: muted)
        tileScroll.drawsBackground = false
        tileScroll.hasVerticalScroller = true
        tileScroll.scrollerStyle = .overlay
        tileScroll.autohidesScrollers = true
        tileScroll.documentView = tileList
        base.addSubview(tileScroll)
        refreshApps([])
        zone.remove = { [weak self] bundle in self?.sink(["op": "remove", "bundle": bundle]) }
        zone.registerForDraggedTypes([appType])
        base.addSubview(zone)
        label(
            NSRect(x: 26, y: 378, width: 155, height: 78),
            nativeDesk ? "拖入已打开的应用，将它的当前窗口移到扩展屏。移出后恢复原位置。" : "从访达拖入应用或文本文件。来宾需装有同款应用，本机窗口保持不变。", size: 12,
            color: muted)
        label(NSRect(x: 26, y: 464, width: 155, height: 20), "当前文稿", weight: .semibold, color: muted)
        button(
            save, "保存", "square.and.arrow.down", #selector(saveGuest),
            NSRect(x: 14, y: 487, width: 87, height: 38))
        button(
            paste, "粘贴", "doc.on.clipboard", #selector(pasteGuest),
            NSRect(x: 99, y: 487, width: 91, height: 38))
        paste.toolTip = "使用独立桌面的剪贴板"
        button(
            insert, "输入", "keyboard", #selector(typeGuest),
            NSRect(x: 14, y: 527, width: 87, height: 38))
        button(
            undoEdit, "撤销", "arrow.uturn.backward", #selector(undoGuest),
            NSRect(x: 99, y: 527, width: 91, height: 38))
        undoEdit.toolTip = "在独立桌面执行一次撤销。可用保存按钮保留还原后的内容。"
        let commands = NSMenu()
        commands.autoenablesItems = false
        for (title, command) in [
            ("全选", "cmd+a"), ("复制到独立剪贴板", "cmd+c"), ("粘贴", "cmd+v"),
            ("撤销", "cmd+z"), ("保存", "cmd+s"),
        ] {
            let item = commands.addItem(
                withTitle: title, action: #selector(editorMenu(_:)), keyEquivalent: "")
            item.representedObject = command
            item.target = self
        }
        surface.menu = commands
        button(
            export, nativeDesk ? "复制选中文字" : "导出已保存副本", "square.and.arrow.up", #selector(exportGuest),
            NSRect(x: 14, y: 566, width: 176, height: 40))
        label(
            NSRect(x: 26, y: 622, width: 152, height: 68),
            nativeDesk ? "操作本机真实窗口。\n隐藏后继续工作，移出前请检查修改。" : "临时桌面\n隐藏后继续工作，退出前请导出文稿。", size: 12, color: muted)
        surface.receiveURL = { [weak self] in self?.drop($0) ?? false }
        surface.registerForDraggedTypes([.fileURL])
        surface.manual = { [weak self] line, frame in
            guard let self else { return }
            if running {
                interrupt()
            } else {
                sink(["op": "manual", "frame": frame, "command": line, "bundle": active])
            }
        }
        surface.toolTip = "任务运行时点画面可打断。空闲时可点击、滚动，右键可复制到独立剪贴板。"
        base.addSubview(surface)
        label(
            NSRect(x: 212, y: 584, width: 790, height: 23), "正在准备工作区…", size: 13, color: muted,
            existing: status)
        prompt.frame = NSRect(x: 209, y: 620, width: 677, height: 42)
        prompt.font = .systemFont(ofSize: 16)
        prompt.placeholderString = "告诉 MiniSkydive 在当前应用里做什么"
        prompt.bezelStyle = .roundedBezel
        prompt.controlSize = .large
        prompt.target = self
        prompt.action = #selector(submitGoal)
        base.addSubview(prompt)
        button(
            submit, "开始", "arrow.up", #selector(submitGoal), NSRect(x: 893, y: 617, width: 124, height: 45),
            accent: teal)
        panel.initialFirstResponder = prompt
        applyControls()
    }

    func refreshApps(_ joined: [String]) {
        let defaults = appNames.map { $0.0 }
        let ids = defaults + joined.filter { !defaults.contains($0) }
        if tiles.map({ $0.identifierString }) != ids {
            for tile in tiles { tile.removeFromSuperview() }
            tiles.removeAll()
            tileList.frame = NSRect(x: 0, y: 0, width: 168, height: max(203, ids.count * 52 - 6))
            for (i, id) in ids.enumerated() {
                let tile = AppTile(frame: NSRect(x: 0, y: i * 52, width: 168, height: 46))
                let preset = appNames.first { $0.0 == id }
                let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: id)
                let title = preset?.1 ?? url.map { FileManager.default.displayName(atPath: $0.path) } ?? id
                tile.identifierString = id
                tile.title = title.hasSuffix(".app") ? String(title.dropLast(4)) : title
                tile.icon =
                    url.map { NSWorkspace.shared.icon(forFile: $0.path) }
                    ?? NSImage(systemSymbolName: preset?.2 ?? "app", accessibilityDescription: title)
                tile.clicked = { [weak self] in self?.add(id) }
                tile.remove = { [weak self] in self?.zone.remove?(id) }
                tile.toolTip = nativeDesk ? "把后台窗口移入扩展屏，右键移出并恢复位置" : "\(tile.title) · 打开独立实例。右键或拖到移出区可移出。"
                tiles.append(tile)
                tileList.addSubview(tile)
            }
        }
        for tile in tiles {
            let nowActive = tile.identifierString == active
            if nowActive && !tile.selected { tile.scrollToVisible(tile.bounds) }
            tile.selected = nowActive
            tile.joined = joined.contains(tile.identifierString)
        }
    }

    func applyControls() {
        stop.isEnabled = running
        prompt.isEnabled = ready && !active.isEmpty
        submit.isEnabled = prompt.isEnabled
        submit.title = running ? "改指令" : "开始"
        let editing = ready && !running && !active.isEmpty
        save.isEnabled =
            editing && (nativeDesk ? active == "com.microsoft.Powerpoint" : active == appNames.first?.0)
        paste.isEnabled = nativeDesk ? editing : save.isEnabled
        insert.isEnabled = nativeDesk ? editing : save.isEnabled
        undoEdit.isEnabled = nativeDesk ? editing : save.isEnabled
        for item in surface.menu?.items ?? [] {
            let key = item.representedObject as? String
            let copy = (key == "cmd+c" && !active.isEmpty) || (key == "cmd+a" && active == "com.apple.Safari")
            item.isEnabled =
                nativeDesk
                ? (editing && (key != "cmd+s" || save.isEnabled))
                : save.isEnabled || (copy && ready && !running)
        }
        if nativeDesk { export.isEnabled = editing } else if !ready { export.isEnabled = false }
        didUpdate?()
    }
    func show() {
        visible = true
        if panel.isMiniaturized { panel.deminiaturize(nil) }
        panel.orderFrontRegardless()
        sink(["op": "visible", "show": true])
    }
    @objc func hide() {
        visible = false
        surface.image = nil
        surface.point = nil
        panel.orderOut(nil)
        sink(["op": "visible", "show": false])
    }
    func windowShouldClose(_ sender: NSWindow) -> Bool {
        hide()
        return false
    }
    func windowWillMiniaturize(_ notification: Notification) { hide() }
    @objc func interrupt() {
        if running {
            status.stringValue = "正在打断…"
            sink(["op": "interrupt"])
        }
    }
    @objc func submitGoal() {
        let text = prompt.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard ready, !active.isEmpty, !text.isEmpty else { return }
        if text.utf8.count > 2048 {
            status.stringValue = "请缩短指令"
            return
        }
        sink(["op": "submit", "text": text, "bundle": active])
        prompt.stringValue = ""
    }
    @objc func exportGuest() {
        if nativeDesk { surface.manual?("press cmd+c", surface.frameID) } else { sink(["op": "export"]) }
    }
    @objc func saveGuest() { surface.manual?("press cmd+s", surface.frameID) }
    @objc func pasteGuest() { surface.manual?("press cmd+v", surface.frameID) }
    @objc func undoGuest() { surface.manual?("press cmd+z", surface.frameID) }
    @objc func editorMenu(_ sender: NSMenuItem) {
        guard sender.isEnabled, ready, !running, visible, let chord = sender.representedObject as? String
        else { return }
        surface.manual?("press " + chord, surface.frameID)
    }
    func submitText(_ text: String) {
        guard insert.isEnabled && visible && !text.isEmpty else { return }
        guard text.unicodeScalars.count <= 1024, !text.contains("\0"),
            let bytes = try? JSONSerialization.data(withJSONObject: text, options: [.fragmentsAllowed]),
            let json = String(data: bytes, encoding: .utf8)
        else {
            status.stringValue = "每次可输入 1 至 1024 个字符"
            return
        }
        surface.manual?("type " + json, surface.frameID)
    }
    @objc func typeGuest() {
        guard insert.isEnabled && visible else { return }
        let dialog = NSAlert()
        dialog.messageText = "输入到独立桌面"
        dialog.informativeText = nativeDesk ? "写入工作区中已聚焦的文本选区，不使用系统剪贴板。" : "文字会通过来宾剪贴板插入文稿的光标位置，或替换选中的文字。"
        dialog.addButton(withTitle: "输入")
        dialog.addButton(withTitle: "取消")
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 345, height: 30))
        field.placeholderString = "要输入的文字"
        dialog.accessoryView = field
        dialog.window.initialFirstResponder = field
        dialog.beginSheetModal(for: panel) { [weak self] response in
            if response == .alertFirstButtonReturn { self?.submitText(field.stringValue) }
        }
    }
    func add(_ bundle: String) {
        guard ready else { return }
        sink(["op": "add", "bundle": bundle])
    }
    func drop(_ url: URL) -> Bool {
        guard ready, url.isFileURL else { return false }
        let ext = url.pathExtension.lowercased()
        if ext == "app", let bundle = Bundle(url: url)?.bundleIdentifier,
            bundle.utf8.count <= 255,
            bundle.range(
                of: #"^[A-Za-z0-9][A-Za-z0-9-]*(\.[A-Za-z0-9][A-Za-z0-9-]*)+$"#,
                options: .regularExpression) != nil
        {
            add(bundle)
            return true
        }
        if nativeDesk {
            status.stringValue = "请拖入正在运行的应用图标。文稿请在本机应用里打开。"
            return false
        }
        if ["txt", "md"].contains(ext),
            let info = try? url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey, .fileSizeKey]
            ),
            info.isRegularFile == true, info.isSymbolicLink == false, (info.fileSize ?? Int.max) <= 32768,
            let bytes = try? Data(contentsOf: url), bytes.count <= 32768, !bytes.contains(0),
            String(data: bytes, encoding: .utf8) != nil
        {
            sink(["op": "add", "bundle": "com.apple.TextEdit", "data": bytes.base64EncodedString()])
            return true
        }
        status.stringValue = "请拖入独立桌面已安装的应用或 32 KB 内的 UTF-8 文本文件（.txt 或 .md）"
        return false
    }
    func saveCopy(_ data: Data) {
        guard visible else { return }
        let dialog = NSSavePanel()
        dialog.nameFieldStringValue = "独立桌面副本.txt"
        dialog.beginSheetModal(for: panel) { [weak self] result in
            guard result == .OK, let location = dialog.url else { return }
            do {
                try data.write(to: location, options: .withoutOverwriting)
                self?.status.stringValue = "已导出 \(location.lastPathComponent)"
            } catch {
                self?.status.stringValue = "无法写入，请另选一个新文件名"
            }
        }
    }
    func receive(_ event: [String: Any]) {
        switch event["kind"] as? String {
        case "paused":
            surface.image = nil
            surface.point = nil
            surface.frameID = -1
            status.stringValue = "画面已停更，暂停输入"
        case "preview":
            guard visible, let encoded = event["image"] as? String, let data = Data(base64Encoded: encoded),
                let image = NSImage(data: data), let id = event["frame"] as? Int
            else { return }
            surface.frameID = id
            surface.image = image
            if status.stringValue == "画面已停更，暂停输入" { status.stringValue = "已恢复实时画面" }
        case "action":
            if let x = event["x"] as? Int, let y = event["y"] as? Int {
                surface.point = NSPoint(
                    x: CGFloat(x) * surface.bounds.width / 1280, y: CGFloat(y) * surface.bounds.height / 800)
            }
            let names = [
                "press": "按键", "type": "输入文字", "edit_text": "编辑文稿", "click": "点击", "double_click": "双击",
                "scroll": "滚动", "open_url": "打开网页",
            ]
            status.stringValue = "独立桌面 · " + (names[event["verb"] as? String ?? ""] ?? "正在操作")
        case "state", "error":
            ready = event["ready"] as? Bool ?? false
            running = event["running"] as? Bool ?? false
            if active != (event["active"] as? String ?? "") {
                surface.point = nil
                if nativeDesk && (event["active"] as? String ?? "").isEmpty { surface.image = nil }
            }
            active = event["active"] as? String ?? ""
            let apps = event["apps"] as? [String] ?? []
            refreshApps(apps)
            if event["kind"] as? String == "error" { surface.image = nil }
            if nativeDesk {
                engine.stringValue = "本机扩展屏   ·   本地 35B   ·   窗口定向操作"
            } else if event["cloud"] as? Bool == true {
                engine.stringValue = "云端 5.5   ·   任务期间向 ModelBest 发送来宾画面与指令"
            } else if event["warm"] as? Bool == true {
                engine.stringValue = "本地 35B   ·   权重保留 30 秒   ·   鼠标和剪贴板独立"
            } else {
                engine.stringValue = "本地 35B   ·   鼠标和剪贴板独立"
            }
            export.isEnabled = ready && !running && event["hasFile"] as? Bool == true
            status.stringValue = event["detail"] as? String ?? ""
            applyControls()
        case "export":
            if let text = event["data"] as? String, let data = Data(base64Encoded: text), data.count <= 32768
            {
                saveCopy(data)
            }
        default: break
        }
    }
}
