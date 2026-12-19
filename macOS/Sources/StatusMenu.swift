import SwiftUI

/// AppKit tracks the native menu. Refreshes can change the underlying status
/// while the chevron stays visible until the menu closes.
enum StatusIcon: String {
    case online = "square.3.layers.3d"
    case offline = "exclamationmark.triangle"
    case expanded = "chevron.up"

    init(online: Bool, expanded: Bool) {
        self = expanded ? .expanded : (online ? .online : .offline)
    }

    @MainActor var image: NSImage? {
        let symbol = NSImage(systemSymbolName: rawValue, accessibilityDescription: "Mnemonikon")
        guard self == .expanded else { return symbol }
        return symbol?.withSymbolConfiguration(.init(pointSize: 11, weight: .semibold)) ?? symbol
    }
}

@MainActor
final class StatusMenu: NSObject, NSMenuDelegate {
    private var item: NSStatusItem?
    private let menu = NSMenu(title: "Mnemonikon")
    private var expanded = false
    private weak var archive: Archive?
    private var open: OpenWindowAction?
    private var settings: OpenSettingsAction?
    private let state = NSMenuItem()
    private let profile = NSMenuItem()
    private let missing = NSMenuItem()
    private let queue = NSMenuItem()
    private let date = NSMenuItem()
    private let refresh = NSMenuItem(title: "Status aktualisieren", action: #selector(reload), keyEquivalent: "")

    override init() {
        super.init()
        menu.delegate = self
        menu.autoenablesItems = false
        for line in [state, profile, missing, queue, date] {
            line.isEnabled = false
            menu.addItem(line)
        }
        menu.addItem(.separator())
        command("Gedächtnis durchsuchen", #selector(search))
        command("Archivstatus anzeigen", #selector(overview))
        refresh.target = self
        menu.addItem(refresh)
        menu.addItem(.separator())
        command("Einstellungen …", #selector(preferences))
        command("Mnemonikon beenden", #selector(quit))
    }

    private func command(_ title: String, _ action: Selector) {
        menu.addItem(withTitle: title, action: action, keyEquivalent: "").target = self
    }

    func attach(_ archive: Archive, open: OpenWindowAction, settings: OpenSettingsAction) {
        self.open = open
        self.settings = settings
        guard self.archive !== archive else { return }
        self.archive = archive
        observe()
    }

    private func observe() {
        guard let archive else { return }
        withObservationTracking {
            if archive.menuInserted {
                if item == nil {
                    item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
                    item?.menu = menu
                    item?.button?.setAccessibilityLabel("Mnemonikon")
                }
                updateIcon(archive)
                updateLines(archive)
            } else if let item {
                if expanded { menu.cancelTracking() }
                expanded = false
                item.menu = nil
                NSStatusBar.system.removeStatusItem(item)
                self.item = nil
            }
        } onChange: { [weak self] in
            Task { @MainActor in self?.observe() }
        }
    }

    private func updateLines(_ archive: Archive) {
        state.title = "Mnemonikon · \(archive.state)"
        profile.title = archive.status.map { "\($0.profile) · \($0.messages.formatted()) Archivzeilen" } ?? ""
        missing.title = archive.missingLabel
        queue.title = archive.queueLabel
        date.title = archive.inventory.map {
            "Gesprächsabdeckung · " + Date(timeIntervalSince1970: $0.measured_at)
                .formatted(date: .omitted, time: .standard)
        } ?? ""
        for line in [profile, missing, queue, date] {
            line.isHidden = archive.status == nil || line.title.isEmpty
        }
        refresh.isEnabled = !archive.refreshing
    }

    private func updateIcon(_ archive: Archive) {
        item?.button?.image = StatusIcon(online: archive.online, expanded: expanded).image
    }

    func menuWillOpen(_ menu: NSMenu) {
        guard let archive else { return }
        expanded = true
        updateIcon(archive)
        archive.requestCounts()
        updateLines(archive)
    }

    func menuDidClose(_ menu: NSMenu) {
        expanded = false
        if let archive { updateIcon(archive) }
    }

    private func show(_ screen: Screen) {
        guard let archive else { return }
        archive.screen = screen
        open?(id: "archive")
        NSApp.activate(ignoringOtherApps: true)
        if screen == .search { archive.focusRequest += 1 }
        if screen == .status { archive.refresh() }
    }

    @objc private func search() { show(.search) }
    @objc private func overview() { show(.status) }
    @objc private func reload() { archive?.refresh() }
    @objc private func preferences() {
        NSApp.activate(ignoringOtherApps: true)
        settings?()
    }
    @objc private func quit() { NSApp.terminate(nil) }
}
