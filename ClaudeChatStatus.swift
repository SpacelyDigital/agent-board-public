import Foundation

#if AGENT_BOARD_DIRECT
import AppKit
import ApplicationServices
#endif

/// Reads status controls of identified open conversations in Claude Desktop.
enum ClaudeChatStatus {
    enum Status: String, Sendable {
        case cooking, idle, open
    }

    struct Reading: Equatable, Sendable {
        let id: String
        let title: String
        let status: Status
    }

    struct Diagnostics: CustomStringConvertible, Sendable {
        var applications = 0
        var windows = 0
        var visibleWindows = 0
        var webAreas = 0
        var pageURLs = 0
        var shellURLs = 0
        var acceptedShells = 0
        var navigationLandmarks = 0
        var historyLandmarks = 0
        var historyLinks = 0
        var searchedHistoryLinks = 0
        var currentLinks = 0
        var currentLinkURLs = 0
        var verifiedPages = 0
        var mainPanes = 0
        var textInputs = 0
        var composers = 0
        var buttons = 0
        var sendControls = 0
        var completeIdleScopes = 0
        var incompleteControlScopes = 0
        var childCountUnavailable = 0
        var incompleteChildBatches = 0
        var emptyChildValues = 0
        var childTruncations = 0
        var childCountMismatches = 0
        var childCopyFailures = 0
        var depthTruncations = 0
        var maximumChildCount = 0
        var controlReadFailures = 0
        var controlChildFailures = 0
        var controlDepthTruncations = 0
        var maximumControlChildCount = 0
        var stopControls = 0
        var respondingMarkers = 0
        var classifications = 0
        var nodes = 0
        var roleReadFailures = 0
        var arrayReadFailures = 0
        var axTimeouts = 0
        var walkLimits = 0
        var deadlineReached = false
        var requestLimitReached = false

        var counters: [String: Int] {
            [
                "apps": applications, "windows": windows, "visible_windows": visibleWindows,
                "web_areas": webAreas, "page_urls": pageURLs, "shell_urls": shellURLs,
                "accepted_shells": acceptedShells, "navigation_landmarks": navigationLandmarks,
                "history_landmarks": historyLandmarks, "history_links": historyLinks,
                "searched_history_links": searchedHistoryLinks,
                "current_links": currentLinks, "current_link_urls": currentLinkURLs,
                "walk_limits": walkLimits, "role_failures": roleReadFailures,
                "recognized_pages": verifiedPages, "text_inputs": textInputs, "composers": composers,
                "stop_controls": stopControls, "idle_controls": sendControls, "classifications": classifications,
                "complete_idle_scopes": completeIdleScopes, "incomplete_control_scopes": incompleteControlScopes,
                "child_count_unavailable": childCountUnavailable, "incomplete_child_batches": incompleteChildBatches,
                "empty_child_values": emptyChildValues,
                "child_truncations": childTruncations, "child_count_mismatches": childCountMismatches,
                "child_copy_failures": childCopyFailures, "depth_truncations": depthTruncations,
                "max_child_count": maximumChildCount, "control_read_failures": controlReadFailures,
                "control_child_failures": controlChildFailures, "control_depth_truncations": controlDepthTruncations,
                "max_control_child_count": maximumControlChildCount,
                "deadline_reached": deadlineReached ? 1 : 0, "request_limit_reached": requestLimitReached ? 1 : 0,
            ]
        }

        // Only fixed field names and numeric/boolean counters. Never include IDs,
        // URLs, labels, titles, or arbitrary AX errors in a diagnostic message.
        var description: String {
            "apps=\(applications) windows=\(windows) visible=\(visibleWindows) webAreas=\(webAreas) urls=\(pageURLs) " +
            "verified=\(verifiedPages) main=\(mainPanes) inputs=\(textInputs) composers=\(composers) buttons=\(buttons) " +
            "send=\(sendControls) stop=\(stopControls) responding=\(respondingMarkers) classified=\(classifications) " +
            "nodes=\(nodes) roleFailures=\(roleReadFailures) arrayFailures=\(arrayReadFailures) timeouts=\(axTimeouts) " +
            "walkLimits=\(walkLimits) deadline=\(deadlineReached) requestLimit=\(requestLimitReached)"
        }
    }

    struct Scan: Sendable {
        let readings: [Reading]
        let diagnostics: Diagnostics
    }

    static var isTrusted: Bool {
        #if AGENT_BOARD_DIRECT
        AXIsProcessTrusted()
        #else
        false
        #endif
    }

    /// Only the explicit settings action should call this. Polling never prompts.
    @discardableResult static func requestPermission() -> Bool {
        #if AGENT_BOARD_DIRECT
        AXIsProcessTrustedWithOptions([kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary)
        #else
        false
        #endif
    }

    /// Synchronous and bounded. Call this on a background queue, not the UI thread.
    static func read() -> [Reading] {
        readWithDiagnostics().readings
    }

    /// Only publish recognized chat identities and controls. A missing grant
    /// is distinct from a successful scan with no eligible chat windows.
    static func statusSnapshot() -> [[String: String]]? {
        guard isTrusted else { return nil }
        return read().map { ["id": $0.id, "title": $0.title, "status": $0.status.rawValue] }
    }

    static func readWithDiagnostics() -> Scan {
        #if AGENT_BOARD_DIRECT
        guard isTrusted else { return Scan(readings: [], diagnostics: Diagnostics()) }
        return DesktopChatAccessibilityReader(profile: .claude).scan()
        #else
        return Scan(readings: [], diagnostics: Diagnostics())
        #endif
    }

    static func exactReading(id: String, title: String, status: Status?, currentID: () -> String?) -> Reading? {
        guard currentID() == id else { return nil }
        return Reading(id: id, title: title, status: status ?? .open)
    }

    static func chatID(from url: URL) -> String? {
        chatID(from: url, host: "claude.ai", pathPrefix: "/chat/")
    }

    #if AGENT_BOARD_DIRECT
    static func projectThreadID(from url: URL) -> String? {
        guard let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              parts.scheme?.lowercased() == "https", parts.percentEncodedHost?.lowercased() == "claude.ai",
              parts.user == nil, parts.password == nil, parts.port == nil || parts.port == 443,
              parts.fragment == nil, let query = parts.percentEncodedQuery, query.hasPrefix("thread=") else { return nil }
        let path = parts.percentEncodedPath
        guard let prefix = ["/epitaxy/project/", "/code/project/"].first(where: { path.hasPrefix($0) }) else { return nil }
        let channel = String(path.dropFirst(prefix.count))
        let thread = String(query.dropFirst("thread=".count))
        func valid(_ value: String, prefix: String) -> Bool {
            guard value.hasPrefix(prefix) else { return false }
            let bytes = value.utf8.dropFirst(prefix.utf8.count)
            return (6...120).contains(bytes.count) && bytes.allSatisfy {
                (65...90).contains($0) || (97...122).contains($0) || (48...57).contains($0) || $0 == 95
            }
        }
        guard valid(channel, prefix: "chan_"), valid(thread, prefix: "cmsg_") else { return nil }
        return "project:" + channel + ":thread:" + thread
    }
    #endif

    static func chatID(from url: URL, host: String, pathPrefix: String) -> String? {
        guard let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              parts.scheme?.lowercased() == "https", parts.percentEncodedHost?.lowercased() == host,
              parts.user == nil, parts.password == nil, parts.port == nil || parts.port == 443 else { return nil }
        return chatID(fromPath: parts.percentEncodedPath, prefix: pathPrefix)
    }

    static func chatID(fromPath path: String, prefix: String) -> String? {
        guard path.hasPrefix(prefix) else { return nil }
        let rawID = String(path.dropFirst(prefix.count))
        guard rawID.utf8.count == 36, let uuid = UUID(uuidString: rawID),
              uuid.uuidString.lowercased() == rawID.lowercased() else { return nil }
        return uuid.uuidString.lowercased()
    }

    static func displayTitle(from pageTitle: String?) -> String {
        var title = String((pageTitle ?? "").unicodeScalars.prefix(200)).split(whereSeparator: \.isWhitespace).joined(separator: " ")
        for suffix in [" - Claude", " – Claude"] where title.hasSuffix(suffix) {
            title.removeLast(suffix.count)
            break
        }
        return title.isEmpty || title == "Claude" ? "Claude chat" : String(title.unicodeScalars.prefix(160))
    }

    static func classify(composer: Bool, stop: Bool, responding: Bool, send: Bool,
                         idleScopeComplete: Bool) -> Status? {
        guard composer else { return nil }
        if stop || responding { return .cooking }
        return send && idleScopeComplete ? .idle : nil
    }
}

#if AGENT_BOARD_DIRECT
final class DesktopChatAccessibilityReader {
    struct WindowTitleFallback {
        let chatTitle: (String?, String?) -> String?
        let identifier: (String, String) -> String
        let composerLabel: String
        let stopLabel: String
        let idleLabel: String
        // A shared Electron shell and composer are not provider identity.
        // Require a provider-specific control in the same composer container.
        let providerControlLabels: Set<String>

