import AppKit
import Observation

enum AppVisibility: String, CaseIterable {
    case both, dock, menu
    var title: String {
        switch self {
        case .both: "Dock und Menüleiste"
        case .dock: "Nur Dock"
        case .menu: "Nur Menüleiste"
        }
    }

    var policy: NSApplication.ActivationPolicy { self == .menu ? .accessory : .regular }
    var hasMenu: Bool { self != .dock }

    static func saved(in defaults: UserDefaults?) -> Self {
        Self(rawValue: defaults?.string(forKey: "appVisibility") ?? "") ?? .both
    }
}

enum Screen: String, CaseIterable {
    case search = "Suche", status = "Archivstatus", privacy = "Datenschutz"
    var symbol: String {
        switch self {
        case .search: "magnifyingglass"
        case .status: "chart.bar.xaxis"
        case .privacy: "lock.shield"
        }
    }
}

@MainActor @Observable
final class Archive {
    var screen: Screen = .search
    var profiles: [String]
    private(set) var profile: String
    let home: URL
    private let defaults: UserDefaults?
    private(set) var visibility: AppVisibility

    var visibilityChoice: AppVisibility {
        get { visibility }
        set {
            guard newValue != visibility else { return }
            // Restore the Dock before allowing removal of the last menu item.
            let chosen: AppVisibility
            if let app = NSApp, app.activationPolicy() != newValue.policy {
                let keyWindow = app.keyWindow
                chosen = app.setActivationPolicy(newValue.policy) ? newValue : .both
                if let keyWindow {
                    Task { @MainActor in
                        guard keyWindow.isVisible else { return }
                        app.activate(ignoringOtherApps: true)
                        keyWindow.makeKeyAndOrderFront(nil)
                    }
                }
            } else {
                chosen = newValue
            }
            visibility = chosen
            defaults?.set(chosen.rawValue, forKey: "appVisibility")
        }
    }

    var menuInserted: Bool {
        get { visibility.hasMenu }
        set {
            // macOS may also remove a menu extra when dragged out of the bar.
            if newValue != visibility.hasMenu { visibilityChoice = newValue ? .both : .dock }
        }
    }
    private(set) var status: Status?
    private(set) var inventory: Inventory?
    private(set) var scanning = false
    private(set) var scanFailed = false
    @ObservationIgnored private var scan: Task<Void, Never>?

    private func forgetCounts() {
        scan?.cancel()
        inventory = nil
        scanning = false
        scanFailed = false
    }

    func requestCounts(force: Bool = false) {
        guard let status, status.supports_statistics == true, !scanning else { return }
        if !force, let inventory, Date().timeIntervalSince1970 - inventory.measured_at < 30 { return }
        let endpoint = client
        scanning = true
        scanFailed = false
        scan = Task {
            do {
                let latest = try await endpoint.inventory(for: status.archive_id)
                try Task.checkCancellation()
                inventory = latest
            } catch {
                if Task.isCancelled { return }
                scanFailed = true
            }
            scanning = false
        }
    }

    var missingLabel: String {
        if scanFailed { return "Gesprächsabdeckung nicht verfügbar" }
        if let inventory { return "Ohne E5-Vektor · " + inventory.missing.formatted() }
        return scanning ? "Gesprächsabdeckung wird ermittelt …" : "Gesprächsabdeckung unbekannt"
    }

    var queueLabel: String {
        guard let pending = status?.pending_messages else { return "Automatische Indexierung aus" }
        return "Neue Zeilen in der Warteschlange · " + pending.formatted()
    }
    private(set) var updated: Date?
    private(set) var size: Int64?
    private(set) var connectionError: String?
    private(set) var refreshing = false
    private(set) var query = ""
    // The draft can change while the last search and its original are still visible.
    private(set) var resultQuery = ""
    var canClearSearch: Bool { !query.isEmpty || results != nil }
    var source = ""
    private(set) var results: Results?
    private(set) var searchError: String?
    private(set) var searching = false
    private(set) var selected: Passage?
    private(set) var page: Page?
    private(set) var pageError: String?
    private(set) var loadingPage = false
    private(set) var pageOffset = 0
    var focusRequest = 0
    @ObservationIgnored private var monitor: Task<Void, Never>?
    @ObservationIgnored private var lastCheck: Date?
    @ObservationIgnored private var lastSocket: UInt64?
    @ObservationIgnored private var health: Task<Void, Never>?
    @ObservationIgnored private var lookup: Task<Void, Never>?
    @ObservationIgnored private var detail: Task<Void, Never>?

