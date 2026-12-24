// Modified for the MiniSkydive local EfficientStream fork.
import SwiftUI

struct StreamDetails: View {
    @ObservedObject var vm: MiniSkydiveViewModel

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Label(vm.observerName + " · MLX 4-bit", systemImage: "cpu").font(.headline)
            Text("Window #\(vm.windowID) · \(vm.driveMode ? "Input enabled" : "Read only")")
            Text("GPT-6.1 Terra receives task text and local model observations.")
            Text("Microphone off by default · Silero + SenseVoice on device")
                .foregroundStyle(.secondary)
        }
    }
}

struct SettingsWindowView: View {
    @ObservedObject var vm: MiniSkydiveViewModel

    var body: some View {
        Form {
            StreamDetails(vm: vm)
            Toggle("Show short replies as screen captions", isOn: $vm.routeRepliesToCaptions)
            Toggle("Use microphone", isOn: Binding(get: { vm.liveEnabled }, set: { vm.setLive($0) }))
            Toggle("语音播报回复（说话或停止时自动打断）", isOn: $vm.speakReplies)
            Toggle("显示 AI 鼠标指针、轨迹与点击波纹", isOn: $vm.showVirtualCursor)
            Toggle("文本输入时高亮焦点输入框（零大模型消耗）", isOn: $vm.highlightInputFocus)
            Toggle("显示双工流调试小窗并记录性能日志（JSONL）", isOn: $vm.debugTraceEnabled)
            Button("Stop task") { vm.stopCurrentTask() }
            Text("To change windows, quit and start a new session.").foregroundStyle(.secondary)
        }
        .padding(24)
    }
}