        func acceptsProviderControl(role: String, label: String, enabled: Bool, hidden: Bool) -> Bool {
            role == "AXButton" && enabled && !hidden && providerControlLabels.contains(label)
        }
    }

    struct ShellIdentity {
        let acceptsURL: (URL) -> Bool
        let currentLinkID: (URL, String?) -> String?
        let navigationLabels: Set<String>
        let titleFallback: WindowTitleFallback?
    }

    struct Profile {
        let bundleID: String
        let chatID: (URL) -> String?
        let displayTitle: (String?) -> String
        let fallbackTitle: String
        let composerLabels: Set<String>
        let stopLabels: Set<String>
        let idleLabels: Set<String>
        let responseLabels: Set<String>
        let windowLimit: Int
        let searchNestedWebAreas: Bool
        let shellIdentity: ShellIdentity?

        static var claude: Self {
            .init(bundleID: "com.anthropic.claudefordesktop",
                  chatID: ClaudeChatStatus.chatID(from:), displayTitle: ClaudeChatStatus.displayTitle(from:),
                  fallbackTitle: "Claude chat", composerLabels: ["Write your prompt to Claude"],
                  stopLabels: ["Stop response"], idleLabels: ["Send", "Send message", "Use voice mode"],
                  responseLabels: ["Claude is responding"], windowLimit: 32, searchNestedWebAreas: false,
                  shellIdentity: nil)
        }
    }

    // Read only the structural branch that owns this thread's composer.
    // The scan never descends into the transcript, navigation or message text.
    private struct ProjectPanelVisit<Element> {
        let node: Element
        let depth: Int
        let parent: Element?
        let outer: Element?
    }

    struct ProjectPanel<Element> {
        let role: (Element) -> String?
        let excluded: (Element) -> Bool
        let namedGroup: (Element, String) -> Bool
        let workingText: (Element) -> Bool
        let composer: (Element) -> Bool
        let stopButton: (Element) -> Bool
        let children: (Element) -> [Element]
        let available: () -> Bool

        private func structural(_ role: String) -> Bool {
            ["AXWebArea", "AXGroup", "AXSplitGroup", "AXScrollArea", "AXLayoutArea", "AXLayoutItem",
             "AXPane", "AXSection", "AXForm", "AXLandmarkMain", "AXLandmarkRegion"].contains(role)
        }

        func reading(in page: Element, for id: String, currentID: () -> String?,
                     headingTitle: ((Element) -> String?)? = nil) -> ClaudeChatStatus.Reading? {
            guard currentID() == id else { return nil }
            let status: ClaudeChatStatus.Status = working(in: page) ? .cooking : .open
            let title = headingTitle.flatMap { selectedThreadTitle(in: page, headingTitle: $0) } ?? ""
            return ClaudeChatStatus.exactReading(id: id, title: title, status: status, currentID: currentID)
        }

        private func selectedThreadTitle(in page: Element, headingTitle: (Element) -> String?) -> String? {
            // Claude places the selected thread heading in a toolbar immediately preceding
            // the branch with its named thread pane. Other panes also have toolbars.
            var stack: [(Element, Int, Element?)] = [(page, 0, nil)]
            var visited = 0
            while visited < 112, available(), let (node, depth, toolbar) = stack.popLast() {
                visited += 1
                guard let type = role(node), structural(type), !excluded(node),
                      type != "AXWebArea" || depth == 0 else { continue }
                if type == "AXGroup" && namedGroup(node, "Threads") {
                    guard let toolbar, containsThreadMessages(node) else { continue }
                    var headings = [Element]()
                    for item in children(toolbar) where !excluded(item) {
                        if role(item) == "AXHeading" { headings.append(item) }
                    }
                    guard headings.count == 1, let heading = headings.first else { continue }
                    if let title = headingTitle(heading), available() { return title }
                    continue
                }
                guard depth < 23, type != "AXGroup" || !namedGroup(node, "Thread messages") else { continue }
                let nested = children(node)
                var previous: Element?
                for child in nested {
                    let adjacent = previous.flatMap { role($0) == "AXToolbar" && !excluded($0) ? $0 : nil }
                    stack.append((child, depth + 1, adjacent ?? (nested.count == 1 ? toolbar : nil)))
                    previous = child
                }
            }
            return nil
        }

        private func containsThreadMessages(_ pane: Element) -> Bool {
            var stack = [(pane, 0)]
            var visited = 0
            while visited < 36, available(), let (node, depth) = stack.popLast() {
                visited += 1
                guard let type = role(node), structural(type), type != "AXWebArea", !excluded(node) else { continue }
                if type == "AXGroup" && namedGroup(node, "Thread messages") { return true }
                guard depth < 9 else { continue }
                stack.append(contentsOf: children(node).reversed().map { ($0, depth + 1) })
            }
            return false
        }

