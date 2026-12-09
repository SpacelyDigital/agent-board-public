import Foundation

/// Run with ClaudeChatStatus.swift in a temporary build. Does not query any app.
@main
struct ClaudeChatStatusProof {
    #if AGENT_BOARD_DIRECT
    static func checkProjectIndexSchedule() {
        typealias Samples = DesktopChatAccessibilityReader.ProjectIndexWindowSamples<String>
        var schedule = Samples()
        var now = 0.0
        var budget = 1
        var attempts = [String]()
        var current = ["a": "first-account-project", "b": "project-b", "c": "project-c"]
        var visible: Set<String> = ["a", "b", "c"]
        var failRefresh = Set<String>()
        var scanRows = [String: [String]]()

        func scan(_ windows: [String]) -> Set<String> {
            Set(schedule.scan(windows: windows, now: { now }, mayRefresh: { budget > 0 }, refresh: { key in
                budget -= 1
                attempts.append(key)
                guard let identity = current[key], visible.contains(key), !failRefresh.contains(key) else { return nil }
                let rows = (scanRows[key] ?? [identity]).map { ["id": $0] }
                return .init(identity: identity, rows: rows)
            }, beginVerification: {}, revalidate: { key, identity in
                visible.contains(key) && current[key] == identity
            }).compactMap { $0["id"] })
        }

        precondition(scan(["a", "b", "c"]) == ["first-account-project"])
        budget = 1
        now = 2
        precondition(scan(["c", "a", "b"]) == ["first-account-project", "project-b"])
        budget = 1
        now = 4
        precondition(scan(["b", "c", "a"]) == ["first-account-project", "project-b", "project-c"])
        precondition(attempts == ["a", "b", "c"], "Changing focus must not starve an unrefreshed window")

        current["a"] = "different-account-project"
        visible.remove("b")
        now = 4.5
        precondition(scan(["b", "a", "c"]) == ["project-c"], "Route changes and minimized windows invalidate leases")
        budget = 1
        precondition(scan(["b", "a", "c"]) == ["different-account-project", "project-c"])
        precondition(scan(["a", "b"]) == ["different-account-project"], "Closed windows lose their leases immediately")

        budget = 2
        scanRows["a"] = ["first-row", "second-row"]
        precondition(scan(["a", "b"]) == ["first-row", "second-row"])
        now = 6
        budget = 2
        scanRows["a"] = ["second-row"]
        precondition(scan(["a", "b"]) == ["second-row"], "A verified partial refresh does not extend rows it did not observe")

        now = 11.9
        precondition(scan(["a"]) == ["second-row"])
        now = 12.01
        precondition(scan(["a"]).isEmpty, "Continuing to verify the window identity does not renew its status lease")

        budget = 1
        precondition(scan(["a"]) == ["second-row"])
        budget = 1
        failRefresh.insert("a")
        precondition(scan(["a"]).isEmpty, "An invalid inspected window must not fall back to its old lease")
    }

