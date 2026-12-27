import AppKit

let nativeDesk = !CommandLine.arguments.dropFirst().contains("--vm")
let appNames = [
    ("com.apple.TextEdit", "文本编辑", "doc.text"),
    ("com.apple.Safari", "Safari", "safari"),
    nativeDesk
        ? ("com.microsoft.Powerpoint", "PowerPoint", "rectangle.on.rectangle")
        : ("com.apple.calculator", "计算器", "plus.forwardslash.minus"),
]
let appType = NSPasteboard.PasteboardType("ai.miniskydive.desk.app")
let teal = NSColor(srgbRed: 0.02, green: 0.44, blue: 0.39, alpha: 1)
let paper = NSColor(srgbRed: 0.96, green: 0.97, blue: 0.97, alpha: 1)
let dark = NSColor(srgbRed: 0.08, green: 0.16, blue: 0.19, alpha: 1)
let muted = NSColor(srgbRed: 0.33, green: 0.40, blue: 0.43, alpha: 1)

func paint(
    _ text: String, at origin: NSPoint, size: CGFloat, color: NSColor, weight: NSFont.Weight = .regular
) {
    text.draw(
        at: origin,
        withAttributes: [.font: NSFont.systemFont(ofSize: size, weight: weight), .foregroundColor: color])
}

func box(_ rect: NSRect, radius: CGFloat, color: NSColor) {
    color.setFill()
    NSBezierPath(roundedRect: rect, xRadius: radius, yRadius: radius).fill()
}

class Layer: NSView {
    override var isFlipped: Bool { true }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

final class DeskBackground: Layer {
    override func draw(_ dirtyRect: NSRect) {
        paper.setFill()
        bounds.fill()
        NSColor.white.withAlphaComponent(0.62).setFill()
        NSRect(x: 0, y: 0, width: 195, height: bounds.height).fill()
        NSColor.separatorColor.withAlphaComponent(0.22).setFill()
        NSRect(x: 194, y: 0, width: 1, height: bounds.height).fill()
    }
}

final class AppTile: Layer, NSDraggingSource {
    var identifierString = ""
    var title = ""
    var icon: NSImage?
    var joined = false { didSet { needsDisplay = true } }
    var selected = false { didSet { needsDisplay = true } }
    var clicked: (() -> Void)?
    var remove: (() -> Void)?
    private var start: NSEvent?

    override func draw(_ dirtyRect: NSRect) {
        box(bounds, radius: 9, color: selected ? teal.withAlphaComponent(0.11) : .clear)
        icon?.draw(
            in: NSRect(x: 8, y: 7, width: 32, height: 32), from: .zero, operation: .sourceOver,
            fraction: 1, respectFlipped: true, hints: nil)
        let style = NSMutableParagraphStyle()
        style.lineBreakMode = .byTruncatingTail
        title.draw(
            in: NSRect(x: 48, y: 13, width: bounds.width - 76, height: 20),
            withAttributes: [
                .font: NSFont.systemFont(ofSize: 14, weight: .medium),
                .foregroundColor: selected ? teal : dark, .paragraphStyle: style,
            ])
        if joined {
            box(
                NSRect(x: bounds.maxX - 21, y: 20, width: 7, height: 7),
                radius: 4, color: selected ? teal : muted.withAlphaComponent(0.45))
        } else {
            paint("+", at: NSPoint(x: bounds.maxX - 25, y: 11), size: 18, color: muted)
        }
    }