        func working(in page: Element) -> Bool {
            // The expanded Browser layout puts the actual thread beside a
            // separate Threads list. Start from the transcript landmark and
            // try at most two enclosing branch points. An inner transcript
            // wrapper can contain controls of its own but no reply footer.
            var stack = [ProjectPanelVisit(node: page, depth: 0, parent: nil, outer: nil)]
            var visited = 0
            while visited < 128, available(), let visit = stack.popLast() {
                visited += 1
                let node = visit.node
                guard let type = role(node), structural(type), !excluded(node),
                      type != "AXWebArea" || visit.depth == 0 else { continue }
                if type == "AXGroup" && namedGroup(node, "Thread messages") {
                    if let parent = visit.parent, panelIsWorking(parent, requireStop: true) { return true }
                    if let outer = visit.outer, panelIsWorking(outer, requireStop: true) { return true }
                    continue
                }
                if type == "AXGroup" && namedGroup(node, "Threads") {
                    if panelIsWorking(node, requireStop: false) { return true }
                    continue
                }
                guard visit.depth < 22 else { continue }
                let nested = children(node)
                let parent = nested.count > 1 ? node : visit.parent
                let outer = nested.count > 1 ? visit.parent : visit.outer
                stack.append(contentsOf: nested.map { ProjectPanelVisit(node: $0, depth: visit.depth + 1, parent: parent, outer: outer) })
            }
            return false
        }

        private func panelIsWorking(_ panel: Element, requireStop: Bool) -> Bool {
            // Electron inserts groups that web accessibility views flatten.
            // Unwrap only a single-child structural path. Sibling branches
            // must still belong to this panel in transcript/status/footer order.
            var branches = children(panel)
            for _ in 0..<4 {
                guard branches.count == 1, let node = branches.first, role(node) == "AXGroup",
                      !excluded(node), !namedGroup(node, "Thread messages") else { break }
                branches = children(node)
            }
            var messages: Int?
            var footer: Int?
            var input: Element?
            var inputIndex: Int?
            var stopBranches: [Int] = []
            var statusBoxes: [(Int, Element)] = []
            for (index, branch) in branches.enumerated() {
                var stack = [(branch, 0)]
                var count = 0
                while let (node, depth) = stack.popLast(), count < 64, available() {
                    count += 1
                    guard let type = role(node), !excluded(node) else { continue }
                    if type == "AXGroup" && namedGroup(node, "Thread messages") {
                        guard messages == nil else { return false }
                        messages = index
                        continue
                    }
                    if type == "AXGroup" && namedGroup(node, "Latest from this thread") {
                        guard footer == nil else { return false }
                        footer = index
                        continue
                    }
                    if requireStop && type == "AXButton" && stopButton(node) { stopBranches.append(index) }
                    if type == "AXTextArea" || type == "AXTextField" {
                        if composer(node) {
                            guard input == nil else { return false }
                            input = node
                            inputIndex = index
                        }
                        continue
                    }
                    if type == "AXStaticText" && depth == 0 { statusBoxes.append((index, node)) }
                    guard depth < 16 && structural(type) && type != "AXWebArea",
                          type != "AXGroup" || !namedGroup(node, "Threads") else { continue }
                    let nested = children(node)
                    if depth == 0 && nested.count == 1, let only = nested.first,
                       role(only) == "AXStaticText", !excluded(only) {
                        statusBoxes.append((index, only))
                        continue
                    }
                    stack.append(contentsOf: nested.map { ($0, depth + 1) })
                }
            }
            guard let messages, let footer, let inputIndex, let input, messages < footer, footer <= inputIndex,
                  (!requireStop || (messages == 0 && footer == inputIndex && footer == branches.count - 1
                                    && stopBranches == [inputIndex])), available(), composer(input) else { return false }
            let statuses = statusBoxes.filter { $0.0 > messages && $0.0 < footer }
            guard statuses.count == 1, !requireStop || statuses[0].0 == messages + 1 else { return false }
            return workingText(statuses[0].1) && available()
        }
    }

    private static let containers: Set<String> = [
        "AXWindow", "AXWebArea", "AXGroup", "AXSplitGroup", "AXScrollArea", "AXLayoutArea",
        "AXLayoutItem", "AXToolbar", "AXPane", "AXSection", "AXForm", "AXUnknown",
        "AXWebApplication", "AXLandmarkMain", "AXLandmarkRegion",
    ]
    private static let ignoredLandmarks: Set<String> = [
        "AXLandmarkNavigation", "AXLandmarkComplementary", "AXLandmarkSearch",
    ]
    private static let navigationContainers: Set<String> = [
        "AXLandmarkNavigation", "AXLandmarkComplementary", "AXList", "AXListItem", "AXOutline", "AXRow",
        "AXMenu", "AXMenuItem", "AXTabGroup", "AXDisclosureTriangle",
    ]

    // General AX reads exclude values, text ranges and selected text. A single
    // verified project status slot has its own exact-match accessor below.
    private enum Attribute: String {
        case windows = "AXWindows", children = "AXChildren"
        case mainWindow = "AXMainWindow", focusedWindow = "AXFocusedWindow", visibleChildren = "AXVisibleChildren"
        case role = "AXRole", subrole = "AXSubrole", hidden = "AXHidden", minimized = "AXMinimized"
        case url = "AXURL", title = "AXTitle", description = "AXDescription", enabled = "AXEnabled"
        case placeholder = "AXPlaceholderValue", help = "AXHelp", ariaCurrent = "AXARIACurrent"
        case label = "AXLabelValue", titleElement = "AXTitleUIElement"
    }

    private struct Node {
        let element: AXUIElement
        let parents: [AXUIElement]
    }

    private struct CurrentLink {
        let element: AXUIElement
        let id: String
    }

    /// Rotate both stages independently. Never publish a window until its active route
    /// was verified during this pass. Preserve a title only for that same window and route.
    struct WindowSamples {
        typealias Reading = ClaudeChatStatus.Reading
        private struct Sample {
            let reading: Reading
            let observed: TimeInterval
        }
        private var samples: [String: Sample] = [:]
        private var lastIdentity: [String: UInt64] = [:]
        private var lastActivity: [String: UInt64] = [:]
        private var sequence: UInt64 = 0

        private func ordered(_ keys: [String], by last: [String: UInt64]) -> [String] {
            keys.enumerated().sorted { a, b in
                let first = last[a.element] ?? 0, second = last[b.element] ?? 0
                return first == second ? a.offset < b.offset : first < second
            }.map(\.element)
        }

