import SwiftUI

struct Overview: View {
    let archive: Archive
    let status: Status
    @State private var inventory: Inventory?
    @State private var scanFailed = false
    @State private var scanning = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 22) {
                HStack {
                    VStack(alignment: .leading, spacing: 5) {
                        HStack {
                            StateDot(archive: archive)
                            Text(archive.state).font(.title2.weight(.semibold))
                        }
                        if let updated = archive.updated {
                            Text("Profil \(status.profile) · Stand \(updated.formatted(date: .omitted, time: .standard))")
                                .foregroundStyle(.secondary)
                        }
                    }
                    Spacer()
                    Button { archive.refresh() } label: { Label("Aktualisieren", systemImage: "arrow.clockwise") }
                        .disabled(archive.refreshing)
                }
                HStack(spacing: 13) {
                    Metric(symbol: "tray.full", title: "Archivzeilen", value: status.messages.formatted(), tint: .iris)
                    Metric(symbol: "doc.text.magnifyingglass", title: "Volltexteinträge", value: status.fts_rows.formatted(), tint: .lagoon)
                    Metric(symbol: "internaldrive", title: "Datenbank", value: archive.size.map {
                        ByteCountFormatter.string(fromByteCount: $0, countStyle: .file)
                    } ?? "–", tint: .blue)
                    .help("Dateigröße von Datenbank und Schreibprotokoll, ohne ausgelagerte Inhalte")
                }
                if let current = inventory, current.archive_id == status.archive_id {
                    CountsView(data: current, databaseSize: archive.size)
                }
                if scanning {
                    HStack {
                        ProgressView().controlSize(.small)
                        Text("Gespräche und Werkzeuge werden gezählt …")
                    }.foregroundStyle(.secondary)
                } else if scanFailed {
                    Text("Statistik konnte nicht aktualisiert werden. Versuche es mit ⌘R erneut.")
                        .foregroundStyle(.secondary)
                }
                VStack(alignment: .leading, spacing: 10) {
                    Text("Laufende Indexierung").font(.headline)
                    GroupBox {
                        VStack(alignment: .leading, spacing: 12) {
                            InfoRow("Modell", value: status.embeddings == "local-e5" ?
                                    "Multilingual E5 Small" : status.embeddings == "disabled" ? "Deaktiviert" : status.embeddings)
                            if let backend = status.e5_backend {
                                InfoRow("Ausführung", value: backend == "mlx" ? "MLX · Apple GPU" : backend.uppercased())
                            }
                            if let pending = status.pending_messages {
                                InfoRow("Neue Archivzeilen in der Warteschlange", value: pending.formatted())
                            }
                            if status.supports_statistics != true, let count = status.indexed_chunks {
                                InfoRow("Indexierte Textabschnitte", value: count.formatted())
                            }
                        }.monospacedDigit().padding(12)
                    }
                    Text("Die Warteschlange erfasst nur neue Zeilen. Ältere Lücken sind in der Gesprächsabdeckung sichtbar.")
                        .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
                Connections(status: status)
            }.padding(30).frame(maxWidth: 890, alignment: .leading)
        }
        .task(id: archive.updated) {
            guard status.supports_statistics == true else { return }
            scanFailed = false
            scanning = true
            do {
                let latest = try await archive.client.inventory(for: status.archive_id)
                try Task.checkCancellation()
                inventory = latest
            } catch {
                if Task.isCancelled { return }
                scanFailed = true
            }
            scanning = false
        }
    }
}

private struct CountsView: View {
    let data: Inventory
    let databaseSize: Int64?

