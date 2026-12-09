// Commish Bot for the league's iMessage group chat.
//
// Watches one Messages chat for texts starting with "@commishbot" (any capitalisation), asks the
// League Hub's Commish Bot (POST /api/commish-bot/chat, iMessage mode) and sends its reply back
// into the chat, quoting the question. Runs in the background on a Mac signed into Messages; see
// README.md in this folder. It needs Full Disk Access, to read Messages' database
// (~/Library/Messages/chat.db, opened read-only), and permission to control Messages, to send.
//
//   commishbot --chat "fantasy prem⚽️" --my-name "Varun Kadikar"
//   commishbot --chat-identifier you@icloud.com --my-name "Varun Kadikar" --my-handle you@icloud.com  (testing)
//
// Options: --api URL (default the live site), --daily-limit N (questions per person per day,
// default 30), --poll SECONDS (default 3), --dry-run (log replies instead of sending), --state PATH.
//
// Rules: a message triggers only if, after leading whitespace, it starts with "@commishbot"
// followed by whitespace or nothing. Each message is read once, when it arrives (an edit later
// doesn't trigger). The bot sees the question plus the last 3 questions and answers; no other
// message in the chat ever leaves the Mac. Each person gets --daily-limit questions a day (league
// time); the next one gets a one-off canned reply, then nothing until tomorrow. Messages that arrive while
// the Mac is asleep are answered, oldest first, when it wakes.

import Foundation
import SQLite3

setvbuf(stdout, nil, _IOLBF, 0)

let TRIGGER = "@commishbot"
let DEFAULT_DAILY_LIMIT = 30
let HISTORY_EXCHANGES = 3
let LEAGUE_TZ = TimeZone(identifier: "America/New_York")!
let BOT_PREFIX = "🤖 Commish Bot"
let SUPPORT_DIR = FileManager.default.homeDirectoryForCurrentUser
    .appendingPathComponent("Library/Application Support/league-hub-imessage")
let CHAT_DB = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Messages/chat.db").path

// MARK: - Options

struct Options {
    var chatName: String?
    var chatIdentifier: String?
    var myName = ""
    var myHandles: Set<String> = []
    var api = "https://gentlemens-league-hub.vercel.app"
    var poll: TimeInterval = 3
    var dailyLimit = DEFAULT_DAILY_LIMIT
    var dryRun = false
    var statePath = SUPPORT_DIR.appendingPathComponent("commishbot-state.json").path
}

func parseOptions() -> Options {
    var o = Options()
    var args = Array(CommandLine.arguments.dropFirst())
    func next(_ flag: String) -> String {
        guard !args.isEmpty else { fail("\(flag) needs a value") }
        return args.removeFirst()
    }
    while !args.isEmpty {
        let flag = args.removeFirst()
        switch flag {
        case "--chat": o.chatName = next(flag)
        case "--chat-identifier": o.chatIdentifier = next(flag)
        case "--my-name": o.myName = next(flag)
        case "--my-handle": o.myHandles.insert(normalize(next(flag)))
        case "--api": o.api = next(flag).trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        case "--poll": o.poll = TimeInterval(next(flag)) ?? 3
        case "--daily-limit": o.dailyLimit = Int(next(flag)) ?? DEFAULT_DAILY_LIMIT
        case "--dry-run": o.dryRun = true
        case "--state": o.statePath = next(flag)
        default: fail("Unknown option \(flag)")
        }
    }
    if (o.chatName == nil) == (o.chatIdentifier == nil) { fail("Give exactly one of --chat or --chat-identifier") }
    if o.myName.isEmpty { fail("--my-name is required (who your own messages are from)") }
    return o
}

func fail(_ message: String) -> Never {
    log("Error: \(message)")
    exit(2)
}

func log(_ message: String) {
    let stamp = ISO8601DateFormatter.string(from: Date(), timeZone: LEAGUE_TZ, formatOptions: [.withInternetDateTime])
    print("[\(stamp)] \(message)")
}

/// Handles compare without case, spaces or punctuation, and phone numbers by their last 10 digits.
func normalize(_ handle: String) -> String {
    let lower = handle.lowercased()
    if lower.contains("@") { return lower.trimmingCharacters(in: .whitespaces) }
    let digits = lower.filter(\.isNumber)
    return String(digits.suffix(10))
}