        mutating func scan<Page>(windows: [String], now: () -> TimeInterval,
                                 mayIdentify: () -> Bool, identify: (String) -> (Page, Reading)?,
                                 startActivity: () -> Void, mayClassify: () -> Bool,
                                 classify: (String, Page, Reading) -> Reading?) -> [Reading] {
            let current = Set(windows)
            samples = samples.filter { current.contains($0.key) }
            lastIdentity = lastIdentity.filter { current.contains($0.key) }
            lastActivity = lastActivity.filter { current.contains($0.key) }
            var identified: [String: (Page, Reading)] = [:]
            for key in ordered(windows, by: lastIdentity) {
                guard mayIdentify() else { break }
                sequence += 1
                lastIdentity[key] = sequence
                guard let (page, identity) = identify(key) else {
                    samples.removeValue(forKey: key)
                    continue
                }
                identified[key] = (page, identity)
                if samples[key]?.reading.id != identity.id { samples.removeValue(forKey: key) }
            }
            startActivity()
            for key in ordered(windows.filter { identified[$0] != nil }, by: lastActivity).prefix(4) {
                guard mayClassify(), let (page, identity) = identified[key] else { break }
                sequence += 1
                lastActivity[key] = sequence
                guard let reading = classify(key, page, identity), identity.id == reading.id else {
                    // The route changed or became unreadable while inspecting its controls.
                    identified.removeValue(forKey: key)
                    samples.removeValue(forKey: key)
                    continue
                }
                let named = Reading(id: reading.id, title: reading.title.isEmpty ? (samples[key]?.reading.title ?? "") : reading.title,
                                    status: reading.status)
                samples[key] = Sample(reading: named, observed: now())
            }
            let end = now()
            var unique: [String: Reading] = [:]
            for key in windows {
                guard let (_, identity) = identified[key] else { continue }
                let sample = samples[key]
                let fresh = sample.map { end >= $0.observed && end - $0.observed <= 6 } ?? false
                let row = Reading(id: identity.id,
                                  title: identity.title.isEmpty ? (sample?.reading.title ?? "") : identity.title,
                                  status: fresh ? (sample?.reading.status ?? .open) : .open)
                if let prior = unique[row.id], prior.status == .cooking || (prior.status == .idle && row.status == .open) { continue }
                unique[row.id] = row
            }
            return unique.values.sorted { $0.id < $1.id }
        }
    }

    private final class ClaudeWindowSchedule: @unchecked Sendable {
        let lock = NSLock()
        var samples = WindowSamples()
    }

    private static let claudeSchedule = ClaudeWindowSchedule()
    // An AX window is an opaque object. Compare references by CFEqual rather
    // than treating a title, position, or pointer hash as a window identifier.
    private final class WindowTokens: @unchecked Sendable {
        private struct Entry {
            let application: String
            let window: AXUIElement
            let token: String
        }

        private let lock = NSLock()
        private var entries: [Entry] = []

        func token(for window: AXUIElement, application: String) -> String {
            lock.lock()
            defer { lock.unlock() }
            if let index = entries.firstIndex(where: { $0.application == application && CFEqual($0.window, window) }) {
                let entry = entries.remove(at: index)
                entries.append(entry)
                return entry.token
            }
            if entries.count >= 32 { entries.removeFirst() }
            let token = UUID().uuidString.lowercased()
            entries.append(.init(application: application, window: window, token: token))
            return token
        }
    }

    private static let windowTokens = WindowTokens()
    private static let claudeWindowTokens = WindowTokens()

    private let deadline = ProcessInfo.processInfo.systemUptime + 2.2
    private var phaseDeadline = TimeInterval.infinity
    private var phaseRequests = Int.max
    private var timeLimit: TimeInterval { min(deadline, phaseDeadline) }
    private var requests: Int
    private var projectAllowanceUsed = false
    private var readFailures = 0
    private var diagnostics = ClaudeChatStatus.Diagnostics()
    private var scanningControls = false
    private var reservingVerification = false
    private let profile: Profile
    private var available: Bool {
        min(requests, phaseRequests) > (reservingVerification ? 12 : 0)
            && ProcessInfo.processInfo.systemUptime < timeLimit - (reservingVerification ? 0.20 : 0)
    }

    init(profile: Profile) {
        self.profile = profile
        self.requests = profile.shellIdentity == nil ? 900 : 1_600
    }

    func scan() -> ClaudeChatStatus.Scan {
        if profile.bundleID == "com.anthropic.claudefordesktop" { return scanClaudeWindows() }
        var readings: [String: ClaudeChatStatus.Reading] = [:]
        for app in NSRunningApplication.runningApplications(withBundleIdentifier: profile.bundleID).prefix(2) {
            guard available else { break }
            diagnostics.applications += 1
            guard app.bundleIdentifier == profile.bundleID, !app.isTerminated else { continue }
            let root = AXUIElementCreateApplication(app.processIdentifier)
            var windows: [AXUIElement] = []
            for candidate in [element(root, .mainWindow), element(root, .focusedWindow)].compactMap({ $0 })
                + elements(root, .windows, limit: profile.windowLimit) {
                if !windows.contains(where: { CFEqual($0, candidate) }) { windows.append(candidate) }
            }
            diagnostics.windows += windows.count
            for window in windows.prefix(profile.windowLimit) {
                guard available else { break }
                // Minimized windows and hidden apps can still expose their
                // current controls. Only unreadable/hidden content is unknown.
                guard flag(window, .hidden) != true else { continue }
                diagnostics.visibleWindows += 1
                let application = "\(app.processIdentifier):\(app.launchDate?.timeIntervalSinceReferenceDate ?? -1)"
                guard let reading = read(window: window, application: application) else { continue }
                if let prior = readings[reading.id], prior.status == .cooking || (prior.status == .idle && reading.status == .open) { continue }
                readings[reading.id] = reading
            }
        }
        diagnostics.classifications = readings.count
        diagnostics.deadlineReached = ProcessInfo.processInfo.systemUptime >= deadline
        diagnostics.requestLimitReached = requests == 0
        return .init(readings: readings.values.sorted { $0.id < $1.id }, diagnostics: diagnostics)
    }

