import SwiftUI

struct PreferencesButton: View {
    @Environment(\.openSettings) private var openSettings

    var body: some View {
        Button {
            NSApp.activate(ignoringOtherApps: true)
            openSettings()
        } label: {
            Label("Einstellungen …", systemImage: "gearshape")
        }
    }
}

struct PreferencesView: View {
    @Bindable var archive: Archive

    var body: some View {
        Form {
            Section("Darstellung") {
                Picker("App anzeigen", selection: $archive.visibilityChoice) {
                    ForEach(AppVisibility.allCases, id: \.self) { option in
                        Text(option.title).tag(option)
                    }
                }.pickerStyle(.radioGroup)
            }
            Section("Lokales Archiv") {
                HStack {
                    Picker("Profil", selection: $archive.profileChoice) {
                        if !archive.profiles.contains(archive.profile) {
                            Text(archive.profile.isEmpty ? "Auswählen" : "\(archive.profile) (offline)")
                                .tag(archive.profile)
                        }
                        ForEach(archive.profiles, id: \.self) { Text($0).tag($0) }
                    }.disabled(archive.profiles.isEmpty)
                    Button { archive.refresh() } label: { Image(systemName: "arrow.clockwise") }
                        .buttonStyle(.borderless).disabled(archive.refreshing)
                        .help("Profile aktualisieren")
                }
                Text("Ein Profilwechsel leert das Suchfeld und die angezeigten Treffer. Die Auswahl gilt nur für diese App.")
                    .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            UpdateSection()
        }
        .formStyle(.grouped)
        .frame(width: 470, height: 515)
        .onAppear { archive.refresh() }
    }
}

private struct UpdateSection: View {
    @State private var update = UpdateStatus.read()
    @State private var failed = false
    @State private var requesting = false
    private let version = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "–"

    var body: some View {
        Section("Aktualisierungen") {
            HStack {
                Text("App \(version)")
                if let update {
                    Text("Dienst \(update.installed)").foregroundStyle(.secondary)
                    Spacer()
                    Button("Jetzt prüfen") {
                        requesting = true
                        Task {
                            failed = await Task.detached {
                                do { try UpdateStatus.requestCheck(); return false }
                                catch { return true }
                            }.value
                            requesting = false
                        }
                    }.disabled(requesting || update.busy)
                }
            }
            if let update {
                VStack(alignment: .leading, spacing: 4) {
                    Text(failed ? "Update-Dienst nicht erreichbar." : update.message)
                    if let app = update.app, app != version {
                        Text("App \(app) ist bereit. Zum Wechseln die App beenden und neu öffnen.")
                    }
                    if let checked = update.checked {
                        Text("Letzte Prüfung: \(Date(timeIntervalSince1970: checked).formatted(date: .abbreviated, time: .shortened))")
                            .foregroundStyle(.secondary)
                    }
                }.font(.callout).fixedSize(horizontal: false, vertical: true)
            } else {
                Text("Automatische Updates sind nicht eingerichtet.").foregroundStyle(.secondary)
            }
            Link("Releases auf GitHub", destination: URL(string: "https://github.com/ben-wf/mnemonikon/releases")!)
        }
        .task {
            while !Task.isCancelled {
                update = UpdateStatus.read()
                try? await Task.sleep(for: .seconds(2))
            }
        }
    }
}