    /// Exercise the production two-stage schedule against disposable windows, with
    /// deterministic costs and a clock. It never enumerates running applications.
    static func checkWindowSchedule() {
        typealias Reading = ClaudeChatStatus.Reading
        typealias Status = ClaudeChatStatus.Status
        var schedule = DesktopChatAccessibilityReader.WindowSamples()
        let keys = (0..<9).map { "window-\($0)" }
        let ids = (1...9).map { String(format: "40000000-0000-4000-8000-%012d", $0) }
        var route = Dictionary(uniqueKeysWithValues: zip(keys, ids))
        var clock: TimeInterval = 100
        var identityCost: [String: Int] = [:]
        var activityCost: [String: Int] = [:]
        var status: [String: Status] = [:], title: [String: String] = [:]
        var navigated = Set<String>()
        var checked = [String](), probed = [String]()
        func poll(_ windows: [String], identities: Int = 40, activities: Int = 40) -> [Reading] {
            var discovery = identities, controls = 0
            checked.removeAll()
            probed.removeAll()
            return schedule.scan(windows: windows, now: { clock }, mayIdentify: { discovery > 0 },
                identify: { window -> (String, Reading)? in
                    checked.append(window)
                    discovery -= identityCost[window] ?? 1
                    return route[window].map { ($0, Reading(id: $0, title: "", status: .open)) }
                },
                startActivity: { controls = activities }, mayClassify: { controls > 0 },
                classify: { window, page, identity in
                    precondition(page == identity.id && route[window] == page)
                    probed.append(window)
                    controls -= activityCost[window] ?? 1
                    if navigated.contains(window) { return nil }
                    return Reading(id: page, title: title[window] ?? "", status: status[window] ?? .idle)
                })
        }

        // A focused window may spend the entire activity allowance. Exact identities
        // in the other windows still appear, and the next two passes reach all nine.
        activityCost[keys[0]] = 40
        status[keys[0]] = .cooking
        var rows = poll(keys)
        precondition(Set(rows.map(\.id)) == Set(ids) && probed == [keys[0]])
        precondition(rows.first { $0.id == ids[0] }?.status == .cooking)
        precondition(rows.filter { $0.status == .open }.count == 8)
        let resequenced = [keys[8]] + Array(keys.dropLast()) // the user focuses another window
        var seen = Set(probed)
        _ = poll(resequenced); precondition(probed.count == 4); seen.formUnion(probed)
        _ = poll(keys); precondition(probed.count == 4); seen.formUnion(probed)
        precondition(seen == Set(keys))

        // An unreadable first document can exhaust the identity budget. Attempt order
        // advances independently; activity gets its own allowance on the next pass.
        schedule = .init()
        identityCost[keys[0]] = 40
        route.removeValue(forKey: keys[0])
        rows = poll(keys, identities: 2)
        precondition(checked == [keys[0]] && rows.isEmpty && probed.isEmpty)
        var discovered = Set<String>(), classified = Set<String>()
        for _ in 0..<4 {
            rows = poll(keys, identities: 2)
            precondition(checked.count == 2 && probed.count == 2 && rows.count == 2)
            discovered.formUnion(checked); classified.formUnion(probed)
        }
        precondition(discovered == Set(keys.dropFirst()) && classified == discovered)

        let a = keys[1], b = keys[2]
        let project = "project:chan_example1:thread:cmsg_example2"
        schedule = .init()
        route[a] = project; title[a] = "Selected fixture thread"; status[a] = .cooking
        rows = poll([a])
        precondition(rows == [.init(id: project, title: title[a]!, status: .cooking)])
        clock = 106
        precondition(poll([a], activities: 0).first?.status == .cooking)
        clock = 107
        precondition(poll([a], activities: 0) == [.init(id: project, title: title[a]!, status: .open)])
        title[a] = "Renamed fixture thread"
        precondition(poll([a]).first?.title == title[a])
        clock = 104
        precondition(poll([a], activities: 0).first?.status == .open)

        // Same route in another physical window cannot inherit activity or a title.
        route[b] = project
        precondition(poll([b], activities: 0) == [.init(id: project, title: "", status: .open)])
        precondition(poll([a], activities: 0) == [.init(id: project, title: "", status: .open)])
        _ = poll([a])
        route[a] = ids[5]
        precondition(poll([a], activities: 0) == [.init(id: ids[5], title: "", status: .open)])
        _ = poll([a])
        navigated.insert(a)
        precondition(poll([a]).isEmpty, "A switch during a control probe retires the earlier route")
        navigated.remove(a)
        precondition(poll([a], activities: 0).first?.status == .open)
        _ = poll([a])
        precondition(poll([]).isEmpty)
        precondition(poll([a], activities: 0).first?.status == .open)
        _ = poll([a])
        route.removeValue(forKey: a)
        precondition(poll([a]).isEmpty)
        route[a] = ids[5]
        precondition(poll([a], activities: 0).first?.status == .open)

        // Mirrored windows deduplicate by the verified conversation, including a
        // focused window with no activity evidence alongside an actively working one.
        schedule = .init()
        route[b] = route[a]; status[a] = .idle; status[b] = .cooking
        let mirrored = poll([a, b])
        precondition(mirrored.count == 1 && mirrored[0].status == .cooking)
        precondition(poll([a]).first?.status == .idle)
    }
    #endif