    private func scanClaudeWindows() -> ClaudeChatStatus.Scan {
        let schedule = Self.claudeSchedule
        schedule.lock.lock()
        defer { schedule.lock.unlock() }
        var windows: [String: AXUIElement] = [:]
        var discoveryOrder: [String] = []
        for app in NSRunningApplication.runningApplications(withBundleIdentifier: profile.bundleID).prefix(2) {
            guard available, !app.isTerminated else { continue }
            diagnostics.applications += 1
            let application = "\(app.processIdentifier):\(app.launchDate?.timeIntervalSinceReferenceDate ?? -1)"
            let root = AXUIElementCreateApplication(app.processIdentifier)
            let listed = [element(root, .focusedWindow), element(root, .mainWindow)].compactMap { $0 }
                + elements(root, .windows, limit: profile.windowLimit)
            for window in listed {
                guard windows.count < profile.windowLimit else { break }
                let key = Self.claudeWindowTokens.token(for: window, application: application)
                if windows.updateValue(window, forKey: key) == nil { discoveryOrder.append(key) }
            }
        }
        diagnostics.windows = windows.count
        // Reserve time for activity even when every attempted identity is slow. Each
        // identity attempt advances the queue, including unreadable or ambiguous windows.
        let identityDeadline = deadline - 1.2
        requests = 4_800
        let rows = schedule.samples.scan(windows: discoveryOrder, now: { ProcessInfo.processInfo.systemUptime },
            mayIdentify: { self.requests > 0 && ProcessInfo.processInfo.systemUptime < identityDeadline },
            identify: { key -> (AXUIElement, ClaudeChatStatus.Reading)? in
                guard let window = windows[key] else { return nil }
                self.phaseDeadline = min(identityDeadline, ProcessInfo.processInfo.systemUptime + (windows.count == 1 ? 0.7 : 0.18))
                self.phaseRequests = 340
                guard self.flag(window, .hidden) != true, let document = self.document(in: window),
                      let id = document.project ?? document.chat else { return nil }
                let title = document.project == nil ? self.readTitle(document.page) : ""
                guard let identity = ClaudeChatStatus.exactReading(id: id, title: title, status: nil, currentID: {
                    guard self.flag(document.page, .hidden) != true, let url = self.pageURL(of: document.page) else { return nil }
                    return self.profile.chatID(url) ?? ClaudeChatStatus.projectThreadID(from: url)
                }) else { return nil }
                self.diagnostics.visibleWindows += 1
                return (document.page, identity)
            },
            startActivity: {
                self.diagnostics.requestLimitReached = self.requests == 0
                self.phaseDeadline = self.deadline
                self.phaseRequests = Int.max
                self.requests = 900
            },
            mayClassify: { self.available },
            classify: { key, page, identity in
                guard let window = windows[key] else { return nil }
                let project = identity.id.hasPrefix("project:")
                return self.classify(window: window, application: "", document:
                    (page, project ? nil : identity.id, project ? identity.id : nil, nil))
            })
        diagnostics.classifications = rows.count
        diagnostics.deadlineReached = ProcessInfo.processInfo.systemUptime >= deadline
        diagnostics.requestLimitReached = diagnostics.requestLimitReached || requests == 0
        return .init(readings: rows, diagnostics: diagnostics)
    }

    private typealias Document = (page: AXUIElement, chat: String?, project: String?, shell: URL?)

    private func read(window: AXUIElement, application: String) -> ClaudeChatStatus.Reading? {
        guard let document = document(in: window) else { return nil }
        return classify(window: window, application: application, document: document)
    }

    private func document(in window: AXUIElement) -> Document? {
        var page: AXUIElement?
        var pageID: String?
        var projectID: String?
        var shellURL: URL?
        let isClaude = profile.bundleID == "com.anthropic.claudefordesktop"
        var competingDocuments = false
        walk(window, maxNodes: 112, maxDepth: 12, descendIntoWebAreas: profile.searchNestedWebAreas) { node, role, _ in
            guard role == "AXWebArea" else { return false }
            self.diagnostics.webAreas += 1
            guard self.flag(node.element, .hidden) != true,
                  let url = self.pageURL(of: node.element) else { return false }
            self.diagnostics.pageURLs += 1
            if url.scheme?.lowercased() == "app" { self.diagnostics.shellURLs += 1 }
            if isClaude && node.parents.contains(where: { self.flag($0, .hidden) == true }) { return false }
            if let id = self.profile.chatID(url) {
                if isClaude && page != nil { competingDocuments = true; return true }
                page = node.element
                pageID = id
                return !isClaude
            }
            if isClaude, let id = ClaudeChatStatus.projectThreadID(from: url) {
                if page != nil { competingDocuments = true; return true }
                page = node.element
                projectID = id
                return false
            }
            if self.profile.shellIdentity?.acceptsURL(url) == true {
                self.diagnostics.acceptedShells += 1
                page = node.element
                shellURL = url
                return true
            }
            return false
        }
        guard let page, !competingDocuments, !isClaude || available else { return nil }
        return (page, pageID, projectID, shellURL)
    }

