import Foundation

final class PressRecording {
    private let lock = NSLock()
    private var samples: Data?
    private let byteLimit = 16_000 * 2 * 20

    func begin() {
        lock.lock()
        defer { lock.unlock() }
        samples = Data()
    }

    func append(_ chunk: Data) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        guard let count = samples?.count else { return true }
        guard count + chunk.count <= byteLimit else {
            samples = nil
            return false
        }
        samples?.append(chunk)
        return true
    }

    func finish() -> Data? {
        lock.lock()
        defer { samples = nil; lock.unlock() }
        guard let samples, !samples.isEmpty else { return nil }
        return samples
    }
}
