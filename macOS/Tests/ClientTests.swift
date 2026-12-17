import Foundation

@main
struct ClientTests {
    @MainActor
    static func main() async throws {
        let home = URL(fileURLWithPath: CommandLine.arguments[1])
        let client = Client(home: home, profile: "sample")
        precondition(Client.profiles(at: home) == ["sample"])
        precondition(!Client.valid("../other") && !Client.valid("abc\n"))
        precondition(!Client.valid(String(repeating: "a", count: 65)))
        let status = try await client.status()
        precondition(status.messages == 4 && status.fts_rows == 4 && status.profile == "sample")
        let results = try await client.search("Leuchtturm")
        let question = results.hits.first { $0.passage.origin.role == "user" && $0.passage.origin.source == "hermes" }!
        let answer = try await client.fetch(question.reply!, at: 0)
        precondition(answer.content == "Um acht an der Mole." && answer.origin.role == "assistant")
        let item = results.hits.first { $0.passage.origin.source == "codex" && $0.passage.origin.role == "user" }!.passage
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

        let archive = Archive(home: home)
        archive.refresh()
        while archive.refreshing { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.online)
        archive.searchText = "Leuchtturm"
        archive.submit()
        archive.clear()
        try await Task.sleep(for: .milliseconds(100))
        precondition(archive.results == nil && archive.selected == nil && archive.page == nil)
        archive.searchText = "Leuchtturm"
        archive.submit()
        while archive.searching || archive.loadingPage { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.page != nil)
        archive.selectedReference = question.reply!.ref
        while archive.loadingPage { try await Task.sleep(for: .milliseconds(10)) }
        precondition(archive.page?.content == answer.content)
        archive.source = "codex"
        precondition(archive.hits.count == 1)
        archive.profileChoice = "absent"
        while archive.refreshing { try await Task.sleep(for: .milliseconds(10)) }
        precondition(!archive.online && archive.results == nil && archive.query.isEmpty && archive.page == nil)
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
