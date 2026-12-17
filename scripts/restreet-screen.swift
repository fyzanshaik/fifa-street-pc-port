import Foundation
import CoreGraphics
import ImageIO
import Vision
import Darwin

func unit(_ value: CGFloat) -> Double {
    (Double(min(1, max(0, value))) * 10000).rounded() / 10000
}
func confidence(_ value: Float) -> Double {
    (Double(min(1, max(0, value))) * 1000).rounded() / 1000
}
struct ObservationKey: Comparable {
    let row: Int
    let minX: Double
    let midY: Double
    let width: Double
    let height: Double
    let ordinal: Int

    static func < (lhs: ObservationKey, rhs: ObservationKey) -> Bool {
        if lhs.row != rhs.row { return lhs.row > rhs.row }
        if lhs.minX != rhs.minX { return lhs.minX < rhs.minX }
        if lhs.midY != rhs.midY { return lhs.midY > rhs.midY }
        if lhs.width != rhs.width { return lhs.width < rhs.width }
        if lhs.height != rhs.height { return lhs.height < rhs.height }
        return lhs.ordinal < rhs.ordinal
    }
}
func observationKey(_ box: CGRect, ordinal: Int) -> ObservationKey {
    ObservationKey(row: Int((Double(box.midY) * 50).rounded()), minX: Double(box.minX),
                   midY: Double(box.midY), width: Double(box.width),
                   height: Double(box.height), ordinal: ordinal)
}
struct Bounds: Codable { let x, y, width, height: Double }
struct TextItem: Codable { let text: String; let confidence: Double; let bounds: Bounds }
struct Response: Codable {
    let ok: Bool; let texts: [TextItem]; let phase_hint: String
    let fail_closed: Bool; let input_authorized: Bool; let error: String?
}

func emit(_ response: Response, exitCode: Int32) -> Never {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
    FileHandle.standardOutput.write(try! encoder.encode(response))
    FileHandle.standardOutput.write(Data([0x0A]))
    exit(exitCode)
}
func fail(_ error: String) -> Never {
    emit(Response(ok: false, texts: [], phase_hint: "unknown", fail_closed: true,
                  input_authorized: false, error: error), exitCode: 1)
}
let confusable: [Character: Character] = [
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P",
    "С": "C", "Т": "T", "У": "Y", "Х": "X", "І": "I", "Ј": "J", "Ѕ": "S",
    "Α": "A", "Β": "B", "Ε": "E", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N",
    "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X", "Ϲ": "C", "İ": "I",
]
func normalize(_ text: String) -> String {
    var result = ""
    var pendingSpace = false
    for character in text.precomposedStringWithCompatibilityMapping.uppercased() {
        let folded = confusable[character] ?? character
        if folded.isASCII && (folded.isLetter || folded.isNumber) {
            if pendingSpace && !result.isEmpty { result.append(" ") }
            result.append(folded)
            pendingSpace = false
        } else {
            pendingSpace = true
        }
    }
    return result
}
let arguments = CommandLine.arguments
guard arguments.count == 2, !arguments[1].isEmpty else { fail("usage") }
let path = arguments[1]
var isDirectory: ObjCBool = false
guard FileManager.default.fileExists(atPath: path, isDirectory: &isDirectory),
      !isDirectory.boolValue,
      let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil) else {
    fail("unreadable")
}
guard CGImageSourceGetType(source) as String? == "public.png",
      CGImageSourceGetCount(source) > 0,
      let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
    fail("decode_failed")
}
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.recognitionLanguages = ["en-US"]
request.usesLanguageCorrection = false
do {
    try VNImageRequestHandler(cgImage: image, orientation: .up, options: [:]).perform([request])
} catch {
    fail("ocr_failed")
}
let observations = (request.results ?? [])
    .enumerated()
    .sorted { left, right in
        observationKey(left.element.boundingBox, ordinal: left.offset)
            < observationKey(right.element.boundingBox, ordinal: right.offset)
    }
    .map { $0.element }