    private func classify(window: AXUIElement, application: String, document: Document) -> ClaudeChatStatus.Reading? {
        let (page, pageID, projectID, shellURL) = document
        let isClaude = profile.bundleID == "com.anthropic.claudefordesktop"
        // Save enough budget for the same-page check even on an unusually large conversation.
        reservingVerification = isClaude
        defer { reservingVerification = false }
        func currentExactID() -> String? {
            reservingVerification = false
            guard flag(page, .hidden) != true, let url = pageURL(of: page) else { return nil }
            return projectID == nil ? profile.chatID(url) : ClaudeChatStatus.projectThreadID(from: url)
        }
        func openChat() -> ClaudeChatStatus.Reading? {
            guard isClaude, let id = pageID else { return nil }
            reservingVerification = false
            return ClaudeChatStatus.exactReading(id: id, title: readTitle(page), status: nil, currentID: currentExactID)
        }
        if let projectID {
            // Only the first exact project route gets the additional budget
            // for nested split layouts. The 2.2s deadline covers all windows.
            if !projectAllowanceUsed {
                projectAllowanceUsed = true
                requests += 700
            }
            let panel = ProjectPanel<AXUIElement>(
                role: { self.value($0, .role) as? String },
                excluded: { node in
                    self.flag(node, .hidden) == true ||
                        (self.value(node, .subrole) as? String).map(Self.ignoredLandmarks.contains) == true
                },
                namedGroup: { self.match($0, [$1]) != nil },
                workingText: { self.projectWorkingLabel(on: $0) },
                composer: { self.matchesComposer($0, labels: ["Write your reply to Claude"], desktopShell: false) },
                stopButton: { self.flag($0, .enabled) != false && self.controlLabel($0, expected: ["Stop"]) != nil },
                children: { self.elements($0, .children, limit: 24, preferEnd: true) },
                available: { self.available })
            // The panel verifies the exact route both before and after any label or status reads.
            var firstCheck = true
            guard let reading = panel.reading(in: page, for: projectID, currentID: {
                if firstCheck {
                    firstCheck = false
                    return self.pageURL(of: page).flatMap(ClaudeChatStatus.projectThreadID(from:))
                }
                return currentExactID()
            }, headingTitle: { heading in
                // Only the selected toolbar's single direct heading reaches this accessor.
                let raw = (self.value(heading, .title) as? String) ?? (self.value(heading, .description) as? String)
                guard let raw else { return nil }
                let title = ClaudeChatStatus.displayTitle(from: raw)
                return title == self.profile.fallbackTitle ? nil : title
            }) else { return nil }
            diagnostics.verifiedPages += 1
            if reading.status == .cooking { diagnostics.respondingMarkers += 1 }
            return reading
        }
        let fallback = pageID == nil && shellURL != nil ? profile.shellIdentity?.titleFallback : nil
        let fallbackTitle = fallback.flatMap { windowChatTitle(window: window, page: page, using: $0) }
        let useTitle = fallbackTitle != nil
        let link = shellURL != nil && !useTitle ? profile.shellIdentity.flatMap { currentChatLink(in: page, using: $0) } : nil
        let exactID = pageID ?? link?.id
        guard exactID != nil || fallbackTitle != nil else { return nil }
        diagnostics.verifiedPages += 1

        // The shell fallback must not broaden its provider-specific composer
        // label with generic/Work labels accepted on an exact chat URL.
        let composerLabels = useTitle ? Set(fallback.map { [$0.composerLabel] } ?? []) : profile.composerLabels
        let stopLabels = profile.stopLabels.union(fallback.map { [$0.stopLabel] } ?? [])
        let idleLabels = profile.idleLabels.union(fallback.map { [$0.idleLabel] } ?? [])
        let pageNode = Node(element: page, parents: [])
        var main: Node?
        walk(page, maxNodes: 36, maxDepth: 7, omitScrollAreas: true) { node, role, subrole in
            guard role == "AXLandmarkMain" || subrole == "AXLandmarkMain" else { return false }
            main = node
            return true
        }
        if main != nil { diagnostics.mainPanes += 1 }
        var composer: Node?
        var responding = false
        func lookForComposer(in scope: Node, omitScrollAreas: Bool, maxNodes: Int) {
            walk(scope.element, parents: scope.parents, maxNodes: maxNodes, maxDepth: 23,
                 tailFirst: true, omitScrollAreas: omitScrollAreas) { node, role, subrole in
                if role == "AXTextArea" || role == "AXTextField" {
                    self.diagnostics.textInputs += 1
                    if self.flag(node.element, .hidden) != true, self.flag(node.element, .enabled) != false,
                       self.matchesComposer(node.element, labels: composerLabels, desktopShell: useTitle) {
                        composer = node
                        return true
                    }
                }
                // Only an actual status element may expose a response marker.
                if !useTitle, !responding, node.parents.count <= 6,
                   self.isResponseStatus(node.element, role: role, subrole: subrole) { responding = true }
                return false
            }
        }
        // Prefer the main landmark and the tail of its structural branches. A
        // long transcript/sidebar no longer fills the queue before the composer.
        if useTitle {
            if let main { lookForComposer(in: main, omitScrollAreas: false, maxNodes: 130) }
            if composer == nil { lookForComposer(in: pageNode, omitScrollAreas: false, maxNodes: 200) }
        } else {
            if let main { lookForComposer(in: main, omitScrollAreas: true, maxNodes: 105) }
            if composer == nil { lookForComposer(in: pageNode, omitScrollAreas: true, maxNodes: 130) }
            if composer == nil { lookForComposer(in: main ?? pageNode, omitScrollAreas: false, maxNodes: 185) }
        }
        guard let composer else { return openChat() }
        diagnostics.composers += 1

        var stop = false
        var send = false
        var idleScopeComplete = false
        var providerVerified = !useTitle
        var providerControl: AXUIElement?
        var seenButtons: [AXUIElement] = []
        let controlLabels = stopLabels.union(idleLabels)
        // Keep control-name reads close to the composer and out of the transcript
        // scroll area, recents, and nested web documents.
        for ancestor in composer.parents.suffix(5).reversed() {
            let scopeIsPage = CFEqual(ancestor, page)
            // Do not accept another composer's model picker or a global mode
            // selector from the page/sidebar as evidence for this composer.
            if useTitle && (scopeIsPage || main.map({ CFEqual(ancestor, $0.element) }) == true) { break }
            scanningControls = true
            let initialControlReadFailures = readFailures
            // Claude's finished composer contains nested structural wrappers
            // beyond six levels. Keep the node/request/time bounds, but allow
            // the narrow control scope to finish before considering it idle.
            let scopeComplete = walk(ancestor, maxNodes: 54, maxDepth: scopeIsPage ? 2 : 24,
                                     tailFirst: true, omitScrollAreas: true) { node, role, subrole in
                if role == "AXButton", !seenButtons.contains(where: { CFEqual($0, node.element) }) {
                    seenButtons.append(node.element)
                    self.diagnostics.buttons += 1
                    guard self.flag(node.element, .hidden) != true else { return false }
                    if useTitle, let fallback,
                       let label = self.match(node.element, fallback.providerControlLabels, extra: [.help, .label]),
                       fallback.acceptsProviderControl(role: role, label: label,
                                                       enabled: self.flag(node.element, .enabled) != false, hidden: false) {
                        providerVerified = true
                        providerControl = node.element
                    }
                    guard let label = self.controlLabel(node.element, expected: controlLabels) else { return false }
                    if stopLabels.contains(label), self.flag(node.element, .enabled) != false {
                        stop = true
                        self.diagnostics.stopControls += 1
                        return providerVerified
                    }
                    if idleLabels.contains(label) {
                        send = true
                        self.diagnostics.sendControls += 1
                    }
                } else if !useTitle && self.isResponseStatus(node.element, role: role, subrole: subrole) {
                    responding = true
                    return true
                }
                return false
            }
            scanningControls = false
            diagnostics.controlReadFailures += readFailures - initialControlReadFailures
            // A complete scan of the nearest composer-control scope is enough
            // to establish idle. Rewalking every wider ancestor after finding
            // Send can exhaust the AX budget on a finished long response.
            // Active controls retain precedence, and truncated scopes cannot
            // establish that no Stop/response control was present.
            if !scopeComplete { diagnostics.incompleteControlScopes += 1 }
            if send && scopeComplete {
                idleScopeComplete = true
                diagnostics.completeIdleScopes += 1
            }
            if providerVerified && (stop || responding || idleScopeComplete) { break }
        }
        if responding { diagnostics.respondingMarkers += 1 }
        guard providerVerified,
              let status = ClaudeChatStatus.classify(composer: true, stop: stop, responding: responding,
                                                    send: send, idleScopeComplete: idleScopeComplete),
              available else { return openChat() }
        reservingVerification = false
        // Recheck the page identity before returning evidence obtained in a UI
        // that can navigate while this scan is underway.
        if let fallback, let fallbackTitle, let shellURL {
            guard pageURL(of: page) == shellURL,
                  windowChatTitle(window: window, page: page, using: fallback) == fallbackTitle,
                  let providerControl,
                  flag(providerControl, .hidden) != true, flag(providerControl, .enabled) != false,
                  match(providerControl, fallback.providerControlLabels, extra: [.help, .label]) != nil else { return nil }
            if requests > 500, let shell = profile.shellIdentity, let verified = currentChatLink(in: page, using: shell),
               readTitle(verified.element) == String(fallbackTitle.prefix(160)),
               pageURL(of: page) == shellURL,
               currentChatID(of: verified.element, using: shell) == verified.id {
                return .init(id: verified.id, title: String(fallbackTitle.prefix(160)), status: status)
            }
            let token = Self.windowTokens.token(for: window, application: application)
            return .init(id: fallback.identifier(token, fallbackTitle), title: String(fallbackTitle.prefix(160)), status: status)
        }
        guard let id = exactID else { return nil }
        let title: String
        if let link, let shellURL, let shell = profile.shellIdentity {
            title = readTitle(link.element)
            guard pageURL(of: page) == shellURL, value(link.element, .role) as? String == "AXLink",
                  currentChatID(of: link.element, using: shell) == id else { return nil }
        } else {
            title = readTitle(page)
            guard pageURL(of: page).flatMap(profile.chatID) == id else { return nil }
        }
        return .init(id: id, title: title, status: status)
    }