    static func main() {
        #if AGENT_BOARD_DIRECT
        checkProjectIndexSchedule()
        #endif
        #if AGENT_BOARD_DIRECT
        let chip = "Usage: Weekly · all models: 91%, Resets Thu 5:00 AM, Compacts automatically"
        precondition(ClaudeChatStatus.WeeklyUsage.parse(chip, at: 1)?.usedPercent == 91)
        precondition(ClaudeChatStatus.WeeklyUsage.parse(chip, at: 1)?.resetLabel == "Resets Thu 5:00 AM")
        for bad in [chip.replacingOccurrences(of: "all models", with: "Fable"),
                    chip.replacingOccurrences(of: "91%", with: "101%"), "Weekly 91% used"] {
            precondition(ClaudeChatStatus.WeeklyUsage.parse(bad, at: 1) == nil)
        }
        #endif
        let id = "11111111-1111-4111-8111-111111111111"
        func chatID(_ url: String) -> String? {
            URL(string: url).flatMap(ClaudeChatStatus.chatID(from:))
        }
        precondition(chatID("https://claude.ai/chat/\(id.uppercased())?view=example#footer") == id)
        precondition(chatID("https://claude.ai/chat/\(id)?artifact=\(id)") == id,
                     "A side-panel artifact must not replace the owning chat identity")
        for url in [
            "http://claude.ai/chat/\(id)", "https://app.claude.ai/chat/\(id)",
            "https://claude.ai.example/chat/\(id)", "https://claude.ai@other.example/chat/\(id)",
            "https://other@claude.ai/chat/\(id)", "https://claude.ai:8443/chat/\(id)",
            "https://claude.ai/project/\(id)", "https://claude.ai/chat/\(id)/extra",
            "https://claude.ai/share/\(id)", "https://claude.ai/chat/new",
            "https://claude.ai/%63hat/\(id)", "https://claude.ai/chat/%31\(id.dropFirst())",
        ] {
            precondition(chatID(url) == nil, "Accepted an unverified chat route: \(url)")
        }

        precondition(ClaudeChatStatus.displayTitle(from: "\n Example conversation  - Claude\t") == "Example conversation")
        precondition(ClaudeChatStatus.displayTitle(from: "Claude") == "Claude chat")
        precondition(ClaudeChatStatus.displayTitle(from: String(repeating: "é", count: 240)).count == 160)

        let classify = { (composer: Bool, stop: Bool, responding: Bool, send: Bool) in
            ClaudeChatStatus.classify(composer: composer, stop: stop, responding: responding,
                                      send: send, idleScopeComplete: true)
        }
        precondition(classify(false, true, true, true) == nil, "Detached controls are not chat evidence")
        precondition(classify(true, false, false, false) == nil, "A composer alone cannot imply completion")
        precondition(classify(true, true, false, true) == .cooking, "Stop overrides Send or voice-mode idle evidence")
        precondition(classify(true, false, true, true) == .cooking, "Responding overrides Send or voice-mode idle evidence")
        precondition(classify(true, false, true, false) == .cooking)
        precondition(classify(true, false, false, true) == .idle)
        precondition(ClaudeChatStatus.classify(composer: true, stop: false, responding: false,
                                               send: true, idleScopeComplete: false) == nil,
                     "Send cannot imply idle when any control scope is incomplete")
        precondition(ClaudeChatStatus.classify(composer: true, stop: true, responding: false,
                                               send: true, idleScopeComplete: false) == .cooking,
                     "Positive Stop evidence does not require a complete idle scan")

        #if AGENT_BOARD_DIRECT
        let indexProject = "https://claude.ai/epitaxy/project/chan_example01"
        let indexURL = URL(string: indexProject + "?thread=cmsg_example01")!
        precondition(ClaudeChatStatus.projectChannel(from: URL(string: indexProject)!) == "chan_example01")
        precondition(ClaudeChatStatus.projectChannel(from: indexURL) == "chan_example01")
        precondition(ClaudeChatStatus.sidebarID(from: URL(string: indexProject)!) == "project:chan_example01")
        precondition(ClaudeChatStatus.sidebarID(from: indexURL) == "project:chan_example01:thread:cmsg_example01")
        for unknown in [indexProject + "?other=x", indexProject + "?thread=cmsg_example01&other=x",
                        indexProject + "#extra", "about:blank", "https://elsewhere.example/code/project/chan_example01"] {
            precondition(ClaudeChatStatus.projectChannel(from: URL(string: unknown)!) == nil)
            precondition(ClaudeChatStatus.sidebarID(from: URL(string: unknown)!) == nil)
        }
        let indexID = ClaudeChatStatus.projectThreadID(from: indexURL)!
        let waiting = ["id": indexID, "title": "Fictional task", "status": "index_needs_input"]
        let opened = ["id": indexID, "title": "", "status": "open"]
        let working = ["id": indexID, "title": "Live task", "status": "cooking"]
        let other = ["id": "project:chan_another0:thread:cmsg_another0", "title": "Separate work", "status": "index_working"]
        precondition(ClaudeChatStatus.mergeProjectIndex([waiting, other], with: [opened]) == [waiting, other])
        precondition(ClaudeChatStatus.mergeProjectIndex([waiting, other], with: [working]) == [working, other])
        precondition(ClaudeChatStatus.mergeProjectIndex([waiting], with: []) == [waiting])
        var visible = Set(["known"]), pressed = [String]()
        let advertised = ["known", UUID().uuidString, UUID().uuidString]
        func enroll(_ projects: [String]) -> DesktopChatAccessibilityReader.WatchResult {
            DesktopChatAccessibilityReader.watch(projects, safe: { true }, presence: { visible.contains($0) ? .confirmed : .absent }) {
                pressed.append($0); visible.insert($0); return true
            }
        }
        let firstBatch = enroll(advertised)
        precondition(firstBatch.opened == 2 && firstBatch.preexisting == 1 && !firstBatch.interrupted)
        precondition(enroll(advertised).opened == 0 && pressed == Array(advertised.dropFirst()))
        visible.remove(advertised[1]) // A user-closed window stays closed until another gesture.
        let later = advertised + [UUID().uuidString]
        precondition(!visible.contains(advertised[1]) && enroll(later).opened == 2)
        var hasInput = false
        let interrupted = DesktopChatAccessibilityReader.watch(later, safe: { !hasInput }, presence: { _ in .absent }) { _ in
            hasInput = true; return true
        }
        precondition(interrupted.interrupted && interrupted.opened == 1)
        let unknown = DesktopChatAccessibilityReader.watch(later, safe: { true }, presence: { _ in .unconfirmed }) { _ in
            preconditionFailure("Incomplete window lists never authorize another window")
        }
        precondition(unknown.unconfirmed == later.count && !unknown.interrupted && unknown.opened == 0)
        checkWindowSchedule()
        var sidebar = DesktopChatAccessibilityReader.SidebarSchedule()
        let front = "focused", detached = "detached", library = "library"
        precondition(sidebar.order([front, library]).first == front)
        sidebar.begin(front)
        // Changing focus between polls can't keep the new library window out.
        precondition(sidebar.order([front, library]).first == library)
        sidebar.begin(library)
        precondition(sidebar.order([library, front, detached]).first == detached)
        sidebar.begin(detached)
        precondition(sidebar.order([library, detached, front]).first == front)
        let firstPage = sidebar.start(library, count: 810)
        sidebar.finish(library, start: firstPage, inspected: 400, count: 810)
        precondition(sidebar.start(library, count: 811) == 400)
        sidebar.finish(library, start: 400, inspected: 400, count: 811)
        precondition(sidebar.start(library, count: 811) == 800)
        _ = sidebar.order([detached])
        precondition(sidebar.start(library, count: 811) == 0)
        // Python validates code points and the serialized receipt has a byte limit.
        // Combining marks all belong to one Swift Character and must still be bounded.
        let combining = "A" + String(repeating: "\u{301}", count: 100_000)
        precondition(ClaudeChatStatus.displayTitle(from: combining).unicodeScalars.count == 160)
        let maxID = "project:chan_" + String(repeating: "x", count: 120)
            + ":thread:cmsg_" + String(repeating: "a", count: 120)
        let largestTitle = ClaudeChatStatus.displayTitle(from: String(repeating: "\u{1}", count: 161))
        let maxRows = (0..<DesktopChatAccessibilityReader.Profile.claude.windowLimit).map { _ in
            ["id": maxID, "title": largestTitle, "status": "cooking"]
        }
        let encoded = try! JSONSerialization.data(withJSONObject: ["observed_at": 1.0, "chats": maxRows])
        precondition(maxRows.count > 4 && maxRows.count <= 64 && encoded.count < 65_536)
        let channel = "chan_example1"
        let thread = "cmsg_example2"
        let key = "project:" + channel + ":thread:" + thread
        func projectID(_ link: String) -> String? {
            URL(string: link).flatMap(ClaudeChatStatus.projectThreadID(from:))
        }
        for prefix in ["/epitaxy/project/", "/code/project/"] {
            let base = "https://claude.ai" + prefix + channel
            precondition(projectID(base + "?thread=" + thread) == key)
            for invalid in [base, base + "/?thread=" + thread, base + "?thread=x", base + "?thread=%63msg_example2",
                            base + "?thread=" + thread + "&thread=cmsg_another", base + "?thread=" + thread + "#other",
                            base + "?view=" + thread, base + "?thread=" + thread + "&x=y",
                            base.replacingOccurrences(of: "claude.ai", with: "example.com") + "?thread=" + thread,
                            base.replacingOccurrences(of: "chan_", with: "shortcut_") + "?thread=" + thread] {
                precondition(projectID(invalid) == nil)
            }
        }
        precondition(projectID("https://claude.ai/chat/" + id) == nil)
        precondition(chatID("https://claude.ai/code/project/" + channel + "?thread=" + thread) == nil)

        final class Control {
            let role: String
            var name: String
            var children: [Control]
            var enabled = true
            var hidden = false
            init(_ role: String, _ name: String = "", _ children: [Control] = []) {
                self.role = role; self.name = name; self.children = children
            }
        }
        let fake = Control("AXStaticText", "Claude is working")
        let messages = Control("AXGroup", "Thread messages", [fake])
        let latest = Control("AXGroup", "Latest from this thread")
        let input = Control("AXTextArea", "Write your reply to Claude")
        let status = Control("AXStaticText", "Claude is working")
        let panel = Control("AXGroup", "Threads", [Control("AXGroup", "", [messages]), status, latest, Control("AXGroup", "", [input])])
        let side = Control("AXGroup", "sidebar", [panel]); side.hidden = true
        let root = Control("AXWebArea", "", [side, panel])
        var readStatuses = [Control]()
        let scan = DesktopChatAccessibilityReader.ProjectPanel<Control>(
            role: { $0.role }, excluded: { $0.hidden },
            namedGroup: { $0.name == $1 },
            workingText: { readStatuses.append($0); return $0.name == "Claude is working" },
            composer: { $0.name == "Write your reply to Claude" }, stopButton: { $0.name == "Stop" && $0.enabled }, children: { $0.children },
            available: { true })
        precondition(scan.working(in: root) && readStatuses.count == 1 && readStatuses[0] === status)
        panel.children.remove(at: 1)
        precondition(!scan.working(in: root) && readStatuses.count == 1)
        panel.children.insert(status, at: 1); input.name = "Write your prompt to Claude"
        precondition(!scan.working(in: root))
        input.name = "Write your reply to Claude"; status.hidden = true
        precondition(!scan.working(in: root))
        status.hidden = false; messages.hidden = true
        precondition(!scan.working(in: root))
        messages.hidden = false; root.children = [side]
        precondition(!scan.working(in: root))
        precondition(!readStatuses.contains { $0 === fake })
        root.children = [panel]
        panel.children = [Control("AXGroup", "", [
            Control("AXGroup", "", [messages]), Control("AXGroup", "", [status]),
            Control("AXGroup"), Control("AXGroup", "", [latest, Control("AXGroup", "", [input])])])]
        precondition(scan.working(in: root), "Nested Electron wrappers must retain the same thread boundaries")
        precondition(scan.reading(in: root, for: key, currentID: { key }) ==
                         ClaudeChatStatus.Reading(id: key, title: "", status: .cooking))
        precondition(scan.reading(in: root, for: key, currentID: { "project:chan_example1:thread:cmsg_another" }) == nil)
        precondition(scan.reading(in: root, for: key, currentID: { nil }) == nil)
        var identityReads = 0
        precondition(scan.reading(in: root, for: key, currentID: {
            identityReads += 1
            return identityReads == 1 ? key : "project:chan_example1:thread:cmsg_another"
        }) == nil)
        let previousReads = readStatuses.count
        panel.children[0].children.insert(Control("AXStaticText", "Claude is working"), at: 2)
        precondition(!scan.working(in: root) && previousReads == readStatuses.count)
        panel.children[0].children.remove(at: 2)
        input.hidden = true
        precondition(!scan.working(in: root) && previousReads == readStatuses.count)

        // A split Browser layout reserves the named Threads group for a list.
        // The selected reply owns its own transcript, status, footer and Stop.
        input.hidden = false
        let stop = Control("AXButton", "Stop")
        let transcriptShell = Control("AXGroup", "", [Control("AXGroup"), messages])
        let composerControls = Control("AXGroup", "", [input, stop])
        let footer = Control("AXGroup", "", [latest, composerControls])
        let main = Control("AXGroup", "", [transcriptShell, Control("AXGroup", "", [status]), Control("AXGroup"), footer])
        let otherThreads = Control("AXGroup", "Threads", [Control("AXGroup")])
        let external = Control("AXWebArea", "", [main])
        let split = Control("AXWebArea", "", [otherThreads, external, main])
        precondition(scan.reading(in: split, for: key, currentID: { key })?.status == .cooking)
        precondition(!readStatuses.contains { $0 === fake })
        split.children = [otherThreads, external]
        precondition(!scan.working(in: split), "Embedded browser controls cannot belong to the project")
        split.children.append(main)
        stop.enabled = false
        precondition(!scan.working(in: split), "An inactive Stop does not verify an unnamed panel")
        stop.enabled = true
        composerControls.children = [input]
        split.children.insert(Control("AXGroup", "", [stop]), at: 0)
        precondition(!scan.working(in: split), "A Stop in a different pane cannot verify the thread")
        messages.children = [stop, fake]
        precondition(!scan.working(in: split), "Status text or Stop in the transcript cannot verify the thread")
        composerControls.children = [input, stop]
        status.name = "Finished"
        precondition(!scan.working(in: split), "An idle thread must not produce a signal")
        status.name = "Claude is working"
        main.children.append(Control("AXGroup", "", [latest, input, stop]))
        precondition(!scan.working(in: split), "Two competing reply footers cannot verify a unique thread")
        main.children.removeLast()
        split.children = [otherThreads]
        precondition(!scan.working(in: split), "Closing the thread clears local work evidence")

        precondition(ClaudeChatStatus.exactReading(id: id, title: "Visible chat", status: nil, currentID: { id }) ==
                     .init(id: id, title: "Visible chat", status: .open))
        precondition(ClaudeChatStatus.exactReading(id: id, title: "Visible chat", status: nil, currentID: { nil }) == nil)
        precondition(ClaudeChatStatus.exactReading(id: id, title: "Visible chat", status: nil, currentID: { key }) == nil)
        precondition(scan.reading(in: split, for: key, currentID: { key })?.status == .open)
        let threadHeading = Control("AXHeading", "Fictional selected thread")
        let chatToolbar = Control("AXToolbar", "", [threadHeading])
        let unrelated = Control("AXToolbar", "", [Control("AXHeading", "Different pane")])
        let selector = Control("AXGroup", "Threads", [messages])
        let selected = Control("AXWebArea", "", [unrelated, Control("AXGroup"), chatToolbar, Control("AXGroup", "", [selector])])
        var headingReads = [String]()
        func selectedReading() -> ClaudeChatStatus.Reading? {
            scan.reading(in: selected, for: key, currentID: { key }, headingTitle: { item in
                headingReads.append(item.name)
                return item.name
            })
        }
        precondition(selectedReading() == .init(id: key, title: threadHeading.name, status: .open))
        precondition(headingReads == [threadHeading.name], "Only the adjacent selected thread heading may be read")
        chatToolbar.children.append(Control("AXHeading", "Ambiguous"))
        precondition(selectedReading()?.title == "")
        chatToolbar.children.removeLast()
        selector.children = [Control("AXStaticText", "Unrelated list entry")]
        precondition(selectedReading()?.title == "", "A list titled Threads does not identify a selected thread")
        selector.children = [messages]
        chatToolbar.hidden = true
        precondition(selectedReading()?.title == "")
        chatToolbar.hidden = false
        selected.children = [chatToolbar, unrelated, Control("AXGroup"), selector]
        precondition(selectedReading()?.title == "", "An unrelated toolbar cannot name the current thread")
        selected.children = [chatToolbar, selector]
        var switched = false
        let moved = scan.reading(in: selected, for: key, currentID: { switched ? nil : key },
                                 headingTitle: { heading in switched = true; return heading.name })
        precondition(moved == nil, "A title read during navigation must be discarded")

        let profile = DesktopChatAccessibilityReader.Profile.claude
        precondition(profile.composerLabels.contains("Write your prompt to Claude"))
        precondition(profile.idleLabels.contains("Send"), "An exact Claude chat can expose the shorter Send label")
        precondition(profile.idleLabels.contains("Send message"), "The observed finished chat exposes Send message")
        precondition(profile.idleLabels.contains("Use voice mode"), "The finished composer also exposes voice mode")
        precondition(!profile.idleLabels.contains("Dictate"), "Dictate also appears while a response is active")
        precondition(profile.stopLabels.contains("Stop response"), "Active response controls take precedence")
        let complete = DesktopChatAccessibilityReader.completeChildBatch
        precondition(complete(nil, 0, 24, 3), "A successful short child copy does not require a count")
        precondition(complete(nil, 0, 24, 0), "A successful empty child copy proves a leaf")
        precondition(!complete(nil, 0, 24, 24), "A full unknown-count batch can be truncated")
        precondition(!complete(nil, 1, 24, 3), "A tail batch cannot prove the whole scope")
        precondition(complete(24, 0, 24, 24), "A known exact full batch is complete")
        precondition(!complete(25, 1, 24, 24), "A known truncated tail is incomplete")
        precondition(!complete(3, 0, 24, 2), "An inconsistent returned count is incomplete")
        precondition(DesktopChatAccessibilityReader.absentChildValue(.noValue, knownCount: nil))
        precondition(!DesktopChatAccessibilityReader.absentChildValue(.noValue, knownCount: 1))
        precondition(!DesktopChatAccessibilityReader.absentChildValue(.attributeUnsupported, knownCount: nil))
        precondition(!DesktopChatAccessibilityReader.absentChildValue(.cannotComplete, knownCount: nil))
        precondition(!DesktopChatAccessibilityReader.absentChildValue(.failure, knownCount: nil))
        #endif

        #if !AGENT_BOARD_DIRECT
        precondition(!ClaudeChatStatus.isTrusted && !ClaudeChatStatus.requestPermission() && ClaudeChatStatus.read().isEmpty
                     && ClaudeChatStatus.statusSnapshot() == nil,
                     "Store builds must not inspect other apps or request accessibility access")
        #endif
        print("Claude chat identity, title bounds, and explicit status evidence passed.")
    }
}