    init(home: URL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".mnemonikon"),
         defaults: UserDefaults? = nil) {
        self.defaults = defaults
        visibility = AppVisibility.saved(in: defaults)
        self.home = home
        let available = Client.profiles(at: home)
        profiles = available
        if let saved = defaults?.string(forKey: "selectedProfile"), Client.valid(saved) {
            // Keep a saved but offline profile. Never switch silently to a different archive.
            profile = saved
        } else {
            profile = available.count == 1 ? available[0] : ""
        }
    }

    var client: Client { Client(home: home, profile: profile) }
    var online: Bool { status != nil }
    var state: String {
        if profile.isEmpty { return profiles.isEmpty ? "Kein Profil" : "Profil auswählen" }
        if refreshing && !online { return "Verbinden …" }
        if !online { return "Nicht verbunden" }
        if status?.e5_backend == "offline" { return "E5 offline" }
        if let n = status?.pending_messages, n > 0 { return "Indexierung läuft" }
        return "Verbunden"
    }
    var hits: [Hit] {
        (results?.hits ?? []).filter { source.isEmpty || $0.passage.origin.source == source }
            .sorted { $0.match == .text && $1.match == .semantic }
    }
    var trimmed: String { query.trimmingCharacters(in: .whitespacesAndNewlines) }

    // Writable key paths keep SwiftUI from having to adapt an actor-isolated
    // method reference to a Binding setter on older Swift 6 compilers.
    var profileChoice: String {
        get { profile }
        set { if newValue != profile { choose(newValue) } }
    }
    var searchText: String {
        get { query }
        set {
            guard newValue != query else { return }
            query = newValue
            lookup?.cancel()
            searching = false
            searchError = nil
        }
    }
    var selectedReference: String {
        get { selected?.ref ?? "" }
        set {
            guard newValue != selected?.ref else { return }
            for hit in hits {
                if hit.id == newValue { select(hit.passage); return }
                if let reply = hit.reply, reply.ref == newValue { select(reply); return }
            }
        }
    }

    // A status request counts index rows. Avoid competing with interactive
    // searches by checking the socket inode between infrequent refreshes.
    func startMonitoring() {
        guard monitor == nil else { return }
        monitor = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(15))
                guard let self else { return }
                let changed = self.lastSocket != self.client.socketIdentity
                let interval: TimeInterval = self.online ? 300 : 60
                if changed || (self.lastCheck?.timeIntervalSinceNow ?? -600) < -interval {
                    self.refresh()
                }
            }
        }
    }

    func choose(_ name: String) {
        health?.cancel()
        forgetCounts()
        refreshing = false
        clear()
        profile = name
        defaults?.set(name, forKey: "selectedProfile")
        status = nil
        connectionError = nil
        updated = nil
        size = nil
        refresh()
    }

    func refresh() {
        guard !refreshing else { return }
        lastCheck = Date()
        profiles = Client.profiles(at: home)
        if profile.isEmpty, profiles.count == 1 { profile = profiles[0] }
        guard !profile.isEmpty else { return }
        lastSocket = client.socketIdentity
        refreshing = true
        let endpoint = client
        health = Task {
            do {
                let value = try await endpoint.status()
                guard !Task.isCancelled else { return }
                if let old = status, old.archive_id != value.archive_id {
                    clear()
                    forgetCounts()
                }
                status = value
                size = endpoint.databaseSize()
                updated = Date()
                connectionError = nil
                if screen == .status || menuInserted { requestCounts(force: true) }
            } catch {
                guard !Task.isCancelled else { return }
                status = nil
                forgetCounts()
                clear()
                connectionError = error.localizedDescription
            }
            refreshing = false
        }
    }

    func clear() {
        query = ""
        resetResults()
    }
    private func resetResults() {
        lookup?.cancel()
        results = nil
        resultQuery = ""
        source = ""
        searchError = nil
        searching = false
        select(nil)
    }
    func submit() {
        guard online, !trimmed.isEmpty, !searching else { return }
        searchError = nil
        searching = true
        let endpoint = client, text = trimmed
        lookup = Task {
            do {
                let value = try await endpoint.search(text)
                guard !Task.isCancelled else { return }
                resultQuery = text
                results = value
                select(hits.first?.passage)
            } catch {
                guard !Task.isCancelled else { return }
                resetResults()
                searchError = error.localizedDescription
            }
            searching = false
        }
    }
    func select(_ passage: Passage?, offset: Int? = nil) {
        detail?.cancel()
        selected = passage
        page = nil
        pageError = nil
        loadingPage = passage != nil
        guard let passage else { return }
        let start = offset ?? Highlight(resultQuery).offset(passage)
        pageOffset = start
        let endpoint = client
        detail = Task {
            do {
                let value = try await endpoint.fetch(passage, at: start)
                guard !Task.isCancelled else { return }
                page = value
            } catch {
                guard !Task.isCancelled else { return }
                if error as? ConnectionProblem == .expired {
                    resetResults()
                    searchError = error.localizedDescription
                    return
                }
                pageError = error.localizedDescription
            }
            loadingPage = false
        }
    }
    func copy(_ text: String) {
        let board = NSPasteboard.general
        board.clearContents()
        board.setString(text, forType: .string)
    }
}
