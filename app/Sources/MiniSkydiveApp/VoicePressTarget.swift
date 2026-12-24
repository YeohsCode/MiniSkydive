import AppKit
import AVFoundation
import SwiftUI

extension MiniSkydiveViewModel {
    func beginRecording() {
        guard connection == .connected, !liveEnabled else { return }
        guard AVCaptureDevice.authorizationStatus(for: .audio) == .authorized else {
            requestMicPermission()
            return
        }
        speechOutput.stop()
        liveEnabled = true
        session.micCapture.beginRecording()
    }

    func endRecording(send: Bool = false) {
        guard liveEnabled else { return }
        liveEnabled = false
        isSpeaking = false
        micLevel = 0
        if send, connection == .connected {
            if let samples = session.micCapture.finishRecording() {
                session.sendRecording(samples)
            }
        } else {
            session.micCapture.stop()
        }
    }
}

struct VoicePressTarget: NSViewRepresentable {
    let vm: MiniSkydiveViewModel

    final class PressView: NSView {
        weak var vm: MiniSkydiveViewModel?
        override var mouseDownCanMoveWindow: Bool { false }
        override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
        override func mouseDown(with event: NSEvent) { vm?.beginRecording() }
        override func mouseUp(with event: NSEvent) { vm?.endRecording(send: true) }
    }

    func makeNSView(context: Context) -> PressView {
        let view = PressView()
        view.vm = vm
        view.setAccessibilityRole(.button)
        view.setAccessibilityLabel("按住说话，松开发送，Esc 取消")
        return view
    }

    func updateNSView(_ view: PressView, context: Context) { view.vm = vm }

    static func dismantleNSView(_ view: PressView, coordinator: ()) {
        view.vm?.endRecording()
    }
}
