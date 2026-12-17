import SwiftUI

/// Match whole words, ignoring case and diacritics as in the archive's unicode61 index.
/// Only the preview may abbreviate a passage. Keep originals and copy operations verbatim.
struct Highlight {
    private static let words = try! NSRegularExpression(pattern: #"[\p{L}\p{N}\p{M}]+"#)
    private let terms: Set<String>

    private static func tokens(_ text: String) -> [Range<String.Index>] {
        words.matches(in: text, range: NSRange(text.startIndex..., in: text))
            .compactMap { Range($0.range, in: text) }
    }
    private static func folded(_ word: Substring) -> String {
        word.folding(options: [.caseInsensitive, .diacriticInsensitive], locale: Locale(identifier: "en_US_POSIX"))
    }
    init(_ query: String) {
        terms = Set(Self.tokens(query).map { Self.folded(query[$0]) })
    }
    func matches(_ text: String) -> [Range<String.Index>] {
        Self.tokens(text).filter { terms.contains(Self.folded(text[$0])) }
    }
    func styled(_ text: String) -> AttributedString {
        var result = AttributedString(text)
        for match in matches(text) {
            guard let range = Range(match, in: result) else { continue }
            result[range].backgroundColor = Color.yellow.opacity(0.38)
            result[range].inlinePresentationIntent = .stronglyEmphasized
        }
        return result
    }
    func preview(_ passage: Passage) -> AttributedString {
        let text = passage.content
        let first = matches(text).first?.lowerBound ?? text.startIndex
        let start = text.index(first, offsetBy: -30, limitedBy: text.startIndex) ?? text.startIndex
        let prefix = passage.offset > 0 || start > text.startIndex ? "… " : ""
        let snippet = text[start...].prefix(300).split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
        return styled(prefix + snippet)
    }
    func offset(_ passage: Passage) -> Int {
        let text = passage.content
        guard let first = matches(text).first else { return passage.offset }
        // The wire protocol counts Python code points, not Swift grapheme clusters.
        let distance = text[..<first.lowerBound].unicodeScalars.count
        return distance > 300 ? passage.offset + distance - 120 : passage.offset
    }
}
