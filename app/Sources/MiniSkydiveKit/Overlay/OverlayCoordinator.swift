import AppKit
import ApplicationServices
import Combine
import Foundation
import QuartzCore

/// Full-screen borderless overlay panel that refuses AppKit's menu-bar frame clamping.
private final class UnconstrainedOverlayPanel: NSPanel {
    override func constrainFrameRect(_ frameRect: NSRect, to screen: NSScreen?) -> NSRect { frameRect }
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

/// Observable state for on-screen Metal ink, draw toolbar, and bottom captions.
public final class OverlayModel: ObservableObject {
    @Published public var drawModeActive: Bool = false
    @Published public var inkTool: InkToolKind = .pen
    @Published public var inkColor: String = "coral"
    @Published public var routeRepliesToCaptions: Bool = false
    @Published public var hasActiveInk: Bool = false

    public init() {}
}

/// Clean-room full-screen borderless overlay coordinator hosting:
/// - `MetalInkCanvas` (60 FPS Metal GPU pen/marker renderer)
/// - `SkydiveScreenLabelLayer` (screen-space callout labels)
/// - `SkydiveSubtitlePlatter` (Liquid-Glass / HUD bottom captions)
/// - `SkydiveInkToolbar` & `DoodleInput` (interactive draw mode)
public final class OverlayController {
    public let model: OverlayModel
    public weak var floatingBarWindow: NSWindow?
    public var onClearRequested: (() -> Void)?

    private var canvasPanel: NSPanel?
    private var rootView: NSView?
    private var inkCanvas: MetalInkCanvas?
    private var labelLayer: SkydiveScreenLabelLayer?
    private var doodleView: DoodleInput?
    private var subtitlePlatter: SkydiveSubtitlePlatter?
    private var toolbar: SkydiveInkToolbar?
    private var expiryTimer: Timer?
    private var screenObserver: NSObjectProtocol?
    private var screen: NSScreen?
    private var virtualCursorLayer: CALayer?
    private var virtualCursorHideWork: DispatchWorkItem?
    private var lastVirtualCursorPoint: CGPoint?
    private var focusHighlightLayer: CAShapeLayer?
    private var focusHighlightHideWork: DispatchWorkItem?
    public var virtualCursorEnabled: Bool = true
    /// 文本输入时是否通过系统无障碍接口高亮当前焦点输入框（零大模型 token 消耗）
    public var focusHighlightEnabled: Bool = true

    public init(model: OverlayModel = OverlayModel()) {
        self.model = model
    }

    deinit {
        expiryTimer?.invalidate()
        if let obs = screenObserver {
            NotificationCenter.default.removeObserver(obs)
        }
    }

    /// True when Esc should clear on-screen ink / exit draw mode.
    public var handlesEscape: Bool {
        model.drawModeActive || hasVisibleOverlay
    }

    public var hasVisibleOverlay: Bool {
        (inkCanvas?.hasInk ?? false) || (labelLayer?.hasLabels ?? false) || (subtitlePlatter?.hasCaption ?? false)
    }

    public func install(on targetScreen: NSScreen? = NSScreen.main) {
        guard canvasPanel == nil, let scr = targetScreen ?? NSScreen.screens.first else { return }
        self.screen = scr

        let frame = scr.frame
        let panel = UnconstrainedOverlayPanel(
            contentRect: frame,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.level = .screenSaver
        panel.sharingType = .readOnly
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.ignoresMouseEvents = true
        panel.isReleasedWhenClosed = false
        panel.hidesOnDeactivate = false
        panel.animationBehavior = .none
        panel.collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]
        panel.setFrame(frame, display: false)

        let root = NSView(frame: NSRect(origin: .zero, size: frame.size))
        root.wantsLayer = true
        panel.contentView = root
        self.rootView = root

        do {
            let canvas = try MetalInkCanvas(size: frame.size, scale: scr.backingScaleFactor)
            canvas.frame = root.bounds
            canvas.autoresizingMask = [.width, .height]
            root.addSubview(canvas)
            self.inkCanvas = canvas
        } catch {
            NSLog("MiniSkydive Metal canvas unavailable: %@", error.localizedDescription)
        }

        let labels = SkydiveScreenLabelLayer(frame: root.bounds)
        labels.autoresizingMask = [.width, .height]
        root.addSubview(labels)
        self.labelLayer = labels

        let doodle = DoodleInput(frame: root.bounds)
        doodle.autoresizingMask = [.width, .height]
        doodle.canvas = inkCanvas
        doodle.controller = self
        doodle.isHidden = true
        root.addSubview(doodle)
        self.doodleView = doodle

        let platter = SkydiveSubtitlePlatter(screen: scr)
        self.subtitlePlatter = platter

        let bar = SkydiveInkToolbar(screen: scr)
        bar.controller = self
        self.toolbar = bar

        self.canvasPanel = panel
        panel.orderFrontRegardless()

        expiryTimer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in
            self?.tickExpiry()
        }

        screenObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.syncScreenGeometry()
        }
    }

    private func syncScreenGeometry() {
        guard let scr = NSScreen.main ?? NSScreen.screens.first else { return }
        moveOverlay(to: scr)
    }

    private func moveOverlay(to scr: NSScreen) {
        guard let panel = canvasPanel else { return }
        self.screen = scr
        if panel.frame != scr.frame {
            hideVirtualCursor()
            focusHighlightLayer?.removeFromSuperlayer()
            panel.setFrame(scr.frame, display: true)
        }
    }

    static func overlayPoint(_ point: CGPoint, displayBounds: CGRect) -> CGPoint {
        CGPoint(x: point.x - displayBounds.minX, y: displayBounds.maxY - point.y)
    }

    private func positionOverlay(at point: CGPoint) -> CGPoint? {
        for scr in NSScreen.screens {
            guard let number = scr.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber else { continue }
            let bounds = CGDisplayBounds(number.uint32Value)
            guard bounds.contains(point) else { continue }
            moveOverlay(to: scr)
            return Self.overlayPoint(point, displayBounds: bounds)
        }
        return nil
    }

    /// Animate a crisp expanding cyan ring at a global Quartz display point (top-left origin) on GUI click.
    public func showClickRipple(atDisplayPoint globalTopLeft: CGPoint) {
        guard let rootLayer = rootView?.layer, let point = positionOverlay(at: globalTopLeft) else { return }

        let radius: CGFloat = 16
        let ring = CAShapeLayer()
        ring.bounds = CGRect(x: 0, y: 0, width: radius * 2, height: radius * 2)
        ring.position = point
        ring.path = CGPath(ellipseIn: ring.bounds, transform: nil)
        ring.fillColor = nil
        ring.strokeColor = NSColor(hex: 0x22D3EE).cgColor
        ring.lineWidth = 2.2
        rootLayer.addSublayer(ring)

        let scale = CABasicAnimation(keyPath: "transform.scale")
        scale.fromValue = 0.35
        scale.toValue = 1.65
        let fade = CABasicAnimation(keyPath: "opacity")
        fade.fromValue = 0.9
        fade.toValue = 0.0
        let group = CAAnimationGroup()
        group.animations = [scale, fade]
        group.duration = 0.48
        group.timingFunction = CAMediaTimingFunction(name: .easeOut)
        group.isRemovedOnCompletion = false
        group.fillMode = .forwards

        CATransaction.begin()
        CATransaction.setCompletionBlock { ring.removeFromSuperlayer() }
        ring.add(group, forKey: "ripple")
        CATransaction.commit()
    }

    /// Smoothly glide a non-intrusive glowing AI virtual cursor arrow + badge across the click-through overlay.
    public func showVirtualCursor(atDisplayPoint globalTopLeft: CGPoint, verb: String = "move") {
        guard virtualCursorEnabled, let rootLayer = rootView?.layer,
              let targetPt = positionOverlay(at: globalTopLeft), let scr = screen else { return }
        // 绘制从上一个指针位置到目标位置的渐隐移动轨迹线，方便直观看到鼠标移动路径
        if let prevPt = lastVirtualCursorPoint, hypot(targetPt.x - prevPt.x, targetPt.y - prevPt.y) >= 8 {
            drawCursorTrail(from: prevPt, to: targetPt, in: rootLayer, isDrag: verb.lowercased().contains("drag"))
        }
        lastVirtualCursorPoint = targetPt
        let cursor: CALayer
        if let existing = virtualCursorLayer {
            cursor = existing
            let moveAnim = CABasicAnimation(keyPath: "position")
            moveAnim.fromValue = existing.presentation()?.position ?? existing.position
            moveAnim.toValue = targetPt
            moveAnim.duration = 0.14
            moveAnim.timingFunction = CAMediaTimingFunction(name: .easeOut)
            existing.position = targetPt
            existing.add(moveAnim, forKey: "glide")
        } else {
            let container = CALayer()
            container.bounds = CGRect(x: 0, y: 0, width: 54, height: 34)
            container.anchorPoint = CGPoint(x: 0, y: 1) // tip of cursor arrow at (0, height) in AppKit bottom-left coords
            container.position = targetPt

            let arrow = CAShapeLayer()
            let p = CGMutablePath()
            p.move(to: CGPoint(x: 0, y: 34))
            p.addLine(to: CGPoint(x: 0, y: 15))
            p.addLine(to: CGPoint(x: 5, y: 20))
            p.addLine(to: CGPoint(x: 10, y: 12))
            p.addLine(to: CGPoint(x: 13, y: 14))
            p.addLine(to: CGPoint(x: 8, y: 22))
            p.addLine(to: CGPoint(x: 14, y: 22))
            p.closeSubpath()
            arrow.path = p
            arrow.fillColor = NSColor(hex: 0x0EA5E9).cgColor
            arrow.strokeColor = NSColor.white.cgColor
            arrow.lineWidth = 1.4
            arrow.shadowColor = NSColor(hex: 0x22D3EE).cgColor
            arrow.shadowOpacity = 0.55
            arrow.shadowRadius = 4
            arrow.shadowOffset = .zero
            container.addSublayer(arrow)

            let pill = CALayer()
            pill.frame = CGRect(x: 16, y: 4, width: 24, height: 15)
            pill.backgroundColor = NSColor(hex: 0x4F46E5, alpha: 0.92).cgColor
            pill.cornerRadius = 7.5
            pill.borderColor = NSColor(hex: 0x38BDF8, alpha: 0.85).cgColor
            pill.borderWidth = 1.0

            let txt = CATextLayer()
            txt.string = "AI"
            txt.fontSize = 9.5
            txt.font = NSFont.systemFont(ofSize: 9.5, weight: .bold)
            txt.alignmentMode = .center
            txt.foregroundColor = NSColor.white.cgColor
            txt.contentsScale = scr.backingScaleFactor
            txt.frame = CGRect(x: 0, y: 1, width: 24, height: 13)
            pill.addSublayer(txt)
            container.addSublayer(pill)

            rootLayer.addSublayer(container)
            virtualCursorLayer = container
            cursor = container
        }

        cursor.opacity = 1.0
        virtualCursorHideWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            self?.hideVirtualCursor()
        }
        virtualCursorHideWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 3.4, execute: work)
    }

    public func hideVirtualCursor() {
        virtualCursorHideWork?.cancel()
        virtualCursorHideWork = nil
        lastVirtualCursorPoint = nil
        guard let layer = virtualCursorLayer else { return }
        virtualCursorLayer = nil
        CATransaction.begin()
        CATransaction.setAnimationDuration(0.22)
        CATransaction.setCompletionBlock { layer.removeFromSuperlayer() }
        layer.opacity = 0.0
        CATransaction.commit()
    }

    /// 在透明覆盖层上绘制鼠标移动轨迹线（拖动时加粗并使用靛紫色以区分普通移动）
    private func drawCursorTrail(from start: CGPoint, to end: CGPoint, in rootLayer: CALayer, isDrag: Bool) {
        let trail = CAShapeLayer()
        let path = CGMutablePath()
        path.move(to: start)
        path.addLine(to: end)
        trail.path = path
        trail.fillColor = nil
        trail.strokeColor = (isDrag ? NSColor(hex: 0x6366F1, alpha: 0.85) : NSColor(hex: 0x22D3EE, alpha: 0.72)).cgColor
        trail.lineWidth = isDrag ? 3.8 : 2.4
        trail.lineCap = .round
        trail.lineDashPattern = isDrag ? nil : [6, 5]
        rootLayer.addSublayer(trail)

        let fade = CABasicAnimation(keyPath: "opacity")
        fade.fromValue = 0.95
        fade.toValue = 0.0
        fade.duration = isDrag ? 1.8 : 1.15
        fade.timingFunction = CAMediaTimingFunction(name: .easeOut)
        fade.isRemovedOnCompletion = false
        fade.fillMode = .forwards

        CATransaction.begin()
        CATransaction.setCompletionBlock { trail.removeFromSuperlayer() }
        trail.add(fade, forKey: "trailFade")
        CATransaction.commit()
    }

    /// 零大模型 token 消耗：通过 macOS 原生无障碍接口读取当前真实焦点输入框位置并高亮框选。
    /// 若系统未暴露焦点元素或不是可编辑输入区域，则静默跳过。
    public func highlightFocusedInput(duration: TimeInterval = 2.2) {
        guard focusHighlightEnabled else { return }
        if canvasPanel == nil { install() }
        guard let rootLayer = rootView?.layer else { return }

        let systemWide = AXUIElementCreateSystemWide()
        var focusedRef: CFTypeRef?
        let status = AXUIElementCopyAttributeValue(systemWide, kAXFocusedUIElementAttribute as CFString, &focusedRef)
        guard status == .success, let focusedObj = focusedRef else { return }
        let element = focusedObj as! AXUIElement

        var roleRef: CFTypeRef?
        AXUIElementCopyAttributeValue(element, kAXRoleAttribute as CFString, &roleRef)
        let role = (roleRef as? String) ?? ""
        let allowedRoles: Set<String> = [
            "AXTextField", "AXTextArea", "AXSearchField", "AXComboBox", "AXWebArea",
        ]
        // 避免误框选整个桌面或超大窗口；只高亮合理尺寸的输入框
        guard allowedRoles.contains(role) else { return }

        var posRef: CFTypeRef?
        var sizeRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, kAXPositionAttribute as CFString, &posRef) == .success,
              AXUIElementCopyAttributeValue(element, kAXSizeAttribute as CFString, &sizeRef) == .success,
              let posVal = posRef, let sizeVal = sizeRef else {
            return
        }

        var origin = CGPoint.zero
        var size = CGSize.zero
        guard AXValueGetValue(posVal as! AXValue, .cgPoint, &origin),
              AXValueGetValue(sizeVal as! AXValue, .cgSize, &size),
              size.width >= 20, size.height >= 14,
              let point = positionOverlay(at: origin), let scr = screen,
              size.width <= scr.frame.width * 0.92,
              size.height <= scr.frame.height * 0.65 else {
            return
        }

        // 将 Quartz 左上角全局坐标转为 AppKit 左下角局部坐标
        let rect = CGRect(x: point.x - 3, y: point.y - size.height - 3, width: size.width + 6, height: size.height + 6)

        focusHighlightHideWork?.cancel()
        focusHighlightLayer?.removeFromSuperlayer()

        let box = CAShapeLayer()
        box.path = CGPath(roundedRect: rect, cornerWidth: 8, cornerHeight: 8, transform: nil)
        box.fillColor = NSColor(hex: 0x22D3EE, alpha: 0.08).cgColor
        box.strokeColor = NSColor(hex: 0x22D3EE, alpha: 0.95).cgColor
        box.lineWidth = 2.6
        box.shadowColor = NSColor(hex: 0x4F46E5).cgColor
        box.shadowOpacity = 0.65
        box.shadowRadius = 7
        box.shadowOffset = .zero
        rootLayer.addSublayer(box)
        focusHighlightLayer = box
        canvasPanel?.orderFrontRegardless()

        let pulse = CABasicAnimation(keyPath: "lineWidth")
        pulse.fromValue = 2.0
        pulse.toValue = 3.4
        pulse.duration = 0.45
        pulse.autoreverses = true
        pulse.repeatCount = 2
        box.add(pulse, forKey: "pulse")

        let work = DispatchWorkItem { [weak self] in
            guard let self, let layer = self.focusHighlightLayer else { return }
            self.focusHighlightLayer = nil
            CATransaction.begin()
            CATransaction.setAnimationDuration(0.28)
            CATransaction.setCompletionBlock { layer.removeFromSuperlayer() }
            layer.opacity = 0.0
            CATransaction.commit()
        }
        focusHighlightHideWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + duration, execute: work)
    }

    /// System recordings include our overlay windows; ScreenCaptureKit excludes our own process via its content filter.
    public func setVisibleToCapture(_ visible: Bool) {
        let mode: NSWindow.SharingType = .readOnly
        canvasPanel?.sharingType = mode
        subtitlePlatter?.sharingType = mode
        toolbar?.sharingType = mode
    }

    public func toggleDrawMode() {
        setDrawMode(!model.drawModeActive)
    }

    public func setDrawMode(_ active: Bool, tool: InkToolKind? = nil, color: String? = nil) {
        if canvasPanel == nil { install() }
        if let tool { model.inkTool = tool }
        if let color { model.inkColor = color }
        model.drawModeActive = active

        canvasPanel?.ignoresMouseEvents = !active
        doodleView?.isHidden = !active
        if active {
            canvasPanel?.orderFrontRegardless()
        }
        syncToolbarVisibility()
    }

    public func clearInk(notifySession: Bool = false) {
        inkCanvas?.clear()
        labelLayer?.clear()
        subtitlePlatter?.dismiss(animated: true)
        if model.drawModeActive {
            model.drawModeActive = false
            canvasPanel?.ignoresMouseEvents = true
            doodleView?.isHidden = true
        }
        model.hasActiveInk = false
        syncToolbarVisibility()
        if notifySession {
            onClearRequested?()
        }
    }

    public func showCaption(_ text: String, ttlMs: Int? = nil, isTranscript: Bool = false) {
        if canvasPanel == nil { install() }
        guard let platter = subtitlePlatter, let scr = screen else { return }
        let avoidFrame = (floatingBarWindow?.isVisible == true) ? floatingBarWindow?.frame : nil
        platter.position(in: scr.visibleFrame, avoiding: avoidFrame)
        if isTranscript {
            platter.transcript(text)
        } else {
            platter.show(text: text, interval: 0.025, done: true, append: false, ttlMs: ttlMs)
        }
        model.hasActiveInk = hasVisibleOverlay
        syncToolbarVisibility()
    }

    /// Project points from an `InkDrawInstruction` into display-local top-left AppKit coordinates.
    public static func projectPoints(
        instruction: InkDrawInstruction,
        displaySize: CGSize
    ) -> [CGPoint] {
        guard displaySize.width > 0, displaySize.height > 0 else { return [] }
        if !instruction.normPoints.isEmpty {
            return instruction.normPoints.compactMap { pair -> CGPoint? in
                guard pair.count >= 2 else { return nil }
                return CGPoint(
                    x: min(max(0, pair[0]), 1.0) * Double(displaySize.width),
                    y: min(max(0, pair[1]), 1.0) * Double(displaySize.height)
                )
            }
        }
        let fw = instruction.frameWidth > 0 ? instruction.frameWidth : Double(displaySize.width)
        let fh = instruction.frameHeight > 0 ? instruction.frameHeight : Double(displaySize.height)
        return instruction.points.compactMap { pair -> CGPoint? in
            guard pair.count >= 2 else { return nil }
            let nx = min(max(0, pair[0] / fw), 1.0)
            let ny = min(max(0, pair[1] / fh), 1.0)
            return CGPoint(x: nx * Double(displaySize.width), y: ny * Double(displaySize.height))
        }
    }

    public static func projectLabelPoint(
        instruction: InkDrawInstruction,
        displaySize: CGSize
    ) -> CGPoint? {
        guard displaySize.width > 0, displaySize.height > 0 else { return nil }
        if let nx = instruction.nx, let ny = instruction.ny {
            return CGPoint(
                x: min(max(0, nx), 1.0) * Double(displaySize.width),
                y: min(max(0, ny), 1.0) * Double(displaySize.height)
            )
        }
        if let x = instruction.x, let y = instruction.y {
            let fw = instruction.frameWidth > 0 ? instruction.frameWidth : Double(displaySize.width)
            let fh = instruction.frameHeight > 0 ? instruction.frameHeight : Double(displaySize.height)
            return CGPoint(
                x: min(max(0, x / fw), 1.0) * Double(displaySize.width),
                y: min(max(0, y / fh), 1.0) * Double(displaySize.height)
            )
        }
        return nil
    }

    public func applyInk(_ instruction: InkDrawInstruction) {
        if canvasPanel == nil { install() }
        let shape = instruction.shape.lowercased()

        if shape == "clear" {
            clearInk(notifySession: false)
            return
        }

        if shape == "caption" {
            if let text = instruction.text, !text.isEmpty {
                showCaption(text, ttlMs: instruction.ttlMs)
            }
            return
        }

        guard let scr = screen else { return }
        let displaySize = scr.frame.size

        // Auto-fade drawn marks smoothly on their own (default 10s, capped at 20s so ink never sticks forever)
        let rawTTL = instruction.ttlMs ?? 10_000
        let effectiveTTL = rawTTL > 0 ? min(rawTTL, 20_000) : 10_000
        if shape == "label" {
            if let text = instruction.text, !text.isEmpty,
               let pt = Self.projectLabelPoint(instruction: instruction, displaySize: displaySize) {
                let fontSize = min(28.0, max(17.0, displaySize.width / 83.0))
                labelLayer?.add(
                    text: text,
                    at: pt,
                    background: instruction.bg,
                    target: nil,
                    color: InkPalette.color(instruction.color),
                    fontSize: fontSize,
                    ttlMs: effectiveTTL > 0 ? effectiveTTL : nil
                )
                model.hasActiveInk = true
                syncToolbarVisibility()
            }
            return
        }

        // pen | marker | path — restore 5 PM arc-length pacing & calibrated default palette
        let pts = Self.projectPoints(instruction: instruction, displaySize: displaySize)
        guard pts.count >= 2 else { return }
        let isMarker = (shape == "marker")
        let strokeWidth = CGFloat(instruction.width ?? (isMarker ? 36.0 : 5.0))
        let color = InkPalette.color(instruction.color ?? (isMarker ? "amber" : "coral"))
        let arcLength = zip(pts, pts.dropFirst()).reduce(CGFloat.zero) { total, pair in
            total + hypot(pair.1.x - pair.0.x, pair.1.y - pair.0.y)
        }
        let duration = min(0.66, max(0.12, Double(arcLength) / 1150.0))
        let stroke = InkStroke(
            points: pts,
            color: color,
            width: strokeWidth,
            marker: isMarker,
            duration: duration,
            ttlMs: effectiveTTL > 0 ? effectiveTTL : nil
        )
        canvasPanel?.orderFrontRegardless()
        inkCanvas?.enqueue(stroke, flight: 0.08)
        model.hasActiveInk = true
        syncToolbarVisibility()
    }

    private func tickExpiry() {
        let now = CACurrentMediaTime()
        inkCanvas?.expire(at: now)
        labelLayer?.expire(at: now)
        let active = hasVisibleOverlay
        if model.hasActiveInk != active {
            model.hasActiveInk = active
            syncToolbarVisibility()
        }
    }

    private func syncToolbarVisibility() {
        let showBar = model.drawModeActive || (inkCanvas?.hasInk ?? false) || (labelLayer?.hasLabels ?? false)
        toolbar?.update(
            drawing: model.drawModeActive,
            marker: model.inkTool == .marker,
            color: model.inkColor,
            visible: showBar
        )
    }
}
