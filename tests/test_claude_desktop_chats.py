"""Exercise the private native snapshot, board lifecycle and exact chat links."""

from contextlib import redirect_stderr
import io
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

import server
from board_store import Conflict
from chat_links import UnsupportedChatLink, open_command


FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"
LAUNCH = "ABCDEF12-3456-4789-8123-123456789ABC"
WINDOW = "window:0123456789abcdef0123456789abcdef"


class ClaudeDesktopChatTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name).resolve()
        self.token_file = self.folder / (".collector-access-" + LAUNCH)
        self.token = "a" * 64
        self.token_file.write_text(self.token)
        self.token_file.chmod(0o600)
        self.file = self.folder / ("claude-chat-status-" + LAUNCH + ".json")
        self.launch = server.NativeLaunchFiles(self.folder, LAUNCH, self.token_file, self.token, parent_lifetime=True)
        self.addCleanup(self.launch.cleanup)
        self.source = server.ClaudeDesktopChatSource(self.launch, self.file, LAUNCH)
        self.monitor = self.make_monitor(self.source)
        self.now = time.time() + 1

    def make_monitor(self, source, *, chatgpt=None):
        # Construct neither real provider reader nor any optional account helper.
        with patch.object(server, "CodexSource"), patch.object(server, "ClaudeSource"):
            monitor = server.Monitor(self.folder, claude_chat_source=source, chatgpt_chat_source=chatgpt)
        monitor.sources = []
        return monitor

    @staticmethod
    def row(ident=FIRST, status="cooking", title="Check keyboard navigation"):
        return {"id": ident, "title": title, "status": status}

    def publish(self, *chats, observed=None):
        self.write(json.dumps({"observed_at": self.now if observed is None else observed, "chats": chats}).encode())

    def write(self, raw):
        temporary = self.folder / "producer-temporary"
        temporary.write_bytes(raw)
        temporary.chmod(0o600)
        temporary.replace(self.file)

    def scan(self, elapsed=1):
        self.now += elapsed
        with patch.object(server.time, "time", return_value=self.now):
            self.monitor.scan()
            return self.monitor.snapshot()

    def get(self, ident=FIRST):
        return self.monitor.store.get("claude:desktop_chat:" + ident)

    def test_project_index_waiting_review_and_new_work_across_reentry(self):
        ident = "project:chan_fixture000:thread:cmsg_fixture000"
        def show(status):
            self.publish(self.row(ident, title="Design review", status=status))
            return self.scan()
        def live(state):
            return next(r for r in state["sessions"] if r["id"] == ident)
        state = show("index_needs_input")
        row = live(state)
        self.assertEqual((row["status"], state["attention_count"], row["notification_eligible"]), ("needs_you", 1, False))
        self.assertTrue(row["can_open"])
        first = row["event_id"]
        self.monitor.store.review(row["key"], first)
        self.assertEqual(show("index_needs_input")["history"][0]["event_id"], first)
        self.publish()
        state = self.scan()
        self.assertEqual(state["attention_count"], 0)
        with patch.object(server.time, "time", return_value=self.now):
            # Off screen, the saved thread keeps its card actions and link.
            self.assertEqual(self.monitor.indexed_project(row["key"])["key"], row["key"])
            self.assertIsNone(self.monitor.indexed_project("claude:index:project:chan_unknown:thread:cmsg_unknown"))
            saved, = self.monitor.saved_desktop_page()["rows"]
        self.assertEqual(saved["last_observed_status"], "needs_you")
        self.assertEqual(show("index_needs_input")["history"][0]["event_id"], first)
        self.monitor.store.restore(row["key"], first)
        self.assertEqual(live(show("index_working"))["status"], "cooking")
        self.publish()
        self.scan()
        self.assertFalse(live(show("index_needs_input"))["notification_eligible"])
        show("index_working")
        new = live(show("index_needs_input"))
        self.assertNotEqual(new["event_id"], first)
        self.assertTrue(new["notification_eligible"])
        self.publish()
        self.scan()
        self.assertFalse(live(show("index_needs_input"))["notification_eligible"])
        self.assertFalse(show("index_resolved")["sessions"])
        self.assertFalse(show("index_idle")["sessions"])

    def test_project_threads_stay_on_the_board_while_another_project_is_shown(self):
        waiting = "project:chan_fixtureAAA:thread:cmsg_fixtureAAA"
        working = "project:chan_fixtureAAA:thread:cmsg_fixtureBBB"
        other = "project:chan_fixtureCCC:thread:cmsg_fixtureCCC"
        self.publish(self.row(waiting, title="Audit the network Paused", status="index_needs_input"),
                     self.row(working, title="Ship the TV app Not connected", status="index_working"))
        first = {r["id"]: r for r in self.scan()["sessions"]}
        # The sidebar's connection label is not part of the thread's title.
        self.assertEqual(first[waiting]["title"], "Audit the network")
        self.assertEqual(first[working]["title"], "Ship the TV app")
        self.assertFalse(first[waiting].get("index_stale"))
        # Claude now shows a different project: the first project's threads stay.
        self.publish(self.row(other, title="Make stills", status="index_working"))
        board = self.scan()
        rows = {r["id"]: r for r in board["sessions"]}
        self.assertEqual({waiting, working, other}, set(rows))
        self.assertEqual((rows[waiting]["status"], rows[working]["status"]), ("needs_you", "cooking"))
        self.assertTrue(rows[waiting]["index_stale"] and rows[working]["index_stale"])
        self.assertIn("Last seen in Claude", rows[waiting]["detail"])
        self.assertFalse(rows[waiting]["notification_eligible"])
        self.assertEqual(rows[waiting]["event_id"], first[waiting]["event_id"])
        self.assertEqual(board["counts"]["needs_you"], 1)
        # Coming back to the project refreshes it; a resolved thread leaves the board.
        self.publish(self.row(waiting, title="Audit the network", status="index_resolved"),
                     self.row(working, title="Ship the TV app", status="index_working"))
        board = self.scan()
        rows = {r["id"]: r for r in board["sessions"]}
        self.assertNotIn(waiting, rows)
        self.assertFalse(rows[working].get("index_stale"))
        self.assertEqual(board["counts"]["needs_you"], 0)
        # Off screen, Working is not trusted for long. With no local session to
        # confirm it, the thread moves from Cooking to Unconfirmed, not away.
        later = self.source.INDEX_COOKING_RETAIN + 5
        self.publish(self.row(other, title="Make stills Using your Chrome", status="index_working"),
                     observed=self.now + later)
        board = self.scan(elapsed=later)
        rows = {r["id"]: r for r in board["sessions"]}
        self.assertEqual(rows[other]["title"], "Make stills")
        self.assertEqual((rows[working]["status"], rows[other]["status"]), ("disconnected", "cooking"))
        self.assertIn("last showed this thread working", rows[working]["detail"])
        self.assertEqual(board["counts"]["cooking"], 1)
        unconfirmed = rows[working]["event_id"]
        self.assertEqual(rows[working]["event_id"], {r["id"]: r for r in self.scan()["sessions"]}[working]["event_id"])
        # Claude's own listing replaces the inference, even when it shows no work.
        self.publish(self.row(working, title="Ship the TV app", status="index_idle"))
        board = self.scan()
        self.assertNotIn(working, {r["id"] for r in board["sessions"]})
        self.publish(self.row(waiting, title="Audit the network", status="index_needs_input"),
                     self.row(working, title="Ship the TV app", status="index_working"))
        row = {r["id"]: r for r in self.scan()["sessions"]}[working]
        self.assertEqual(row["status"], "cooking")
        self.assertNotEqual(row["event_id"], unconfirmed)
        # Unconfirmed can be reviewed away like any finished card.
        self.publish(self.row(other, title="Make stills", status="index_working"), observed=self.now + later)
        row = {r["id"]: r for r in self.scan(elapsed=later)["sessions"]}[working]
        self.monitor.store.review(row["key"], row["event_id"])
        self.assertIn(working, {r["id"] for r in self.scan()["history"]})
        self.publish(self.row(waiting, title="Audit the network", status="index_needs_input"),
                     self.row(working, title="Ship the TV app", status="index_working"))
        self.scan()
        # A thread nobody has seen for INDEX_RETAIN moves to Background.
        self.publish(self.row(other, title="Make stills", status="index_working"))
        board = self.scan(elapsed=self.source.INDEX_RETAIN + 5)
        self.assertNotIn(working, {r["id"] for r in board["sessions"]})
        self.assertIn(working, {r["id"] for r in board["background"]})

    def test_off_screen_threads_follow_their_local_session_on_this_mac(self):
        tv = "project:chan_fixtureAAA:thread:cmsg_fixtureTV1"
        other = "project:chan_fixtureCCC:thread:cmsg_fixtureCCC"
        worker = "claude:worker-1"
        self.monitor.project_links_ready = True
        self.publish(self.row(tv, title="Ship the TV app", status="index_working"))
        self.scan()

        def save_worker(status, stamp):
            self.monitor.store.apply([{
                "key": worker, "id": "worker-1", "provider": "claude", "cwd": "",
                "title": server.UNTITLED_PROJECT_WORKER, "status": status, "updated_at": stamp,
                "detail": "Claude is working.", "can_open": False, "confirmed_live": status == "cooking",
                "background_reason": "internal_project_worker",
                "event_id": f"claude:worker-1:{status}:{stamp}"}], stamp)
            return self.monitor.store.get(worker)["event_id"]

        # Claude shows another project. This Mac runs the TV thread's session,
        # tied to it by the thread's wakes, and that session is working.
        self.monitor.project_worker_threads = {worker: "claude:index:" + tv}
        event = save_worker("cooking", self.now)
        self.monitor.active_project_workers = {worker: (event, self.now + 10_000)}
        later = self.source.INDEX_COOKING_RETAIN + 5
        self.publish(self.row(other, title="Make stills", status="index_working"), observed=self.now + later)
        board = self.scan(elapsed=later)
        rows = {r["id"]: r for r in board["sessions"]}
        self.assertEqual(set(rows), {tv, other})
        self.assertEqual(rows[tv]["status"], "cooking")
        self.assertTrue(rows[tv]["worker_linked"])
        self.assertFalse(rows[tv].get("index_stale"))
        self.assertEqual(board["counts"]["cooking"], 2)
        # The session finishes. For a minute that may only be a pause between
        # steps, so the card stays in Cooking. Then the thread moves to Ready,
        # saved that way so Review and History behave like any other reply.
        self.monitor.active_project_workers = {}
        save_worker("ready", self.now + 2)
        board = self.scan()
        self.assertEqual(next(r for r in board["sessions"] if r["id"] == tv)["status"], "cooking")
        settle = self.source.INDEX_WORKER_SETTLE + 2
        self.publish(self.row(other, title="Make stills", status="index_working"), observed=self.now + settle)
        board = self.scan(elapsed=settle)
        row = next(r for r in board["sessions"] if r["id"] == tv)
        self.assertEqual(row["status"], "ready")
        self.assertIn("stopped working", row["detail"])
        self.assertFalse(row["notification_eligible"])
        self.assertEqual((board["counts"]["cooking"], board["counts"]["ready"]), (1, 1))
        self.assertEqual(self.monitor.store.get(row["key"])["status"], "ready")
        self.review(row["key"], row["event_id"])
        self.assertIn(tv, {r["id"] for r in self.scan()["history"]})
        # Back on screen, what Claude lists wins.
        self.publish(self.row(tv, title="Ship the TV app", status="index_needs_input"))
        row = next(r for r in self.scan()["sessions"] if r["id"] == tv)
        self.assertEqual(row["status"], "needs_you")

    def test_a_local_session_found_after_startup_settles_an_unconfirmed_thread(self):
        tv = "project:chan_fixtureAAA:thread:cmsg_fixtureTV2"
        other = "project:chan_fixtureCCC:thread:cmsg_fixtureCCC"
        worker = "claude:worker-2"
        self.monitor.project_links_ready = True
        self.publish(self.row(tv, title="Ship the TV app", status="index_working"))
        self.scan()
        seen = self.now
        # Right after a restart the session's history is not indexed yet, so
        # the off-screen thread is first marked Unconfirmed.
        later = self.source.INDEX_COOKING_RETAIN + 5
        self.publish(self.row(other, title="Make stills", status="index_working"), observed=self.now + later)
        row = {r["id"]: r for r in self.scan(elapsed=later)["sessions"]}[tv]
        self.assertEqual(row["status"], "disconnected")
        # Its session is then found: it stopped after Claude last showed the
        # thread working, so the thread moves to Ready.
        self.monitor.store.apply([{
            "key": worker, "id": "worker-2", "provider": "claude", "cwd": "",
            "title": server.UNTITLED_PROJECT_WORKER, "status": "ready", "updated_at": seen + 60,
            "detail": "Claude finished responding.", "can_open": False, "confirmed_live": False,
            "background_reason": "internal_project_worker", "event_id": "claude:worker-2:ready"}], self.now)
        self.monitor.project_worker_threads = {worker: "claude:index:" + tv}
        self.publish(self.row(other, title="Make stills", status="index_working"), observed=self.now + 1)
        row = {r["id"]: r for r in self.scan()["sessions"]}[tv]
        self.assertEqual(row["status"], "ready")
        self.assertIn("stopped working", row["detail"])
        # It stays settled; nothing is rewritten on later readings.
        self.publish(self.row(other, title="Make stills", status="index_working"), observed=self.now + 1)
        again = {r["id"]: r for r in self.scan()["sessions"]}[tv]
        self.assertEqual((again["status"], again["event_id"]), ("ready", row["event_id"]))

    def review(self, key, event):
        with patch.object(server.time, "time", return_value=self.now):
            self.monitor.store.review(key, event)

    def link_worker(self, ident, thread, status, stamp, active=False):
        key = "claude:" + ident
        self.monitor.store.apply([{
            "key": key, "id": ident, "provider": "claude", "cwd": "",
            "title": server.UNTITLED_PROJECT_WORKER, "status": status, "updated_at": stamp,
            "detail": "Claude is working.", "can_open": False, "confirmed_live": status == "cooking",
            "event_id": f"claude:{ident}:{status}:{stamp}"}], stamp)
        self.monitor.project_worker_threads[key] = "claude:index:" + thread
        event = self.monitor.store.get(key)["event_id"]
        self.monitor.active_project_workers = {key: (event, self.now + 10_000)} if active else {}

    def show_other(self, elapsed=1):
        other = "project:chan_fixtureCCC:thread:cmsg_fixtureCCC"
        self.publish(self.row(other, title="Make stills", status="index_working"), observed=self.now + elapsed)
        return self.scan(elapsed=elapsed)

    def test_off_screen_threads_wait_for_the_session_match_after_launch(self):
        tv = "project:chan_fixtureAAA:thread:cmsg_fixtureTV3"
        self.publish(self.row(tv, title="Ship the TV app", status="index_working"))
        self.scan()
        # Agent Board relaunched ten seconds ago while Claude shows another
        # project. Until local sessions are matched to threads, a thread last
        # listed working long ago keeps its card and nothing is saved.
        later = self.source.INDEX_COOKING_RETAIN + 5
        self.monitor.project_links_ready = False
        self.monitor.project_links_since = self.now + later - 10
        row = {r["id"]: r for r in self.show_other(later)["sessions"]}[tv]
        self.assertEqual((row["status"], row["index_stale"]), ("cooking", True))
        self.assertEqual(self.monitor.store.get("claude:index:" + tv)["status"], "cooking")
        # Matched, with no session on this Mac working on it: Unconfirmed.
        self.monitor.project_links_ready = True
        row = {r["id"]: r for r in self.show_other()["sessions"]}[tv]
        self.assertEqual(row["status"], "disconnected")
        self.assertIn("last showed this thread working", row["detail"])

    def test_an_unconfirmed_step_saved_by_build_117_settles_from_its_session(self):
        tv = "project:chan_fixtureAAA:thread:cmsg_fixtureTV4"
        self.publish(self.row(tv, title="Ship the TV app", status="index_working"))
        self.scan()
        listed = self.now
        # Build 117 saved Unconfirmed right after launch, stamped with the time
        # it saved the step rather than when Claude last showed it working.
        later = self.source.INDEX_COOKING_RETAIN + 5
        stamp = self.now + later
        saved = self.monitor.store.get("claude:index:" + tv)
        with patch.object(server.time, "time", return_value=stamp):
            self.assertIsNotNone(self.monitor._record_index_inference(
                saved, "disconnected", stamp, "Claude last showed this thread working at 5:52 pm. "
                "Open the project in Claude to refresh it.", f"unconfirmed:{stamp:.6f}"))
        # Its session on this Mac had stopped a minute after it was listed.
        self.link_worker("worker-4", tv, "ready", listed + 60)
        self.monitor.project_links_ready = True
        row = {r["id"]: r for r in self.show_other(later + 1)["sessions"]}[tv]
        self.assertEqual(row["status"], "ready")
        self.assertIn("stopped working", row["detail"])

    def test_a_session_that_may_still_be_working_settles_nothing(self):
        tv = "project:chan_fixtureAAA:thread:cmsg_fixtureTV5"
        self.monitor.project_links_ready = True
        self.publish(self.row(tv, title="Ship the TV app", status="index_working"))
        self.scan()
        # Its session reports working, but its proof lapsed for a moment.
        later = self.source.INDEX_COOKING_RETAIN + 5
        self.link_worker("worker-5", tv, "cooking", self.now + later - 1)
        row = {r["id"]: r for r in self.show_other(later)["sessions"]}[tv]
        self.assertEqual(row["status"], "cooking")
        self.assertEqual(self.monitor.store.get("claude:index:" + tv)["status"], "cooking")

    def test_a_reviewed_thread_comes_back_when_its_session_works_again(self):
        tv = "project:chan_fixtureAAA:thread:cmsg_fixtureTV6"
        key = "claude:index:" + tv
        self.monitor.project_links_ready = True
        self.publish(self.row(tv, title="Ship the TV app", status="index_needs_input"))
        row = {r["id"]: r for r in self.scan()["sessions"]}[tv]
        self.review(key, row["event_id"])
        self.assertIn(tv, {r["id"] for r in self.show_other()["history"]})
        # Off screen, its session on this Mac works on a new message: one card,
        # in Cooking, with no separate worker card.
        self.link_worker("worker-6", tv, "cooking", self.now + 1, active=True)
        board = self.show_other(2)
        cards = [r for r in board["sessions"] if r["title"] == "Ship the TV app"]
        self.assertEqual([(r["id"], r["status"], r.get("worker_linked")) for r in cards], [(tv, "cooking", True)])
        self.assertNotIn(tv, {r["id"] for r in board["history"]})
        # It finishes: a minute later the new reply is Ready to review.
        self.link_worker("worker-6", tv, "ready", self.now + 1)
        self.assertEqual({r["id"]: r for r in self.show_other()["sessions"]}[tv]["status"], "cooking")
        board = self.show_other(self.source.INDEX_WORKER_SETTLE + 2)
        row = {r["id"]: r for r in board["sessions"]}[tv]
        self.assertEqual(row["status"], "ready")
        self.assertNotEqual(row["event_id"], self.monitor.store.get(key)["reviewed_event"])
        # Reviewed again, it stays in History until there is newer work.
        self.review(key, row["event_id"])
        board = self.show_other()
        self.assertNotIn(tv, {r["id"] for r in board["sessions"]})
        self.assertIn(tv, {r["id"] for r in board["history"]})
        board = self.show_other(self.source.INDEX_WORKER_SETTLE + 40)
        self.assertNotIn(tv, {r["id"] for r in board["sessions"]})
        self.assertIn(tv, {r["id"] for r in board["history"]})

    def test_sessions_count_as_matched_only_when_background_histories_are_read(self):
        class Reader:
            background_reasons = {"claude:worker-8": "internal_project_worker"}
            def __init__(self, checking):
                self.checking = checking
            def scan(self, now, cutoff):
                return ([{"provider": "claude", "id": "worker-8", "status": "cooking", "updated_at": now,
                          "event_id": "worker-8:1", "history_checking": self.checking, "title": "Worker"}],
                        {"available": True, "history_checking": 0})
        with patch.object(server.time, "time", return_value=self.now):
            self.monitor._scan_local_source(Reader(True), "claude")
            self.assertFalse(self.monitor.project_links_ready)
            self.monitor._scan_local_source(Reader(False), "claude")
            self.assertTrue(self.monitor.project_links_ready)

    def test_a_later_session_of_the_thread_replaces_an_earlier_stop(self):
        tv = "project:chan_fixtureAAA:thread:cmsg_fixtureTV7"
        self.publish(self.row(tv, title="Ship the TV app", status="index_working"))
        self.scan()
        listed = self.now
        later = self.source.INDEX_COOKING_RETAIN + 5
        stamp = self.now + later
        saved = self.monitor.store.get("claude:index:" + tv)
        with patch.object(server.time, "time", return_value=stamp):
            self.monitor._record_index_inference(saved, "disconnected", stamp, "Unconfirmed.",
                                                 f"unconfirmed:{stamp:.6f}")
        # Only an earlier session of the thread, from last week, is matched yet.
        old = listed - 8 * 86400
        self.monitor.store.activated_at = old - 60  # The board has run since then.
        self.link_worker("worker-7a", tv, "disconnected", old)
        self.monitor.project_links_ready = True
        row = {r["id"]: r for r in self.show_other(later + 1)["sessions"]}[tv]
        self.assertEqual(row["status"], "ready")
        self.assertIn(time.strftime("%b %-d, ", time.localtime(old)), row["detail"])
        # The latest session, which stopped after Claude listed the thread, wins.
        self.link_worker("worker-7b", tv, "ready", listed + 60)
        row = {r["id"]: r for r in self.show_other()["sessions"]}[tv]
        self.assertEqual(row["status"], "ready")
        self.assertIn("stopped working at " + time.strftime("%-I:%M %p", time.localtime(listed + 60)).lower(),
                      row["detail"])
        event = row["event_id"]
        self.assertEqual({r["id"]: r for r in self.show_other()["sessions"]}[tv]["event_id"], event)

    def test_a_late_window_reading_keeps_the_board_until_the_grace_ends(self):
        self.publish(self.row())
        self.assertEqual([r["status"] for r in self.scan()["sessions"]], ["cooking"])
        # The reader missed its deadline; the file is older than MAX_AGE.
        self.assertEqual([r["status"] for r in self.scan(elapsed=20)["sessions"]], ["cooking"])
        self.assertTrue(self.monitor.desktop_views["claude"].available)
        self.assertFalse(self.scan(elapsed=self.source.DISPLAY_GRACE)["sessions"])
        self.assertFalse(self.monitor.desktop_views["claude"].available)

    def test_new_project_thread_with_unknown_marker_remains_discoverable_and_quiet(self):
        self.publish()
        self.scan()
        ident = "project:chan_" + uuid.uuid4().hex + ":thread:cmsg_" + uuid.uuid4().hex
        def observe(status):
            self.publish(self.row(ident, status=status))
            return self.scan()

        for marker in ("index_unconfirmed", "index_idle", "index_resolved"):
            board = observe(marker)
            listed, = board["sidebar_chats"]
            self.assertEqual(listed["id"], ident)
            self.assertFalse(board["sessions"] or board["attention_count"])
        self.assertEqual(observe("index_working")["sessions"][0]["status"], "cooking")
        ready = observe("index_ready")
        self.assertEqual((ready["sessions"][0]["status"], ready["attention_count"]), ("ready", 1))
        self.assertTrue(ready["sessions"][0]["notification_eligible"])
        self.assertEqual(observe("index_ready")["sessions"][0]["event_id"], ready["sessions"][0]["event_id"])
        self.assertFalse(observe("index_unconfirmed")["attention_count"])

    def test_new_threads_in_two_project_indexes_join_after_startup_during_another_chat(self):
        def project():
            return "project:chan_" + uuid.uuid4().hex

        def new_thread(channel, title, status):
            return self.row(channel + ":thread:cmsg_" + uuid.uuid4().hex, status, title)

        # Start monitoring with only an unrelated selected chat. All project
        # and thread IDs are first seen after the running collector's first poll.
        focused = self.row(str(uuid.uuid4()), "open", "Ordinary open chat")
        self.publish(focused)
        self.assertFalse(self.scan()["sessions"])
        first = project()
        working = new_thread(first, "Build release", "index_working")
        self.publish(focused, working)
        state = self.scan()
        self.assertEqual([(r["id"], r["status"]) for r in state["sessions"]], [(working["id"], "cooking")])

        second = project()
        waiting = new_thread(second, "Review design", "index_needs_input")
        another = new_thread(first, "Second release", "index_working")
        self.publish(focused, working, waiting, another)
        state = self.scan()
        self.assertEqual({r["id"]: r["status"] for r in state["sessions"]},
                         {working["id"]: "cooking", another["id"]: "cooking", waiting["id"]: "needs_you"})
        events = {r["id"]: r["event_id"] for r in state["sessions"]}
        self.assertEqual(state["attention_count"], 1)
        with patch.object(server.time, "time", return_value=self.now):
            for row in state["sessions"]:
                _, channel, _, thread = row["id"].split(":")
                self.assertEqual(server.chat_url(self.monitor.indexed_project(row["key"])),
                                 "claude://code/project/" + channel + "?thread=" + thread)
        # Native window order can change every poll. Report each identity once;
        # a stable waiting state must retain its event through the reordered read.
        self.publish(waiting, focused, another, working)
        repeated = self.scan()
        self.assertEqual({r["id"]: r["event_id"] for r in repeated["sessions"]}, events)
        self.assertEqual(len(repeated["sessions"]), 3)
        self.publish(focused, waiting, dict(working, status="index_idle"), another)
        self.assertEqual({r["id"] for r in self.scan()["sessions"]}, {waiting["id"], another["id"]})

    def test_visible_weekly_control_uses_its_own_time_and_expires_without_affecting_chats(self):
        def display(used, age=0, reset="Resets Thu 5:00 AM"):
            self.write(json.dumps({"observed_at": self.now, "chats": [self.row()],
                                   "weekly_usage": {"used_percent": used, "observed_at": self.now - age,
                                                    "reset_label": reset}}).encode())
            state = self.scan()
            self.assertEqual(state["counts"]["cooking"], 1)
            return next(item for item in state["usage"] if item["id"] == "claude")

        valid = display(91)
        self.assertEqual(valid["source"], "desktop_control")
        self.assertEqual(valid["windows"][0]["remaining_percent"], 9)
        self.assertEqual(valid["windows"][0]["reset_label"], "Resets Thu 5:00 AM")
        for invalid in (display(False), display(101), display(30, age=32), display(30, reset="Thread usage")):
            self.assertNotEqual(invalid.get("source"), "desktop_control")
        self.assertEqual(display(0)["windows"][0]["remaining_percent"], 100)
        self.publish()
        self.assertNotIn("desktop_control", str(self.scan()["usage"]))

    def test_local_profile_publishes_only_current_exact_windows_and_never_uses_saved_account_titles(self):
        project = "project:chan_fixture000:thread:cmsg_fixture000"
        with patch.object(server, "CodexSource"), patch.object(server, "ClaudeSource") as claude:
            self.monitor = server.Monitor(self.folder, local_sources_only=True, claude_chat_source=self.source)
            self.assertFalse(claude.call_args.kwargs["allow_commands"])
        self.monitor.sources = []
        self.addCleanup(self.monitor.store.close)
        self.assertIsNone(self.monitor.project_source)
        self.assertIsNone(self.monitor.usage_source)
        self.assertTrue(self.monitor.local_codex_granted)
        self.assertIsNotNone(self.monitor.local_claude_quota)
        self.monitor.store.apply([{"provider": "claude", "id": "desktop_chat:" + FIRST, "source_kind": "desktop_chat",
            "title": "Previous private account", "event_id": "prior", "status": "ready", "updated_at": self.now},
            {"provider": "claude", "id": project, "source_kind": "project", "title": "Prior project",
             "project_scope": "a" * 64, "project_role": "thread", "project_thread_id": "cmsg_fixture000",
             "project_channel_id": "chan_fixture000", "event_id": "prior", "status": "cooking", "updated_at": self.now}
        ], self.now)
        # Older imports may lack a source_kind discriminator. Their reserved ID
        # still identifies them as account data, including in history counts.
        with self.monitor.store.connect() as db:
            db.execute("UPDATE sessions SET extra = '{}' WHERE id = ?", ("desktop_chat:" + FIRST,))
        self.publish(self.row(title="Current window"), self.row(project, title=""))
        state = self.scan()
        self.assertEqual(state["counts"]["cooking"], 2)
        self.assertEqual({row["title"] for row in state["sessions"]}, {"Claude project thread", "Current window"})
        self.assertTrue(all(row["visible_only"] and not row["notification_eligible"] for row in state["sessions"]))
        self.assertNotIn("Previous private account", json.dumps(state))
        with patch.object(server.time, "time", return_value=self.now):
            opened = self.monitor.open_desktop_chat("claude:" + project)
            self.assertEqual(server.chat_url(opened), "claude://code/project/chan_fixture000?thread=cmsg_fixture000")
        self.publish(self.row(status="idle", title="Current window"))
        state = self.scan()
        self.assertFalse(state["sessions"] or state["attention_count"] or state["history_total"])
        self.assertEqual([r["title"] for r in state["background"]], ["Current window"])
        self.publish()
        state = self.scan()
        self.assertFalse(state["background"] or state["history"] or state["sessions"])
        with patch.object(server.time, "time", return_value=self.now):
            self.assertIsNone(self.monitor.open_desktop_chat("claude:" + project))

    def test_verified_open_project_survives_work_transitions_without_becoming_an_alert(self):
        ident = "project:chan_fixture000:thread:cmsg_fixture000"
        key = "claude:" + ident
        for state, group in (("open", "background"), ("cooking", "sessions"), ("open", "background")):
            self.publish(self.row(ident, status=state, title="My visible thread"))
            snapshot = self.scan()
            [row] = [r for group_name in ("sessions", "history", "background") for r in snapshot[group_name]
                     if r["key"] == key]
            self.assertIn(row, snapshot[group])
            self.assertEqual(row["title"], "My visible thread")
            self.assertEqual(row.get("open_only", False), state == "open")
            self.assertEqual(snapshot["attention_count"], 0)
            self.assertFalse(row["notification_eligible"])
            self.assertEqual(server.chat_url(row), "claude://code/project/chan_fixture000?thread=cmsg_fixture000")
        self.publish()
        snapshot = self.scan()
        self.assertFalse(snapshot["sessions"] or snapshot["background"])
        self.assertTrue(snapshot["sources"][0]["waiting_for_chat"])
        with self.monitor.store.connect() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT provider,id,title FROM desktop_visits")],
                             [("claude", ident, "My visible thread")])
            self.assertIsNone(self.monitor.store.get(key))

    def test_sidebar_chats_are_quiet_and_expire_without_becoming_saved_visits(self):
        project = "project:chan_fixture000:thread:cmsg_fixture000"
        self.publish(self.row(FIRST, status="listed"), self.row(project, status="listed"))
        snapshot = self.scan()
        self.assertEqual(snapshot["attention_count"], 0)
        self.assertFalse(snapshot["sessions"] or snapshot["background"] or snapshot["saved_count"])
        self.assertEqual([row["id"] for row in snapshot["sidebar_chats"]], ["desktop_chat:" + FIRST, project])
        self.assertTrue(all(not row["saved"] for row in snapshot["sidebar_chats"]))
        with patch.object(server.time, "time", return_value=self.now):
            for ident, url in (("desktop_chat:" + FIRST, "https://claude.ai/chat/" + FIRST),
                               (project, "claude://code/project/chan_fixture000?thread=cmsg_fixture000")):
                opened = self.monitor.open_desktop_chat("claude:" + ident)
                self.assertEqual(server.chat_url(opened), url)

        self.publish(self.row(FIRST, status="open"), self.row(project, status="listed"))
        snapshot = self.scan()
        self.assertEqual([row["id"] for row in snapshot["sidebar_chats"]], [project])
        self.assertEqual([row["id"] for row in snapshot["background"]], ["desktop_chat:" + FIRST])
        self.publish(self.row(FIRST, status="listed"), self.row(project, status="listed"))
        snapshot = self.scan()
        self.assertEqual([row["saved"] for row in snapshot["sidebar_chats"]], [True, False])
        self.assertEqual(snapshot["saved_count"], 1)
        snapshot = self.scan(elapsed=13)
        self.assertFalse(snapshot.get("sidebar_chats"))
        self.assertEqual(snapshot["saved_count"], 1)
        with patch.object(server.time, "time", return_value=self.now):
            self.assertIsNone(self.monitor.open_desktop_chat("claude:" + project))

    def test_new_project_shortcut_is_openable_without_inventing_a_thread_or_activity(self):
        self.publish(self.row(status="open"))
        initial = self.scan()
        self.assertFalse(initial.get("sidebar_chats"))
        channel = "chan_" + uuid.uuid4().hex
        key = "project:" + channel
        self.publish(self.row(status="open"), self.row(key, status="listed", title="New project"))
        snapshot = self.scan()
        shortcut, = snapshot["sidebar_chats"]
        self.assertEqual((shortcut["id"], shortcut["title"], shortcut["source_kind"]), (key, "New project", "project_shortcut"))
        self.assertTrue(self.source.health()["coverage_limited"])
        self.assertIn("1 listed Claude project", self.source.health()["detail"])
        self.assertFalse(shortcut["saved"] or snapshot["attention_count"] or snapshot["sessions"])
        with patch.object(server.time, "time", return_value=self.now):
            self.assertEqual(server.chat_url(self.monitor.open_desktop_chat("claude:" + key)), "claude://code/project/" + channel)
        self.publish(self.row(key, status="listed", title="New project"), self.row(key + ":thread:cmsg_generated", status="index_idle"))
        self.scan()
        self.assertFalse(self.source.health().get("coverage_limited", False))
        for state in ("open", "cooking", "index_working", "index_needs_input"):
            self.publish(self.row(key, status=state))
            with self.assertRaises(ValueError):
                self.source.read_snapshot(self.now)
        self.publish(self.row(status="open"))
        self.assertFalse(self.scan().get("sidebar_chats"))
        self.assertFalse(self.monitor.store.saved_desktop_keys([("claude", key)]))

    def test_sidebar_refuses_unverified_routes_and_clears_on_window_loss(self):
        self.publish(self.row(status="listed"))
        self.assertTrue(self.scan()["sidebar_chats"])
        self.publish()
        self.assertFalse(self.scan().get("sidebar_chats"))
        for ident in (WINDOW, "project:chan_fixture000:unknown", "https://example.com/chat/" + FIRST):
            self.publish(self.row(ident, status="listed"))
            with self.assertRaises(ValueError):
                self.source.read_snapshot(self.now)

    def test_chatgpt_exact_document_goes_from_open_to_saved_without_an_alert(self):
        self.file = self.folder / ("chatgpt-chat-status-" + LAUNCH + ".json")
        source = server.ChatGPTDesktopChatSource(self.launch, self.file, LAUNCH)
        with patch.object(server, "CodexSource"), patch.object(server, "ClaudeSource"):
            self.monitor = server.Monitor(self.folder, local_sources_only=True, chatgpt_chat_source=source)
        self.addCleanup(self.monitor.store.close)
        self.monitor.sources = []
        self.publish(self.row(status="open", title="Visible conversation"))
        state = self.scan()
        self.assertFalse(state["sessions"] or state["attention_count"] or state["saved_count"])
        row, = state["background"]
        self.assertTrue(row["open_only"])
        self.assertEqual(server.chat_url(row), "https://chatgpt.com/c/" + FIRST)
        self.publish()
        state = self.scan()
        self.assertFalse(state["background"] or state["sessions"] or state["attention_count"])
        self.assertEqual(state["saved_count"], 1)
        entry, = self.monitor.saved_desktop_page("chatgpt")["rows"]
        self.assertEqual((entry["id"], entry["title"], entry["can_open"]),
                         ("desktop_chat:" + FIRST, "Visible conversation", True))
        for ident in (WINDOW, "project:chan_sample00:thread:cmsg_thread00", "codex/thread/" + FIRST):
            self.publish(self.row(ident=ident, status="open"))
            with self.assertRaises(ValueError):
                source.read_snapshot(self.now)

    def test_regular_open_route_is_quiet_and_identical_visits_do_not_write_every_poll(self):
        self.publish(self.row(status="open"))
        snapshot = self.scan()
        self.assertTrue(snapshot["background"][0]["open_only"])
        with self.monitor.store.connect() as db:
            first = db.total_changes
        for _ in range(10):
            self.publish(self.row(status="open"))
            self.scan()
        with self.monitor.store.connect() as db:
            self.assertEqual(db.total_changes, first)
        self.publish(self.row(status="open", title="Updated title"))
        self.scan()
        with self.monitor.store.connect() as db:
            self.assertEqual(db.execute("SELECT title FROM desktop_visits").fetchone()[0], "Updated title")

    def test_local_empty_receipt_stays_healthy_without_extending_positive_evidence(self):
        self.source.visible_only = True
        self.publish()
        self.assertEqual(self.source.read_snapshot(self.now + 75)[2], {})
        with self.assertRaises(ValueError):
            self.source.read_snapshot(self.now + 76)
        self.publish(self.row())
        self.assertTrue(self.source.read_snapshot(self.now + 12)[2])
        with self.assertRaises(ValueError):
            self.source.read_snapshot(self.now + 13)

    def test_local_profile_rejects_cloud_readers_or_flags_at_construction(self):
        for prohibited in (dict(projects_enabled=True), dict(usage_enabled=True),
                           dict(claude_chat_source=object()), dict(chatgpt_chat_source=object())):
            with self.subTest(prohibited=prohibited), self.assertRaises(ValueError):
                server.Monitor(self.folder, local_sources_only=True, **prohibited)


    def test_parser_refuses_unknown_duplicate_and_oversize_snapshots(self):
        invalid = (
            lambda: self.publish(self.row(status="unknown")),
            lambda: self.publish(self.row(), self.row(status="idle")),
            lambda: self.publish(self.row(ident="not-a-chat-id")),
            lambda: self.publish(self.row(title="a" * 501)),
            lambda: self.publish(*(self.row() for _ in range(self.source.MAX_CHATS + 1))),
            lambda: self.write(b" " * (self.source.MAX_BYTES + 1)),
            lambda: self.write(b'{"observed_at": true, "chats": []}'),
            lambda: self.write(b'{"observed_at": 1, "observed_at": 2, "chats": []}'),
            lambda: self.write(b"\xff"),
        )
        for change in invalid:
            self.publish(self.row())
            self.scan()
            self.assertIsNone(self.get())
            change()
            self.assertFalse(self.scan()["sessions"])
            self.publish(self.row(status="idle"))
            self.scan()
            self.assertIsNone(self.get())

    def test_unsafe_files_never_supply_idle(self):
        canary = self.folder / "other-private-file"
        for kind in ("symlink", "hardlink", "public", "fifo", "missing"):
            with self.subTest(kind=kind):
                self.publish(self.row())
                self.scan()
                self.assertIsNone(self.get())
                self.publish(self.row(status="idle"))
                private_idle = self.file.read_bytes()
                self.file.unlink()
                canary.write_bytes(private_idle)
                canary.chmod(0o600)
                if kind == "symlink":
                    self.file.symlink_to(canary)
                elif kind == "hardlink":
                    os.link(canary, self.file)
                elif kind == "public":
                    self.file.write_bytes(private_idle)
                    self.file.chmod(0o644)
                elif kind == "fifo":
                    os.mkfifo(self.file, 0o600)
                self.assertFalse(self.scan()["sessions"])
                self.assertIsNone(self.get())
                self.assertEqual(canary.read_bytes(), private_idle)
                self.assertEqual(canary.stat().st_mode & 0o777, 0o600)

    def test_claude_diagnostics_accept_only_bounded_numeric_counters(self):
        self.write(json.dumps({"observed_at": self.now, "chats": [self.row()],
                               "diagnostics": {"composers": 1, "idle_controls": 0, "request_limit_reached": 0,
                                   "complete_idle_scopes": 0, "incomplete_control_scopes": 2,
                                   "child_count_unavailable": 3, "incomplete_child_batches": 1,
                                   "empty_child_values": 4, "child_truncations": 2,
                                   "child_count_mismatches": 1, "child_copy_failures": 0,
                                   "depth_truncations": 3, "max_child_count": 34,
                                   "control_read_failures": 0, "control_child_failures": 1,
                                   "control_depth_truncations": 1, "max_control_child_count": 26}}).encode())
        self.scan()
        self.assertTrue(self.source.read_snapshot(self.now)[2][FIRST][1] == "cooking")
        for invalid in ({"title": "Private text"}, {"composers": True}, {"request_limit_reached": 2}, {"composers": 10001},
                        {"empty_child_values": "Private text"}, {"incomplete_control_scopes": -1}):
            self.write(json.dumps({"observed_at": self.now, "chats": [], "diagnostics": invalid}).encode())
            self.assertFalse(self.scan()["sessions"])


    def test_only_exact_owned_launch_path_is_accepted(self):
        with self.assertRaises(ValueError):
            server.ClaudeDesktopChatSource(self.launch, self.folder / "some-other-file", LAUNCH)
        with self.assertRaises(ValueError):
            server.ClaudeDesktopChatSource(self.launch, self.file, LAUNCH.lower())
        unvalidated = server.NativeLaunchFiles(self.folder, LAUNCH, self.token_file, self.token)
        with self.assertRaises(ValueError):
            server.ClaudeDesktopChatSource(unvalidated, self.file, LAUNCH)
        self.folder.chmod(0o755)
        self.publish(self.row())
        self.scan()
        self.assertIsNone(self.get())

    def test_launch_flag_rejects_non_native_and_isolated_modes_before_file_access(self):
        status = ["--claude-chat-status-file", str(self.file)]
        native = ["--parent-lifetime-stdin", "--instance-id", LAUNCH, "--access-token-file", str(self.token_file)]
        for args in (status, status + native + ["--sandbox"], status + native + ["--store-profile"],
                     status + native + ["--sample-mode"], status + native + ["--codex-root", str(self.folder)]):
            with self.subTest(args=args), patch.object(server.sys, "argv", ["server", *args]), \
                 patch.object(server, "read_access_token", side_effect=AssertionError("Invalid launch read")), \
                 redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as rejected:
                server.main()
            self.assertEqual(rejected.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
