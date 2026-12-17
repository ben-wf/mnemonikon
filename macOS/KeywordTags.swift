// Local, stateless helper. Never put a search query in the argument list.
import Foundation
import NaturalLanguage

let input = FileHandle.standardInput.readDataToEndOfFile()
let text = try JSONDecoder().decode(String.self, from: input)
let tagger = NLTagger(tagSchemes: [.lemma, .lexicalClass])
tagger.string = text
let range = text.startIndex..<text.endIndex
tagger.setLanguage(.german, range: range)
var words = [[String]]()
tagger.enumerateTags(in: range, unit: .word, scheme: .lexicalClass,
                     options: [.omitPunctuation, .omitWhitespace]) { tag, span in
    let word = String(text[span])
    let lemma = tagger.tag(at: span.lowerBound, unit: .word, scheme: .lemma).0?.rawValue ?? word
    words.append([word, lemma, tag?.rawValue ?? ""])
    return true
}
FileHandle.standardOutput.write(try JSONEncoder().encode(words))