// MARK: - State

struct Exchange: Codable {
    var name: String
    var question: String
    var reply: String
}

struct State: Codable {
    var lastRowID: Int64 = 0
    var history: [Exchange] = []
    var usageDay = ""
    var usage: [String: Int] = [:]
}

func loadState(_ path: String) -> State? {
    guard let data = FileManager.default.contents(atPath: path) else { return nil }
    return try? JSONDecoder().decode(State.self, from: data)
}

func saveState(_ state: State, _ path: String) {
    do {
        try FileManager.default.createDirectory(atPath: (path as NSString).deletingLastPathComponent, withIntermediateDirectories: true)
        let data = try JSONEncoder().encode(state)
        try data.write(to: URL(fileURLWithPath: path), options: .atomic)
    } catch {
        log("Warning: couldn't save state: \(error)")
    }
}

func leagueDay(_ date: Date = Date()) -> String {
    let f = DateFormatter()
    f.timeZone = LEAGUE_TZ
    f.dateFormat = "yyyy-MM-dd"
    return f.string(from: date)
}

// MARK: - Messages database (read-only)

struct IncomingMessage {
    var rowID: Int64
    var text: String
    var fromMe: Bool
    var handle: String
}

final class MessagesDB {
    private var db: OpaquePointer?

    init?() {
        let flags = SQLITE_OPEN_READONLY | SQLITE_OPEN_NOMUTEX
        guard sqlite3_open_v2("file:\(CHAT_DB)?mode=ro", &db, flags | SQLITE_OPEN_URI, nil) == SQLITE_OK,
              (try? query("SELECT 1", []) { _ in }) != nil else {
            if let opened = db { sqlite3_close(opened) }
            return nil
        }
    }

    deinit { sqlite3_close(db) }

    /// Runs a statement, binding text or integer parameters, calling `row` for each result row.
    func query(_ sql: String, _ params: [Any], row: (OpaquePointer) -> Void) throws {
        var stmt: OpaquePointer?
        guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK else {
            throw NSError(domain: "sqlite", code: 1, userInfo: [NSLocalizedDescriptionKey: String(cString: sqlite3_errmsg(db))])
        }
        defer { sqlite3_finalize(stmt) }
        let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
        for (i, p) in params.enumerated() {
            if let s = p as? String { sqlite3_bind_text(stmt, Int32(i + 1), s, -1, transient) }
            else if let n = p as? Int64 { sqlite3_bind_int64(stmt, Int32(i + 1), n) }
        }
        while true {
            let rc = sqlite3_step(stmt)
            if rc == SQLITE_ROW { row(stmt!) } else if rc == SQLITE_DONE { break } else {
                throw NSError(domain: "sqlite", code: Int(rc), userInfo: [NSLocalizedDescriptionKey: String(cString: sqlite3_errmsg(db))])
            }
        }
    }

    func chatIDs(name: String?, identifier: String?) throws -> [Int64] {
        var ids: [Int64] = []
        let (sql, param) = name != nil
            ? ("SELECT ROWID FROM chat WHERE display_name = ?", name!)
            : ("SELECT ROWID FROM chat WHERE chat_identifier = ? COLLATE NOCASE", identifier!)
        try query(sql, [param]) { ids.append(sqlite3_column_int64($0, 0)) }
        return ids
    }

    func maxRowID(chats: [Int64]) throws -> Int64 {
        var maxID: Int64 = 0
        let list = chats.map(String.init).joined(separator: ",")
        try query("SELECT IFNULL(MAX(message_id), 0) FROM chat_message_join WHERE chat_id IN (\(list))", []) {
            maxID = sqlite3_column_int64($0, 0)
        }
        return maxID
    }

