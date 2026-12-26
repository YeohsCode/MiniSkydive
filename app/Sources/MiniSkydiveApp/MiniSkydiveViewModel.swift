// Modified for the MiniSkydive local EfficientStream fork.
import AppKit
import ApplicationServices
import AVFoundation
import Combine
import CoreGraphics
import Foundation
import MiniSkydiveKit
import SwiftUI

/// Central `@MainActor` state store driving the Floating Bar, Menu Bar, Settings, History,
/// OverlayController and the local session.
@MainActor
final class MiniSkydiveViewModel: ObservableObject {
    private let defaults = UserDefaults.standard
    let session = SkydiveSessionClient()
    let visualTerra = ProcessInfo.processInfo.environment["MINISKYDIVE_VISUAL_TERRA"] == "1"
    var observerName: String {
        switch ProcessInfo.processInfo.environment["MINISKYDIVE_OBSERVER"] {
        case "minicpm-o-4_5-mlx-4bit": "MiniCPM-o 4.5 · MLX 4-bit"
        case "efficientstream-mlx": "EfficientStream 0.8B · MLX 4-bit"
        default: "Local observer off"
        }
    }
    var terraNotice: String {
        visualTerra
            ? "GPT-6.1 Terra receives your instructions and images of the selected window."
            : "GPT-6.1 Terra receives task text and local model observations."
    }
    let windowID = ProcessInfo.processInfo.environment["MINISKYDIVE_WINDOW"] ?? "–"
    let driveMode = ProcessInfo.processInfo.environment["MINISKYDIVE_EXECUTE"] == "1"
    let overlay = OverlayController()
    let hotkeys = GlobalHotkeyMonitor()
    /// 原生语音播报引擎（回复朗读 + 打断即停）
    let speechOutput = SpeechOutputEngine()

    // Connection & live runtime state
    @Published var connection: ConnectionStatus = .offline
    @Published var connectionNote: String? = nil
    @Published var phase: AgentPhase = .idle
    @Published var phaseLabel: String = "Listening"
    @Published var phaseDetail: String? = nil
    @Published var liveEnabled: Bool = false
    @Published var isSpeaking: Bool = false
    @Published var micLevel: Float = 0
    @Published var draftText: String = ""
    @Published var bubble: LiveBubble? = nil
    @Published var tasks: [TaskRecord] = []
    @Published var activeTask: TaskRecord? = nil

    // Persisted configuration
    @Published var routeRepliesToCaptions: Bool {
        didSet {
            defaults.set(routeRepliesToCaptions, forKey: "ms.routeCaptions")
            overlay.model.routeRepliesToCaptions = routeRepliesToCaptions
        }
    }
    /// 是否使用语音朗读 AI 回复（默认开启，说话或停止时立刻打断停播）
    @Published var speakReplies: Bool {
        didSet {
            defaults.set(speakReplies, forKey: "ms.speakReplies")
            speechOutput.enabled = speakReplies
            if !speakReplies { speechOutput.stop() }
        }
    }
    /// 是否在屏幕覆盖层显示 AI 鼠标指针、移动轨迹和点击波纹
    @Published var showVirtualCursor: Bool {
        didSet {
            defaults.set(showVirtualCursor, forKey: "ms.showVirtualCursor")
            overlay.virtualCursorEnabled = showVirtualCursor
            if !showVirtualCursor { overlay.hideVirtualCursor() }
        }
    }
    /// 文本输入时是否高亮当前焦点输入框（零大模型 token）
    @Published var highlightInputFocus: Bool {
        didSet {
            defaults.set(highlightInputFocus, forKey: "ms.highlightInputFocus")
            overlay.focusHighlightEnabled = highlightInputFocus
        }
    }
    /// 双工流实时调试小窗开关（打开后同时把执行项/预测项/耗时写入本地 JSONL 日志）
    @Published var debugTraceEnabled: Bool {
        didSet {
            defaults.set(debugTraceEnabled, forKey: "ms.debugTraceEnabled")
            session.setDebugTrace(debugTraceEnabled)
            onDebugTraceWindowToggle?(debugTraceEnabled)
        }
    }
    @Published var debugTraces: [DebugTraceEntry] = []
    @Published var latestExecTrace: DebugTraceEntry? = nil
    @Published var latestPredictTrace: DebugTraceEntry? = nil
    let debugTraceLogPath: String

    // macOS Permissions snapshot
    @Published var hasScreenPermission: Bool = false
    @Published var hasAccessibilityPermission: Bool = false
    @Published var hasMicPermission: Bool = false
    @Published var micAuthStatus: AVAuthorizationStatus = .notDetermined
    @Published var screenCaptureBlocked: Bool = false
    @Published var micCaptureBlocked: Bool = false
    @Published var micSilentWarning: Bool = false
    @Published var accessibilityBlocked: Bool = false
    @Published var permissionBannerDismissed: Bool = false

