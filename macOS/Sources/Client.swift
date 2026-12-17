import Darwin
import Foundation

struct Status: Decodable, Sendable {
    let profile: String
    let archive_id: String
    let messages, fts_rows: Int
    let embeddings: String
    let unified, supports_statistics: Bool?
    let e5_backend: String?
    let embedding_backend: String?
    var backend: String? { embedding_backend ?? e5_backend }
    var modelName: String {
        switch embeddings {
        case "local-e5": return "Multilingual E5 Small"
        case "local-qwen": return "Qwen3 Embedding 0.6B"
        case "disabled": return "Deaktiviert"
        default: return embeddings
        }
    }
    let pending_messages, indexed_chunks, messages_with_chunks: Int?
    let deletion_sync: [String: String]?
}

struct Inventory: Decodable, Sendable {
    struct SourceCounts: Decodable, Sendable {
        let messages, covered: Int
    }
    let archive_id: String
    let measured_at: Double
    let rows, summaries, conversations, covered, conversation_chunks: Int
    let calls, outputs, notices, other, technical_chunks, indexed_chunks: Int
    let sources: [String: SourceCounts]
    let external_bytes: Int64?
    var missing: Int { conversations - covered }
}

private struct Scan: Decodable, Sendable {
    let inventory: Inventory?
}

struct Origin: Decodable, Sendable, Equatable {
    let source, thread_id, role: String
    let platform, project: String?
    let observed_at: Double?

    var app: String { source == "codex" ? "Codex" : source == "hermes" ? "Hermes" : source }
    var speaker: String { role == "user" ? "Du" : "Assistent" }
    var date: String {
        guard let time = observed_at else { return "Ohne Datum" }
        return Date(timeIntervalSince1970: time).formatted(
            .dateTime.day().month(.abbreviated).year().hour().minute().locale(Locale(identifier: "de_DE")))
    }
}

struct Passage: Decodable, Identifiable, Sendable {
    let ref: String
    let origin: Origin
    let offset: Int
    let content: String
    var id: String { ref }
    var number: String { String(ref.split(separator: ":").dropFirst(2).first ?? "") }
}

struct Hit: Decodable, Identifiable, Sendable {
    let passage: Passage
    let reply: Passage?
    let fingerprint: String?
    let length: Int?
    var id: String { passage.ref }

    enum Match: String, Decodable, Sendable { case text, semantic, keyword
        var priority: Int {
            switch self { case .text: 0; case .semantic: 1; case .keyword: 2 }
        }
    }
    let match: Match
    enum CodingKeys: String, CodingKey { case reply, arms, match_type, fingerprint, total_chars }
    init(from decoder: Decoder) throws {
        passage = try Passage(from: decoder)
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        fingerprint = try fields.decodeIfPresent(String.self, forKey: .fingerprint)
        length = try fields.decodeIfPresent(Int.self, forKey: .total_chars)
        reply = try fields.decodeIfPresent(Passage.self, forKey: .reply)
        if let kind = try fields.decodeIfPresent(Match.self, forKey: .match_type) {
            match = kind
        } else {
            // Previous local services supplied retrieval arms only.
            match = try fields.decode([String].self, forKey: .arms).contains("fts") ? .text : .semantic
        }
    }
}

struct Results: Decodable, Sendable {
    let hits: [Hit]
    let degraded: Bool
    let cursor: String?
    let truncated: Bool
}

struct Neighbors: Decodable, Sendable {
    let ref: String
    let previous, next: Passage?
}

struct Page: Decodable, Sendable {
    static let size = 8000
    let ref, content: String
    let origin: Origin
    let offset, total_chars: Int
    // Service offsets count Unicode code points, not Swift grapheme clusters.
    var end: Int { offset + content.unicodeScalars.count }
    var hasMore: Bool { end < total_chars }
}

enum ConnectionProblem: Error, LocalizedError {
    case offline, unsafe, timeout, invalid, expired, failed, longQuery, expiredSearch
    var errorDescription: String? {
        switch self {
        case .offline: "Der lokale Dienst ist nicht erreichbar. Prüfe das Profil und den Dienst."
        case .unsafe: "Das Profil oder die Verbindung ist nicht privat. Die Anfrage wurde abgebrochen."
        case .timeout: "Der Dienst antwortet zu langsam. Versuche es gleich noch einmal."
        case .invalid: "Die Antwort des Dienstes ist ungültig oder inkompatibel."
        case .expiredSearch: "Die Trefferliste ist abgelaufen. Bitte suche erneut."
        case .expired: "Die Nachricht wurde entfernt oder hat sich geändert. Suche erneut."
        case .failed: "Der Dienst konnte die Anfrage nicht ausführen."
        case .longQuery: "Bitte kürze die Suchanfrage auf höchstens 4.096 Zeichen."
        }
    }
}

