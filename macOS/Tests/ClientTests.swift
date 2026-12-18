import Foundation

@main
struct ClientTests {
    @MainActor
    static func main() async throws {
        let report = Data(#"{"installed":"2.1.0","app":"2.1.0","latest":"2.2.0","checked":123,"state":"waiting"}"#.utf8)
        let pending = try JSONDecoder().decode(UpdateStatus.self, from: report)
        precondition(!pending.busy && pending.message.contains("2.2.0"))
        let recovery = try JSONDecoder().decode(UpdateStatus.self, from: Data(#"{"installed":"2.1.0","state":"rollback"}"#.utf8))
        precondition(recovery.app == nil && recovery.message.contains("wiederhergestellt"))
        let home = URL(fileURLWithPath: CommandLine.arguments[1])
        let client = Client(home: home, profile: "sample")
        precondition(Client.profiles(at: home) == ["sample"])
        precondition(!Client.valid("../other") && !Client.valid("abc\n"))
        precondition(!Client.valid(String(repeating: "a", count: 65)))
        let status = try await client.status()
        precondition(status.messages == 29 && status.fts_rows == 29 && status.profile == "sample")
        precondition(status.supports_statistics == true)
        let counts = try await client.inventory(for: status.archive_id)
        precondition(counts.rows == 29 && counts.conversations == 29 && counts.covered == 0)
        precondition(counts.sources["hermes"]?.messages == 2 && counts.sources["codex"]?.messages == 27)
        let results = try await client.search("Leuchtturm")
        precondition(results.hits.count == 2 && results.hits.allSatisfy { $0.match == .text })
        let empty = try await client.search("Qyx92843")
        precondition(empty.hits.isEmpty)
        let token = Highlight("Kekse")
        let sentence = "🍪 Schokokekse, KEKSE und Ke\u{301}kse."
        let styled = token.styled(sentence)
        precondition(String(styled.characters) == sentence)
        precondition(styled.runs.filter { $0.backgroundColor != nil }.count == 2)
        let sample = #"{"ref":"a","origin":{"source":"hermes","thread_id":"t","role":"user"},"offset":0,"content":"Gebäck","match_type":"semantic"}"#
        let suggested = try JSONDecoder().decode(Hit.self, from: Data(sample.utf8))
        precondition(suggested.match == .semantic)
        let question = results.hits.first { $0.passage.origin.role == "user" && $0.passage.origin.source == "hermes" }!
        let next = try await client.neighbors(question.passage)
        precondition(next.previous == nil && next.next?.ref == question.reply?.ref)
        let previous = try await client.neighbors(question.reply!)
        precondition(previous.previous?.ref == question.passage.ref && previous.next == nil)
        let answer = try await client.fetch(question.reply!, at: 0)
        precondition(answer.content == "Um acht an der Mole." && answer.origin.role == "assistant")
        let item = results.hits.first { $0.passage.origin.source == "codex" && $0.passage.origin.role == "user" }!.passage
        let last = try await client.search("Endmarke")
        let ending = last.hits.first!.passage
        let mark = Highlight("Endmarke")
        precondition(String(mark.preview(ending).characters).contains("Endmarke"))
        let focused = try await client.fetch(ending, at: mark.offset(ending))
        precondition(focused.content.hasSuffix("Endmarke.") && focused.content.unicodeScalars.count == 129)
        let first = try await client.fetch(item, at: 0)
        precondition(first.hasMore && first.end == 8000 && first.content.count < first.end)
        let second = try await client.fetch(item, at: first.end)
        precondition(!second.hasMore && (first.content + second.content).hasSuffix("Endmarke."))
        let stale = Passage(ref: String(item.ref.dropLast()) + (item.ref.hasSuffix("a") ? "b" : "a"),
                            origin: item.origin, offset: 0, content: item.content)
        do {
            _ = try await client.fetch(stale, at: 0)
            fatalError("Stale reference accepted")
        } catch ConnectionProblem.expired {}
        do {
            _ = try await client.search(String(repeating: "a", count: 4097))
            fatalError("Long request accepted")
        } catch ConnectionProblem.longQuery {}

        func synthetic(_ id: String, _ text: String, _ date: Int, extra: Int = 0) throws -> Hit {
            let item: [String: Any] = [
                "ref": id, "origin": ["source": "hermes", "thread_id": "sketch",
                                      "role": "user", "observed_at": date] as [String: Any],
                "offset": 0, "content": text, "match_type": "text",
                "total_chars": text.unicodeScalars.count + extra, "fingerprint": id
            ]
            return try JSONDecoder().decode(Hit.self, from: JSONSerialization.data(withJSONObject: item))
        }
        let phrase = "Wir fahren am Donnerstag zusammen mit dem Rad zum Leuchtturm"
        let original = try synthetic("original", phrase, 1)
        let quote = try synthetic("quote", "Du schriebst: " + phrase, 2)
        let longer = try synthetic("long", phrase, 3, extra: 500)
        let groups = HitGroup.collect([quote, longer, original, original])
        precondition(groups.count == 2 && groups.first?.id == original.id)
        precondition(groups.first?.members.count == 3 && groups.last?.id == longer.id)
        var tracking = MenuTracking()
        precondition(tracking.begin(mouseDown: 1.0))
        precondition(!tracking.begin(mouseDown: 1.5) && tracking.active)
        tracking.end(at: 1.501)
        precondition(!tracking.begin(mouseDown: 1.5) && !tracking.active)
        precondition(tracking.begin(mouseDown: 1.502))
        tracking.end(at: 2)
        precondition(tracking.begin(mouseDown: nil))
        tracking.end(at: 3)
        let suite = "mnemonikon-tests-" + UUID().uuidString
        let preferences = UserDefaults(suiteName: suite)!
        defer { preferences.removePersistentDomain(forName: suite) }
        let archive = Archive(home: home, defaults: preferences)
        precondition(archive.visibility == .both && archive.menuInserted)
        for option in AppVisibility.allCases {
            archive.visibilityChoice = option
            let reopened = Archive(home: home, defaults: preferences)
            precondition(reopened.visibility == option)
            precondition(reopened.menuInserted || reopened.visibility.policy == .regular)
        }
        archive.visibilityChoice = .menu
        archive.menuInserted = false
        precondition(archive.visibility == .dock)
        archive.menuInserted = true
        precondition(archive.visibility == .both)
        preferences.set("invalid", forKey: "appVisibility")
        precondition(Archive(home: home, defaults: preferences).visibility == .both)
        archive.refresh()
        while archive.refreshing { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.online)
        while archive.scanning { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.inventory?.missing == 29 && archive.missingLabel == "Ohne Vektor · 29")
        precondition(archive.queueLabel == "Automatische Indexierung aus")
        archive.searchText = "Leuchtturm"
        archive.submit()
        archive.clear()
        try await Task.sleep(for: .milliseconds(100))
        precondition(archive.results == nil && archive.selected == nil && archive.page == nil)
        archive.searchText = "Leuchtturm"
        archive.submit()
        while archive.searching || archive.loadingPage { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.page != nil)
        let initialSelection = archive.selectedReference
        archive.step(1)
        precondition(archive.selectedReference != initialSelection)
        archive.step(-1)
        precondition(archive.selectedReference == initialSelection)
        archive.select(question.passage)
        archive.selectedReference = question.reply!.ref
        while archive.loadingPage { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.page?.content == answer.content && archive.anchor?.ref == question.id)
        // Replacing the draft (even via Select All + Delete) keeps the last
        // result, selected original, source filter and highlighting together.
        archive.searchText = ""
        precondition(archive.canClearSearch && archive.resultQuery == "Leuchtturm")
        precondition(archive.page?.content == answer.content)
        archive.options.source = "codex"
        while archive.searching || archive.loadingPage { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.hits.count == 1)
        archive.select(archive.hits.first?.passage)
        while archive.loadingPage { try await Task.sleep(for: .milliseconds(10)) }
        archive.searchText = "Qyx92843"
        archive.submit()
        precondition(archive.searching && archive.hits.count == 1 && archive.options.source == "codex")
        archive.searchText = "Endmarke"
        precondition(!archive.searching && archive.resultQuery == "Leuchtturm")
        archive.submit()
        while archive.searching || archive.loadingPage { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.resultQuery == "Endmarke" && archive.page?.content == focused.content)
        precondition(archive.options.source == "codex")
        archive.searchText = "Qyx92843"
        archive.submit()
        while archive.searching { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.results?.hits.isEmpty == true && archive.page == nil && archive.selected == nil)
        archive.searchText = "Leuchtturm"
        precondition(archive.results != nil && archive.resultQuery == "Qyx92843")
        archive.submit()
        while archive.searching || archive.loadingPage { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.hits.count == 1 && archive.selected?.ref == item.ref)
        archive.clear()
        precondition(!archive.canClearSearch && archive.resultQuery.isEmpty && archive.options.source.isEmpty)
        archive.searchText = "Leuchtturm"
        archive.submit()
        while archive.searching || archive.loadingPage { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.hits.count == 2 && archive.page != nil)
        archive.searchText = "Segelprobe"
        archive.submit()
        while archive.searching || archive.loadingPage { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.hits.count == 20 && archive.results?.cursor != nil)
        let selectedBeforePaging = archive.selectedReference
        archive.loadMore()
        while archive.searching { try await Task.sleep(for: .milliseconds(10)) }
        precondition(Set(archive.hits.map(\.id)).count == 25 && archive.results?.cursor == nil)
        precondition(archive.selectedReference == selectedBeforePaging)
        archive.options = SearchOptions(source: "codex", mode: "text", role: "user", project: "Hafen")
        while archive.searching || archive.loadingPage { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.hits.count == 20)
        archive.profileChoice = "absent"
        while archive.refreshing { try await Task.sleep(for: .milliseconds(10)) }
        precondition(!archive.online && archive.results == nil && archive.query.isEmpty && archive.page == nil)
        precondition(archive.inventory == nil && !archive.missingLabel.contains("29"))
        let restored = Archive(home: home, defaults: preferences)
        precondition(restored.profile == "absent" && restored.query.isEmpty)
        restored.profileChoice = "sample"
        while restored.refreshing { try await Task.sleep(for: .milliseconds(10)) }
        precondition(restored.online && Archive(home: home, defaults: preferences).profile == "sample")
        let run = home.appendingPathComponent("run").path
        guard chmod(run, 0o755) == 0 else { fatalError() }
        defer { chmod(run, 0o700) }
        do {
            _ = try await client.status()
            fatalError("Non-private socket directory accepted")
        } catch ConnectionProblem.unsafe {}
        print("Swift client and model checks passed")
    }
}
