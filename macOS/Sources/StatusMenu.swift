import SwiftUI

/// A dismissing mouse-down can be delivered to the status button again after
/// AppKit ends menu tracking. Ignore that event, with no delay for a fresh click.
struct MenuTracking {
    private(set) var active = false
    private var closedAt: TimeInterval = 0

    mutating func begin(mouseDown: TimeInterval?) -> Bool {
        guard !active else { return false }
        if let mouseDown, mouseDown <= closedAt { return false }
        active = true
        return true
    }

    mutating func end(at time: TimeInterval) {
        active = false
        closedAt = time
    }
}

@MainActor
final class StatusMenu: NSObject {
    private var item: NSStatusItem?
    private let menu = NSMenu(title: "Mnemonikon")
    private var tracking = MenuTracking()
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
                    if let button = item?.button {
                        button.target = self
                        button.action = #selector(toggle)
                        button.sendAction(on: [.leftMouseDown, .rightMouseDown])
                    }
                }
                let symbol = archive.online ? "square.3.layers.3d" : "exclamationmark.triangle"
                item?.button?.image = NSImage(systemSymbolName: symbol, accessibilityDescription: "Mnemonikon")
                item?.button?.setAccessibilityLabel("Mnemonikon")
                updateLines(archive)
            } else if let item {
                if tracking.active { menu.cancelTracking() }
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

    @objc private func toggle() {
        guard let archive, let button = item?.button else { return }
        let event = NSApp.currentEvent
        let mouse = event?.type == .leftMouseDown || event?.type == .rightMouseDown
        guard tracking.begin(mouseDown: mouse ? event?.timestamp : nil) else {
            if tracking.active { menu.cancelTracking() }
            return
        }
        archive.requestCounts()
        updateLines(archive)
        button.highlight(true)
        defer {
            tracking.end(at: ProcessInfo.processInfo.systemUptime)
            button.highlight(false)
        }
        let y = button.isFlipped ? button.bounds.maxY : button.bounds.minY
        menu.popUp(positioning: nil, at: NSPoint(x: 0, y: y), in: button)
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
