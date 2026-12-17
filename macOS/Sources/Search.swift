import SwiftUI

struct SearchView: View {
    @Bindable var archive: Archive
    @FocusState private var focused: Bool

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                TextField("Suchbegriff oder Frage", text: $archive.searchText).textFieldStyle(.plain)
                    .focused($focused)
                    .onSubmit { search() }
                    .onKeyPress(.downArrow) {
                        guard !archive.hits.isEmpty else { return .ignored }
                        archive.listRequest += 1
                        return .handled
                    }
                    .disableAutocorrection(true)
                    .onExitCommand { archive.clear() }
                Button {
                    archive.clear()
                    focused = true
                } label: { Image(systemName: "xmark.circle.fill") }
                    .buttonStyle(.plain).foregroundStyle(.secondary).help("Suche löschen")
                    .disabled(!archive.canClearSearch).opacity(archive.canClearSearch ? 1 : 0)
                    .accessibilityHidden(!archive.canClearSearch)
                Button { search() } label: {
                    Group {
                        if archive.searching {
                            ProgressView().controlSize(.small)
                        } else {
                            Image(systemName: "arrow.right").font(.body.bold())
                        }
                    }.frame(width: 22, height: 24)
                }.buttonStyle(.borderedProminent).disabled(archive.trimmed.isEmpty || archive.searching)
                    .help("Suchen (↩)")
            }
            .font(.system(size: 16)).padding(.leading, 17).padding(.trailing, 9).padding(.vertical, 9)
            .background(.background, in: RoundedRectangle(cornerRadius: 16))
            .overlay(RoundedRectangle(cornerRadius: 16).stroke(focused ? Color.iris : Color.secondary.opacity(0.3),
                                                           lineWidth: focused ? 1.6 : 1))
            .shadow(color: .black.opacity(0.055), radius: 8, y: 3)
            .padding(.horizontal, 28).padding(.vertical, 16)
            SearchControls(archive: archive)
            Divider()
            content.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .center)
        }
        .onAppear { focused = true }
        .onChange(of: archive.focusRequest) { focused = true }
    }

    @ViewBuilder
    private var content: some View {
        if let result = archive.results {
            ResultsView(archive: archive, result: result)
        } else if let problem = archive.searchError {
            VStack {
                Text(problem).foregroundStyle(.secondary)
                Button("Erneut suchen") { search() }.padding()
            }
        } else if archive.searching {
            Text("Durchsuche das Archiv …").foregroundStyle(.secondary)
        } else {
            VStack(spacing: 0) {
                Image(nsImage: NSApp.applicationIconImage).resizable().frame(width: 92, height: 92)
                    .shadow(color: Color.iris.opacity(0.13), radius: 16, y: 7)
                Text("Gedächtnis durchsuchen").font(.system(size: 28, weight: .semibold))
                    .padding(.top, 14)
                Text("Finde eine Nachricht mit Stichworten oder einer Frage.")
                    .foregroundStyle(.secondary).font(.title3).padding(.top, 6)
                Label("Lokales Archiv · \(archive.status?.messages.formatted() ?? "–") Archivzeilen",
                      systemImage: "lock").foregroundStyle(.secondary).font(.callout).padding(.top, 24)
            }
        }
    }

    private func search() {
        archive.submit()
        focused = true
    }
}

struct ResultsView: View {
    @Bindable var archive: Archive
    let result: Results
    @FocusState private var listFocused: Bool
    @FocusState private var originalFocused: Bool

    @ViewBuilder
    private func row(_ hit: Hit) -> some View {
        let item = hit.passage
        Button { archive.select(item); listFocused = true } label: {
            HitView(item: item, query: archive.resultQuery,
                    selected: archive.anchor?.ref == item.ref, reply: hit.reply != nil)
        }.buttonStyle(.plain).id(item.ref)
    }

