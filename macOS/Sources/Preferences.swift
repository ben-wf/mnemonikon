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
        }
        .formStyle(.grouped)
        .frame(width: 440, height: 330)
        .onAppear { archive.refresh() }
    }
}
