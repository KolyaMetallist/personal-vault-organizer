import AppKit
import Foundation
import ImageIO
import PDFKit
import Vision

struct PageResult: Encodable {
    let kind: String
    let pageNumbers: [Int]
    let issueYears: [Int]
}

struct FileResult: Encodable {
    let path: String
    let pages: [PageResult]
    let error: String?
}

func analyze(_ image: CGImage, orientation: CGImagePropertyOrientation = .up) throws -> PageResult {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = false
    request.recognitionLanguages = ["uk-UA", "ru-RU", "en-US"]
    if #available(macOS 13.0, *) {
        request.automaticallyDetectsLanguage = true
    }
    let handler = VNImageRequestHandler(cgImage: image, orientation: orientation, options: [:])
    try handler.perform([request])
    let observations = request.results ?? []
    let lines = observations.compactMap { $0.topCandidates(1).first?.string }
    let text = lines.joined(separator: "\n").uppercased()
    let kind: String
    let identityMarkers = ["SURNAME", "GIVEN NAMES", "NATIONALITY", "ПРІЗВИЩЕ", "ПРІЗВИЩА", "ФАМИЛИЯ"]
    let markerCount = identityMarkers.filter { text.contains($0) }.count
    if text.contains("P<UKR") || text.contains("P<UKRAINE") || markerCount >= 2 {
        kind = "identity_page"
    } else if text.contains("ПАСПОРТ") && (text.contains("УКРАЇН") || text.contains("УКРАИН")) {
        kind = "cover_or_identity_page"
    } else if text.range(of: #"\bVISA\b|ВІЗА|ВИЗА"#, options: .regularExpression) != nil {
        kind = "visa"
    } else if text.range(of: #"РЕЄСТРАЦІ|РЕГИСТРАЦИ|ПРОПИСК"#, options: .regularExpression) != nil {
        kind = "registration"
    } else if text.range(of: #"\b(ENTRY|EXIT)\b|В.?ЇЗД|ВЫЕЗД"#, options: .regularExpression) != nil {
        kind = "border_stamps"
    } else {
        kind = "unknown"
    }

    var pageNumbers = Set<Int>()
    for observation in observations {
        guard let value = observation.topCandidates(1).first?.string.trimmingCharacters(in: .whitespaces),
              value.range(of: #"^\d{1,2}$"#, options: .regularExpression) != nil,
              let number = Int(value), (1...48).contains(number) else { continue }
        let box = observation.boundingBox
        if (box.minY < 0.16 || box.maxY > 0.84) && (box.minX < 0.2 || box.maxX > 0.8)
                && box.height < 0.1 {
            pageNumbers.insert(number)
        }
    }
    let pagePattern = try NSRegularExpression(pattern: #"(?i)\b(?:PAGE|СТОР|СТР)\.?\s*[:№]?\s*(\d{1,2})\b"#)
    for line in lines {
        let range = NSRange(line.startIndex..., in: line)
        for match in pagePattern.matches(in: line, range: range) {
            if let numberRange = Range(match.range(at: 1), in: line),
               let number = Int(line[numberRange]), (1...48).contains(number) {
                pageNumbers.insert(number)
            }
        }
    }

    var issueYears = Set<Int>()
    for (index, line) in lines.enumerated() {
        let upper = line.uppercased()
        guard upper.contains("ISSU") || upper.contains("ВИДАЧ") || upper.contains("ВЫДАЧ") else { continue }
        let nearby = lines[index...min(index + 3, lines.count - 1)].joined(separator: " ")
        let regex = try NSRegularExpression(pattern: #"\b(?:19|20)\d{2}\b"#)
        let range = NSRange(nearby.startIndex..., in: nearby)
        for match in regex.matches(in: nearby, range: range) {
            if let yearRange = Range(match.range, in: nearby),
               let year = Int(nearby[yearRange]), (1990...2030).contains(year) {
                issueYears.insert(year)
            }
        }
    }
    return PageResult(kind: kind, pageNumbers: pageNumbers.sorted(), issueYears: issueYears.sorted())
}

func render(_ page: PDFPage) -> CGImage? {
    let bounds = page.bounds(for: .mediaBox)
    guard bounds.width > 0, bounds.height > 0 else { return nil }
    let scale = min(3.0, 2500.0 / max(bounds.width, bounds.height))
    let width = Int(bounds.width * scale)
    let height = Int(bounds.height * scale)
    guard width > 0, height > 0,
          let context = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8,
                                  bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else { return nil }
    context.setFillColor(NSColor.white.cgColor)
    context.fill(CGRect(x: 0, y: 0, width: width, height: height))
    context.scaleBy(x: scale, y: scale)
    context.translateBy(x: -bounds.minX, y: -bounds.minY)
    page.draw(with: .mediaBox, to: context)
    return context.makeImage()
}

func process(_ path: String) -> FileResult {
    let url = URL(fileURLWithPath: path)
    do {
        if url.pathExtension.lowercased() == "pdf" {
            guard let document = PDFDocument(url: url), !document.isLocked, document.pageCount > 0 else {
                return FileResult(path: path, pages: [], error: "Cannot open PDF or PDF is locked")
            }
            var pages: [PageResult] = []
            for index in 0..<document.pageCount {
                guard let page = document.page(at: index), let image = render(page) else {
                    return FileResult(path: path, pages: [], error: "Cannot render PDF page \(index + 1)")
                }
                pages.append(try analyze(image))
            }
            return FileResult(path: path, pages: pages, error: nil)
        }
        guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
              let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
            return FileResult(path: path, pages: [], error: "Cannot open image")
        }
        let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any]
        let rawOrientation = properties?[kCGImagePropertyOrientation] as? UInt32 ?? 1
        let orientation = CGImagePropertyOrientation(rawValue: rawOrientation) ?? .up
        return FileResult(path: path, pages: [try analyze(image, orientation: orientation)], error: nil)
    } catch {
        let failure = error as NSError
        return FileResult(path: path, pages: [], error: "Local OCR failed (code \(failure.code))")
    }
}

do {
    let paths = try JSONDecoder().decode([String].self, from: FileHandle.standardInput.readDataToEndOfFile())
    let results = paths.map(process)
    let output = try JSONEncoder().encode(results)
    FileHandle.standardOutput.write(output)
} catch {
    fputs("Failed to process OCR request\n", stderr)
    exit(1)
}