    @ViewBuilder
    private func section(_ kind: Hit.Match, _ title: String) -> some View {
        let groups = archive.groups.filter { $0.members[0].match == kind }
        if !groups.isEmpty {
            Text("\(title) · \(groups.count)").font(.callout.weight(.semibold))
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 12).padding(.vertical, 8)
            if kind == .semantic {
                Text("Ähnliche Inhalte können andere Wörter verwenden.")
                    .font(.caption).foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 12).padding(.bottom, 4)
            }
            ForEach(groups) { group in
                row(group.members[0])
                if group.members.count > 1 {
                    let count = group.members.count - 1
                    let open = archive.expanded.contains(group.id)
                    Button {
                        if open {
                            archive.expanded.remove(group.id)
                            if group.members.dropFirst().contains(where: { $0.id == archive.anchor?.ref }) {
                                archive.select(group.members[0].passage)
                            }
                        } else {
                            archive.expanded.insert(group.id)
                        }
                    } label: {
                        Label(count == 1 ? "Eine weitere Fundstelle" : "\(count) weitere Fundstellen",
                              systemImage: open ? "chevron.down" : "chevron.right")
                    }.buttonStyle(.borderless).font(.callout).padding(.bottom, 6)
                    if open {
                        ForEach(group.members.dropFirst()) { hit in
                            row(hit).padding(.leading, 14)
                        }
                    }
                }
            }
        }
    }

    private var list: some View {
        ScrollViewReader { reader in
            ScrollView {
                LazyVStack(spacing: 4) {
                    section(.text, "Worttreffer")
                    section(.semantic, "Semantische Vorschläge")
                    section(.keyword, "Weitere Schlüsselworttreffer")
                    if let problem = archive.moreError {
                        Text(problem).foregroundStyle(.secondary)
                        Button("Suche wiederholen") { archive.submit() }
                    } else if result.cursor != nil {
                        Button(archive.loadingMore ? "Lade …" : "Weitere Treffer laden") {
                            archive.loadMore()
                        }.disabled(archive.searching).padding()
                    } else if result.truncated {
                        Text("Suchgrenze erreicht. Bitte grenze die Suche weiter ein.").font(.callout)
                    }
                }.padding(9)
            }
            .id(archive.resultQuery)
            .focusable().focused($listFocused)
            .onChange(of: archive.anchor?.ref) {
                if let ref = archive.anchor?.ref { reader.scrollTo(ref) }
            }
            .onChange(of: archive.listRequest) { listFocused = true }
            .onKeyPress(.downArrow) { archive.step(1); return .handled }
            .onKeyPress(.upArrow) { archive.step(-1); return .handled }
            .onKeyPress(.return) { originalFocused = true; return .handled }
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text("Für „\(archive.resultQuery)“").lineLimit(1).truncationMode(.middle)
                    .help(archive.resultQuery)
                Spacer()
                if result.degraded {
                    Label("Semantik nicht verfügbar", systemImage: "exclamationmark.triangle")
                        .foregroundStyle(.orange)
                }
                let count = archive.hits.count
                Text(count == 1 ? "1 Fundstelle" : "\(count) Fundstellen")
                    .help("Anzahl der bisher geladenen Nachrichten einschließlich Wiederholungen.")
            }.foregroundStyle(.secondary).font(.callout)
                .padding(.horizontal, 28).padding(.vertical, 9)
            Divider()
            if archive.hits.isEmpty {
                ContentUnavailableView {
                    Label(archive.options.mode == "semantic" && result.degraded
                          ? "Suche nicht verfügbar" : "Keine Treffer", systemImage: "magnifyingglass")
                } description: {
                    Text(archive.options.mode == "semantic" && result.degraded
                         ? "Die semantische Suche ist gerade nicht verfügbar."
                         : "Prüfe die Schreibweise oder versuche eine kürzere Frage.")
                } actions: {
                    if archive.options != SearchOptions() {
                        Button("Alle Quellen und Filter zurücksetzen") { archive.options = SearchOptions() }
                    } else if archive.resultQuery.hasPrefix("\"") && archive.resultQuery.hasSuffix("\"") {
                        Button("Ohne Anführungszeichen suchen") {
                            archive.searchText = archive.resultQuery.trimmingCharacters(in: CharacterSet(charactersIn: "\""))
                            archive.submit()
                        }
                    } else {
                        Button("Suchtext bearbeiten") { archive.focusRequest += 1 }
                    }
                }.frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                HSplitView {
                    list.frame(minWidth: 235, idealWidth: 300, maxWidth: 375)
                    OriginalView(archive: archive).frame(minWidth: 355, maxWidth: .infinity)
                        .focusable().focused($originalFocused)
                        .onKeyPress(.escape) { listFocused = true; return .handled }
                }
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
    }
}

struct HitView: View {
    let item: Passage
    let query: String
    let selected, reply: Bool
    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack {
                Source(origin: item.origin)
                Spacer()
                if reply { Image(systemName: "bubble.left.and.bubble.right").help("Mit zugehöriger Antwort") }
                Text(item.origin.speaker)
            }.font(.callout).foregroundStyle(.secondary)
            Text(Highlight(query).preview(item))
                .lineLimit(3).multilineTextAlignment(.leading).lineSpacing(2)
            Text(item.origin.date).font(.caption).foregroundStyle(.secondary)
        }.padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(selected ? Color.iris.opacity(0.12) : .clear, in: RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(selected ? Color.iris.opacity(0.4) : .clear))
        .contentShape(Rectangle())
    }
}

struct Source: View {
    let origin: Origin
    var body: some View {
        Text(origin.app).font(.callout.weight(.semibold))
            .foregroundStyle(origin.source == "codex" ? Color.lagoon : Color.iris)
    }
}