private struct Response<T: Decodable>: Decodable {
    let version: Int
    let result: T?
    let error: String?
}

struct Client: Sendable {
    let home: URL
    let profile: String
    private var socketPath: String { home.appendingPathComponent("run/\(profile).sock").path }
    static let maxBytes = 1024 * 1024

    static func valid(_ name: String) -> Bool {
        (1...64).contains(name.utf8.count) && name.utf8.allSatisfy {
            (65...90).contains($0) || (97...122).contains($0) || (48...57).contains($0) || $0 == 45 || $0 == 95
        }
    }

    static func profiles(at home: URL) -> [String] {
        let fm = FileManager.default
        let live = (try? fm.contentsOfDirectory(atPath: home.appendingPathComponent("run").path)) ?? []
        let saved = (try? fm.contentsOfDirectory(atPath: home.appendingPathComponent("profiles").path)) ?? []
        let names = saved + live.filter { $0.hasSuffix(".sock") }.map { String($0.dropLast(5)) }
        return Set(names.filter(valid)).sorted()
    }

    private func checked(_ path: String, _ type: mode_t) throws -> stat {
        var info = stat()
        guard lstat(path, &info) == 0 else { throw ConnectionProblem.offline }
        guard info.st_uid == getuid(), (info.st_mode & S_IFMT) == type,
              info.st_mode & 0o077 == 0 else { throw ConnectionProblem.unsafe }
        return info
    }

    var socketIdentity: UInt64? {
        guard Self.valid(profile), (try? checked(home.path, S_IFDIR)) != nil,
              (try? checked(home.appendingPathComponent("run").path, S_IFDIR)) != nil else { return nil }
        return try? checked(socketPath, S_IFSOCK).st_ino
    }

    func databaseSize() -> Int64? {
        guard Self.valid(profile) else { return nil }
        let base = home.appendingPathComponent("profiles/\(profile)").path
        guard (try? checked(home.path, S_IFDIR)) != nil,
              (try? checked(base, S_IFDIR)) != nil,
              let db = try? checked(base + "/lcm.db", S_IFREG) else { return nil }
        return db.st_size + ((try? checked(base + "/lcm.db-wal", S_IFREG))?.st_size ?? 0)
    }

    func status() async throws -> Status {
        let status: Status = try await request("status", [:])
        guard status.profile == profile else { throw ConnectionProblem.invalid }
        return status
    }

    func inventory(for archiveID: String) async throws -> Inventory {
        for _ in 0..<90 {
            let scan: Scan = try await request("statistics", [:])
            if let value = scan.inventory {
                guard value.archive_id == archiveID, value.covered <= value.conversations,
                      value.conversations + value.calls + value.outputs + value.notices + value.other == value.rows
                else { throw ConnectionProblem.invalid }
                return value
            }
            try await Task.sleep(for: .seconds(1))
        }
        throw ConnectionProblem.timeout
    }

    func search(_ query: String, options: SearchOptions = SearchOptions(), cursor: String? = nil) async throws -> Results {
        guard query.unicodeScalars.count <= 4096 else { throw ConnectionProblem.longQuery }
        var params = options.parameters
        params["query"] = query
        if let cursor { params["cursor"] = cursor }
        return try await request("browse", params)
    }

    func neighbors(_ item: Passage) async throws -> Neighbors {
        let result: Neighbors = try await request("neighbors", ["ref": item.ref])
        guard result.ref == item.ref else { throw ConnectionProblem.expired }
        for neighbor in [result.previous, result.next].compactMap({ $0 }) {
            guard neighbor.origin.source == item.origin.source,
                  neighbor.origin.thread_id == item.origin.thread_id,
                  neighbor.origin.project == item.origin.project,
                  neighbor.ref != item.ref else { throw ConnectionProblem.expired }
        }
        return result
    }

    func fetch(_ passage: Passage, at offset: Int) async throws -> Page {
        let page: Page = try await request("fetch", ["ref": passage.ref, "offset": offset, "limit": Page.size])
        guard page.ref == passage.ref, page.origin == passage.origin, page.offset == offset,
              page.end <= page.total_chars, page.end > offset || page.total_chars == 0 else {
            throw ConnectionProblem.expired
        }
        return page
    }

