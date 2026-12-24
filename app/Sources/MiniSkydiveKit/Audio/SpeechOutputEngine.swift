import AVFoundation
import Foundation

/// 基于 macOS 原生 AVSpeechSynthesizer 的轻量语音播报引擎（零额外模型、零网络延迟）。
/// 支持中英文自动选声，并在用户开口说话、发送新文字或按 Esc 停止时立即打断停播。
public final class SpeechOutputEngine: NSObject, AVSpeechSynthesizerDelegate, @unchecked Sendable {
    private let synthesizer = AVSpeechSynthesizer()
    private let lock = NSLock()
    /// 是否开启语音回复朗读
    public var enabled: Bool = true
    /// 回调播报状态变化（可用于 UI 提示或防回声）
    public var onSpeakingChanged: ((Bool) -> Void)?

    public override init() {
        super.init()
        synthesizer.delegate = self
    }

    /// 立即打断当前正在朗读的语音
    public func stop() {
        lock.lock()
        let active = synthesizer.isSpeaking || synthesizer.isPaused
        lock.unlock()
        if active {
            synthesizer.stopSpeaking(at: .immediate)
        }
    }

    /// 朗读回复文本；若已在朗读则先打断旧语音，避免多条回复排队堆积
    public func speak(_ text: String) {
        guard enabled else { return }
        let clean = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty else { return }
        // 截断超长播报，避免一口气朗读整篇报错日志
        let spoken = clean.count > 260 ? String(clean.prefix(260)) + "。" : clean

        stop()

        let utterance = AVSpeechUtterance(string: spoken)
        let hasCJK = spoken.unicodeScalars.contains { scalar in
            (0x4E00...0x9FFF).contains(scalar.value)
        }
        utterance.voice = AVSpeechSynthesisVoice(language: hasCJK ? "zh-CN" : "en-US")
        utterance.rate = AVSpeechUtteranceDefaultSpeechRate * (hasCJK ? 1.06 : 1.0)
        utterance.volume = 0.92
        synthesizer.speak(utterance)
    }

    public func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didStart utterance: AVSpeechUtterance) {
        DispatchQueue.main.async { [weak self] in
            self?.onSpeakingChanged?(true)
        }
    }

    public func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        DispatchQueue.main.async { [weak self] in
            self?.onSpeakingChanged?(false)
        }
    }

    public func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        DispatchQueue.main.async { [weak self] in
            self?.onSpeakingChanged?(false)
        }
    }
}