    private let traceLogQueue = DispatchQueue(label: "com.miniskydive.debug-trace-log")
    private var bubbleDismissWork: DispatchWorkItem?
    private var permissionTimer: Timer?
    private var cancellables = Set<AnyCancellable>()
    var onToggleBarRequested: (() -> Void)?
    var onDebugTraceWindowToggle: ((Bool) -> Void)?

    init() {
        self.routeRepliesToCaptions = defaults.bool(forKey: "ms.routeCaptions")
        self.speakReplies = defaults.object(forKey: "ms.speakReplies") as? Bool ?? true
        self.showVirtualCursor = defaults.object(forKey: "ms.showVirtualCursor") as? Bool ?? true
        self.highlightInputFocus = defaults.object(forKey: "ms.highlightInputFocus") as? Bool ?? true
        let envDebug = ProcessInfo.processInfo.environment["MINISKYDIVE_DEBUG_TRACE"] == "1"
        self.debugTraceEnabled = envDebug || defaults.bool(forKey: "ms.debugTraceEnabled")
        let logDir = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Logs/MiniSkydive", isDirectory: true)
        let df = DateFormatter()
        df.dateFormat = "yyyyMMdd"
        self.debugTraceLogPath = logDir.appendingPathComponent("duplex_trace_\(df.string(from: Date())).jsonl").path
        self.session.delegate = self

        overlay.model.routeRepliesToCaptions = routeRepliesToCaptions
        overlay.virtualCursorEnabled = showVirtualCursor
        overlay.focusHighlightEnabled = highlightInputFocus
        speechOutput.enabled = speakReplies
        overlay.model.objectWillChange
            .sink { [weak self] _ in self?.objectWillChange.send() }
            .store(in: &cancellables)

        NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)
            .merge(with: NotificationCenter.default.publisher(for: NSWindow.didBecomeKeyNotification))
            .sink { [weak self] _ in
                Task { @MainActor [weak self] in
                    self?.pollPermissionsAndRecover()
                }
            }
            .store(in: &cancellables)