var texts: [TextItem] = []
var normalized: [String] = []
var recognized: [String] = []
for observation in observations {
    guard let candidate = observation.topCandidates(1).first else { continue }
    let text = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !text.isEmpty else { continue }
    let box = observation.boundingBox
    texts.append(TextItem(text: text, confidence: confidence(candidate.confidence),
                          bounds: Bounds(x: unit(box.minX), y: unit(box.minY),
                                         width: unit(box.width), height: unit(box.height))))
    recognized.append(text)
    let part = normalize(text)
    if !part.isEmpty { normalized.append(part) }
}
let cues: [(String, [String])] = [
    ("title", ["PRESS START"]),
    ("autosave", ["AUTOSAVE INFORMATION", "AUTOSAVE"]),
    ("main_menu", ["HIT THE STREETS"]),
    ("match_type", ["SELECT MATCH TYPE"]),
    ("select_sides", ["SELECT SIDES"]),
    ("select_team", ["SELECT TEAM"]),
    ("tutorial_videos", ["TUTORIAL VIDEOS"]),
    ("loading", ["LOADING", "NOW LOADING"]),
    ("gameplay", ["1ST HALF", "2ND HALF"]),
]
let blockedPhrases = [
    "SIGN IN", "SIGNIN", "LOG IN", "LOGIN", "SIGN UP", "EA ACCOUNT", "XBOX ACCOUNT",
    "CREATE ACCOUNT", "ACCOUNT", "PASSWORD", "USERNAME", "EMAIL",
    "AGREEMENT", "EULA", "TERMS OF", "PRIVACY", "CONSENT", "AGREE", "ACCEPT", "DECLINE",
    "END USER LICENSE", "ARE YOU SURE", "DO YOU WANT TO", "YES", "NO",
    "OVERWRITE", "DELETE SAVE", "QUIT GAME", "EXIT GAME", "PARENTAL", "AGE VERIFICATION",
    "ERROR", "FAILED", "DISCONNECTED", "PURCHASE", "BUY NOW", "SUBSCRIBE",
    "UPDATE REQUIRED", "DOWNLOAD REQUIRED",
]
let haystack = " " + normalized.joined(separator: " ") + " "
func containsPhrase(_ phrase: String) -> Bool {
    haystack.contains(" \(phrase) ")
}
func number(_ token: Substring) -> Int? {
    guard !token.isEmpty, token.allSatisfy({ $0.isASCII && $0.isNumber }) else { return nil }
    return Int(token)
}
func isClock(_ part: String) -> Bool {
    let pieces = part.split(separator: " ")
    guard pieces.count == 2, pieces[0].count <= 2, pieces[1].count == 2,
          let minutes = number(pieces[0]), let seconds = number(pieces[1]),
          minutes < 100, seconds < 60 else { return false }
    return true
}
func isScore(_ part: String) -> Bool {
    let pieces = part.split(separator: " ")
    guard pieces.count == 2 else { return false }
    return pieces.allSatisfy { $0.count == 1 && number($0) != nil }
}
let blocked = recognized.contains { $0.contains("?") } || blockedPhrases.contains(where: containsPhrase)
let hasHighlights = containsPhrase("HIGHLIGHTS")
let hasRestart = containsPhrase("RESTART")
let hasTimedMatch = containsPhrase("TIMED MATCH")
let hasQuitTo = containsPhrase("QUIT TO")
let hasScore = normalized.contains(where: isScore)
let hasClock = normalized.contains(where: isClock)
let postMatchMarker = hasHighlights || hasRestart || hasTimedMatch || hasQuitTo || hasScore || hasClock
let strongPostMatch = hasHighlights && hasRestart && hasTimedMatch && hasScore && hasClock
let pauseMarkers = ["INSTANT", "REPLAY", "TIMED", "RESTART", "QUIT TO", "MATCH SETUP"]
let pauseCue = containsPhrase("PAUSED") || containsPhrase("RESUME MATCH")
    || (containsPhrase("RESUME") && containsPhrase("MATCH")
        && pauseMarkers.contains(where: containsPhrase))
var phases = blocked ? [] : cues.filter { entry in entry.1.contains(where: containsPhrase) }.map(\.0)
if !blocked {
    if pauseCue { phases.append("pause") }
    if strongPostMatch { phases.append("post_match") }
    if containsPhrase("MATCH SETUP") && !postMatchMarker && !pauseCue {
        phases.append("match_setup")
    }
}
let confidentPhase = !blocked && phases.count == 1
emit(Response(ok: true, texts: texts, phase_hint: confidentPhase ? phases[0] : "unknown",
              fail_closed: !confidentPhase, input_authorized: false, error: nil), exitCode: 0)