    /// Ordinary text messages in these chats after `after`, oldest first (no tapbacks, no
    /// "renamed the group"-style events).
    func messages(chats: [Int64], after: Int64) throws -> [IncomingMessage] {
        let list = chats.map(String.init).joined(separator: ",")
        let sql = """
            SELECT m.ROWID, m.text, m.attributedBody, m.is_from_me, IFNULL(h.id, '')
            FROM message m
            JOIN chat_message_join j ON j.message_id = m.ROWID
            LEFT JOIN handle h ON h.ROWID = m.handle_id
            WHERE j.chat_id IN (\(list)) AND m.ROWID > ?
              AND IFNULL(m.associated_message_type, 0) = 0 AND IFNULL(m.item_type, 0) = 0
            ORDER BY m.ROWID
            """
        var out: [IncomingMessage] = []
        try query(sql, [after]) { stmt in
            var text = ""
            if let c = sqlite3_column_text(stmt, 1) { text = String(cString: c) }
            if text.isEmpty, let blob = sqlite3_column_blob(stmt, 2) {
                // Newer macOS leaves `text` empty and stores an archived NSAttributedString instead.
                let data = Data(bytes: blob, count: Int(sqlite3_column_bytes(stmt, 2)))
                text = decodeAttributedBody(data) ?? ""
            }
            out.append(IncomingMessage(
                rowID: sqlite3_column_int64(stmt, 0),
                text: text,
                fromMe: sqlite3_column_int(stmt, 3) != 0,
                handle: sqlite3_column_text(stmt, 4).map { String(cString: $0) } ?? ""
            ))
        }
        return out
    }
}

func decodeAttributedBody(_ data: Data) -> String? {
    // The blob is an old-style (typedstream) archive, which only NSUnarchiver reads.
    (NSUnarchiver.unarchiveObject(with: data) as? NSAttributedString)?.string
}

// MARK: - Trigger

/// The question after "@commishbot", or nil if the message doesn't start with the trigger.
func question(in text: String) -> String? {
    let trimmed = text.drop(while: { $0.isWhitespace })
    guard trimmed.lowercased().hasPrefix(TRIGGER) else { return nil }
    let rest = trimmed.dropFirst(TRIGGER.count)
    if let first = rest.first, !first.isWhitespace { return nil }  // "@commishbotty" isn't the trigger
    return rest.trimmingCharacters(in: .whitespacesAndNewlines)
}

// MARK: - Messages app (AppleScript)

/// Sends argv[1] to the chat named argv[3] (argv[2] = "chat") or to the iMessage address argv[3].
let SEND_SCRIPT = """
on run argv
    set msg to item 1 of argv
    set targetKind to item 2 of argv
    set target to item 3 of argv
    tell application "Messages"
        if targetKind is "chat" then
            set matches to (every chat whose name is target)
            if (count of matches) is not 1 then error "Expected one Messages chat named " & target & ", found " & (count of matches)
            send msg to item 1 of matches
        else
            set svc to first account whose service type is iMessage
            send msg to participant target of svc
        end if
    end tell
end run
"""

/// "handle<TAB>full name" for each member of the chat named argv[1].
let PARTICIPANTS_SCRIPT = """
on run argv
    set out to ""
    tell application "Messages"
        set matches to (every chat whose name is (item 1 of argv))
        if (count of matches) is 0 then return ""
        repeat with p in participants of item 1 of matches
            set out to out & (handle of p) & tab & (full name of p) & linefeed
        end repeat
    end tell
    return out
end run
"""

@discardableResult
func osascript(_ script: String, _ args: [String]) throws -> String {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
    p.arguments = ["-"] + args
    let input = Pipe(), output = Pipe(), errors = Pipe()
    p.standardInput = input
    p.standardOutput = output
    p.standardError = errors
    try p.run()
    input.fileHandleForWriting.write(script.data(using: .utf8)!)
    try input.fileHandleForWriting.close()
    let out = output.fileHandleForReading.readDataToEndOfFile()
    let err = errors.fileHandleForReading.readDataToEndOfFile()
    p.waitUntilExit()
    if p.terminationStatus != 0 {
        throw NSError(domain: "osascript", code: Int(p.terminationStatus),
                      userInfo: [NSLocalizedDescriptionKey: String(decoding: err, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)])
    }
    return String(decoding: out, as: UTF8.self)
}

// MARK: - Commish Bot API

struct BotError: Error { var message: String }

