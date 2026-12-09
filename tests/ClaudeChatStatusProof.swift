import Foundation

/// Run with ClaudeChatStatus.swift in a temporary build. Does not query any app.
@main
struct ClaudeChatStatusProof {
    static func main() {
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
