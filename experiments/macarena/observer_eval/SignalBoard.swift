// Disposable guest fixture. No accessibility, network, or event-injection APIs.
import AppKit

struct Scene: Decodable {
    let token, phase: String
    let labels: [String]
    let x, y: Int
}

final class Choice: NSButton {
    var dark = false
    override func draw(_ dirtyRect: NSRect) {
        let shape = NSBezierPath(roundedRect: bounds.insetBy(dx: 2, dy: 2), xRadius: 14, yRadius: 14)
        let ink = NSColor(srgbRed: 0.09, green: 0.21, blue: 0.35, alpha: 1)
        (dark ? ink : NSColor.white).setFill()
        shape.fill()
        ink.withAlphaComponent(0.28).setStroke()
        shape.stroke()
        let attributes: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 38, weight: .semibold),
            .foregroundColor: dark ? NSColor.white : ink
        ]
        let sz = title.size(withAttributes: attributes)
        title.draw(at: NSPoint(x: bounds.midX - sz.width / 2, y: bounds.midY - sz.height / 2),
                   withAttributes: attributes)
    }
}

final class Board: NSObject {
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1032, height: 510),
                          styleMask: [.titled], backing: .buffered, defer: false)
    let dir = Bundle.main.bundleURL.deletingLastPathComponent()
    var token = ""
    var state: [String: Any] = [:]
    var footer = NSTextField(labelWithString: "")

    func publish() {
        let data = try! JSONSerialization.data(withJSONObject: state)
        try! data.write(to: dir.appendingPathComponent("result.json"), options: .atomic)
    }

    @objc func choose(_ sender: Choice) {
        guard state["clicked"] == nil else { return }
        state["clicked"] = sender.title
        footer.stringValue = "Recorded    " + sender.title
        publish()
    }

    func update() {
        guard let data = try? Data(contentsOf: dir.appendingPathComponent("scene.json")),
              let scene = try? JSONDecoder().decode(Scene.self, from: data),
              scene.token != token, scene.labels.count == 3 else { return }
        token = scene.token
        let view = NSView(frame: NSRect(x: 0, y: 0, width: 1032, height: 510))
        window.contentView = view
        window.isMovable = false
        window.setFrameOrigin(NSPoint(x: scene.x, y: scene.y))
        window.title = "Work queue"
        window.backgroundColor = NSColor(srgbRed: 0.94, green: 0.96, blue: 0.98, alpha: 1)
        let banner = NSTextField(labelWithString: scene.phase == "notice" ? "Sync in progress" : "Choose a queue")
        banner.frame = NSRect(x: 34, y: 314, width: 964, height: 118)
        banner.drawsBackground = true
        banner.backgroundColor = scene.phase == "notice" ? .systemOrange : window.backgroundColor
        banner.textColor = .black
        banner.font = .systemFont(ofSize: 43, weight: .medium)
        view.addSubview(banner)
        footer = NSTextField(labelWithString: "Ready")
        footer.frame = NSRect(x: 38, y: 30, width: 955, height: 70)
        footer.font = .systemFont(ofSize: 39, weight: .medium)
        footer.textColor = .black
        view.addSubview(footer)
        let cover = scene.phase == "cover"
        var points = [[Int]]()
        let labels = cover ? ["Dismiss"] : scene.labels
        for (i, label) in labels.enumerated() {
            let button = Choice(frame: NSRect(x: 34 + i * 326, y: 126, width: cover ? 965 : 312, height: 160))
            button.title = label
            button.dark = cover || scene.phase == "theme"
            button.isBordered = false
            button.target = self
            button.action = #selector(choose(_:))
            view.addSubview(button)
            let rect = window.convertToScreen(button.convert(button.bounds, to: nil))
            points.append([Int(rect.midX), Int(NSScreen.screens[0].frame.maxY - rect.midY)])
        }
        window.makeKeyAndOrderFront(nil)
        window.displayIfNeeded()
        state = ["token": scene.token, "points": points, "pid": ProcessInfo.processInfo.processIdentifier,
                 "labels": labels, "width": Int(NSScreen.screens[0].frame.width),
                 "height": Int(NSScreen.screens[0].frame.height)]
        publish()
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let board = Board()
board.update()
app.activate(ignoringOtherApps: true)
Timer.scheduledTimer(withTimeInterval: 0.05, repeats: true) { _ in board.update() }
app.run()