func askBot(api: String, sender: String, question: String, history: [Exchange]) throws -> String {
    var turns: [[String: String]] = []
    for ex in history {
        turns.append(["role": "user", "text": "\(ex.name): \(ex.question)"])
        turns.append(["role": "assistant", "text": ex.reply])
    }
    let body: [String: Any] = [
        "channel": "imessage",
        "sender": sender,
        "message": "\(sender): \(question.isEmpty ? "(just tagged you, no question)" : question)",
        "history": turns,
    ]
    var req = URLRequest(url: URL(string: "\(api)/api/commish-bot/chat")!, timeoutInterval: 180)
    req.httpMethod = "POST"
    req.setValue("application/json", forHTTPHeaderField: "Content-Type")
    req.httpBody = try JSONSerialization.data(withJSONObject: body)

    var result: Result<(Data, URLResponse), Error>!
    let done = DispatchSemaphore(value: 0)
    URLSession.shared.dataTask(with: req) { data, response, error in
        if let error = error { result = .failure(error) } else { result = .success((data ?? Data(), response!)) }
        done.signal()
    }.resume()
    done.wait()
    let (data, response) = try result.get()
    let status = (response as? HTTPURLResponse)?.statusCode ?? 0
    guard status == 200 else { throw BotError(message: "HTTP \(status): \(String(decoding: data.prefix(300), as: UTF8.self))") }

    // Newline-delimited events; the reply is the message text after the last tool call or result.
    var reply = ""
    for line in String(decoding: data, as: UTF8.self).split(separator: "\n") {
        guard let event = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any],
              let type = event["type"] as? String else { continue }
        switch type {
        case "message": reply += event["text"] as? String ?? ""
        case "tool_call", "tool_result": reply = ""
        case "error": throw BotError(message: event["error"] as? String ?? "unknown error")
        default: break
        }
    }
    reply = plainText(reply)
    guard !reply.isEmpty else { throw BotError(message: "empty reply") }
    return reply
}

/// Strips Markdown the model slips in anyway, since iMessage would show it as raw symbols.
func plainText(_ text: String) -> String {
    var lines: [String] = []
    for var line in text.components(separatedBy: "\n") {
        line = line.replacingOccurrences(of: "**", with: "").replacingOccurrences(of: "__", with: "")
        if let r = line.range(of: "^#{1,6} +", options: .regularExpression) { line.removeSubrange(r) }
        if let r = line.range(of: "^\\s*[*] +", options: .regularExpression) { line.replaceSubrange(r, with: "- ") }
        lines.append(line)
    }
    return lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
}

func quoted(_ name: String, _ question: String) -> String {
    let first = name.split(separator: " ").first.map(String.init) ?? name
    let q = question.count > 80 ? String(question.prefix(77)) + "…" : question
    return q.isEmpty ? "\(BOT_PREFIX) ↩️ \(first)" : "\(BOT_PREFIX) ↩️ \(first): \"\(q)\""
}

// MARK: - Main loop

/// `commishbot --self-test`: checks the trigger rule and reply cleanup, without touching Messages.
func selfTest() -> Never {
    let cases: [(String, String?)] = [
        ("@commishbot who's top?", "who's top?"),
        ("@CommishBot who's top?", "who's top?"),
        ("   @COMMISHBOT   spaces  ", "spaces"),
        ("@commishbot\nnew line", "new line"),
        ("@commishbot", ""),
        ("hey @commishbot who's top?", nil),
        ("@commishbotty who's top?", nil),
        ("@commish bot who's top?", nil),
        ("commishbot who's top?", nil),
        ("🤖 Commish Bot ↩️ Varun: \"@commishbot hi\"", nil),
        ("", nil),
    ]
    var failed = 0
    for (text, want) in cases {
        let got = question(in: text)
        let ok = got == want
        if !ok { failed += 1 }
        print("\(ok ? "ok  " : "FAIL") \(text.debugDescription) -> \(got.debugDescription)")
    }
    let md = plainText("## Big Week\n**FC VAR** win\n* Bruno 46\n- Saka 12")
    let mdOK = md == "Big Week\nFC VAR win\n- Bruno 46\n- Saka 12"
    if !mdOK { failed += 1 }
    print("\(mdOK ? "ok  " : "FAIL") markdown -> \(md.debugDescription)")
    print(quoted("Danny Najafian", String(repeating: "x", count: 100)))
    exit(failed == 0 ? 0 : 1)
}

