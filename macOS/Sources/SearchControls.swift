import SwiftUI

struct SearchControls: View {
    @Bindable var archive: Archive
    @State private var showFilters = false

    var body: some View {
        HStack(spacing: 12) {
            Picker("Herkunft", selection: $archive.options.source) {
                Text("Alle").tag("")
                Text("Hermes").tag("hermes")
                Text("Codex").tag("codex")
            }.pickerStyle(.segmented).labelsHidden().frame(width: 232)
            Spacer()
            Picker("Suchmodus", selection: $archive.options.mode) {
                Text("Automatisch").tag("auto")
                Text("Worttreffer").tag("text")
                Text("Semantisch").tag("semantic")
            }.labelsHidden().frame(width: 150)
            Button {
                showFilters = true
            } label: {
                Label("Filter", systemImage: archive.options.hasFilters
                      ? "line.3.horizontal.decrease.circle.fill" : "line.3.horizontal.decrease.circle")
            }
            .tint(archive.options.hasFilters ? Color.iris : .secondary)
            .popover(isPresented: $showFilters, arrowEdge: .bottom) {
                FilterPanel(archive: archive, draft: archive.options)
            }
        }
        .padding(.horizontal, 28).padding(.bottom, 14)
    }
}

private struct FilterPanel: View {
    let archive: Archive
    @State var draft: SearchOptions
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("Suche eingrenzen").font(.headline)
            Picker("Sprecher", selection: $draft.role) {
                Text("Alle").tag("")
                Text("Du").tag("user")
                Text("Assistent").tag("assistant")
            }.pickerStyle(.segmented)
            TextField("Projekt oder Teil des Pfads", text: $draft.project)
            dateRow("Von", $draft.from)
            dateRow("Bis", $draft.through)
            HStack {
                Button("Zurücksetzen") {
                    draft.role = ""
                    draft.project = ""
                    draft.from = nil
                    draft.through = nil
                }
                Spacer()
                Button("Anwenden") {
                    archive.options = draft
                    dismiss()
                }
                .keyboardShortcut(.defaultAction)
                .disabled(Calendar.current.compare(draft.from ?? .distantPast,
                                                   to: draft.through ?? .distantFuture,
                                                   toGranularity: .day) == .orderedDescending)
            }
        }.frame(width: 315).padding(20)
    }

    private func dateRow(_ title: String, _ date: Binding<Date?>) -> some View {
        HStack {
            Toggle(title, isOn: Binding(get: { date.wrappedValue != nil },
                                        set: { date.wrappedValue = $0 ? Date.now : nil }))
            Spacer()
            DatePicker(title, selection: Binding(get: { date.wrappedValue ?? Date.now },
                                                  set: { date.wrappedValue = $0 }),
                       displayedComponents: .date)
                .labelsHidden().disabled(date.wrappedValue == nil)
        }
    }
}