    private func windowChatTitle(window: AXUIElement, page: AXUIElement, using fallback: WindowTitleFallback) -> String? {
        fallback.chatTitle(value(window, .title) as? String, value(page, .title) as? String)
    }

    private func currentChatLink(in page: AXUIElement, using shell: ShellIdentity) -> CurrentLink? {
        var navigation: AXUIElement?
        walk(page, maxNodes: 120, maxDepth: 16, includeNavigation: true) { node, role, subrole in
            guard role == "AXLandmarkNavigation" || subrole == "AXLandmarkNavigation" else { return false }
            self.diagnostics.navigationLandmarks += 1
            guard self.flag(node.element, .hidden) != true,
                  self.match(node.element, shell.navigationLabels) != nil else { return false }
            self.diagnostics.historyLandmarks += 1
            navigation = node.element
            return true
        }
        guard let navigation else { return nil }
        var current: CurrentLink?
        var ambiguous = false
        func consider(_ link: AXUIElement) -> Bool {
            diagnostics.historyLinks += 1
            guard let id = currentChatID(of: link, using: shell) else { return false }
            if let current, current.id != id {
                ambiguous = true
                return true
            }
            if current == nil { current = CurrentLink(element: link, id: id) }
            return false
        }
        let links = visibleHistoryLinks(in: navigation)
        if links.isEmpty {
            walk(navigation, maxNodes: 180, maxDepth: 23, includeNavigation: true, leadingDepthFirst: true) { node, role, _ in
                role == "AXLink" && consider(node.element)
            }
        } else {
            diagnostics.searchedHistoryLinks += links.count
            for link in links where value(link, .role) as? String == "AXLink" {
                if consider(link) { break }
            }
        }
        return ambiguous ? nil : current
    }

    private func visibleHistoryLinks(in navigation: AXUIElement) -> [AXUIElement] {
        guard budget(navigation) else { return [] }
        let search: [String: Any] = ["AXSearchKey": "AXLinkSearchKey", "AXVisibleOnly": true,
                                     "AXDirection": "AXDirectionNext", "AXResultsLimit": 64]
        var result: CFTypeRef?
        let status = AXUIElementCopyParameterizedAttributeValue(
            navigation, "AXUIElementsForSearchPredicate" as CFString, search as CFDictionary, &result
        )
        guard status == .success, let links = result as? [AXUIElement], links.count <= 64 else { return [] }
        return links
    }

    private func currentChatID(of link: AXUIElement, using shell: ShellIdentity) -> String? {
        // Read the current-page marker before looking at the URL so non-current
        // links in the user's history never have their destinations read.
        guard let current = value(link, .ariaCurrent) as? String, current == "page",
              flag(link, .hidden) != true else { return nil }
        diagnostics.currentLinks += 1
        guard let url = pageURL(of: link) else { return nil }
        diagnostics.currentLinkURLs += 1
        return shell.currentLinkID(url, current)
    }

    private func readTitle(_ element: AXUIElement) -> String {
        let title = profile.displayTitle(value(element, .title) as? String)
        return title == profile.fallbackTitle ? profile.displayTitle(value(element, .description) as? String) : title
    }

    @discardableResult
    private func walk(_ root: AXUIElement, parents: [AXUIElement] = [], maxNodes: Int, maxDepth: Int,
                      tailFirst: Bool = false, omitScrollAreas: Bool = false,
                      descendIntoWebAreas: Bool = false, includeNavigation: Bool = false, leadingDepthFirst: Bool = false,
                      visit: (Node, String, String?) -> Bool) -> Bool {
        var nodes = [Node(element: root, parents: parents)]
        var index = 0
        var visited = 0
        var unreadableNode = false
        var completeChildren = true
        let initialReadFailures = readFailures
        let useStack = tailFirst || leadingDepthFirst
        while (useStack ? !nodes.isEmpty : index < nodes.count), visited < maxNodes, available {
            let node = useStack ? nodes.removeLast() : nodes[index]
            if !useStack { index += 1 }
            visited += 1
            diagnostics.nodes += 1
            guard let role = value(node.element, .role) as? String else {
                diagnostics.roleReadFailures += 1
                unreadableNode = true
                continue
            }
            let depth = node.parents.count - parents.count
            let subrole = role == "AXGroup" ? value(node.element, .subrole) as? String : nil
            if !includeNavigation, let subrole, Self.ignoredLandmarks.contains(subrole) { continue }
            if visit(node, role, subrole) { return false }
            guard Self.containers.contains(role) || (includeNavigation && Self.navigationContainers.contains(role)),
                  (role != "AXWebArea" || depth == 0 || descendIntoWebAreas),
                  (!omitScrollAreas || role != "AXScrollArea" || depth == 0) else { continue }
            if depth >= maxDepth {
                // A depth boundary is complete only when the container is
                // proven empty. Navigation/transcript exclusions above remain
                // deliberate exclusions from the composer-control scope.
                let boundary = elementBatch(node.element, .children, limit: 1, preferEnd: true)
                if !boundary.complete || !boundary.elements.isEmpty {
                    completeChildren = false
                    diagnostics.depthTruncations += 1
                    if scanningControls { diagnostics.controlDepthTruncations += 1 }
                }
                continue
            }
            var batch: (elements: [AXUIElement], complete: Bool) = ([], false)
            if role == "AXScrollArea", !includeNavigation {
                batch = elementBatch(node.element, .visibleChildren, limit: 24, preferEnd: tailFirst)
            }
            if batch.elements.isEmpty { batch = elementBatch(node.element, .children, limit: 24, preferEnd: tailFirst) }
            if !batch.complete { completeChildren = false }
            let children = batch.elements
            let parents = node.parents + [node.element]
            if leadingDepthFirst {
                nodes.append(contentsOf: children.reversed().map { Node(element: $0, parents: parents) })
            } else {
                nodes.append(contentsOf: children.map { Node(element: $0, parents: parents) })
            }
        }
        if visited == maxNodes && (useStack ? !nodes.isEmpty : index < nodes.count) { diagnostics.walkLimits += 1 }
        return available && !unreadableNode && completeChildren && readFailures == initialReadFailures
            && (useStack ? nodes.isEmpty : index >= nodes.count)
    }

    private func isResponseStatus(_ element: AXUIElement, role: String, subrole: String?) -> Bool {
        guard role == "AXStatus" || role == "AXBusyIndicator" || role == "AXProgressIndicator" ||
              subrole == "AXApplicationStatus" else { return false }
        return flag(element, .hidden) != true && match(element, profile.responseLabels) != nil
    }

