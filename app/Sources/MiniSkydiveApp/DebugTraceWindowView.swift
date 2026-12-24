import AppKit
import MiniSkydiveKit
import SwiftUI

/// 双工流实时调试小窗：分栏展示当前执行项、当前预测项与各自耗时，并提供 JSONL 性能日志一键定位。
struct DebugTraceWindowView: View {
    @ObservedObject var vm: MiniSkydiveViewModel
    @State private var waitingSince = Date()

    private func badgeInfo(for kind: String) -> (title: String, color: Color) {
        switch kind {
        case "task": return ("整题", MSDesign.emerald)
        case "predict": return ("预测", MSDesign.indigo)
        case "llm": return ("模型", MSDesign.amber)
        case "frame": return ("取帧", MSDesign.sky)
        default: return ("执行", MSDesign.sky)
        }
    }

    private func formatMs(_ ms: Double?) -> String {
        guard let ms else { return "—" }
        return String(format: "%.1f ms", ms)
    }

    private var execCount: Int { vm.debugTraces.filter { $0.kind == "exec" }.count }
    private var predictHits: Int {
        vm.debugTraces.filter { $0.kind == "predict" && ($0.status == "dispatch" || $0.status == "verified" || $0.status == "ready") }.count
    }
    private var predictCancels: Int {
        vm.debugTraces.filter { $0.kind == "predict" && $0.status == "cancelled" }.count
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            // 顶部实时摘要卡片
            HStack(spacing: 8) {
                summaryCard(
                    title: "当前执行项",
                    value: vm.latestExecTrace?.label ?? "等待中",
                    sub: vm.latestExecTrace.map { "\($0.status) · \(formatMs($0.durationMs))" } ?? "暂无记录",
                    accent: MSDesign.sky
                )
                summaryCard(
                    title: "当前预测项",
                    value: vm.latestPredictTrace?.label ?? "等待中",
                    sub: vm.latestPredictTrace.map { "\($0.status) · \(formatMs($0.durationMs))" } ?? "暂无记录",
                    accent: MSDesign.indigo
                )
            }

            // 紧凑统计栏
            HStack(spacing: 12) {
                Label("执行 \(execCount)", systemImage: "play.circle")
                    .foregroundStyle(MSDesign.sky)
                Label("预测命中/就绪 \(predictHits)", systemImage: "sparkles")
                    .foregroundStyle(MSDesign.indigo)
                Label("拦截/取消 \(predictCancels)", systemImage: "xmark.shield")
                    .foregroundStyle(MSDesign.amber)
                Spacer()
                Button("清空") { vm.clearDebugTraces() }
                    .buttonStyle(.borderless)
                    .font(.system(size: 11))
            }
            .font(.system(size: 11, weight: .medium))

            Divider()

            if !vm.draftText.isEmpty, vm.activeTask == nil {
                Label("草稿未发送 · 点击输入框右侧的 ↑ 开始", systemImage: "square.and.pencil")
                    .foregroundStyle(MSDesign.amber)
            }

            if let latest = vm.debugTraces.first, latest.kind == "llm", latest.status == "running", vm.activeTask != nil || vm.phase == .working {
                TimelineView(.periodic(from: waitingSince, by: 0.2)) { context in
                    HStack {
                        ProgressView().controlSize(.small)
                        Text("第 \(latest.step ?? 0) 步 · \(latest.label)")
                        Spacer()
                        Text(String(format: "%.1f s", max(0, context.date.timeIntervalSince(waitingSince))))
                            .monospacedDigit()
                    }.font(.system(size: 12, weight: .medium))
                }
                .onChange(of: latest.id, initial: true) { _, _ in waitingSince = Date() }
            }

            // 实时滚动时间线
            if vm.debugTraces.isEmpty {
                VStack(spacing: 6) {
                    Image(systemName: "waveform.path.ecg")
                        .font(.system(size: 24))
                        .foregroundStyle(.secondary.opacity(0.6))
                    Text("已开启实时追踪，等待任务执行…")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 6) {
                        ForEach(vm.debugTraces) { entry in
                            traceRow(entry)
                        }
                    }
                    .padding(.vertical, 2)
                }
            }

            Divider()

            // 底部日志留存路径与快速定位按钮
            HStack(spacing: 8) {
                Image(systemName: "doc.text")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                Text(vm.debugTraceLogPath)
                    .font(.system(size: 10, design: .monospaced))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                Spacer()
                Button("在 Finder 显示") {
                    let url = URL(fileURLWithPath: vm.debugTraceLogPath)
                    if FileManager.default.fileExists(atPath: url.path) {
                        NSWorkspace.shared.activateFileViewerSelecting([url])
                    } else {
                        NSWorkspace.shared.open(url.deletingLastPathComponent())
                    }
                }
                .font(.system(size: 11))
            }
        }
        .padding(14)
        .frame(minWidth: 420, minHeight: 380)
    }

    private func summaryCard(title: String, value: String, sub: String, accent: Color) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title)
                .font(.system(size: 10, weight: .semibold))
                .foregroundStyle(accent)
            Text(value)
                .font(.system(size: 12, weight: .semibold, design: .monospaced))
                .lineLimit(1)
                .truncationMode(.tail)
            Text(sub)
                .font(.system(size: 10.5, design: .monospaced))
                .foregroundStyle(.secondary)
                .lineLimit(1)
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(accent.opacity(0.08))
        )
        .overlay(
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .stroke(accent.opacity(0.28), lineWidth: 0.8)
        )
    }

    private func traceRow(_ entry: DebugTraceEntry) -> some View {
        let badge = badgeInfo(for: entry.kind)
        return HStack(alignment: .top, spacing: 8) {
            Text(badge.title)
                .font(.system(size: 10, weight: .bold))
                .foregroundStyle(.white)
                .padding(.horizontal, 6)
                .padding(.vertical, 2)
                .background(Capsule().fill(badge.color))

            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 6) {
                    Text(entry.label)
                        .font(.system(size: 11.5, weight: .medium, design: .monospaced))
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Spacer()
                    Text(formatMs(entry.durationMs))
                        .font(.system(size: 10.5, weight: .semibold, design: .monospaced))
                        .foregroundStyle(entry.durationMs != nil ? badge.color : .secondary)
                }
                HStack(spacing: 6) {
                    Text(entry.ts)
                        .font(.system(size: 9.5, design: .monospaced))
                        .foregroundStyle(.secondary)
                    Text(entry.status)
                        .font(.system(size: 9.5, weight: .medium))
                        .foregroundStyle(entry.status == "cancelled" || entry.status.hasPrefix("error") ? MSDesign.rose : .secondary)
                    if !entry.detail.isEmpty {
                        Text(entry.detail)
                            .font(.system(size: 9.5))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                            .truncationMode(.tail)
                    }
                }
            }
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 5)
        .background(
            RoundedRectangle(cornerRadius: 6, style: .continuous)
                .fill(Color.primary.opacity(0.04))
        )
    }
}
