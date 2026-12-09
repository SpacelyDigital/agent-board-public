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
    static func statusSnapshot(includeSidebar: Bool = false) -> [[String: String]]? {
        guard isTrusted else { return nil }
        let rows = read().map { ["id": $0.id, "title": $0.title, "status": $0.status.rawValue] }
        #if AGENT_BOARD_DIRECT
        if includeSidebar {
            let index = DesktopChatAccessibilityReader(profile: .claude).projectIndex()
            let combined = mergeProjectIndex(index, with: rows)
            return DesktopChatAccessibilityReader(profile: .claude).appendingSidebar(to: combined)
        }
        #endif
        return rows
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
    struct WeeklyUsage: Equatable, Sendable {
        let usedPercent: Double
        let resetLabel: String?
        let observedAt: TimeInterval

        static func parse(_ label: String, at time: TimeInterval) -> Self? {
            guard label.utf8.count <= 200 else { return nil }
            let fields = label.components(separatedBy: ", ")
            let prefix = "Usage: Weekly · all models: "
            guard let first = fields.first, first.hasPrefix(prefix), first.hasSuffix("%") else { return nil }
            let number = String(first.dropFirst(prefix.count).dropLast())
            guard number.range(of: #"^[0-9]{1,3}(?:\.[0-9]{1,2})?$"#, options: .regularExpression) != nil,
                  let value = Double(number), (0...100).contains(value) else { return nil }
            let reset = fields.dropFirst().first { $0.range(of: #"^Resets (Mon|Tue|Wed|Thu|Fri|Sat|Sun) (1[0-2]|[1-9]):[0-5][0-9] [AP]M$"#, options: .regularExpression) != nil }
            return .init(usedPercent: value, resetLabel: reset, observedAt: time)
        }
    }

    static func mergeProjectIndex(_ index: [[String: String]], with windows: [[String: String]]) -> [[String: String]] {
        var result = windows
        let positions = Dictionary(uniqueKeysWithValues: windows.enumerated().compactMap { offset, row in
            row["id"].map { ($0, offset) }
        })
        let active = Set(["index_working", "index_needs_input", "index_ready"])
        let prioritized = index.count + windows.count > desktopRowLimit
            ? index.filter { active.contains($0["status"] ?? "") } + index.filter { !active.contains($0["status"] ?? "") }
            : index
        for indexed in prioritized {
            guard let id = indexed["id"] else { continue }
            if let offset = positions[id] {
                if result[offset]["status"] != "cooking" { result[offset] = indexed }
            } else if result.count < desktopRowLimit { result.append(indexed) }
        }
        return result
    }

    // Mirrored by DesktopChatSource.MAX_CHATS in the local receipt reader.
    static let desktopRowLimit = 4096

    static func projectChannel(from url: URL) -> String? {
        guard let route = projectRoute(url), route.query == nil || projectThreadID(from: url) != nil else { return nil }
        return route.channel
    }

    private static func validProjectIdentifier(_ value: String, prefix: String) -> Bool {
        guard value.hasPrefix(prefix) else { return false }
        let bytes = value.utf8.dropFirst(prefix.utf8.count)
        return (6...120).contains(bytes.count) && bytes.allSatisfy {
            (65...90).contains($0) || (97...122).contains($0) || (48...57).contains($0) || $0 == 95
        }
    }

    private static func projectRoute(_ url: URL) -> (channel: String, query: String?)? {
        guard let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              parts.scheme?.lowercased() == "https", parts.percentEncodedHost?.lowercased() == "claude.ai",
              parts.user == nil, parts.password == nil, parts.port == nil || parts.port == 443,
              parts.fragment == nil else { return nil }
        let path = parts.percentEncodedPath
        guard let prefix = ["/epitaxy/project/", "/code/project/"].first(where: { path.hasPrefix($0) }) else { return nil }
        let channel = String(path.dropFirst(prefix.count))
        return validProjectIdentifier(channel, prefix: "chan_") ? (channel, parts.percentEncodedQuery) : nil
    }

    static func isProjectOverview(_ url: URL) -> Bool {
        guard let route = projectRoute(url) else { return false }
        return route.query == nil
    }

    static func sidebarID(from url: URL) -> String? {
        if let id = chatID(from: url) ?? projectThreadID(from: url) { return id }
        guard let route = projectRoute(url), route.query == nil else { return nil }
        return "project:" + route.channel
    }

    static func projectThreadID(from url: URL) -> String? {
        guard let route = projectRoute(url), let query = route.query, query.hasPrefix("thread=") else { return nil }
        let thread = String(query.dropFirst("thread=".count))
        guard validProjectIdentifier(thread, prefix: "cmsg_") else { return nil }
        return "project:" + route.channel + ":thread:" + thread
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

    // General AX reads exclude values, text ranges and selected text. Only
    // verified fixed project status slots have exact-match accessors.
    private enum Attribute: String {
        case windows = "AXWindows", children = "AXChildren", window = "AXWindow"
        case mainWindow = "AXMainWindow", focusedWindow = "AXFocusedWindow", visibleChildren = "AXVisibleChildren"
        case role = "AXRole", subrole = "AXSubrole", hidden = "AXHidden", minimized = "AXMinimized"
        case url = "AXURL", title = "AXTitle", description = "AXDescription", enabled = "AXEnabled"
        case placeholder = "AXPlaceholderValue", help = "AXHelp", ariaCurrent = "AXARIACurrent"
        case label = "AXLabelValue", titleElement = "AXTitleUIElement"
        case parent = "AXParent", linkedElements = "AXLinkedUIElements", expanded = "AXExpanded"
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
    private var verificationRequestReserve = 12
    private let profile: Profile
    private var available: Bool {
        min(requests, phaseRequests) > (reservingVerification ? verificationRequestReserve : 0)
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

    /// Only inspect controls adjacent to a recognized Claude composer's text field.
    func weeklyUsage() -> ClaudeChatStatus.WeeklyUsage? {
        guard ClaudeChatStatus.isTrusted,
              let app = NSRunningApplication.runningApplications(withBundleIdentifier: profile.bundleID).first,
              !app.isTerminated else { return nil }
        phaseDeadline = ProcessInfo.processInfo.systemUptime + 1.0
        let application = AXUIElementCreateApplication(app.processIdentifier)
        let windows = [element(application, .mainWindow)].compactMap { $0 }
            + elements(application, .windows, limit: 6)
        var checked = [AXUIElement]()
        for window in windows where available && !checked.contains(where: { CFEqual($0, window) }) {
            checked.append(window)
            guard flag(window, .hidden) != true, flag(window, .minimized) != true,
                  let doc = document(in: window, allowProjectOverview: true),
                  let originalURL = pageURL(of: doc.page) else { continue }
            if let result = weeklyUsage(in: doc.page, originalURL: originalURL),
               elements(application, .windows, limit: profile.windowLimit).contains(where: { CFEqual($0, window) }) {
                return result
            }
        }
        return nil
    }

    private func weeklyUsage(in page: AXUIElement, originalURL: URL) -> ClaudeChatStatus.WeeklyUsage? {
        var composers = [Node]()
        var controls = [(Node, ClaudeChatStatus.WeeklyUsage)]()
        var stack = [Node(element: page, parents: [])]
        var visited = 0
        let observed = Date().timeIntervalSince1970
        while let node = stack.popLast(), visited < 180, available {
            visited += 1
            guard let role = value(node.element, .role) as? String, flag(node.element, .hidden) != true else { continue }
            if role == "AXTextArea" || role == "AXTextField" {
                if matchesComposer(node.element, labels: ["Write your prompt to Claude", "Write your reply to Claude", "Reply to Claude"], desktopShell: false) {
                    composers.append(node)
                }
            } else if role == "AXPopUpButton" {
                for attr in [Attribute.description, .title, .label] {
                    if let text = value(node.element, attr) as? String, let quota = ClaudeChatStatus.WeeklyUsage.parse(text, at: observed) {
                        controls.append((node, quota))
                        break
                    }
                }
            }
            // Web wrappers can put a dozen structural nodes between the input
            // and the menu button. Require a common local composer ancestor.
            let matched = controls.filter { control, _ in
                composers.contains { input in
                    input.parents.suffix(12).contains { parent in control.parents.suffix(4).contains { CFEqual($0, parent) } }
                }
            }
            if let reading = matched.first?.1 {
                guard matched.allSatisfy({ $0.1 == reading }), pageURL(of: page) == originalURL, flag(page, .hidden) != true else { return nil }
                return reading
            }
            guard Self.containers.contains(role), node.parents.count < 36,
                  role != "AXWebArea" || node.parents.isEmpty else { continue }
            if role == "AXGroup" && (match(node.element, ["Sidebar", "Chat messages", "Thread messages", "Navigation", "Notifications"]) != nil
                || (value(node.element, .subrole) as? String).map(Self.ignoredLandmarks.contains) == true) { continue }
            let parents = node.parents + [node.element]
            stack.append(contentsOf: elements(node.element, .children, limit: 18, preferEnd: true).map { Node(element: $0, parents: parents) })
        }
        return nil
    }

    struct ProjectIndexWindowSamples<Identity> {
        struct Observation {
            let identity: Identity
            let rows: [[String: String]]
        }

        private struct Lease {
            let observation: Observation
            let refreshedAt: TimeInterval
        }

        private var order: [String] = []
        private var leases: [String: Lease] = [:]
        private static var leaseDuration: TimeInterval { 6 }

        mutating func scan(windows: [String], now: () -> TimeInterval, mayRefresh: () -> Bool,
                           refresh: (String) -> Observation?, beginVerification: () -> Void,
                           revalidate: (String, Identity) -> Bool) -> [[String: String]] {
            let current = Set(windows)
            order.removeAll { !current.contains($0) }
            leases = leases.filter { current.contains($0.key) }
            let known = Set(order)
            order.append(contentsOf: windows.filter { !known.contains($0) })

            var refreshed = Set<String>()
            for key in order {
                guard mayRefresh() else { break }
                refreshed.insert(key)
                let started = now()
                if let observation = refresh(key), !observation.rows.isEmpty {
                    leases[key] = Lease(observation: observation, refreshedAt: started)
                } else {
                    leases.removeValue(forKey: key)
                }
            }
            // Advance only the windows that were actually attempted. Focus
            // changes do not reorder the remaining work.
            order.append(contentsOf: order.prefix(refreshed.count))
            order.removeFirst(refreshed.count)

            beginVerification()
            var result = [[String: String]]()
            for key in order {
                guard let lease = leases[key] else { continue }
                let age = now() - lease.refreshedAt
                guard (0...Self.leaseDuration).contains(age),
                      refreshed.contains(key) || revalidate(key, lease.observation.identity) else {
                    leases.removeValue(forKey: key)
                    continue
                }
                result.append(contentsOf: lease.observation.rows)
            }
            return result
        }
    }

    /// Prefer unvisited windows, then the least recently attempted ones.
    /// A change of focus reorders AXWindows but doesn't reset either cursor.
    struct SidebarSchedule {
        private var attempts: [String: UInt64] = [:]
        private var nextLink: [String: Int] = [:]
        private var sequence: UInt64 = 0

        mutating func order(_ keys: [String]) -> [String] {
            let current = Set(keys)
            attempts = attempts.filter { current.contains($0.key) }
            nextLink = nextLink.filter { current.contains($0.key) }
            return keys.enumerated().sorted { first, second in
                let a = attempts[first.element] ?? 0, b = attempts[second.element] ?? 0
                return a == b ? first.offset < second.offset : a < b
            }.map(\.element)
        }

        mutating func begin(_ key: String) {
            sequence += 1
            attempts[key] = sequence
        }

        func start(_ key: String, count: Int) -> Int {
            count > 0 ? (nextLink[key] ?? 0) % count : 0
        }

        mutating func finish(_ key: String, start: Int, inspected: Int, count: Int) {
            nextLink[key] = inspected >= count || count == 0 ? 0 : (start + inspected) % count
        }
    }

    private final class SidebarPolling: @unchecked Sendable {
        let lock = NSLock()
        var schedule = SidebarSchedule()
    }
    private static let claudeSidebar = SidebarPolling()
    private static let chatGPTSidebar = SidebarPolling()
    private struct ProjectIndexIdentity {
        let page: AXUIElement
        let route: URL
        let panel: AXUIElement
        let anchor: AXUIElement
        let anchorRoute: URL
        let detachControl: AXUIElement?
    }

    private final class ProjectIndexSchedule: @unchecked Sendable {
        let lock = NSLock()
        var samples = ProjectIndexWindowSamples<ProjectIndexIdentity>()
    }

    private static let projectIndexSchedule = ProjectIndexSchedule()
    private static let projectIndexWindowTokens = WindowTokens()

    /// Refresh verified indexes fairly and retain only short, revalidated snapshots.
    func projectIndex() -> [[String: String]] {
        let schedule = Self.projectIndexSchedule
        schedule.lock.lock()
        defer { schedule.lock.unlock() }
        guard profile.bundleID == "com.anthropic.claudefordesktop",
              let app = NSRunningApplication.runningApplications(withBundleIdentifier: profile.bundleID).first,
              !app.isTerminated else {
            schedule.samples = ProjectIndexWindowSamples()
            return []
        }
        let application = AXUIElementCreateApplication(app.processIdentifier)
        let process = "\(app.processIdentifier):\(app.launchDate?.timeIntervalSinceReferenceDate ?? -1)"
        let now = { ProcessInfo.processInfo.systemUptime }
        let scanDeadline = now() + 1.5
        let refreshDeadline = scanDeadline - 0.35
        phaseDeadline = refreshDeadline
        requests = 3_600
        let listed = [element(application, .mainWindow), element(application, .focusedWindow)].compactMap { $0 }
            + elements(application, .windows, limit: profile.windowLimit)
        var windows: [String: AXUIElement] = [:]
        var keys: [String] = []
        for window in listed {
            guard keys.count < profile.windowLimit else { break }
            let key = Self.projectIndexWindowTokens.token(for: window, application: process)
            if windows.updateValue(window, forKey: key) == nil { keys.append(key) }
        }

        let rows = schedule.samples.scan(windows: keys, now: now, mayRefresh: {
            now() < refreshDeadline && self.requests > 300
        }, refresh: { key in
            guard let window = windows[key] else { return nil }
            self.phaseDeadline = min(refreshDeadline, now() + 0.5)
            self.phaseRequests = 1_500
            return self.projectIndex(in: window)
        }, beginVerification: {
            self.phaseDeadline = scanDeadline
            self.phaseRequests = Int.max
        }, revalidate: { key, identity in
            guard let window = windows[key], self.available else { return false }
            self.phaseDeadline = min(scanDeadline, now() + 0.07)
            let verified = self.verifyProjectIndex(identity, in: window)
            self.phaseDeadline = scanDeadline
            return verified
        })
        // Two windows can disagree during a refresh. Publish a unique, exact
        // row only when the currently verified observations agree.
        let groups = Dictionary(grouping: rows) { $0["id"] ?? "" }
        return groups.keys.sorted().compactMap { id in
            guard let entries = groups[id], let first = entries.first,
                  entries.allSatisfy({ $0 == first }) else { return nil }
            return first
        }
    }

    private func verifyProjectIndex(_ identity: ProjectIndexIdentity, in window: AXUIElement) -> Bool {
        guard flag(window, .hidden) != true, flag(window, .minimized) != true,
              flag(identity.page, .hidden) != true, pageURL(of: identity.page) == identity.route,
              element(identity.page, .window).map({ CFEqual($0, window) }) == true,
              flag(identity.panel, .hidden) != true, match(identity.panel, ["Threads"]) != nil,
              flag(identity.anchor, .hidden) != true, pageURL(of: identity.anchor) == identity.anchorRoute,
              element(identity.anchor, .window).map({ CFEqual($0, window) }) == true else { return false }
        if let control = identity.detachControl {
            guard flag(control, .hidden) != true, match(control, ["Open in main window"]) != nil else { return false }
        }
        return true
    }

    private func projectIndex(in window: AXUIElement) -> ProjectIndexWindowSamples<ProjectIndexIdentity>.Observation? {
        guard flag(window, .hidden) != true, flag(window, .minimized) != true,
              let doc = document(in: window, allowProjectOverview: true, allowDetachedIndex: true),
              let url = pageURL(of: doc.page) else { return nil }
        let channel = ClaudeChatStatus.projectChannel(from: url)
        let detached = url.absoluteString == "about:blank"
        guard channel != nil || detached else { return nil }

        // Exclude both transcript trees before visiting their descendants. A
        // thread link in a message, sidebar or artifact cannot establish status.
        var tree = [Node(element: doc.page, parents: [])]
        var inspected = 0
        var panel: AXUIElement?, detachControl: AXUIElement?
        while let node = tree.popLast(), inspected < 260, available {
            if panel != nil && (!detached || detachControl != nil) { break }
            inspected += 1
            guard let role = value(node.element, .role) as? String, Self.containers.contains(role),
                  flag(node.element, .hidden) != true, node.parents.count < 30,
                  role != "AXWebArea" || node.parents.isEmpty else { continue }
            if detached && role == "AXToolbar" && match(node.element, ["Page tools"]) != nil {
                var controls = elements(node.element, .children, limit: 32)
                for _ in 0..<4 where detachControl == nil && !controls.isEmpty {
                    var next = [AXUIElement]()
                    for item in controls.prefix(40) {
                        switch value(item, .role) as? String {
                        case "AXButton" where flag(item, .hidden) != true && match(item, ["Open in main window"]) != nil:
                            detachControl = item
                        case "AXGroup": next.append(contentsOf: elements(item, .children, limit: 16))
                        default: break
                        }
                    }
                    controls = next
                }
                continue
            }
            if role == "AXGroup" {
                if match(node.element, ["Chat messages", "Thread messages", "Sidebar", "Navigation", "Notifications"]) != nil
                    || (value(node.element, .subrole) as? String).map(Self.ignoredLandmarks.contains) == true { continue }
                if match(node.element, ["Threads"]) != nil {
                    let top = elements(node.element, .children, limit: 12)
                    let controls = top + top.filter { value($0, .role) as? String == "AXGroup" }
                        .flatMap { elements($0, .children, limit: 6) }
                    if top.contains(where: { value($0, .role) as? String == "AXHeading" && match($0, ["Threads"]) != nil }),
                       controls.contains(where: { value($0, .role) as? String == "AXToolbar" && match($0, ["Threads controls"]) != nil }) {
                        panel = node.element
                        continue
                    }
                }
            }
            let parents = node.parents + [node.element]
            tree.append(contentsOf: elements(node.element, .children, limit: 20, preferEnd: true).map { Node(element: $0, parents: parents) })
        }
        guard let panel, !detached || detachControl != nil else { return nil }
        let priorReserve = verificationRequestReserve
        verificationRequestReserve = 24
        reservingVerification = true
        defer {
            reservingVerification = false
            verificationRequestReserve = priorReserve
        }
        var anchor: (AXUIElement, URL)?
        var rows = [[String: String]](), seen = Set<String>(), conflicts = Set<String>(), channels = Set<String>()
        var blocks = [[panel]], nextBlock = 0
        while nextBlock < blocks.count, available, inspected < 480, rows.count < ClaudeChatStatus.desktopRowLimit {
            let block = blocks[nextBlock]
            nextBlock += 1
            for group in block where available && inspected < 480 && rows.count < ClaudeChatStatus.desktopRowLimit {
                inspected += 1
                guard value(group, .role) as? String == "AXGroup", flag(group, .hidden) != true else { continue }
                let children = elements(group, .children, limit: 300)
                var hasRows = false
                for i in children.indices where i >= 2 && available && rows.count < ClaudeChatStatus.desktopRowLimit {
                    guard value(children[i-2], .role) as? String == "AXCheckBox",
                          value(children[i-1], .role) as? String == "AXLink" else { continue }
                    hasRows = true
                    let link = children[i-1], slot = children[i]
                    guard flag(link, .hidden) != true, flag(slot, .hidden) != true, let route = pageURL(of: link),
                          let id = ClaudeChatStatus.projectThreadID(from: route),
                          let linkedChannel = ClaudeChatStatus.projectChannel(from: route) else { continue }
                    channels.insert(linkedChannel)
                    guard channel == nil || channel == linkedChannel else { continue }
                    // The verified index identifies the thread independently of
                    // its marker. A new provider label still supplies a catalog
                    // entry without guessing its state or raising an alert.
                    let status = indexStatus(in: slot) ?? "index_unconfirmed"
                    let title = readTitle(link)
                    guard !title.isEmpty, title != profile.fallbackTitle, pageURL(of: link) == route else { continue }
                    let entry = ["id": id, "title": title, "status": status]
                    if anchor == nil { anchor = (link, route) }
                    if seen.insert(id).inserted { rows.append(entry) }
                    else if !rows.contains(entry) { conflicts.insert(id) }
                }
                if !hasRows && children.count <= 64 { blocks.append(children) }
            }
        }
        // Leaving the traversal's reserved budget is expected for a large
        // index. Keep verified partial rows if the final scope check succeeds.
        reservingVerification = false
        guard let (anchorElement, anchorRoute) = anchor, !detached || channels.count == 1 else { return nil }
        let identity = ProjectIndexIdentity(page: doc.page, route: url, panel: panel, anchor: anchorElement,
                                            anchorRoute: anchorRoute, detachControl: detachControl)
        guard verifyProjectIndex(identity, in: window) else { return nil }
        return .init(identity: identity, rows: rows.filter { !conflicts.contains($0["id"] ?? "") })
    }

    /// Reached only for an AXStaticText node immediately after an exact thread link
    /// and its row selector inside the verified thread index. No message values.
    private func indexStatus(in box: AXUIElement) -> String? {
        let role = value(box, .role) as? String
        let slot: AXUIElement
        if role == "AXGroup" {
            let children = elements(box, .children, limit: 2)
            guard children.count == 1, value(children[0], .role) as? String == "AXStaticText",
                  flag(children[0], .hidden) != true else { return nil }
            slot = children[0]
        } else {
            guard role == "AXStaticText" else { return nil }
            slot = box
        }
        guard budget(slot) else { return nil }
        var raw: CFTypeRef?
        guard AXUIElementCopyAttributeValue(slot, kAXValueAttribute as CFString, &raw) == .success,
              let raw, CFGetTypeID(raw) == CFStringGetTypeID() else { return nil }
        let label = unsafeBitCast(raw, to: CFString.self)
        for (name, state) in [("Working","index_working"),("Needs attention","index_needs_input"),
                              ("Waiting on you","index_needs_input"),("Ready for review","index_ready"),
                              ("Idle","index_idle"),("Resolved","index_resolved")] {
            let expected = name as CFString
            if CFStringGetLength(label) == CFStringGetLength(expected) && CFStringCompare(label, expected, []) == .compareEqualTo {
                return state
            }
        }
        return nil
    }

    func appendingSidebar(to rows: [[String: String]]) -> [[String: String]] {
        rows + sidebarChats(availableSlots: ClaudeChatStatus.desktopRowLimit - rows.count,
                            excluding: Set(rows.compactMap { $0["id"] }))
    }

    /// A detached thread can have focus while the provider publishes new chats
    /// in a different window's sidebar. Never activate or navigate either one.
    func sidebarChats(availableSlots: Int = ClaudeChatStatus.desktopRowLimit, excluding: Set<String> = []) -> [[String: String]] {
        guard availableSlots > 0,
              let app = NSRunningApplication.runningApplications(withBundleIdentifier: profile.bundleID).first,
              !app.isTerminated else { return [] }
        let application = AXUIElementCreateApplication(app.processIdentifier)
        let isClaude = profile.bundleID == "com.anthropic.claudefordesktop"
        let end = ProcessInfo.processInfo.systemUptime + 1.6
        phaseDeadline = end
        requests = 3600
        let listed = [element(application, .mainWindow), element(application, .focusedWindow)].compactMap { $0 }
            + elements(application, .windows, limit: profile.windowLimit)
        var windows: [AXUIElement] = []
        for window in listed where !windows.contains(where: { CFEqual($0, window) }) { windows.append(window) }
        let polling = isClaude ? Self.claudeSidebar : Self.chatGPTSidebar
        polling.lock.lock()
        defer { polling.lock.unlock() }
        let instance = "\(app.processIdentifier):\(app.launchDate?.timeIntervalSinceReferenceDate ?? -1)"
        let keys = windows.map { Self.windowTokens.token(for: $0, application: instance) }
        let byKey = Dictionary(uniqueKeysWithValues: zip(keys, windows))
        var found: [String: [String: String]] = [:]
        var ordered: [String] = []
        var conflicts = Set<String>()
        for key in polling.schedule.order(keys) {
            guard let window = byKey[key], found.count < availableSlots,
                  ProcessInfo.processInfo.systemUptime < end, requests > 0 else { break }
            polling.schedule.begin(key)
            phaseDeadline = min(end, ProcessInfo.processInfo.systemUptime + 0.8)
            phaseRequests = 1600
            for row in sidebarChats(in: window, key: key, schedule: &polling.schedule, application: application,
                                    isClaude: isClaude, availableSlots: availableSlots - found.count,
                                    excluding: excluding, alreadyListed: Set(found.keys)) {
                guard let id = row["id"] else { continue }
                if let previous = found[id] {
                    if previous != row { conflicts.insert(id) }
                } else {
                    ordered.append(id)
                    found[id] = row
                }
            }
        }
        return ordered.compactMap { conflicts.contains($0) ? nil : found[$0] }
    }

    private func sidebarChats(in window: AXUIElement, key: String, schedule: inout SidebarSchedule,
                              application: AXUIElement, isClaude: Bool, availableSlots: Int,
                              excluding: Set<String>, alreadyListed: Set<String>) -> [[String: String]] {
        guard flag(window, .hidden) != true, flag(window, .minimized) != true else { return [] }
        let names: Set<String> = isClaude ? ["Sidebar"] : ["Chat history", "Home"]
        var navigation: AXUIElement?
        var page: AXUIElement?
        var origin: URL?
        var queue = [Node(element: window, parents: [])]
        var index = 0
        while index < queue.count && index < 180 && available {
            let node = queue[index]
            index += 1
            guard let role = value(node.element, .role) as? String else { continue }
            let subrole = role == "AXGroup" ? value(node.element, .subrole) as? String : nil
            if role == "AXLandmarkNavigation" || subrole == "AXLandmarkNavigation"
                || (isClaude && (role == "AXLandmarkComplementary" || subrole == "AXLandmarkComplementary")) {
                if match(node.element, names, extra: [.label]) != nil,
                   let webArea = node.parents.reversed().first(where: { value($0, .role) as? String == "AXWebArea" }),
                   let url = pageURL(of: webArea), sidebarDocumentURL(url, isClaude: isClaude),
                   flag(node.element, .hidden) != true,
                   !node.parents.contains(where: { flag($0, .hidden) == true }) {
                    navigation = node.element
                    page = webArea
                    origin = url
                    break
                }
                continue
            }
            guard node.parents.count < 19,
                  !["AXLandmarkMain", "AXStaticText", "AXTextArea", "AXLink", "AXButton", "AXMenuBar"].contains(role),
                  let children = value(node.element, .children) as? [AXUIElement]
            else { continue }
            let parents = node.parents + [node.element]
            queue.append(contentsOf: children.prefix(48).map { Node(element: $0, parents: parents) })
        }
        guard let navigation, let page, let origin else { return [] }
        var rows: [[String: String]] = []
        var seen: Set<String> = []
        reservingVerification = true
        let links = accessibleHistoryLinks(in: navigation, visibleOnly: false, limit: 2048)
        let start = schedule.start(key, count: links.count)
        var inspected = 0
        var newRows = 0
        for offset in links.indices {
            guard available, newRows < availableSlots else { break }
            let link = links[(start + offset) % links.count]
            inspected += 1
            guard let (url, title) = sidebarLink(link) else { continue }
            let id = isClaude ? ClaudeChatStatus.sidebarID(from: url)
                : ChatGPTChatStatus.desktopLinkID(from: url)
            guard let id, !excluding.contains(id), seen.insert(id).inserted else { continue }
            if !alreadyListed.contains(id) { newRows += 1 }
            rows.append(["id": id, "title": title, "status": "listed"])
        }
        reservingVerification = false
        guard available, pageURL(of: page) == origin, flag(navigation, .hidden) != true,
              match(navigation, names, extra: [.label]) != nil,
              flag(window, .hidden) != true, flag(window, .minimized) != true,
              elements(application, .windows, limit: profile.windowLimit).contains(where: { CFEqual($0, window) })
        else { return [] }
        schedule.finish(key, start: start, inspected: inspected, count: links.count)
        return rows
    }

    /// Query only ordinary, named link attributes in the verified navigation.
    /// Batching also prevents a slow sidebar from exhausting a poll on a few rows.
    private func sidebarLink(_ link: AXUIElement) -> (URL, String)? {
        guard budget(link) else { return nil }
        let attributes = [Attribute.role, .hidden, .url, .title, .description].map(\.rawValue) as CFArray
        var raw: CFArray?
        guard AXUIElementCopyMultipleAttributeValues(link, attributes, [], &raw) == .success,
              let values = raw as? [Any], values.count == 5,
              values[0] as? String == "AXLink", (values[1] as? NSNumber)?.boolValue != true,
              let url = (values[2] as? URL) ?? (values[2] as? String).flatMap(URL.init(string:)) else { return nil }
        var title = profile.displayTitle(values[3] as? String)
        if title == profile.fallbackTitle { title = profile.displayTitle(values[4] as? String) }
        return title == profile.fallbackTitle ? nil : (url, title)
    }

    private func sidebarDocumentURL(_ url: URL, isClaude: Bool) -> Bool {
        if !isClaude && profile.shellIdentity?.acceptsURL(url) == true { return true }
        guard let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              parts.scheme?.lowercased() == "https",
              parts.percentEncodedHost?.lowercased() == (isClaude ? "claude.ai" : "chatgpt.com"),
              parts.user == nil, parts.password == nil, parts.port == nil || parts.port == 443 else { return false }
        return true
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

    private func document(in window: AXUIElement, allowProjectOverview: Bool = false, allowDetachedIndex: Bool = false) -> Document? {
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
            if node.parents.contains(where: { self.flag($0, .hidden) == true }) { return false }
            if let id = self.profile.chatID(url) {
                if isClaude && page != nil { competingDocuments = true; return true }
                page = node.element
                pageID = id
                return !isClaude
            }
            if isClaude && allowDetachedIndex && url.absoluteString == "about:blank" {
                if page != nil { competingDocuments = true; return true }
                page = node.element
                return false
            }
            if isClaude, allowProjectOverview, ClaudeChatStatus.isProjectOverview(url) {
                if page != nil { competingDocuments = true; return true }
                page = node.element
                return false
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
        // An exact document can remain open with its composer offscreen. Reserve
        // enough budget to recheck its identity after the bounded control search.
        reservingVerification = pageID != nil || projectID != nil
        defer { reservingVerification = false }
        func currentExactID() -> String? {
            reservingVerification = false
            guard flag(page, .hidden) != true, let url = pageURL(of: page) else { return nil }
            return projectID == nil ? profile.chatID(url) : ClaudeChatStatus.projectThreadID(from: url)
        }
        func openChat() -> ClaudeChatStatus.Reading? {
            // Only a directly recognized document qualifies. The shared
            // ChatGPT/Codex shell and its sidebar alone cannot identify an open chat.
            guard let id = pageID, shellURL == nil else { return nil }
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

        // A selected history link can remain on screen in the shared Codex shell.
        // Require the same provider-specific composer and model control even
        // when the window title is generic and the selected link has an exact ID.
        let sharedShell = shellURL != nil
        let composerLabels = sharedShell ? Set(fallback.map { [$0.composerLabel] } ?? []) : profile.composerLabels
        let stopLabels = profile.stopLabels.union(fallback.map { [$0.stopLabel] } ?? [])
        let idleLabels = profile.idleLabels.union(fallback.map { [$0.idleLabel] } ?? [])
        let pageNode = Node(element: page, parents: [])
        var main: Node?
        walk(page, maxNodes: 36, maxDepth: 7, omitScrollAreas: true) { node, role, subrole in
            guard role == "AXLandmarkMain" else { return false }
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
                       self.matchesComposer(node.element, labels: composerLabels, desktopShell: sharedShell) {
                        composer = node
                        return true
                    }
                }
                // Only an actual status element may expose a response marker.
                if !sharedShell, !responding, node.parents.count <= 6,
                   self.isResponseStatus(node.element, role: role, subrole: subrole) { responding = true }
                return false
            }
        }
        // Prefer the main landmark and the tail of its structural branches. A
        // long transcript/sidebar no longer fills the queue before the composer.
        if sharedShell {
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
        var providerVerified = !sharedShell
        var providerControl: AXUIElement?
        var seenButtons: [AXUIElement] = []
        let controlLabels = stopLabels.union(idleLabels)
        // Keep control-name reads close to the composer and out of the transcript
        // scroll area, recents, and nested web documents.
        for ancestor in composer.parents.suffix(5).reversed() {
            let scopeIsPage = CFEqual(ancestor, page)
            // Do not accept another composer's model picker or a global mode
            // selector from the page/sidebar as evidence for this composer.
            if sharedShell && (scopeIsPage || main.map({ CFEqual(ancestor, $0.element) }) == true) { break }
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
                    if sharedShell, let fallback,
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
                } else if !sharedShell && self.isResponseStatus(node.element, role: role, subrole: subrole) {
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
        guard providerVerified, available else { return openChat() }
        let activity = ClaudeChatStatus.classify(composer: true, stop: stop, responding: responding,
                                                send: send, idleScopeComplete: idleScopeComplete)
        if activity == nil && !sharedShell { return openChat() }
        // A shell reading without activity still needs the verified ChatGPT
        // composer control above and an exact selected link rechecked below.
        let status = activity ?? .open
        reservingVerification = false
        // Recheck the page identity before returning evidence obtained in a UI
        // that can navigate while this scan is underway.
        if let fallback, let shellURL {
            guard pageURL(of: page) == shellURL, let providerControl,
                  flag(providerControl, .hidden) != true, flag(providerControl, .enabled) != false,
                  match(providerControl, fallback.providerControlLabels, extra: [.help, .label]) != nil else { return nil }
        }
        if let fallback, let fallbackTitle, let shellURL {
            guard windowChatTitle(window: window, page: page, using: fallback) == fallbackTitle else { return nil }
            if requests > 500, let shell = profile.shellIdentity, let verified = currentChatLink(in: page, using: shell),
               readTitle(verified.element) == String(fallbackTitle.prefix(160)),
               pageURL(of: page) == shellURL,
               currentChatID(of: verified.element, using: shell) == verified.id {
                return .init(id: verified.id, title: String(fallbackTitle.prefix(160)), status: status)
            }
            guard activity != nil else { return nil }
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
        let links = accessibleHistoryLinks(in: navigation, visibleOnly: true, limit: 64)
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

    private func accessibleHistoryLinks(in navigation: AXUIElement, visibleOnly: Bool, limit: Int) -> [AXUIElement] {
        guard budget(navigation) else { return [] }
        let search: [String: Any] = ["AXSearchKey": "AXLinkSearchKey", "AXVisibleOnly": visibleOnly,
                                     "AXDirection": "AXDirectionNext", "AXResultsLimit": limit]
        var result: CFTypeRef?
        let status = AXUIElementCopyParameterizedAttributeValue(
            navigation, "AXUIElementsForSearchPredicate" as CFString, search as CFDictionary, &result
        )
        guard status == .success, let links = result as? [AXUIElement], links.count <= limit else { return [] }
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

/// Invoked only by the direct edition's explicit Watch Projects action. The
/// recurring status reader never presses a control or brings a window forward.
extension DesktopChatAccessibilityReader {
    struct WatchTarget {
        let channel: String
        let title: String
        fileprivate let window, page, sidebar, link, options: AXUIElement
        fileprivate let origin: URL
    }

    private func sidebarAncestor(_ original: AXUIElement, window: AXUIElement) -> (AXUIElement, AXUIElement, URL)? {
        var node = original
        var sidebar: AXUIElement?, page: AXUIElement?, origin: URL?
        for _ in 0..<36 {
            guard let parent = element(node, .parent), flag(parent, .hidden) != true else { return nil }
            node = parent
            if CFEqual(node, window) {
                if let sidebar, let page, let origin { return (sidebar, page, origin) }
                return nil
            }
            let role = value(node, .role) as? String
            if sidebar == nil && (role == "AXGroup" || role == "AXLandmarkComplementary" || role == "AXLandmarkNavigation"),
               match(node, ["Sidebar"]) != nil { sidebar = node }
            if role == "AXWebArea" {
                guard sidebar != nil, page == nil, let url = pageURL(of: node), sidebarDocumentURL(url, isClaude: true)
                else { return nil }
                page = node
                origin = url
            }
        }
        return nil
    }

    private func watchTarget(_ link: AXUIElement, in window: AXUIElement) -> WatchTarget? {
        guard flag(link, .hidden) != true, flag(window, .minimized) != true,
              let route = pageURL(of: link), ClaudeChatStatus.isProjectOverview(route),
              let channel = ClaudeChatStatus.projectChannel(from: route), let row = element(link, .parent),
              let (sidebar, page, origin) = sidebarAncestor(link, window: window) else { return nil }
        let rowChildren = elementBatch(row, .children, limit: 8)
        guard rowChildren.complete else { return nil }
        let links = rowChildren.elements.filter { value($0, .role) as? String == "AXLink" }
        guard links.count == 1, CFEqual(links[0], link) else { return nil }
        let buttons = rowChildren.elements.filter {
            ["AXPopUpButton", "AXButton"].contains(value($0, .role) as? String ?? "") &&
                flag($0, .hidden) != true && flag($0, .enabled) == true
        }
        guard buttons.count == 1 else { return nil }
        let button = buttons[0]
        let prefix = "More options for "
        let labels = [.description, .title, .label].compactMap { (attr: Attribute) -> String? in
            guard let value = value(button, attr) as? String, value.hasPrefix(prefix), value.utf8.count <= 128 else { return nil }
            return String(value.dropFirst(prefix.count))
        }
        guard let name = labels.first, !name.isEmpty, labels.allSatisfy({ $0 == name }),
              match(link, [name, name + ", Running"], extra: [.label]) != nil else { return nil }
        return WatchTarget(channel: channel, title: name, window: window, page: page, sidebar: sidebar,
                           link: link, options: button, origin: origin)
    }

    func watchTargets(_ application: AXUIElement) -> [WatchTarget] {
        requests = 3400
        var result = [String: WatchTarget](), duplicates = Set<String>()
        for window in elements(application, .windows, limit: profile.windowLimit) where available {
            guard flag(window, .minimized) != true, flag(window, .hidden) != true else { continue }
            // Search the named navigation only. Disregard inner WebViews,
            // artifacts, transcript links, selected threads and other sites.
            var queue = [Node(element: window, parents: [])], i = 0
            while i < queue.count && i < 140 && available {
                let node = queue[i]
                i += 1
                guard let role = value(node.element, .role) as? String, flag(node.element, .hidden) != true else { continue }
                if match(node.element, ["Sidebar"]) != nil,
                   let web = node.parents.reversed().first(where: { value($0, .role) as? String == "AXWebArea" }),
                   let origin = pageURL(of: web), sidebarDocumentURL(origin, isClaude: true) {
                    for link in accessibleHistoryLinks(in: node.element, visibleOnly: false, limit: 128) {
                        guard available else { break }
                        if let target = watchTarget(link, in: window) {
                            if let prior = result[target.channel], prior.title != target.title { duplicates.insert(target.channel) }
                            else { result[target.channel] = target }
                        }
                    }
                    break
                }
                guard node.parents.count < 16, Self.containers.contains(role),
                      !["AXLandmarkMain", "AXToolbar"].contains(role),
                      !["Chat messages", "Thread messages", "Threads", "Primary pane"].contains(value(node.element, .description) as? String ?? "")
                else { continue }
                let parents = node.parents + [node.element]
                queue.append(contentsOf: elements(node.element, .children, limit: 18).map { Node(element: $0, parents: parents) })
            }
        }
        let names = Dictionary(grouping: result.values, by: { $0.title })
        return result.values.filter { !duplicates.contains($0.channel) && names[$0.title]?.count == 1 }
            .sorted { $0.title < $1.title }
    }

    enum WatchPresence { case absent, confirmed, unconfirmed }

    func watchPresence(_ target: WatchTarget, application: AXUIElement) -> WatchPresence {
        let list = elementBatch(application, .windows, limit: profile.windowLimit + 1)
        guard list.complete, list.elements.count <= profile.windowLimit else { return .unconfirmed }
        let matching = list.elements.filter {
            !CFEqual($0, target.window) && value($0, .title) as? String == target.title
        }
        guard !matching.isEmpty else { return .absent }
        guard matching.count == 1, let window = matching.first else { return .unconfirmed }
        // An ordinary chat can have the same title as a project. Count the
        // window as watched only after the official index identifies its channel.
        requests = 2300
        let prefix = "project:" + target.channel + ":thread:"
        let rows = projectIndex(in: window)?.rows ?? []
        return !rows.isEmpty && rows.allSatisfy { $0["id"]?.hasPrefix(prefix) == true } ? .confirmed : .unconfirmed
    }

    private func current(_ target: WatchTarget) -> Bool {
        guard let now = watchTarget(target.link, in: target.window) else { return false }
        return now.channel == target.channel && now.title == target.title && now.origin == target.origin &&
            CFEqual(now.sidebar, target.sidebar) && CFEqual(now.page, target.page) && CFEqual(now.options, target.options)
    }

    func openWatchMenu(_ target: WatchTarget, safe: () -> Bool) -> Bool {
        current(target) && flag(target.options, .expanded) == false && safe() && AXUIElementPerformAction(target.options, kAXPressAction as CFString) == .success
    }

    private func ownedWatchMenu(_ target: WatchTarget) -> AXUIElement? {
        guard current(target), flag(target.options, .expanded) == true,
              let linked = value(target.options, .linkedElements) as? [AXUIElement], linked.count == 1,
              let menu = linked.first, match(menu, ["More options for " + target.title], extra: [.label]) != nil,
              let (sidebar, page, origin) = sidebarAncestor(menu, window: target.window),
              CFEqual(sidebar, target.sidebar), CFEqual(page, target.page), origin == target.origin else { return nil }
        var actions: CFArray?
        guard AXUIElementCopyActionNames(menu, &actions) == .success,
              (actions as? [String])?.contains(kAXCancelAction as String) == true else { return nil }
        return menu
    }

    private func cancelOwnWatchMenu(_ target: WatchTarget, safe: () -> Bool) {
        // Claude keeps a portal menu open after AXCancel when the editor has
        // regained focus. Toggling its verified expanded owner closes that menu.
        if ownedWatchMenu(target) != nil, safe() {
            _ = AXUIElementPerformAction(target.options, kAXPressAction as CFString)
        }
    }

    func chooseWatchWindow(_ target: WatchTarget, safe: () -> Bool) -> Bool {
        guard let menu = ownedWatchMenu(target) else { return false }
        var candidates = [AXUIElement](), level = [menu]
        for _ in 0..<3 {
            let children = level.flatMap { elements($0, .children, limit: 28) }
            guard children.count <= 60 else { return false }
            candidates.append(contentsOf: children)
            level = children.filter { ["AXGroup", "AXMenu"].contains(value($0, .role) as? String ?? "") }
        }
        let items = candidates.filter {
            value($0, .role) as? String == "AXMenuItem" && flag($0, .enabled) == true && flag($0, .hidden) != true &&
                match($0, ["Open in new window"], extra: [.label]) != nil
        }
        guard items.count == 1, flag(target.options, .expanded) == true,
              let stillLinked = value(target.options, .linkedElements) as? [AXUIElement], stillLinked.count == 1,
              CFEqual(stillLinked[0], menu), current(target), safe() else { return false }
        return AXUIElementPerformAction(items[0], kAXPressAction as CFString) == .success
    }

    struct WatchResult {
        let projects, preexisting, opened, unconfirmed: Int
        let interrupted: Bool
    }

    /// A single foreground gesture authorizes this batch. Polling never reopens
    /// a window that the user closes. Stop before the next action on new input.
    static func openProjectWindows(boardPID: pid_t) -> WatchResult {
        guard let claude = NSRunningApplication.runningApplications(withBundleIdentifier: Profile.claude.bundleID).first,
              !claude.isTerminated else { return WatchResult(projects: 0, preexisting: 0, opened: 0, unconfirmed: 0, interrupted: false) }
        let application = AXUIElementCreateApplication(claude.processIdentifier)
        guard NSWorkspace.shared.frontmostApplication?.processIdentifier == boardPID else {
            return WatchResult(projects: 0, preexisting: 0, opened: 0, unconfirmed: 0, interrupted: true)
        }
        let events: [CGEventType] = [.keyDown, .leftMouseDown, .rightMouseDown, .otherMouseDown,
                                     .leftMouseDragged, .rightMouseDragged, .scrollWheel]
        let counters = events.map { CGEventSource.counterForEventType(.combinedSessionState, eventType: $0) }
        func safe() -> Bool {
            guard let front = NSWorkspace.shared.frontmostApplication, !claude.isTerminated,
                  front.processIdentifier == boardPID || front.processIdentifier == claude.processIdentifier else { return false }
            return zip(events, counters).allSatisfy {
                CGEventSource.counterForEventType(.combinedSessionState, eventType: $0.0) == $0.1
            }
        }
        let targets = Self(profile: .claude).watchTargets(application)
        return watch(targets, safe: safe, presence: { Self(profile: .claude).watchPresence($0, application: application) }) { target in
            guard Self(profile: .claude).openWatchMenu(target, safe: safe) else { return false }
            var selected = false
            for _ in 0..<8 where !selected && safe() {
                Thread.sleep(forTimeInterval: 0.06)
                selected = Self(profile: .claude).chooseWatchWindow(target, safe: safe)
            }
            guard selected else {
                if safe() { Self(profile: .claude).cancelOwnWatchMenu(target, safe: safe) }
                return false
            }
            var verified = false
            for _ in 0..<15 where !verified && safe() {
                Thread.sleep(forTimeInterval: 0.10)
                verified = Self(profile: .claude).watchPresence(target, application: application) == .confirmed
            }
            return verified
        }
    }

    static func watch<T>(_ targets: [T], safe: () -> Bool, presence: (T) -> WatchPresence, open: (T) -> Bool) -> WatchResult {
        var existing = 0, opened = 0, unconfirmed = 0
        for target in targets {
            guard safe() else { break }
            switch presence(target) {
            case .confirmed: existing += 1
            case .unconfirmed: unconfirmed += 1
            case .absent:
                guard safe(), open(target) else {
                    return WatchResult(projects: targets.count, preexisting: existing, opened: opened,
                                       unconfirmed: unconfirmed, interrupted: true)
                }
                opened += 1
            }
        }
        return WatchResult(projects: targets.count, preexisting: existing, opened: opened, unconfirmed: unconfirmed,
                           interrupted: existing + opened + unconfirmed < targets.count)
    }
}

#endif
