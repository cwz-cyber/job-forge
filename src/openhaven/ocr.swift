import Foundation
import Vision

var texts: [String?] = []
for path in CommandLine.arguments.dropFirst() {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["zh-Hans", "en-US"]
    request.usesLanguageCorrection = true
    do {
        try VNImageRequestHandler(url: URL(fileURLWithPath: path), options: [:]).perform([request])
        let text = (request.results ?? []).compactMap {
            $0.topCandidates(1).first?.string
        }.joined(separator: "\n")
        texts.append(text)
    } catch {
        texts.append(nil)
    }
}
let output = try JSONEncoder().encode(texts)
FileHandle.standardOutput.write(output)
