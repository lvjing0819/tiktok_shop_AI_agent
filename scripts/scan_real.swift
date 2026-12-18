import Foundation
import Vision

// Feed one uid and a representative frame sheet per line, tab separated.
while let line = readLine() {
    autoreleasepool {
        let cols = line.split(separator: "\t")
        guard cols.count == 2 else { return }
        let face = VNDetectFaceRectanglesRequest()
        let ocr = VNRecognizeTextRequest()
        ocr.recognitionLanguages = ["zh-Hans", "en-US", "es-ES"]
        face.usesCPUOnly = true
        ocr.usesCPUOnly = true
        ocr.usesLanguageCorrection = false
        do {
            try VNImageRequestHandler(url: URL(fileURLWithPath: String(cols[1]))).perform([face, ocr])
            let words = (ocr.results ?? []).compactMap { $0.topCandidates(1).first }.filter { $0.confidence > 0.6 }.map { $0.string }.joined(separator: " ")
            print(cols[0], face.results?.count ?? 0, words, separator: "\t")
        } catch { fputs("failed \(cols[0]) \(error)\n", stderr) }
    }
}
