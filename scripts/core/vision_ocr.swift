import Foundation
import ImageIO
import Vision

struct OcrResult: Encodable {
    let path: String
    let text: String
    let confidence: Double
    let error: String?
}

func recognize(_ path: String) -> OcrResult {
    let url = URL(fileURLWithPath: path)
    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
          let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
        return OcrResult(path: path, text: "", confidence: 0, error: "unreadable image")
    }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    request.recognitionLanguages = ["uk-UA", "ru-RU", "en-US", "de-DE", "fr-FR", "ro-RO"]
    if #available(macOS 13.0, *) {
        request.automaticallyDetectsLanguage = true
    }
    do {
        try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
    } catch {
        return OcrResult(path: path, text: "", confidence: 0, error: error.localizedDescription)
    }
    let candidates = (request.results ?? []).compactMap { $0.topCandidates(1).first }
    let text = candidates.map { $0.string }.joined(separator: "\n")
    let confidence = candidates.isEmpty ? 0 : candidates.map { Double($0.confidence) }.reduce(0, +) / Double(candidates.count)
    return OcrResult(path: path, text: text, confidence: confidence * 100, error: nil)
}

let results = CommandLine.arguments.dropFirst().map(recognize)
let data = try JSONEncoder().encode(results)
FileHandle.standardOutput.write(data)
