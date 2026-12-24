// Modified for the MiniSkydive local EfficientStream fork.
import AppKit
import CoreGraphics
import Foundation

/// Callbacks delivered on the main queue from `SkydiveSessionClient`.
public protocol SkydiveSessionDelegate: AnyObject {
    func sessionDidChangeConnection(_ status: ConnectionStatus, detail: String?)
    func sessionDidUpdatePhase(_ phase: AgentPhase, label: String, detail: String?)
    func sessionDidChangeLiveState(_ on: Bool, provider: String?)
    func sessionDidUpdateVoiceActivity(speaking: Bool)
    func sessionDidReceiveTranscript(_ text: String, final: Bool)
    func sessionDidReceiveReply(_ text: String)
    func sessionDidReceiveInk(_ instruction: InkDrawInstruction)
    func sessionDidUpdateTask(_ task: TaskRecord)
    func sessionDidExecuteClick(atDisplayPoint point: CGPoint)
    func sessionDidMoveVirtualCursor(atDisplayPoint point: CGPoint, verb: String)
    func sessionDidRequestInputHighlight()
    func sessionDidReceiveDebugTrace(_ entry: DebugTraceEntry)
    func sessionDidUpdateMicLevel(_ level: Float)
    func sessionDidReceiveError(code: String, message: String)
}

public extension SkydiveSessionDelegate {
    func sessionDidMoveVirtualCursor(atDisplayPoint point: CGPoint, verb: String) {}
    func sessionDidRequestInputHighlight() {}
    func sessionDidReceiveDebugTrace(_ entry: DebugTraceEntry) {}
}

/// Local-only macOS transport. The parent process owns window capture and input.
/// No screen pixels, credentials, or commands to post system input cross this pipe.
public final class SkydiveSessionClient {
    public weak var delegate: SkydiveSessionDelegate?
    public let micCapture = MicCaptureEngine()
    private let writer = NSLock()
    private var started = false

    public init() {
        micCapture.onPCMChunk = { [weak self] data, level in
            guard let self, !data.isEmpty else { return }
            self.notifyMain { $0.sessionDidUpdateMicLevel(level) }
            self.sendJSON(type: "media.pcm16", data: ["samples": data.base64EncodedString()])
        }
        micCapture.onError = { [weak self] message in
            self?.setLive(false)
            self?.notifyMain { $0.sessionDidReceiveError(code: "mic", message: message) }
        }
    }