struct OriginalView: View {
    @Bindable var archive: Archive
    @State private var copied = false
    @State private var textCopied = false

    var body: some View {
        VStack(alignment: .leading, spacing: 13) {
            if let item = archive.selected {
                HStack {
                    Source(origin: item.origin)
                    Text("·  \(item.origin.speaker)  ·  \(item.origin.date)")
                        .foregroundStyle(.secondary).lineLimit(1).minimumScaleFactor(0.85)
                    Spacer()
                    if archive.page != nil {
                        Button {
                            archive.copy(item.ref)
                            copied = true
                            Task {
                                try? await Task.sleep(for: .seconds(2))
                                copied = false
                            }
                        } label: {
                            Image(systemName: copied ? "checkmark" : "link")
                        }.help("Mnemonikon-Referenz kopieren")
                    }
                }
                HStack {
                    Button {
                        archive.select(archive.neighbors?.previous, inThread: true)
                    } label: { Label("Zurück", systemImage: "chevron.left") }
                        .disabled(archive.neighbors?.previous == nil).help("Vorherige Nachricht im Gespräch")
                    Spacer()
                    if archive.contextFailed {
                        Text("Kontext fehlt").font(.caption).foregroundStyle(.secondary)
                    }
                    if let anchor = archive.anchor, anchor.ref != item.ref {
                        Button("Zum Treffer") { archive.select(anchor) }
                    }
                    Spacer()
                    Button {
                        archive.select(archive.neighbors?.next, inThread: true)
                    } label: { Label("Weiter", systemImage: "chevron.right") }
                        .disabled(archive.neighbors?.next == nil).help("Nächste Nachricht im Gespräch")
                }.controlSize(.small)
                if let hit = archive.hits.first(where: { $0.id == item.ref || $0.reply?.ref == item.ref }),
                   let reply = hit.reply {
                    Picker("Nachricht", selection: $archive.selectedReference) {
                        Text("Nachricht").tag(hit.id)
                        Text("Antwort").tag(reply.ref)
                    }.pickerStyle(.segmented).labelsHidden()
                }
                if archive.loadingPage {
                    ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity)
                } else if let error = archive.pageError {
                    Text(error).foregroundStyle(.secondary)
                    Button("Erneut laden") { archive.select(item, offset: archive.pageOffset) }
                } else if let page = archive.page {
                    HStack {
                        Label("Original · Nr. \(item.number)", systemImage: "checkmark.seal")
                            .font(.callout.weight(.medium)).foregroundStyle(.secondary)
                            .help("Referenz beim Abruf durch Mnemonikon geprüft")
                        Spacer()
                        Button {
                            archive.copy(page.content)
                            textCopied = true
                            Task {
                                try? await Task.sleep(for: .seconds(2))
                                textCopied = false
                            }
                        } label: {
                            Label(textCopied ? "Kopiert" : (page.hasMore || page.offset > 0 ? "Abschnitt kopieren" : "Kopieren"),
                                  systemImage: textCopied ? "checkmark" : "doc.on.doc")
                        }.buttonStyle(.borderless)
                    }
                    Divider()
                    ScrollView {
                        Text(Highlight(archive.resultQuery).styled(page.content)).textSelection(.enabled).font(.system(size: 15))
                            .lineSpacing(5).frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.vertical, 5)
                    }.id("\(item.ref)-\(page.offset)")
                    if page.hasMore || page.offset > 0 {
                        HStack {
                            Button { archive.select(item, offset: max(0, page.offset - Page.size)) }
                                label: { Image(systemName: "chevron.left") }
                                .disabled(page.offset == 0).help("Vorheriger Abschnitt")
                            Text("\(page.offset + 1)–\(page.end) von \(page.total_chars)").font(.caption)
                            Button { archive.select(item, offset: page.end) }
                                label: { Image(systemName: "chevron.right") }
                                .disabled(!page.hasMore).help("Nächster Abschnitt")
                            Spacer()
                            Button("Fundstelle") { archive.select(item, inThread: true) }.disabled(page.offset == Highlight(archive.resultQuery).offset(item))
                        }
                    }
                    Divider()
                    VStack(alignment: .leading, spacing: 4) {
                        if let project = item.origin.project {
                            Label(project, systemImage: "folder").lineLimit(1).truncationMode(.middle)
                        }
                        Label(item.origin.thread_id, systemImage: "bubble.left.and.text.bubble.right")
                            .lineLimit(1).truncationMode(.middle)
                    }.font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                }
            }
        }.padding(22).frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            .onChange(of: archive.selected?.ref) { copied = false; textCopied = false }
            .onChange(of: archive.pageOffset) { textCopied = false }
    }
}
