import Foundation

struct UpdateStatus: Decodable, Sendable {
    let installed: String
    let app: String?
    let latest: String?
    let checked: TimeInterval?
    let state: String

    static var directory: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".mnemonikon/updates", isDirectory: true)
    }

    static func read() -> Self? {
        guard let data = try? Data(contentsOf: directory.appendingPathComponent("status.json")) else {
            return nil
        }
        return try? JSONDecoder().decode(Self.self, from: data)
    }

    var busy: Bool { state == "checking" || state == "preparing" }

    var message: String {
        switch state {
        case "ready": "Die erste Prüfung steht aus."
        case "checking": "Suche nach einer neuen Version …"
        case "current": "Keine neuere Version verfügbar."
        case "waiting": "Version \(latest ?? "") verfügbar. Installation im Leerlauf."
        case "preparing": "Version \(latest ?? "") wird geprüft und vorbereitet …"
        case "installed": "Version \(installed) installiert."
        case "rollback": "Update fehlgeschlagen. Vorige Version wiederhergestellt."
        case "signature": "Signatur ungültig. Update abgelehnt."
        case "modified": "Lokale Änderungen gefunden. Installation ausgesetzt."
        case "incompatible": "Manuelle Aktualisierung erforderlich."
        case "recovery": "Wiederherstellung ausstehend. Bitte Dienste prüfen."
        default: "Aktualisierung fehlgeschlagen. Bitte erneut prüfen."
        }
    }

    static func requestCheck() throws {
        try Data().write(to: directory.appendingPathComponent("check"), options: .atomic)
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        task.arguments = ["kickstart", "gui/\(getuid())/local.mnemonikon.updater"]
        task.standardError = FileHandle.nullDevice
        try task.run()
        task.waitUntilExit()
        if task.terminationStatus != 0 { throw CocoaError(.executableLoad) }
    }
}
