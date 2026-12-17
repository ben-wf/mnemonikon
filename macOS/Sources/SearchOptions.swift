import Foundation

struct SearchOptions: Equatable, Sendable {
    var source = ""
    var mode = "auto"
    var role = ""
    var project = ""
    var from: Date?
    var through: Date?

    var hasFilters: Bool { !role.isEmpty || !project.isEmpty || from != nil || through != nil }

    var parameters: [String: any Sendable] {
        var params: [String: any Sendable] = [
            "source": source, "mode": mode, "role": role,
            "project": project.trimmingCharacters(in: .whitespacesAndNewlines)
        ]
        let local = Calendar.current
        if let from { params["since"] = local.startOfDay(for: from).timeIntervalSince1970 }
        if let through, let next = local.date(byAdding: .day, value: 1, to: local.startOfDay(for: through)) {
            params["until"] = next.timeIntervalSince1970
        }
        return params
    }
}

struct HitGroup: Identifiable {
    var members: [Hit]
    var id: String { members[0].id }

    // Only compare full short messages. Two long originals with the same
    // preview may have different conclusions, so require a complete digest.
    private static func words(_ hit: Hit) -> [String] {
        let p = hit.passage
        guard p.offset == 0, hit.length == p.content.unicodeScalars.count else { return [] }
        return p.content.lowercased().split { !$0.isLetter && !$0.isNumber }.map(String.init)
    }

    private static func similar(_ a: [String], _ b: [String]) -> Bool {
        guard min(a.count, b.count) >= 8 else { return false }
        let (short, long) = a.count < b.count ? (a, b) : (b, a)
        if long.count <= short.count * 2 && long.contains(short) { return true }
        guard short.count >= 16, short.count * 10 >= long.count * 9 else { return false }
        return short.difference(from: long).count * 10 <= short.count * 2
    }

    static func collect(_ hits: [Hit]) -> [HitGroup] {
        var groups: [HitGroup] = []
        var texts: [[String]] = []
        var exact: [String: Int] = [:]
        var byPhrase: [ArraySlice<String>: [Int]] = [:]
        for hit in hits {
            let text = words(hit)
            // Candidate groups must share a run of three words. This also
            // avoids running a diff against every previously loaded result.
            let phrases = Set((0..<max(0, text.count - 2)).map { text[$0...($0 + 2)] })
            let index = hit.fingerprint.flatMap { exact[$0] } ??
                Set(phrases.flatMap { byPhrase[$0] ?? [] }).sorted().first { i in
                groups[i].members[0].match == hit.match && similar(text, texts[i])
            }
            if let index {
                groups[index].members.append(hit)
            } else {
                for phrase in phrases { byPhrase[phrase, default: []].append(groups.count) }
                texts.append(text)
                groups.append(HitGroup(members: [hit]))
            }
            if let hash = hit.fingerprint { exact[hash] = index ?? (groups.count - 1) }
        }
        for i in groups.indices where groups[i].members.count > 1 {
            groups[i].members.sort {
                if $0.match != $1.match { return $0.match.priority < $1.match.priority }
                return ($0.passage.origin.observed_at ?? .infinity) < ($1.passage.origin.observed_at ?? .infinity)
            }
        }
        return groups
    }
}
