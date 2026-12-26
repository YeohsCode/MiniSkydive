// Read one in-memory view of a disposable guest. No image files, no network.
import Foundation
import Vision

let image = FileHandle.standardInput.readDataToEndOfFile()
let request = VNRecognizeTextRequest()
let languages = Array(CommandLine.arguments.dropFirst())
request.recognitionLanguages = languages.isEmpty ? ["en-US"] : languages
request.recognitionLevel = .accurate
request.usesLanguageCorrection = false
try VNImageRequestHandler(data: image).perform([request])
struct Line: Encodable {
    let text: String
    let x, y: Double
}
let lines = request.results?.compactMap { item -> Line? in
    guard let candidate = item.topCandidates(1).first else { return nil }
    return Line(text: candidate.string, x: item.boundingBox.minX, y: 1 - item.boundingBox.maxY)
} ?? []
FileHandle.standardOutput.write(try JSONEncoder().encode(lines))
