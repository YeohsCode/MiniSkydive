import Foundation

/// The panel owns a single backend. The only connection is this pair of pipes.
final class Service {
    let process = Process()
    private let commands = Pipe()
    private let messages = Pipe()
    private let writer = DispatchQueue(label: "ai.miniskydive.commands")
    var failed = false

    func send(_ event: [String: Any]) {
        guard process.isRunning,
            var data = try? JSONSerialization.data(withJSONObject: event)
        else { return }
        data.append(10)
        let payload = data
        writer.async { [commands] in
            try? commands.fileHandleForWriting.write(contentsOf: payload)
        }
    }

    func launch(_ arguments: [String], receive: @escaping ([String: Any]?) -> Void) throws {
        let root = Bundle.main.bundleURL.deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        let script = root.appendingPathComponent("start_desk.sh")
        guard Bundle.main.bundleIdentifier == "ai.miniskydive.desk",
            FileManager.default.isExecutableFile(atPath: script.path)
        else {
            throw CocoaError(.fileNoSuchFile)
        }
        var env = ProcessInfo.processInfo.environment.filter {
            [
                "HOME", "TMPDIR", "USER", "LANG", "__CF_USER_TEXT_ENCODING", "ARENA_STORAGE",
                "VISION_GGUF_HOME", "DESK_PYTHON",
            ].contains($0.key)
        }
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        process.environment = env
        process.currentDirectoryURL = root
        process.executableURL = script
        process.arguments = ["--service"] + arguments
        process.standardInput = commands
        process.standardOutput = messages
        try process.run()
        DispatchQueue.global(qos: .userInitiated).async { [messages, process, commands] in
            var pending = Data()
            while true {
                let bytes = messages.fileHandleForReading.availableData
                if bytes.isEmpty { break }
                pending.append(bytes)
                while let index = pending.firstIndex(of: 10) {
                    let line = pending.prefix(upTo: index)
                    defer { pending.removeSubrange(...index) }
                    guard let object = try? JSONSerialization.jsonObject(with: line) as? [String: Any] else {
                        continue
                    }
                    DispatchQueue.main.sync { receive(object) }
                }
                if pending.count > 2_000_000 {
                    messages.fileHandleForReading.closeFile()
                    commands.fileHandleForWriting.closeFile()
                    break
                }
            }
            process.waitUntilExit()
            DispatchQueue.main.async { receive(nil) }
        }
    }
}