    private func bytes(_ size: Int64) -> String {
        ByteCountFormatter.string(fromByteCount: size, countStyle: .file)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("Gesprächsabdeckung").font(.headline)
                Spacer()
                Text(Date(timeIntervalSince1970: data.measured_at), style: .time)
                    .font(.caption).foregroundStyle(.secondary)
            }
            GroupBox {
                VStack(alignment: .leading, spacing: 12) {
                    InfoRow("Nachrichten mit E5-Vektoren",
                            value: "\(data.covered.formatted()) von \(data.conversations.formatted())")
                    if data.conversations > 0 {
                        ProgressView(value: Double(data.covered), total: Double(data.conversations))
                            .tint(.lagoon).accessibilityLabel("Gesprächsabdeckung")
                    }
                    ForEach(["hermes", "codex"], id: \.self) { source in
                        if let count = data.sources[source] {
                            InfoRow(source == "hermes" ? "Hermes" : "Codex",
                                    value: "\(count.covered.formatted()) von \(count.messages.formatted())")
                        }
                    }
                    InfoRow("Ohne E5-Vektor", value: (data.conversations - data.covered).formatted())
                }.padding(12)
            }
            Text("Gezählt werden freigegebene Textnachrichten ohne Werkzeugaufrufe und erkannte Systemmeldungen. Ein Vektor pro Nachricht genügt für die Abdeckung.")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            Text("Archivbestand").font(.headline).padding(.top, 8)
            GroupBox {
                VStack(alignment: .leading, spacing: 12) {
                    InfoRow("Gesprächsnachrichten", value: data.conversations.formatted())
                    InfoRow("Nachrichten mit Werkzeugaufrufen", value: data.calls.formatted())
                    InfoRow("Werkzeugausgaben", value: data.outputs.formatted())
                    InfoRow("Erkannte Systemmeldungen", value: data.notices.formatted())
                    InfoRow("Sonstige und leere Zeilen", value: data.other.formatted())
                    Divider()
                    InfoRow("Zusammenfassungen", value: data.summaries.formatted())
                    InfoRow("Gesprächsvektoren", value: data.conversation_chunks.formatted())
                    InfoRow("Werkzeug- und Systemvektoren", value: data.technical_chunks.formatted())
                    InfoRow("Alle Nachrichtenvektoren", value: data.indexed_chunks.formatted())
                    if let external = data.external_bytes {
                        Divider()
                        InfoRow("Ausgelagerte Dateien", value: bytes(external))
                        if let db = databaseSize {
                            InfoRow("Datenbank und ausgelagerte Dateien", value: bytes(external + db))
                        }
                    }
                }.padding(12)
            }
        }.monospacedDigit()
    }
}

struct Metric: View {
    let symbol, title, value: String
    let tint: Color
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Label(title, systemImage: symbol).foregroundStyle(tint).font(.callout.weight(.medium))
            Text(value).font(.system(size: 25, weight: .semibold, design: .rounded)).monospacedDigit()
                .lineLimit(1).minimumScaleFactor(0.7)
        }.padding(17).frame(maxWidth: .infinity, alignment: .leading)
            .background(tint.opacity(0.085), in: RoundedRectangle(cornerRadius: 16))
    }
}

struct Connections: View {
    let status: Status
    func label(_ name: String) -> String {
        switch status.deletion_sync?[name] {
        case "ok": "Aktiv"
        case "starting": "Startet"
        case "deferred": "Wird erneut versucht"
        default: "Nicht aktiviert"
        }
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Löschabgleich").font(.headline)
            GroupBox {
                VStack(spacing: 10) {
                    InfoRow("Hermes", value: label("hermes"))
                    Divider()
                    InfoRow("Codex", value: label("codex"))
                }.padding(12)
            }
        }
    }
}

struct PrivacyView: View {
    let archive: Archive
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 24) {
                Label("Dein lokales Archiv", systemImage: "lock.shield")
                    .font(.title2.weight(.semibold)).foregroundStyle(Color.iris)
                explanation("Zugriff", "Die App fragt den Mnemonikon-Dienst auf diesem Mac ab. Die Suche umfasst alle für das gewählte Profil freigegebenen Projekte. Die Auswahl der Quelle filtert nur die angezeigten Treffer.")
                explanation("Suchverlauf", "Die App führt keinen Suchverlauf. Beim Schließen des Fensters oder Wechseln des Profils werden die Suchansicht und ihre Treffer geleert. Kopierte Inhalte bleiben in der Systemzwischenablage.")
                explanation("Nachrichten entfernen", "Lösche den Chat in der jeweiligen Ursprungs-App. Bei aktivem Löschabgleich übernimmt Mnemonikon bestätigte Löschungen zeitversetzt. Archivieren allein genügt nicht. Zitate in anderen Gesprächen und Sicherungskopien können erhalten bleiben.")
                if let status = archive.status { Connections(status: status) }
                HStack {
                    Button("Suche und Treffer löschen") { archive.clear() }
                        .disabled(archive.query.isEmpty && archive.results == nil)
                    Spacer()
                    if archive.online {
                        Button("Archivstatus anzeigen") { archive.screen = .status }
                    }
                }
            }.padding(32).frame(maxWidth: 800, alignment: .leading)
        }
    }
    func explanation(_ heading: String, _ body: String) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(heading).font(.headline)
            Text(body).foregroundStyle(.secondary).lineSpacing(3).fixedSize(horizontal: false, vertical: true)
        }
    }
}

private struct InfoRow: View {
    let title, value: String
    init(_ title: String, value: String) {
        self.title = title
        self.value = value
    }
    var body: some View {
        HStack {
            Text(title)
            Spacer()
            Text(value).foregroundStyle(.secondary)
        }
    }
}