if CommandLine.arguments.dropFirst().first == "--self-test" { selfTest() }

let opts = parseOptions()
let chatLabel = opts.chatName ?? opts.chatIdentifier!
log("Commish Bot listening to \(chatLabel) via \(opts.api)\(opts.dryRun ? " (dry run)" : "")")

var db: MessagesDB?
while db == nil {
    db = MessagesDB()
    if db == nil {
        log("Can't read \(CHAT_DB). Give this program Full Disk Access in System Settings > Privacy & Security > Full Disk Access: \(CommandLine.arguments[0]). Retrying in 60s.")
        Thread.sleep(forTimeInterval: 60)
    }
}

var chats: [Int64] = []
while chats.isEmpty {
    chats = (try? db!.chatIDs(name: opts.chatName, identifier: opts.chatIdentifier)) ?? []
    if chats.isEmpty {
        log("No Messages chat matches \(chatLabel). Retrying in 60s.")
        Thread.sleep(forTimeInterval: 60)
    }
}

var state: State
if let saved = loadState(opts.statePath) {
    state = saved
} else {
    // First run: start from now rather than answering the chat's whole history.
    state = State()
    state.lastRowID = (try? db!.maxRowID(chats: chats)) ?? 0
    saveState(state, opts.statePath)
    log("First run: starting after message \(state.lastRowID).")
}

var names: [String: String] = [:]  // normalized handle -> contact name
func senderName(_ m: IncomingMessage) -> String {
    if m.fromMe { return opts.myName }
    let key = normalize(m.handle)
    if names[key] == nil, let chatName = opts.chatName,
       let listing = try? osascript(PARTICIPANTS_SCRIPT, [chatName]) {
        for line in listing.split(separator: "\n") {
            let parts = line.split(separator: "\t", maxSplits: 1).map(String.init)
            if parts.count == 2 { names[normalize(parts[0])] = parts[1] }
        }
    }
    return names[key] ?? m.handle
}

func send(_ text: String) {
    if opts.dryRun {
        log("Would send:\n\(text)")
        return
    }
    do {
        if let chatName = opts.chatName { try osascript(SEND_SCRIPT, [text, "chat", chatName]) }
        else { try osascript(SEND_SCRIPT, [text, "participant", opts.chatIdentifier!]) }
        log("Sent:\n\(text)")
    } catch {
        log("FAILED to send: \(error.localizedDescription)")
    }
}

func handle(_ m: IncomingMessage) {
    guard let q = question(in: m.text) else { return }
    // A copy of my own message arriving back (texting yourself) isn't a second question.
    if !m.fromMe && opts.myHandles.contains(normalize(m.handle)) { return }
    let name = senderName(m)
    let who = m.fromMe ? "me" : normalize(m.handle)
    let today = leagueDay()
    if state.usageDay != today {
        state.usageDay = today
        state.usage = [:]
    }
    let used = state.usage[who, default: 0]
    log("Question from \(name) (\(used + 1) today): \(q)")
    if used >= opts.dailyLimit {
        if used == opts.dailyLimit {
            send("\(quoted(name, q))\n\nThat's your \(opts.dailyLimit) for today, sunshine. Bar's shut. Come back tomorrow.")
        }
        state.usage[who] = used + 1
        return
    }
    do {
        let reply = try askBot(api: opts.api, sender: name, question: q, history: Array(state.history.suffix(HISTORY_EXCHANGES)))
        send("\(quoted(name, q))\n\n\(reply)")
        state.usage[who] = used + 1
        state.history.append(Exchange(name: name, question: q, reply: reply))
        state.history = Array(state.history.suffix(HISTORY_EXCHANGES))
    } catch {
        log("Commish Bot failed: \(error)")
        send("\(quoted(name, q))\n\nBot's popped out for a slash. Try again in a bit.")
    }
}

while true {
    autoreleasepool {
        do {
            for m in try db!.messages(chats: chats, after: state.lastRowID) {
                handle(m)
                state.lastRowID = m.rowID
                saveState(state, opts.statePath)
            }
        } catch {
            log("Warning: couldn't read new messages: \(error.localizedDescription)")
        }
    }
    Thread.sleep(forTimeInterval: opts.poll)
}
