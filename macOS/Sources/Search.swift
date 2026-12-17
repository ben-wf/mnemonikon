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
            content.frame(maxWidth: .infinity, maxHeight: .infinity)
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
    @ViewBuilder
    private func group(_ kind: Hit.Match, _ title: String) -> some View {
        let group = archive.hits.filter { $0.match == kind }
        if !group.isEmpty {
            Text("\(title) · \(group.count)").font(.callout.weight(.semibold))
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 12).padding(.vertical, 8)
            if kind == .semantic {
                Text("Ähnliche Inhalte können andere Wörter verwenden.")
                    .font(.caption).foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 12).padding(.bottom, 4)
            }
            ForEach(group) { hit in
                let item = hit.passage
                Button { archive.select(item) } label: {
                    HitView(item: item, query: archive.resultQuery,
                            selected: archive.selected?.ref == item.ref ||
                                (hit.reply != nil && archive.selected?.ref == hit.reply?.ref),
                            reply: hit.reply != nil)
                }.buttonStyle(.plain).id(item.ref)
            }
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Picker("Herkunft", selection: $archive.source) {
                    Text("Alle").tag("")
                    Text("Hermes").tag("hermes")
                    Text("Codex").tag("codex")
                }.pickerStyle(.segmented).labelsHidden().frame(width: 242)
                    .onChange(of: archive.source) { archive.select(archive.hits.first?.passage) }
                Text("Für „\(archive.resultQuery)“")
                    .lineLimit(1).truncationMode(.middle).foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .help(archive.resultQuery)
                if result.degraded {
                    Label("Eingeschränkte Suche", systemImage: "exclamationmark.triangle")
                        .foregroundStyle(.orange).help("Der Dienst konnte nur einen Teil der Suche ausführen.")
                }
                Text(archive.hits.count == 1 ? "1 Ergebnis" : "\(archive.hits.count) Ergebnisse")
                    .foregroundStyle(.secondary).help("Der Filter gilt für die bis zu 20 besten Treffer.")
            }.padding(.horizontal, 28).padding(.bottom, 14)
            Divider()
            if archive.hits.isEmpty {
                ContentUnavailableView("Keine Treffer", systemImage: "magnifyingglass",
                    description: Text(result.hits.isEmpty ? "Probiere andere Begriffe oder eine kürzere Frage."
                                      : "Unter den besten Treffern ist keine Nachricht aus dieser Quelle."))
            } else {
                HSplitView {
                    ScrollViewReader { reader in
                        ScrollView {
                            LazyVStack(spacing: 4) {
                                group(.text, "Worttreffer")
                                group(.semantic, "Semantische Vorschläge")
                            }.padding(9)
                        }
                        .id(archive.resultQuery)
                        .onChange(of: archive.source) {
                            if let first = archive.hits.first { reader.scrollTo(first.id, anchor: .top) }
                        }
                    }.frame(minWidth: 235, idealWidth: 300, maxWidth: 375)
                    OriginalView(archive: archive).frame(minWidth: 355, maxWidth: .infinity)
                }
            }
        }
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
                            Button("Fundstelle") { archive.select(item) }.disabled(page.offset == Highlight(archive.resultQuery).offset(item))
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