        wireHotkeys()
        refreshPermissions()
    }

    func startApp() {
        overlay.install()
        overlay.setVisibleToCapture(false)
        // An unattended read-only run must not intercept shortcuts in other apps.
        if driveMode || ProcessInfo.processInfo.environment["MINISKYDIVE_ONCE"] != "1" {
            hotkeys.start()
        }
        refreshPermissions()
        startPermissionWatchdog()
        connection = .connecting
        session.connect()
    }

    func shutdown() {
        endRecording()
        permissionTimer?.invalidate()
        hotkeys.stop()
        speechOutput.stop()
        session.disconnect()
    }

    func submitDraft() {
        let text = draftText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        endRecording()
        // 新文本打断旧任务的同时立刻停播上一句语音回复
        speechOutput.stop()
        draftText = ""
        session.sendText(text)
    }

    func stopCurrentTask(scope: String = "user") {
        endRecording()
        speechOutput.stop()
        session.sendStop(scope: scope)
    }

    func clearDebugTraces() {
        debugTraces.removeAll()
        latestExecTrace = nil
        latestPredictTrace = nil
    }

    /// 记录一条调试追踪项（同时更新小窗列表与串行追加写入本地 JSONL 日志文件）
    func recordDebugTrace(_ entry: DebugTraceEntry) {
        guard debugTraceEnabled else { return }
        debugTraces.insert(entry, at: 0)
        if debugTraces.count > 200 {
            debugTraces.removeLast(debugTraces.count - 200)
        }
        if entry.kind == "exec" {
            latestExecTrace = entry
        } else if entry.kind == "predict" {
            latestPredictTrace = entry
        }
        let path = debugTraceLogPath
        traceLogQueue.async {
            let url = URL(fileURLWithPath: path)
            try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            var dict: [String: Any] = [
                "ts": entry.ts,
                "kind": entry.kind,
                "label": entry.label,
                "status": entry.status,
                "detail": entry.detail,
            ]
            if let d = entry.durationMs { dict["duration_ms"] = d }
            if let s = entry.step { dict["step"] = s }
            if let lp = entry.logPath { dict["backend_log_path"] = lp }
            guard var line = try? JSONSerialization.data(withJSONObject: dict) else { return }
            line.append(10)
            if let fh = try? FileHandle(forWritingTo: url) {
                defer { try? fh.close() }
                _ = try? fh.seekToEnd()
                try? fh.write(contentsOf: line)
            } else {
                try? line.write(to: url, options: .atomic)
            }
        }
    }

    func dismissBubble() {
        bubbleDismissWork?.cancel()
        bubble = nil
    }

    func rerunTask(_ task: TaskRecord) {
        session.sendText(task.title)
    }

    func dismissTask(_ task: TaskRecord) {
        tasks.removeAll { $0.id == task.id }
        if activeTask?.id == task.id {
            stopCurrentTask()
            activeTask = nil
        }
    }

    func clearCompletedTasks() {
        tasks.removeAll { !$0.isActive }
    }

    func refreshPermissions() {
        hasScreenPermission = CGPreflightScreenCaptureAccess()
        hasAccessibilityPermission = AXIsProcessTrusted()
        micAuthStatus = AVCaptureDevice.authorizationStatus(for: .audio)
        hasMicPermission = (micAuthStatus == .authorized)
        screenCaptureBlocked = !hasScreenPermission
        micCaptureBlocked = liveEnabled && !hasMicPermission
        micSilentWarning = liveEnabled && hasMicPermission && session.micCapture.isDeliveringZeroSilence
        accessibilityBlocked = driveMode && !hasAccessibilityPermission
        if !screenCaptureBlocked && !micCaptureBlocked && !micSilentWarning && !accessibilityBlocked {
            permissionBannerDismissed = false
        }
    }

    func dismissPermissionBanner() {
        permissionBannerDismissed = true
    }

    func retryMicCapture() {
        endRecording()
        refreshPermissions()
    }

    private func startPermissionWatchdog() {
        permissionTimer?.invalidate()
        permissionTimer = Timer.scheduledTimer(withTimeInterval: 2.5, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.pollPermissionsAndRecover()
            }
        }
    }

    private func pollPermissionsAndRecover() {
        refreshPermissions()
    }

    func requestScreenPermission() {
        CGRequestScreenCaptureAccess()
        openPrivacyPane("Privacy_ScreenCapture")
    }

    func requestAccessibilityPermission() {
        let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        _ = AXIsProcessTrustedWithOptions(opts)
        openPrivacyPane("Privacy_Accessibility")
    }

    func requestMicPermission() {
        let status = AVCaptureDevice.authorizationStatus(for: .audio)
        switch status {
        case .notDetermined:
            // Activate first so macOS presents the native TCC prompt cleanly without System Settings covering it.
            NSApp.activate(ignoringOtherApps: true)
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    self.refreshPermissions()
                    if !granted {
                        self.openPrivacyPane("Privacy_Microphone")
                    }
                }
            }
        case .denied, .restricted:
            openPrivacyPane("Privacy_Microphone")
        case .authorized:
            retryMicCapture()
        @unknown default:
            openPrivacyPane("Privacy_Microphone")
        }
    }

    func openSoundInputSettings() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.Sound-Settings.extension") {
            NSWorkspace.shared.open(url)
        }
    }

    private func openPrivacyPane(_ anchor: String) {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?\(anchor)") {
            NSWorkspace.shared.open(url)
        }
    }

    private func wireHotkeys() {
        $activeTask.combineLatest($phase, $liveEnabled)
            .map { task, phase, recording in task != nil || phase == .working || recording }
            .combineLatest(overlay.model.$drawModeActive, overlay.model.$hasActiveInk)
            .map { busy, drawing, ink in busy || drawing || ink }
            .removeDuplicates()
            .sink { [weak self] needed in self?.hotkeys.setEscapeMonitoring(needed) }
            .store(in: &cancellables)
        hotkeys.onToggleFloatingBar = { [weak self] in
            Task { @MainActor in self?.onToggleBarRequested?() }
        }
        hotkeys.onToggleDrawMode = { [weak self] in
            Task { @MainActor in self?.overlay.toggleDrawMode() }
        }
        hotkeys.onEscapePressed = { [weak self] isDouble in
            Task { @MainActor in
                guard let self else { return }
                self.endRecording()
                if self.overlay.handlesEscape && !isDouble {
                    self.overlay.clearInk()
                }
                if self.activeTask != nil || self.phase == .working || isDouble {
                    self.stopCurrentTask(scope: isDouble ? "escape" : "user")
                }
            }
        }
    }

    private func presentBubble(_ newBubble: LiveBubble, autoDismissAfter seconds: Double?) {
        bubbleDismissWork?.cancel()
        bubble = newBubble
        if let seconds {
            let work = DispatchWorkItem { [weak self] in
                if self?.bubble?.id == newBubble.id {
                    self?.bubble = nil
                }
            }
            bubbleDismissWork = work
            DispatchQueue.main.asyncAfter(deadline: .now() + seconds, execute: work)
        }
    }
}