    public func connect() {
        guard !started else { return }
        started = true
        sendJSON(type: "session.create", data: ["client": MiniSkydiveConstants.clientName])
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            while let line = readLine() {
                DispatchQueue.main.async { self?.handleIncomingJSON(line) }
            }
            DispatchQueue.main.async { NSApp.terminate(nil) }
        }
    }

    public func disconnect() {
        micCapture.stop()
    }

    public func setLive(_ enabled: Bool) {
        if !enabled { micCapture.stop() }
        sendJSON(type: enabled ? "live.start" : "live.stop", data: [:])
    }

    public func sendText(_ text: String) {
        sendJSON(type: "input.text.append", data: ["text": text])
    }

    public func sendStop(scope: String) {
        sendJSON(type: "computer.input.nack", data: ["scope": scope])
    }

    /// 通知后端动态开启或关闭双工流调试追踪与日志落盘
    public func setDebugTrace(_ enabled: Bool) {
        sendJSON(type: "debug.trace.toggle", data: ["enabled": enabled])
    }

    private func sendJSON(type: String, data: [String: Any]) {
        guard var line = try? JSONSerialization.data(withJSONObject: ["type": type, "data": data]) else { return }
        line.append(10)
        writer.lock()
        defer { writer.unlock() }
        do { try FileHandle.standardOutput.write(contentsOf: line) }
        catch { DispatchQueue.main.async { NSApp.terminate(nil) } }
    }

    public static func parseInkInstruction(from data: [String: Any]) -> InkDrawInstruction? {
        guard let shape = data["shape"] as? String else { return nil }
        let params = data["params"] as? [String: Any] ?? [:]

        func parsePoints(_ raw: Any?) -> [[Double]] {
            guard let arr = raw as? [[Any]] else { return [] }
            return arr.compactMap { pair -> [Double]? in
                guard pair.count >= 2,
                      let x = toDouble(pair[0]),
                      let y = toDouble(pair[1]) else { return nil }
                return [x, y]
            }
        }

        return InkDrawInstruction(
            shape: shape.lowercased(),
            color: data["color"] as? String,
            ttlMs: (data["ttl_ms"] as? NSNumber)?.intValue,
            text: params["text"] as? String,
            points: parsePoints(params["points"]),
            normPoints: parsePoints(params["norm_points"]),
            frameWidth: toDouble(params["frame_w"]) ?? 0,
            frameHeight: toDouble(params["frame_h"]) ?? 0,
            width: toDouble(params["width"]),
            x: toDouble(params["x"]),
            y: toDouble(params["y"]),
            nx: toDouble(params["nx"]),
            ny: toDouble(params["ny"]),
            bg: (params["bg"] as? Bool) ?? true
        )
    }

    private static func toDouble(_ value: Any?) -> Double? {
        if let d = value as? Double { return d }
        if let i = value as? Int { return Double(i) }
        if let n = value as? NSNumber { return n.doubleValue }
        return nil
    }

    private func handleIncomingJSON(_ rawText: String) {
        guard let data = rawText.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let type = obj["type"] as? String else {
            return
        }
        let d = obj["data"] as? [String: Any] ?? [:]

        switch type {
        case "session.created":
            notifyMain { $0.sessionDidChangeConnection(.connected, detail: d["provider"] as? String) }
            if let goal = d["instruction"] as? String { sendText(goal) }

        case "computer.label.updated":
            let label = (d["label"] as? String) ?? "Idle"
            let detail = d["detail"] as? String
            let phase: AgentPhase = {
                switch label.lowercased() {
                case "listening": return .listening
                case "working", "thinking", "acting": return .working
                case "paused": return .paused
                case "error": return .error
                default: return .idle
                }
            }()
            notifyMain { $0.sessionDidUpdatePhase(phase, label: label, detail: detail) }

        case "live.state":
            let on = (d["on"] as? Bool) ?? false
            micCapture.isMuted = !on
            if on { micCapture.start() } else { micCapture.stop() }
            notifyMain { $0.sessionDidChangeLiveState(on, provider: d["provider"] as? String) }

        case "live.activity":
            let speaking = (d["active"] as? Bool) ?? false
            notifyMain { $0.sessionDidUpdateVoiceActivity(speaking: speaking) }

        case "live.transcript":
            let text = (d["text"] as? String) ?? ""
            let isFinal = (d["final"] as? Bool) ?? true
            if !text.isEmpty {
                notifyMain { $0.sessionDidReceiveTranscript(text, final: isFinal) }
            }

        case "say":
            let text = (d["text"] as? String) ?? ""
            if !text.isEmpty {
                notifyMain { $0.sessionDidReceiveReply(text) }
            }

        case "ink.draw":
            if let instruction = Self.parseInkInstruction(from: d) {
                notifyMain { $0.sessionDidReceiveInk(instruction) }
            }

        case "task.updated":
            guard let tid = d["task_id"] as? String else { return }
            let record = TaskRecord(
                id: tid,
                title: (d["title"] as? String) ?? "Task",
                state: (d["state"] as? String) ?? "active",
                notes: (d["notes"] as? [String]) ?? []
            )
            notifyMain { $0.sessionDidUpdateTask(record) }

        case "input.highlight":
            notifyMain { $0.sessionDidRequestInputHighlight() }

        case "cursor.event":
            guard let x = Self.toDouble(d["x"]), let y = Self.toDouble(d["y"]) else { return }
            let verb = (d["verb"] as? String) ?? "move"
            let clicked = (d["click"] as? Bool) ?? false
            let pt = CGPoint(x: x, y: y)
            notifyMain {
                $0.sessionDidMoveVirtualCursor(atDisplayPoint: pt, verb: verb)
                if clicked {
                    $0.sessionDidExecuteClick(atDisplayPoint: pt)
                }
            }

        case "debug.trace":
            let entry = DebugTraceEntry(
                ts: (d["ts"] as? String) ?? "",
                kind: (d["kind"] as? String) ?? "exec",
                label: (d["label"] as? String) ?? "",
                status: (d["status"] as? String) ?? "",
                durationMs: Self.toDouble(d["duration_ms"]),
                step: (d["step"] as? NSNumber)?.intValue,
                detail: (d["detail"] as? String) ?? "",
                logPath: d["log_path"] as? String
            )
            notifyMain { $0.sessionDidReceiveDebugTrace(entry) }

        case "error":
            let code = (d["code"] as? String) ?? "runtime"
            let message = (d["message"] as? String) ?? "Unknown error"
            notifyMain { $0.sessionDidReceiveError(code: code, message: message) }

        default:
            break
        }
    }

    private func notifyMain(_ block: @escaping (SkydiveSessionDelegate) -> Void) {
        DispatchQueue.main.async { [weak self] in
            guard let delegate = self?.delegate else { return }
            block(delegate)
        }
    }
}
