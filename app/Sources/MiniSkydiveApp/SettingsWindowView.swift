// Modified for the MiniSkydive local EfficientStream fork.
import SwiftUI

struct StreamDetails: View {
    @ObservedObject var vm: MiniSkydiveViewModel

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Label("EfficientStream 0.8B · MLX 4-bit", systemImage: "cpu").font(.headline)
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
            Button("Stop task") { vm.stopCurrentTask() }
            Text("To change windows, quit and start a new session.").foregroundStyle(.secondary)
        }
        .padding(24)
    }
}