// MARK: - SkydiveSessionDelegate

extension MiniSkydiveViewModel: SkydiveSessionDelegate {
    nonisolated func sessionDidChangeConnection(_ status: ConnectionStatus, detail: String?) {
        Task { @MainActor in
            self.connection = status
            if status != .connected { self.endRecording() }
            self.connectionNote = (status == .connected) ? nil : detail
            if status == .connected && self.debugTraceEnabled {
                self.session.setDebugTrace(true)
            }
        }
    }

    nonisolated func sessionDidUpdatePhase(_ phase: AgentPhase, label: String, detail: String?) {
        Task { @MainActor in
            self.phase = phase
            self.phaseLabel = detail?.isEmpty == false ? detail! : label
            self.phaseDetail = detail
        }
    }

    nonisolated func sessionDidChangeLiveState(_ on: Bool, provider: String?) {
        Task { @MainActor in
            if !on { self.endRecording() }
        }
    }

    nonisolated func sessionDidUpdateVoiceActivity(speaking: Bool) {
        Task { @MainActor in
            self.isSpeaking = speaking
            // 用户一开口立刻打断正在播报的语音回复
            if speaking {
                self.speechOutput.stop()
            }
        }
    }

    nonisolated func sessionDidReceiveTranscript(_ text: String, final: Bool) {
        Task { @MainActor in
            let useCaption = self.routeRepliesToCaptions && text.count <= 140
            if useCaption {
                self.overlay.showCaption(text, ttlMs: final ? 4500 : nil, isTranscript: true)
            }
            self.presentBubble(
                LiveBubble(text: text, isTranscript: true, isFinal: final, usesScreenCaption: useCaption),
                autoDismissAfter: final ? 5.0 : nil
            )
        }
    }

    nonisolated func sessionDidReceiveReply(_ text: String) {
        Task { @MainActor in
            let useCaption = self.routeRepliesToCaptions && text.count <= 180
            if useCaption {
                self.overlay.showCaption(text, ttlMs: 8000, isTranscript: false)
            }
            self.presentBubble(
                LiveBubble(text: text, isTranscript: false, isFinal: true, usesScreenCaption: useCaption),
                autoDismissAfter: text.count > 160 ? nil : 12.0
            )
            // 同步语音播报 AI 回复（若开启语音回复）
            self.speechOutput.speak(text)
        }
    }

    nonisolated func sessionDidReceiveInk(_ instruction: InkDrawInstruction) {
        Task { @MainActor in
            self.overlay.applyInk(instruction)
        }
    }

    nonisolated func sessionDidUpdateTask(_ task: TaskRecord) {
        Task { @MainActor in
            if let idx = self.tasks.firstIndex(where: { $0.id == task.id }) {
                self.tasks[idx] = task
            } else {
                self.tasks.insert(task, at: 0)
                if self.tasks.count > 60 {
                    self.tasks.removeLast(self.tasks.count - 60)
                }
            }
            if task.isActive {
                self.activeTask = task
            } else if self.activeTask?.id == task.id {
                self.activeTask = nil
            }
        }
    }

    nonisolated func sessionDidExecuteClick(atDisplayPoint point: CGPoint) {
        Task { @MainActor in
            self.overlay.showClickRipple(atDisplayPoint: point)
        }
    }

    nonisolated func sessionDidMoveVirtualCursor(atDisplayPoint point: CGPoint, verb: String) {
        Task { @MainActor in
            self.overlay.showVirtualCursor(atDisplayPoint: point, verb: verb)
        }
    }

    nonisolated func sessionDidRequestInputHighlight() {
        Task { @MainActor in
            self.overlay.highlightFocusedInput()
        }
    }

    nonisolated func sessionDidReceiveDebugTrace(_ entry: DebugTraceEntry) {
        Task { @MainActor in
            self.recordDebugTrace(entry)
        }
    }

    nonisolated func sessionDidUpdateMicLevel(_ level: Float) {
        Task { @MainActor in
            if self.liveEnabled { self.micLevel = level }
        }
    }

    nonisolated func sessionDidReceiveError(code: String, message: String) {
        Task { @MainActor in
            self.refreshPermissions()
            if code == "mic" { self.endRecording() }
            if code == "screen" {
                // Keep the compact permission strip visible rather than spamming transient toast bubbles
                return
            }
            let cleanMsg = message.trimmingCharacters(in: .whitespacesAndNewlines)
            self.presentBubble(
                LiveBubble(text: cleanMsg.isEmpty ? "Request failed" : cleanMsg, isTranscript: false, isFinal: true, usesScreenCaption: false),
                autoDismissAfter: 9.0
            )
        }
    }
}