    private func matchesComposer(_ input: AXUIElement, labels: Set<String>, desktopShell: Bool) -> Bool {
        let extra: [Attribute] = desktopShell ? [.placeholder, .help, .label] : [.placeholder]
        if match(input, labels, extra: extra) != nil { return true }
        guard desktopShell, let title = element(input, .titleElement) else { return false }
        return match(title, labels, extra: [.label]) != nil
    }

    private func controlLabel(_ control: AXUIElement, expected: Set<String>) -> String? {
        // Electron can expose an icon button's accessible name through its
        // label or title element instead of AXTitle/AXDescription. Read these
        // only for controls inside the verified composer's structural scope.
        if let label = match(control, expected, extra: [.help, .label]) { return label }
        guard let title = element(control, .titleElement) else { return nil }
        return match(title, expected, extra: [.label])
    }

    private func match(_ element: AXUIElement, _ expected: Set<String>, extra: [Attribute] = []) -> String? {
        for attribute in [Attribute.description, .title] + extra {
            if let label = value(element, attribute) as? String,
               label.utf8.count <= 128 {
                let normalized = label.trimmingCharacters(in: .whitespacesAndNewlines)
                if expected.contains(normalized) { return normalized }
            }
        }
        return nil
    }

    private func projectWorkingLabel(on verifiedStatusSlot: AXUIElement) -> Bool {
        // Electron exposes the fixed status as a static text value. Only the
        // unique non-transcript slot between the two verified thread landmarks
        // reaches this accessor. Inputs and ordinary text never do.
        guard value(verifiedStatusSlot, .role) as? String == "AXStaticText",
              flag(verifiedStatusSlot, .hidden) != true, budget(verifiedStatusSlot) else { return false }
        var raw: CFTypeRef?
        guard AXUIElementCopyAttributeValue(verifiedStatusSlot, kAXValueAttribute as CFString, &raw) == .success,
              let raw, CFGetTypeID(raw) == CFStringGetTypeID() else { return false }
        let label = unsafeBitCast(raw, to: CFString.self)
        let expected = "Claude is working" as CFString
        return CFStringGetLength(label) == CFStringGetLength(expected)
            && CFStringCompare(label, expected, []) == .compareEqualTo
    }

    private func pageURL(of element: AXUIElement) -> URL? {
        let raw = value(element, .url)
        return (raw as? URL) ?? (raw as? String).flatMap { URL(string: $0) }
    }

    private func element(_ parent: AXUIElement, _ attribute: Attribute) -> AXUIElement? {
        guard let raw = value(parent, attribute), CFGetTypeID(raw) == AXUIElementGetTypeID() else { return nil }
        return unsafeBitCast(raw, to: AXUIElement.self)
    }

    private func flag(_ element: AXUIElement, _ attribute: Attribute) -> Bool? {
        (value(element, attribute) as? NSNumber)?.boolValue
    }

    private func budget(_ element: AXUIElement) -> Bool {
        let remaining = timeLimit - ProcessInfo.processInfo.systemUptime
        guard available, remaining > 0.002 else { return false }
        requests -= 1
        phaseRequests -= 1
        let result = AXUIElementSetMessagingTimeout(element, Float(min(0.12, remaining)))
        if result != .success { readFailures += 1 }
        return result == .success
    }

    private func value(_ element: AXUIElement, _ attribute: Attribute) -> CFTypeRef? {
        guard budget(element) else { return nil }
        var raw: CFTypeRef?
        let result = AXUIElementCopyAttributeValue(element, attribute.rawValue as CFString, &raw)
        if result == .cannotComplete { diagnostics.axTimeouts += 1 }
        if result != .success && result != .attributeUnsupported && result != .noValue { readFailures += 1 }
        return result == .success ? raw : nil
    }

    private func elements(_ element: AXUIElement, _ attribute: Attribute, limit: Int,
                          preferEnd: Bool = false) -> [AXUIElement] {
        elementBatch(element, attribute, limit: limit, preferEnd: preferEnd).elements
    }

    static func completeChildBatch(total: Int?, start: Int, limit: Int, returned: Int) -> Bool {
        guard start == 0, limit > 0, returned >= 0, returned <= limit else { return false }
        if let total { return total >= 0 && total <= limit && returned == total }
        // Some providers do not implement the separate count operation. A
        // successful short copy from index zero still contains every child.
        return returned < limit
    }

    static func absentChildValue(_ result: AXError, knownCount: Int?) -> Bool {
        result == .noValue && (knownCount == nil || knownCount == 0)
    }

    private func elementBatch(_ element: AXUIElement, _ attribute: Attribute, limit: Int,
                              preferEnd: Bool = false) -> (elements: [AXUIElement], complete: Bool) {
        var start = 0
        var total: Int?
        let isChildren = attribute == .children || attribute == .visibleChildren
        if preferEnd {
            guard budget(element) else { return ([], false) }
            var count: CFIndex = 0
            let result = AXUIElementGetAttributeValueCount(element, attribute.rawValue as CFString, &count)
            if result == .cannotComplete { diagnostics.axTimeouts += 1 }
            if result != .success && result != .attributeUnsupported && result != .noValue { readFailures += 1 }
            if result == .success {
                if isChildren {
                    diagnostics.maximumChildCount = max(diagnostics.maximumChildCount, min(10_000, count))
                    if scanningControls {
                        diagnostics.maximumControlChildCount = max(diagnostics.maximumControlChildCount, min(10_000, count))
                    }
                }
                guard count > 0 else { return ([], true) }
                total = count
                start = max(0, count - limit)
            } else if isChildren {
                diagnostics.childCountUnavailable += 1
            }
        }
        guard budget(element) else { return ([], false) }
        var raw: CFArray?
        let result = AXUIElementCopyAttributeValues(element, attribute.rawValue as CFString, start, limit, &raw)
        if result == .cannotComplete { diagnostics.axTimeouts += 1 }
        if result != .success && result != .attributeUnsupported && result != .noValue { readFailures += 1 }
        if isChildren && Self.absentChildValue(result, knownCount: total) {
            diagnostics.emptyChildValues += 1
            return ([], true)
        }
        guard result == .success, let elements = raw as? [AXUIElement] else {
            if result != .attributeUnsupported && result != .noValue { diagnostics.arrayReadFailures += 1 }
            if isChildren {
                diagnostics.incompleteChildBatches += 1
                diagnostics.childCopyFailures += 1
                if scanningControls { diagnostics.controlChildFailures += 1 }
            }
            return ([], false)
        }
        // Without a count, a full batch may be truncated. With a count, require
        // every child and a matching returned length; a failed read is never
        // equivalent to a proven empty container.
        let complete = Self.completeChildBatch(total: total, start: start, limit: limit, returned: elements.count)
        if !complete && isChildren {
            diagnostics.incompleteChildBatches += 1
            if start > 0 || total.map({ $0 > limit }) == true {
                diagnostics.childTruncations += 1
            } else if total != nil {
                diagnostics.childCountMismatches += 1
            }
            if scanningControls { diagnostics.controlChildFailures += 1 }
        }
        return (elements, complete)
    }
}
#endif