    override func mouseDown(with event: NSEvent) { start = event }
    override func menu(for event: NSEvent) -> NSMenu? {
        guard joined else { return nil }
        let menu = NSMenu()
        menu.addItem(withTitle: "从独立桌面移出", action: #selector(removeApp), keyEquivalent: "").target = self
        return menu
    }
    @objc func removeApp() {
        if joined { remove?() }
    }
    override func mouseUp(with event: NSEvent) {
        if start != nil && bounds.contains(convert(event.locationInWindow, from: nil)) { clicked?() }
        start = nil
    }
    override func mouseDragged(with event: NSEvent) {
        guard joined, let down = start, let icon,
            hypot(
                down.locationInWindow.x - event.locationInWindow.x,
                down.locationInWindow.y - event.locationInWindow.y) > 4
        else { return }
        start = nil
        let item = NSPasteboardItem()
        item.setString(identifierString, forType: appType)
        let dragged = NSDraggingItem(pasteboardWriter: item)
        let point = convert(event.locationInWindow, from: nil)
        dragged.setDraggingFrame(
            NSRect(x: point.x - 20, y: point.y - 20, width: 40, height: 40), contents: icon)
        beginDraggingSession(with: [dragged], event: event, source: self)
    }
    func draggingSession(_ session: NSDraggingSession, sourceOperationMaskFor context: NSDraggingContext)
        -> NSDragOperation
    {
        context == .withinApplication ? .move : []
    }
}

final class ReturnZone: Layer {
    var remove: ((String) -> Void)?
    var hovered = false { didSet { needsDisplay = true } }
    override func draw(_ dirtyRect: NSRect) {
        let stroke = NSBezierPath(roundedRect: bounds.insetBy(dx: 1, dy: 1), xRadius: 10, yRadius: 10)
        if hovered {
            teal.withAlphaComponent(0.1).setFill()
            stroke.fill()
        }
        (hovered ? teal : muted.withAlphaComponent(0.5)).setStroke()
        stroke.setLineDash([4, 4], count: 2, phase: 0)
        stroke.stroke()
        paint("拖到这里移出应用", at: NSPoint(x: 31, y: 12), size: 12, color: hovered ? teal : muted)
    }
    override func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation {
        hovered = sender.draggingSource is AppTile
        return hovered ? .move : []
    }
    override func draggingExited(_ sender: NSDraggingInfo?) { hovered = false }
    override func performDragOperation(_ sender: NSDraggingInfo) -> Bool {
        defer { hovered = false }
        return accept(sender.draggingPasteboard, from: sender.draggingSource)
    }
    func accept(_ pasteboard: NSPasteboard, from source: Any?) -> Bool {
        guard let tile = source as? AppTile, tile.joined, tile.window === window,
            pasteboard.string(forType: appType) == tile.identifierString
        else { return false }
        remove?(tile.identifierString)
        return true
    }
}

final class Surface: Layer {
    var image: NSImage? { didSet { needsDisplay = true } }
    var frameID = -1
    var hovered = false { didSet { needsDisplay = true } }
    var point: NSPoint? { didSet { needsDisplay = true } }
    var receiveURL: ((URL) -> Bool)?
    var manual: ((String, Int) -> Void)?
    private var lastWheel: TimeInterval = 0
    override func draw(_ dirtyRect: NSRect) {
        NSGraphicsContext.saveGraphicsState()
        NSBezierPath(roundedRect: bounds, xRadius: 14, yRadius: 14).addClip()
        if let image {
            image.draw(
                in: bounds, from: .zero, operation: .sourceOver, fraction: 1,
                respectFlipped: true, hints: [.interpolation: NSImageInterpolation.high.rawValue])
            if let p = point {
                let dot = NSRect(x: p.x - 9, y: p.y - 9, width: 18, height: 18)
                box(dot.insetBy(dx: -7, dy: -7), radius: 16, color: teal.withAlphaComponent(0.25))
                box(dot, radius: 9, color: .white)
                box(dot.insetBy(dx: 2, dy: 2), radius: 7, color: teal)
            }
        } else {
            NSGradient(starting: dark, ending: teal.blended(withFraction: 0.52, of: dark)!)?.draw(
                in: bounds, angle: 26)
            for i in 0..<5 {
                let inset = CGFloat(i) * 31
                let rect = bounds.insetBy(dx: 100 + inset, dy: 55 + inset * 0.64)
                NSColor.white.withAlphaComponent(0.048).setStroke()
                NSBezierPath(roundedRect: rect, xRadius: 24, yRadius: 24).stroke()
            }
            paint(
                "独立工作区", at: NSPoint(x: bounds.midX - 62, y: bounds.midY - 37), size: 24, color: .white,
                weight: .medium)
            paint(
                "准备好后，实时画面会出现在这里", at: NSPoint(x: bounds.midX - 91, y: bounds.midY + 9),
                size: 13, color: .white.withAlphaComponent(0.76))
        }
        if hovered {
            box(bounds, radius: 14, color: dark.withAlphaComponent(0.84))
            paint(
                "松开以加入独立桌面", at: NSPoint(x: bounds.midX - 96, y: bounds.midY - 15),
                size: 21, color: .white, weight: .medium)
        }
        NSGraphicsContext.restoreGraphicsState()
    }
    override func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation {
        hovered = sender.draggingPasteboard.availableType(from: [.fileURL]) != nil
        return hovered ? .copy : []
    }
    override func draggingExited(_ sender: NSDraggingInfo?) { hovered = false }
    override func performDragOperation(_ sender: NSDraggingInfo) -> Bool {
        defer { hovered = false }
        return accept(sender.draggingPasteboard)
    }
    func accept(_ pasteboard: NSPasteboard) -> Bool {
        guard
            let urls = pasteboard.readObjects(
                forClasses: [NSURL.self], options: [.urlReadingFileURLsOnly: true]) as? [URL],
            urls.count == 1, let url = urls.first
        else { return false }
        return receiveURL?(url) ?? false
    }
    private func coords(_ event: NSEvent) -> String? {
        let p = convert(event.locationInWindow, from: nil)
        guard image != nil, bounds.contains(p) else { return nil }
        return "\(Int(p.x * 1000 / bounds.width)) \(Int(p.y * 1000 / bounds.height))"
    }
    override func mouseDown(with event: NSEvent) {
        if let xy = coords(event) { manual?("click " + xy, frameID) }
    }
    override func scrollWheel(with event: NSEvent) {
        guard abs(event.scrollingDeltaY) > 0.1, event.timestamp - lastWheel > 0.35,
            let xy = coords(event)
        else { return }
        lastWheel = event.timestamp
        manual?("scroll \(xy) 0 \(event.scrollingDeltaY < 0 ? 260 : -260)", frameID)
    }
}
