import Foundation
import Vision

var results: [[String]] = []
for path in CommandLine.arguments.dropFirst() {
    let request = VNDetectBarcodesRequest()
    request.symbologies = [.qr]
    do {
        try VNImageRequestHandler(url: URL(fileURLWithPath: path), options: [:]).perform([request])
        results.append((request.results ?? []).compactMap { $0.payloadStringValue })
    } catch {
        results.append([])
    }
}
let output = try JSONEncoder().encode(results)
FileHandle.standardOutput.write(output)
