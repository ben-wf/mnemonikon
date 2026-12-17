import SwiftUI

extension Color {
    static let iris = Color(red: 0.335, green: 0.34, blue: 0.88)
    static let lagoon = Color(red: 0.03, green: 0.61, blue: 0.60)
}

@MainActor
final class Delegate: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        let visibility = AppVisibility.saved(in: .standard)
        if NSApp.activationPolicy() != visibility.policy {
            NSApp.setActivationPolicy(visibility.policy)
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }
}

// Do not restore search text or an open message into a later session.
private struct WindowPolicy: NSViewRepresentable {
    final class PolicyView: NSView {
        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            window?.isRestorable = false
        }
    }
    func makeNSView(context: Context) -> PolicyView { PolicyView() }
    func updateNSView(_ nsView: PolicyView, context: Context) {}
}

@main
struct Mnemonikon: App {
    @NSApplicationDelegateAdaptor(Delegate.self) var delegate
    @State private var archive = Archive(defaults: .standard)

    var body: some Scene {
        Window("Mnemonikon", id: "archive") {
            RootView(archive: archive)
        }
        .defaultSize(width: 1080, height: 685)
        .commands {
            CommandGroup(replacing: .newItem) {
                ShowArchive(archive: archive, title: "Mnemonikon öffnen")
                    .keyboardShortcut("n")
            }
            CommandGroup(after: .textEditing) {
                ShowArchive(archive: archive, title: "Gedächtnis durchsuchen", screen: .search)
                    .keyboardShortcut("f")
                Button("Suche löschen") { archive.clear() }
                    .keyboardShortcut("k", modifiers: [.command, .shift])
                Button("Status aktualisieren") { archive.refresh() }.keyboardShortcut("r")
            }
        }
        Settings {
            PreferencesView(archive: archive)
        }
        MenuBarExtra(isInserted: $archive.menuInserted) {
            Text("Mnemonikon · \(archive.state)")
            if let status = archive.status {
                Text("\(status.profile) · \(status.messages.formatted()) Archivzeilen")
                if let pending = status.pending_messages {
                    Text("\(pending.formatted()) ausstehend · \(status.e5_backend?.uppercased() ?? "E5")")
                }
            }
            if let date = archive.updated {
                Text("Stand " + date.formatted(date: .omitted, time: .standard))
            }
            Divider()
            ShowArchive(archive: archive, title: "Gedächtnis durchsuchen", screen: .search)
            ShowArchive(archive: archive, title: "Archivstatus anzeigen", screen: .status)
            Button("Status aktualisieren") { archive.refresh() }.disabled(archive.refreshing)
            Divider()
            PreferencesButton()
            Button("Mnemonikon beenden") { NSApplication.shared.terminate(nil) }
        } label: {
            Image(systemName: archive.online ? "square.3.layers.3d" : "exclamationmark.triangle")
                .accessibilityLabel("Mnemonikon · \(archive.state)")
        }
    }
}

struct ShowArchive: View {
    let archive: Archive
    let title: String
    var screen: Screen?
    @Environment(\.openWindow) private var open

    var body: some View {
        Button(title) {
            if let screen { archive.screen = screen }
            open(id: "archive")
            NSApp.activate(ignoringOtherApps: true)
            if screen == .search { archive.focusRequest += 1 }
            if screen == .status { archive.refresh() }
        }
    }
}

struct StateDot: View {
    var archive: Archive
    var body: some View {
        Circle().fill(archive.online ? (archive.status?.e5_backend == "offline" ? .orange : .green)
                      : archive.refreshing ? .orange : Color.secondary)
            .frame(width: 8, height: 8).accessibilityHidden(true)
    }
}

struct RootView: View {
    @Bindable var archive: Archive

    var body: some View {
        NavigationSplitView {
            VStack(spacing: 0) {
                HStack(spacing: 8) {
                    Image(nsImage: NSApp.applicationIconImage).resizable().frame(width: 39, height: 39)
                    Text("Mnemonikon").font(.headline)
                    Spacer()
                }.padding(.horizontal, 12).padding(.bottom, 14)
                VStack(spacing: 4) {
                    ForEach(Screen.allCases, id: \.self) { tab in
                        let active = tab == archive.screen
                        Button {
                            archive.screen = tab
                            if tab == .search { archive.focusRequest += 1 }
                            if tab == .status && (archive.updated?.timeIntervalSinceNow ?? -600) < -30 {
                                archive.refresh()
                            }
                        } label: {
                            HStack(spacing: 10) {
                                Image(systemName: tab.symbol).frame(width: 19).foregroundStyle(Color.iris)
                                Text(tab.rawValue).fontWeight(active ? .semibold : .regular)
                                Spacer()
                            }.padding(.horizontal, 12).frame(height: 37)
                                .background(active ? Color.iris.opacity(0.14) : .clear,
                                            in: RoundedRectangle(cornerRadius: 10))
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .accessibilityAddTraits(active ? .isSelected : [])
                    }
                }.padding(.horizontal, 10)
                Spacer()
                VStack(alignment: .leading, spacing: 9) {
                    Divider()
                    HStack {
                        StateDot(archive: archive)
                        Text(archive.state).font(.callout.weight(.medium))
                        Spacer()
                        Button { archive.refresh() } label: { Image(systemName: "arrow.clockwise") }
                            .buttonStyle(.borderless).disabled(archive.refreshing)
                            .help("Status aktualisieren (⌘R)")
                    }
                    PreferencesButton().buttonStyle(.borderless).font(.callout)
                }.padding(16)
            }.navigationSplitViewColumnWidth(min: 186, ideal: 205, max: 260)
        } detail: {
            Group {
                switch archive.screen {
                case .search:
                    if archive.online { SearchView(archive: archive) }
                    else { Disconnected(archive: archive) }
                case .status:
                    if let status = archive.status { Overview(archive: archive, status: status) }
                    else { Disconnected(archive: archive) }
                case .privacy: PrivacyView(archive: archive)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background(Color(nsColor: .windowBackgroundColor))
            .navigationTitle(archive.screen.rawValue)
            .toolbar {
                if archive.refreshing { ProgressView().controlSize(.small) }
                if archive.screen == .search, !archive.query.isEmpty {
                    Button { archive.clear() } label: { Label("Suche löschen", systemImage: "eraser") }
                        .help("Suchtext und Treffer aus dem Fenster entfernen (⇧⌘K)")
                }
            }
        }
        .tint(.iris)
        .frame(minWidth: 890, minHeight: 535)
        .background(WindowPolicy())
        .onAppear {
            archive.refresh()
            archive.startMonitoring()
        }
        .onDisappear { archive.clear() }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            if (archive.updated?.timeIntervalSinceNow ?? -600) < -120 { archive.refresh() }
        }
    }
}

struct Disconnected: View {
    let archive: Archive
    var body: some View {
        VStack(spacing: 15) {
            if archive.refreshing { ProgressView() }
            else { Image(systemName: "bolt.horizontal.circle").font(.system(size: 42)).foregroundStyle(.secondary) }
            Text(archive.state).font(.title2.bold())
            if !archive.refreshing {
                Text(archive.connectionError ?? (archive.profiles.isEmpty
                    ? "Starte den lokalen Mnemonikon-Dienst und aktualisiere die Profilliste."
                    : "Wähle in den Einstellungen ein lokales Profil."))
                    .foregroundStyle(.secondary).multilineTextAlignment(.center).frame(maxWidth: 380)
                HStack {
                    PreferencesButton()
                    Button("Erneut prüfen") { archive.refresh() }
                }.controlSize(.large)
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}
