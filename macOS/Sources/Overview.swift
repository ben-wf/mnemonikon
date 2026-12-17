import SwiftUI

struct Overview: View {
    let archive: Archive
    let status: Status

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
                    Metric(symbol: "text.bubble", title: "Nachrichten", value: status.messages.formatted(), tint: .iris)
                    Metric(symbol: "doc.text.magnifyingglass", title: "Volltexteinträge", value: status.fts_rows.formatted(), tint: .lagoon)
                    Metric(symbol: "internaldrive", title: "Datenbank", value: archive.size.map {
                        ByteCountFormatter.string(fromByteCount: $0, countStyle: .file)
                    } ?? "–", tint: .blue)
                    .help("Dateigröße von Datenbank und Schreibprotokoll, ohne ausgelagerte Inhalte")
                }
                VStack(alignment: .leading, spacing: 10) {
                    Text("Semantische Suche").font(.headline)
                    GroupBox {
                        VStack(alignment: .leading, spacing: 13) {
                            InfoRow("Modell", value: status.embeddings == "local-e5" ?
                                           "Multilingual E5 Small" : status.embeddings == "disabled" ? "Deaktiviert" : status.embeddings)
                            if let backend = status.e5_backend {
                                InfoRow("Ausführung", value: backend == "mlx" ? "MLX · Apple GPU" : backend.uppercased())
                            }
                            if let chunks = status.indexed_chunks, let pending = status.pending_messages {
                                Divider()
                                InfoRow("Indexierte Textabschnitte", value: chunks.formatted())
                                if let covered = status.messages_with_chunks {
                                    InfoRow("Nachrichten mit Vektoren", value: covered.formatted())
                                }
                                InfoRow("Noch zu prüfen", value: pending.formatted())
                                if status.messages > 0 {
                                    ProgressView(value: Double(max(0, status.messages - pending)), total: Double(status.messages))
                                        .tint(pending == 0 ? .lagoon : .iris).accessibilityLabel("Indexierungsfortschritt")
                                }
                            }
                        }.frame(maxWidth: .infinity, alignment: .leading).monospacedDigit().padding(12)
                    }
                    if status.pending_messages != nil {
                        Text("Der Fortschritt zählt geprüfte Nachrichten. Eine Nachricht kann mehrere Textabschnitte oder keinen Vektor haben.")
                        .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    }
                }
                Connections(status: status)
            }.padding(30).frame(maxWidth: 890, alignment: .leading)
        }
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