    private func request<T: Decodable & Sendable>(_ method: String, _ params: [String: any Sendable]) async throws -> T {
        try Task.checkCancellation()
        let data = try JSONSerialization.data(withJSONObject: ["version": 1, "method": method, "params": params]) + [10]
        let reply: Data = try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                continuation.resume(with: Result { try self.exchange(data) })
            }
        }
        try Task.checkCancellation()
        guard let response = try? JSONDecoder().decode(Response<T>.self, from: reply),
              response.version == 1 else { throw ConnectionProblem.invalid }
        if let error = response.error {
            switch error {
            case "expired_search": throw ConnectionProblem.expiredSearch
            case "stale_reference": throw ConnectionProblem.expired
            case "version_mismatch": throw ConnectionProblem.invalid
            default: throw ConnectionProblem.failed
            }
        }
        guard let result = response.result else { throw ConnectionProblem.invalid }
        return result
    }

    // One bounded, newline-framed request per private Unix socket, as in local_client.py.
    private func exchange(_ data: Data) throws -> Data {
        guard Self.valid(profile), data.count <= Self.maxBytes else { throw ConnectionProblem.invalid }
        _ = try checked(home.path, S_IFDIR)
        _ = try checked(home.appendingPathComponent("run").path, S_IFDIR)
        _ = try checked(socketPath, S_IFSOCK)
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw ConnectionProblem.offline }
        defer { close(fd) }
        var yes: Int32 = 1
        guard setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &yes, socklen_t(MemoryLayout.size(ofValue: yes))) == 0,
              fcntl(fd, F_SETFL, O_NONBLOCK) == 0 else { throw ConnectionProblem.offline }
        let deadline = ProcessInfo.processInfo.systemUptime + 15
        func wait(_ events: Int32) throws {
            var item = pollfd(fd: fd, events: Int16(events), revents: 0)
            while true {
                let ms = Int32((deadline - ProcessInfo.processInfo.systemUptime) * 1000)
                guard ms > 0 else { throw ConnectionProblem.timeout }
                let n = poll(&item, 1, ms)
                if n > 0 { return }
                if n == 0 { throw ConnectionProblem.timeout }
                if errno != EINTR { throw ConnectionProblem.offline }
            }
        }
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(socketPath.utf8) + [UInt8(0)]
        guard bytes.count <= MemoryLayout.size(ofValue: addr.sun_path) else { throw ConnectionProblem.invalid }
        withUnsafeMutableBytes(of: &addr.sun_path) { $0.copyBytes(from: bytes) }
        let length = socklen_t(MemoryLayout<sockaddr_un>.size)
        addr.sun_len = UInt8(length)
        let result = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, length) }
        }
        if result != 0 {
            guard errno == EINPROGRESS else { throw ConnectionProblem.offline }
            try wait(POLLOUT)
            var error: Int32 = 0
            var size = socklen_t(MemoryLayout.size(ofValue: error))
            guard getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &size) == 0, error == 0 else {
                throw ConnectionProblem.offline
            }
        }
        var uid: uid_t = 0
        var gid: gid_t = 0
        guard getpeereid(fd, &uid, &gid) == 0, uid == getuid() else { throw ConnectionProblem.unsafe }
        try data.withUnsafeBytes { buf in
            var pos = 0
            while pos < buf.count {
                try wait(POLLOUT)
                let n = send(fd, buf.baseAddress!.advanced(by: pos), buf.count - pos, 0)
                if n < 0 && (errno == EAGAIN || errno == EINTR) { continue }
                guard n > 0 else { throw ConnectionProblem.offline }
                pos += n
            }
        }
        var response = Data()
        var buffer = [UInt8](repeating: 0, count: 65536)
        while response.count < Self.maxBytes {
            try wait(POLLIN)
            let n = recv(fd, &buffer, buffer.count, 0)
            if n < 0 && (errno == EAGAIN || errno == EINTR) { continue }
            guard n > 0 else { throw ConnectionProblem.invalid }
            let part = buffer.prefix(n)
            guard response.count + n <= Self.maxBytes else { throw ConnectionProblem.invalid }
            response.append(contentsOf: part)
            if part.contains(10) {
                guard response.last == 10 else { throw ConnectionProblem.invalid }
                return response
            }
        }
        throw ConnectionProblem.invalid
    }
}
