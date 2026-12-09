import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from board_store import BoardStore
from claude_project_source import (ClaudeProjectSource, ProjectUnavailable, _Client,
                                   _collect, _session_token, _thread_preview, _thread_status,
                                   _idle_thread_completion, _event_id)


CHANNEL = "chan_12345678"
SESSION = "cse_12345678"
THREAD = "cmsg_12345678"
IDENT = "project:" + CHANNEL
TASK = IDENT + ":thread:" + THREAD
NOW = 1793307000.0


class FakeClient:
    def __init__(self, status="blocked", unread=True, thread=None, messages=None):
        self.channel = {"id": CHANNEL, "name": "Test project", "channel_session_id": SESSION,
                        "has_unread": unread, "created_at": NOW - 100000}
        self.session = {"id": SESSION, "status_bucket": status, "unread": unread,
                        "last_event_at": NOW - 30, "updated_at": NOW}
        self.thread = thread
        self.messages = messages or []
        self.calls = []
        self.fail = set()

    def get(self, path):
        self.calls.append(path)
        if path in self.fail:
            raise ProjectUnavailable("Disposable read failure.")
        if path == "/v1/code/channels?scope=all":
            return {"data": [self.channel]}
        if path == "/v1/code/sessions/" + SESSION:
            return {"response_shape": self.session}
        if "/timeline?" in path:
            return {"data": ([self.thread] if self.thread else []) + self.messages}
        if "/threads/" in path:
            return {"data": ([self.thread] if self.thread else []) + self.messages, "next_cursor": ""}
        raise AssertionError(path)


def root(**fields):
    return {"id": THREAD, "has_thread": True, "thread_status": "needs_input",
            "channel_id": CHANNEL, "thread_root_id": THREAD,
            "thread_any_session_working": False, "thread_waits_on_live_prompt": False,
            "has_unread": True, "created_at": NOW - 10000, "last_reply_at": NOW - 10,
            "reply_count": "5", "thread_preview": "Choose the final layout", **fields}


def reply(**fields):
    return {"id": "cmsg_reply123456", "author_agent_id": "cagt_12345678",
            "author_session_id": SESSION, "created_at": NOW - 10,
            "body": "Which layout should I use?", **fields}


class ClaudeProjectTests(unittest.TestCase):
    def collect(self, client, tracked=(), previous=None, *, now=NOW):
        rows, health = _collect(now, NOW - 3600, set(tracked), previous or {}, client)
        return {row["id"]: row for row in rows}, health

    def test_coordinator_uses_own_status_while_child_is_done(self):
        client = FakeClient(thread=root(bound_sessions=[{"id": "child", "status_bucket": "completed"}]))
        rows, health = self.collect(client)
        self.assertTrue(health["available"])
        self.assertEqual(rows[IDENT]["status"], "needs_you")
        self.assertEqual(rows[TASK]["status"], "needs_you")

    def idle_reply_client(self, **fields):
        task = root(**(dict(thread_status="idle", open_decisions=[], channel_id=CHANNEL,
                    thread_root_id=THREAD, has_unread=False,
                    bound_sessions=[{"id": "cse_child123456", "status_bucket": "review_ready"}]) | fields))
        message = reply(channel_id=CHANNEL, thread_root_id=THREAD, author_session_id="cse_child123456",
                        body="The requested check is complete.")
        return FakeClient(thread=task, messages=[message])

    def test_idle_latest_assistant_reply_becomes_ready_without_resolving_thread(self):
        client = self.idle_reply_client()
        rows, health = self.collect(client)
        self.assertTrue(health["available"])
        self.assertEqual(rows[TASK]["status"], "ready")
        self.assertTrue(rows[TASK]["discovery_eligible"])
        self.assertEqual(rows[TASK]["preview"], "The requested check is complete.")
        self.assertEqual(rows[IDENT]["background_reason"], "project_overview")

    def test_idle_completion_preserves_review_on_cache_and_restart_then_new_reply_returns(self):
        client = self.idle_reply_client()
        rows, _ = self.collect(client)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "board.sqlite3"
            with patch("board_store.time.time", return_value=NOW - 3600):
                store = BoardStore(path)
            store.apply(rows.values(), NOW)
            row = store.get("claude:" + TASK)
            store.review(row["key"], row["event_id"])
            cached, _ = self.collect(client, (TASK,), rows)
            restarted = BoardStore(path)
            cold, _ = self.collect(client, (TASK,))
            self.assertEqual(rows[TASK]["event_id"], cached[TASK]["event_id"])
            self.assertEqual(rows[TASK]["event_id"], cold[TASK]["event_id"])
            restarted.apply(cold.values(), NOW + 1)
            self.assertFalse(restarted.get(row["key"])["notification_eligible"])
            client.thread.update(last_reply_at=NOW + 2, reply_count="6")
            client.messages.append(reply(id="cmsg_newreply123456", created_at=NOW + 2,
                                         channel_id=CHANNEL, thread_root_id=THREAD, author_session_id="cse_child123456"))
            fresh, _ = self.collect(client, (TASK,), cached)
            restarted.apply(fresh.values(), NOW + 3)
            self.assertNotEqual(row["event_id"], fresh[TASK]["event_id"])
            self.assertTrue(restarted.get(row["key"])["notification_eligible"])

    @staticmethod
    def legacy_ready(row, client, status="idle"):
        old = {key: value for key, value in row.items()
               if not key.startswith("_project_") and key not in ("project_reply_id", "project_reply_verified")}
        values = [THREAD, client.thread["last_reply_at"], client.thread["reply_count"], status,
                  False, client.thread.get("thread_waits_on_live_prompt")]
        if status == "idle":
            values.append(client.messages[0]["id"])
        old["event_id"] = _event_id(TASK, "ready", values)
        return old

    def test_verified_reply_identity_survives_idle_resolved_optional_flags_and_count_format(self):
        client = self.idle_reply_client()
        initial, _ = self.collect(client)
        for status, waiting, count in (("resolved", None, 5), ("idle", False, "5"), ("resolved", False, "5")):
            client.thread.update(thread_status=status, thread_waits_on_live_prompt=waiting, reply_count=count)
            for previous in ({}, initial):
                with self.subTest(status=status, waiting=waiting, count=count, warm=bool(previous)):
                    current, _ = self.collect(client, (TASK,), previous)
                    self.assertEqual(current[TASK]["status"], "ready")
                    self.assertEqual(current[TASK]["event_id"], initial[TASK]["event_id"])

    def test_resolved_thread_ignores_leftover_prompt_unless_work_resumes(self):
        resolved = root(thread_status="resolved", thread_waits_on_live_prompt=True, has_unread=False)
        self.assertEqual(_thread_status(resolved)[0], "ready")
        resumed = dict(resolved, thread_any_session_working=True)
        self.assertEqual(_thread_status(resumed)[0], "cooking")
        self.assertEqual(_thread_status(root(thread_status="needs_input", has_unread=False))[0], "needs_you")

    def test_legacy_id_ack_survives_resolved_and_work_cycles_with_restart(self):
        for preference in ("reviewed", "snoozed"):
            for transition in ("resolved", "working", "resolved_missing_preview"):
                with self.subTest(preference=preference, transition=transition), tempfile.TemporaryDirectory() as folder:
                    client = self.idle_reply_client()
                    first, _ = self.collect(client)
                    legacy = self.legacy_ready(first[TASK], client)
                    with patch("board_store.time.time", return_value=NOW - 3600):
                        store = BoardStore(Path(folder) / "board.sqlite3")
                    store.apply([legacy], NOW)
                    original = store.get("claude:" + TASK)
                    if preference == "reviewed":
                        with patch("board_store.time.time", return_value=NOW):
                            store.review(original["key"], original["event_id"])
                    else:
                        store.snooze(original["key"], original["event_id"], now=NOW)
                    if transition.startswith("resolved"):
                        changed = self.legacy_ready(first[TASK], client, "resolved")
                        if transition.endswith("missing_preview"):
                            for key in ("preview", "preview_kind", "preview_at"):
                                changed.pop(key, None)
                    else:
                        client.thread.update(thread_status="working", thread_any_session_working=True)
                        working, _ = self.collect(client, (TASK,))
                        changed = working[TASK]
                    store.apply([changed], NOW + 1)
                    store.close()
                    store = BoardStore(Path(folder) / "board.sqlite3")
                    client.thread.update(thread_status="resolved", thread_any_session_working=False)
                    completed, _ = self.collect(client, (TASK,))
                    store.apply([completed[TASK]], NOW + 2)
                    recovered = store.get(original["key"])
                    self.assertEqual(recovered["event_id"], original["event_id"])
                    raw_extra = json.loads(store._db.execute("SELECT extra FROM sessions WHERE key=?", (original["key"],)).fetchone()[0])
                    self.assertEqual(raw_extra["project_reply_event"], original["event_id"])
                    self.assertEqual(recovered["project_reply_event"], original["event_id"])
                    if preference == "reviewed":
                        self.assertEqual(recovered["reviewed_event"], original["event_id"])
                    else:
                        self.assertEqual(recovered["snoozed_until"], NOW + 600)
                    with patch("board_store.time.time", return_value=NOW + 3):
                        self.assertFalse(store.get(original["key"])["notification_eligible"])
                    # Once migrated, the exact reply/event binding must survive
                    # another genuine work state and process restart.
                    client.thread.update(thread_status="working", thread_any_session_working=True)
                    working, _ = self.collect(client, (TASK,))
                    store.apply([working[TASK]], NOW + 3)
                    self.assertEqual(store.get(original["key"])["project_reply_event"], original["event_id"])
                    store.close()
                    store = BoardStore(Path(folder) / "board.sqlite3")
                    # The root can change its counter while the same immutable
                    # assistant reply remains latest. Legacy aliases no longer
                    # match; only the persisted verified binding can retain it.
                    client.thread.update(thread_status="idle", thread_any_session_working=False, reply_count="6")
                    again, _ = self.collect(client, (TASK,))
                    store.apply([again[TASK]], NOW + 4)
                    self.assertEqual(store.get(original["key"])["event_id"], original["event_id"])
                    self.assertEqual(store.get(original["key"])["project_reply_event"], original["event_id"])
                    state = store.snapshot()
                    projected = next(row for group in ("sessions", "history", "background") for row in state[group]
                                     if row["key"] == original["key"])
                    self.assertEqual(projected["event_id"], original["event_id"])
                    self.assertEqual(projected["project_reply_event"], original["event_id"])
                    store.close()

    def test_new_assistant_id_clears_ack_even_when_root_count_time_and_text_repeat(self):
        client = self.idle_reply_client()
        first, _ = self.collect(client)
        with tempfile.TemporaryDirectory() as folder:
            with patch("board_store.time.time", return_value=NOW - 3600):
                store = BoardStore(Path(folder) / "board.sqlite3")
            store.apply([first[TASK]], NOW)
            before = store.get("claude:" + TASK)
            store.review(before["key"], before["event_id"])
            store.snooze(before["key"], before["event_id"], now=NOW)
            client.messages[0]["id"] = "cmsg_different_reply123"
            client.thread["thread_status"] = "resolved"
            # A cold metadata revision re-read gives positive new message-ID
            # evidence even if the provider reused its other revision fields.
            fresh, _ = self.collect(client, (TASK,))
            # Source-controlled metadata cannot forge the board's prior reply
            # binding and suppress this different assistant message.
            fresh[TASK]["project_reply_event"] = before["event_id"]
            self.assertNotEqual(fresh[TASK]["event_id"], first[TASK]["event_id"])
            store.apply([fresh[TASK]], NOW + 1)
            after = store.get(before["key"])
            self.assertNotEqual(after["event_id"], before["event_id"])
            self.assertEqual(after["project_reply_event"], after["event_id"])
            self.assertEqual(after["snoozed_until"], 0)
            self.assertTrue(after["notification_eligible"])
            store.close()

    def test_unchanged_verified_project_proofs_do_not_write_or_grow_wal_before_heartbeat(self):
        client = self.idle_reply_client(thread_status="resolved")
        rows, _ = self.collect(client)
        with tempfile.TemporaryDirectory() as folder:
            with patch("board_store.time.time", return_value=NOW - 3600):
                store = BoardStore(Path(folder) / "board.sqlite3")
            store.apply([rows[TASK]], NOW)
            original = store.get("claude:" + TASK)
            initial_changes = store._db.total_changes
            wal = Path(str(store.path) + "-wal")
            initial_wal = wal.stat().st_size
            for step in range(1, 60):
                observed = dict(rows[TASK], _completion_verified_at=NOW + step,
                                project_status_observed_at=NOW + step)
                store.apply([observed], NOW + step)
            self.assertEqual(store._db.total_changes, initial_changes)
            self.assertEqual(wal.stat().st_size, initial_wal)
            self.assertEqual(store.get(original["key"])["observed_at"], NOW + 59)
            store.apply([dict(rows[TASK], _completion_verified_at=NOW + 60)], NOW + 60)
            self.assertEqual(store._db.total_changes, initial_changes + 1)
            extra = json.loads(store._db.execute("SELECT extra FROM sessions WHERE key=?", (original["key"],)).fetchone()[0])
            self.assertEqual(extra["project_reply_event"], original["event_id"])
            self.assertEqual(extra["project_reply_id"], rows[TASK]["project_reply_id"])
            for key in ("_completion_verified_at", "project_status_observed_at", "_project_reply_revision",
                        "_project_event_aliases", "_project_id_event_aliases"):
                self.assertNotIn(key, extra)
            store.close()

    def test_unchanged_settled_metadata_rechecks_reply_id_after_original_proof_expires(self):
        client = self.idle_reply_client(thread_status="resolved")
        original, _ = self.collect(client)
        self.assertEqual(original[TASK]["_completion_verified_at"], NOW)
        client.messages[0]["id"] = "cmsg_different_reply123"
        previous = original
        def reply_reads():
            return sum("/threads/" in path and parse_qs(urlsplit(path).query).get("limit") == ["100"]
                       for path in client.calls)
        calls = reply_reads()
        for elapsed in (15, 30, 45, 59.99):
            rows, _ = _collect(NOW + elapsed, NOW - 3600, {TASK}, previous, client)
            previous = {row["id"]: row for row in rows}
            self.assertEqual(previous[TASK]["event_id"], original[TASK]["event_id"])
            self.assertEqual(previous[TASK]["_completion_verified_at"], NOW)
            self.assertEqual(reply_reads(), calls)
        rows, _ = _collect(NOW + 60, NOW - 3600, {TASK}, previous, client)
        refreshed = {row["id"]: row for row in rows}
        self.assertNotEqual(refreshed[TASK]["event_id"], original[TASK]["event_id"])
        self.assertEqual(refreshed[TASK]["_completion_verified_at"], NOW + 60)
        self.assertGreater(reply_reads(), calls)

    def test_failed_expired_or_future_proof_cannot_renew_cached_completion(self):
        for status in ("idle", "resolved"):
            with self.subTest(status=status):
                client = self.idle_reply_client(thread_status=status)
                initial, _ = self.collect(client)
                complete_messages = list(client.messages)
                client.messages.clear()
                rows, _ = _collect(NOW + 60, NOW - 3600, {TASK}, initial, client)
                unavailable = {row["id"]: row for row in rows}
                self.assertNotEqual(unavailable[TASK]["status"], "ready")
                self.assertNotIn("_completion_verified_at", unavailable[TASK])
                self.assertEqual(initial[TASK]["_completion_verified_at"], NOW)
                client.messages = complete_messages
                client.messages[0]["id"] = "cmsg_rechecked123456"
                rows, _ = _collect(NOW + 75, NOW - 3600, {TASK}, unavailable, client)
                recovered = {row["id"]: row for row in rows}
                self.assertEqual(recovered[TASK]["_completion_verified_at"], NOW + 75)
                self.assertNotEqual(recovered[TASK]["event_id"], initial[TASK]["event_id"])
                initial[TASK]["_completion_verified_at"] = NOW + 1000
                rows, _ = _collect(NOW + 76, NOW - 3600, {TASK}, initial, client)
                future_rejected = {row["id"]: row for row in rows}
                self.assertEqual(future_rejected[TASK]["_completion_verified_at"], NOW + 76)
                self.assertEqual(future_rejected[TASK]["event_id"], recovered[TASK]["event_id"])

    def test_unverified_resolved_metadata_cannot_alert_or_replace_verified_reply(self):
        client = self.idle_reply_client()
        first, _ = self.collect(client)
        with tempfile.TemporaryDirectory() as folder:
            with patch("board_store.time.time", return_value=NOW - 3600):
                store = BoardStore(Path(folder) / "board.sqlite3")
            store.apply([first[TASK]], NOW)
            before = store.get("claude:" + TASK)
            store.review(before["key"], before["event_id"])
            client.thread["thread_status"] = "resolved"
            client.messages.clear()
            unknown, _ = self.collect(client, (TASK,))
            self.assertEqual(unknown[TASK]["status"], "disconnected")
            self.assertTrue(unknown[TASK]["metadata_only"])
            store.apply([unknown[TASK]], NOW + 1)
            after = store.get(before["key"])
            self.assertEqual(after["event_id"], before["event_id"])
            self.assertEqual(after["reviewed_event"], before["event_id"])
            self.assertFalse(after["notification_eligible"])
            store.close()

    def test_resolved_without_reply_demotes_saved_live_status_and_preserves_acknowledgements(self):
        for status, preference in (("needs_input", None), ("needs_input", "reviewed"),
                                   ("needs_input", "snoozed"), ("working", None)):
            with self.subTest(status=status, preference=preference), tempfile.TemporaryDirectory() as folder:
                clock = [NOW - 3600]
                with patch("board_store.time.time", side_effect=lambda: clock[0]):
                    path = Path(folder) / "board.sqlite3"
                    store = BoardStore(path)
                    try:
                        client = FakeClient(thread=root(thread_status=status,
                            thread_any_session_working=status == "working",
                            thread_waits_on_live_prompt=status == "needs_input"))
                        before, health = self.collect(client)
                        self.assertTrue(health["available"])
                        clock[0] = NOW
                        store.apply([before[TASK]], clock[0])
                        original = store.get("claude:" + TASK)
                        self.assertEqual(original["status"], "cooking" if status == "working" else "needs_you")
                        if preference == "reviewed":
                            store.review(original["key"], original["event_id"])
                        elif preference == "snoozed":
                            store.snooze(original["key"], original["event_id"], now=clock[0])
                        acknowledged = store.get(original["key"])
                        client.thread.update(thread_status="resolved", thread_any_session_working=False,
                                             thread_waits_on_live_prompt=True)
                        self.assertEqual(client.messages, [], "Resolving does not invent an assistant reply")
                        for at, previous in ((NOW + 1, before), (NOW + 2, None)):
                            if previous is None:
                                store.close()
                                store = BoardStore(path)
                            clock[0] = at
                            resolved, health = self.collect(client, (TASK,), previous, now=at)
                            self.assertTrue(health["available"])
                            self.assertEqual(resolved[TASK]["status"], "disconnected")
                            self.assertFalse(resolved[TASK]["pending_review"])
                            self.assertNotIn("_completion_reply_id", resolved[TASK])
                            store.apply([resolved[TASK]], at)
                            current = store.get(original["key"])
                            self.assertEqual(current["status"], "disconnected")
                            self.assertEqual(current["event_id"], original["event_id"])
                            self.assertEqual(current["reviewed_event"], acknowledged["reviewed_event"])
                            self.assertEqual(current["reviewed_at"], acknowledged["reviewed_at"])
                            self.assertEqual(current["snoozed_until"], acknowledged["snoozed_until"])
                            self.assertFalse(current["notification_eligible"])
                            snapshot = store.snapshot()
                            self.assertEqual([item["id"] for section in ("sessions", "history", "background")
                                              for item in snapshot[section]], [TASK])
                            self.assertEqual(snapshot["counts"]["needs_you"], 0)
                            self.assertEqual(snapshot["counts"]["cooking"], 0)
                            self.assertEqual(snapshot["counts"]["ready"], 0)
                            self.assertEqual([item["id"] for item in snapshot["background"]], [TASK])
                            self.assertEqual(snapshot["sessions"], [])
                            self.assertEqual(snapshot["history"], [])
                            self.assertEqual(current["placement_override"], "auto")
                        # A later active worker wins even while the resolved
                        # label and old live-prompt flag have not changed yet.
                        clock[0] = NOW + 3
                        client.thread["thread_any_session_working"] = True
                        resumed, _ = self.collect(client, (TASK,), resolved, now=clock[0])
                        self.assertEqual(resumed[TASK]["status"], "cooking")
                        store.apply([resumed[TASK]], clock[0])
                        current = store.get(original["key"])
                        self.assertEqual(current["status"], "cooking")
                        self.assertFalse(current["notification_eligible"])
                        self.assertEqual(store.snapshot()["counts"]["cooking"], 1)
                        self.assertEqual([item["id"] for item in store.snapshot()["sessions"]], [TASK])
                        self.assertEqual(store.snapshot()["background"], [])
                        # Replaying the preceding resolution must not stop the
                        # new work, although its timestamp is still recent.
                        store.apply([resolved[TASK]], NOW + 4)
                        self.assertEqual(store.get(original["key"])["status"], "cooking")
                    finally:
                        store.close()

    def test_resolution_after_unavailable_moves_to_background_without_rewriting_event_or_repeated_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            clock = [NOW - 3600]
            with patch("board_store.time.time", side_effect=lambda: clock[0]):
                path = Path(folder) / "board.sqlite3"
                store = BoardStore(path)
                try:
                    client = FakeClient(thread=root(thread_status="needs_input",
                                                   thread_waits_on_live_prompt=True))
                    first, _ = self.collect(client)
                    clock[0] = NOW
                    store.apply([first[TASK]], NOW)
                    key = "claude:" + TASK
                    self.assertEqual(store.get(key)["status"], "needs_you")
                    store.close()
                    store = BoardStore(path)
                    clock[0] = NOW + 1
                    store.mark_unavailable("claude", "Waiting for project status after restart.",
                                           source_kind="project")
                    unavailable = store.get(key)
                    self.assertEqual(unavailable["status"], "disconnected")
                    self.assertEqual([item["id"] for item in store.snapshot()["sessions"]], [TASK])
                    self.assertEqual(store.snapshot()["background"], [])
                    client.thread.update(thread_status="resolved", thread_any_session_working=False,
                                         thread_waits_on_live_prompt=True)
                    clock[0] = NOW + 2
                    resolved, health = self.collect(client, (TASK,), now=clock[0])
                    self.assertTrue(health["available"])
                    self.assertNotIn("_completion_reply_id", resolved[TASK])
                    store.apply([resolved[TASK]], clock[0])
                    current = store.get(key)
                    self.assertEqual(current["status"], "disconnected")
                    self.assertEqual(current["detail"], resolved[TASK]["detail"])
                    self.assertIn("resolved", current["detail"])
                    self.assertEqual(current["event_id"], unavailable["event_id"])
                    self.assertFalse(current["notification_eligible"])
                    self.assertEqual(current["placement_override"], "auto")
                    snapshot = store.snapshot()
                    self.assertEqual(snapshot["sessions"], [])
                    self.assertEqual([item["id"] for item in snapshot["background"]], [TASK])
                    self.assertEqual(snapshot["history"], [])
                    self.assertEqual(snapshot["counts"]["ready"], 0)
                    initial_changes = store._db.total_changes
                    wal = Path(str(path) + "-wal")
                    initial_wal = wal.stat().st_size
                    for elapsed in range(3, 62):
                        clock[0] = NOW + elapsed
                        resolved, health = self.collect(client, (TASK,), resolved, now=clock[0])
                        self.assertTrue(health["available"])
                        store.apply([resolved[TASK]], clock[0])
                    self.assertEqual(store._db.total_changes, initial_changes)
                    self.assertEqual(wal.stat().st_size, initial_wal)
                    self.assertEqual(store.get(key)["event_id"], unavailable["event_id"])
                    self.assertEqual([item["id"] for item in store.snapshot()["background"]], [TASK])
                finally:
                    store.close()

    def test_exact_resolved_root_overrides_stale_active_timeline_and_demotes_saved_status(self):
        exact_path = f"/v1/code/channels/{CHANNEL}/threads/{THREAD}?limit=1"
        for status in ("needs_input",):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as folder:
                with patch("board_store.time.time", return_value=NOW - 3600):
                    store = BoardStore(Path(folder) / "board.sqlite3")
                try:
                    client = FakeClient(thread=root(thread_status=status,
                        thread_any_session_working=status == "working",
                        thread_waits_on_live_prompt=status == "needs_input"))
                    previous, _ = self.collect(client)
                    store.apply([previous[TASK]], NOW)
                    original = store.get("claude:" + TASK)
                    exact = dict(client.thread, thread_status="resolved", thread_any_session_working=False,
                                 thread_waits_on_live_prompt=True)
                    original_get = client.get

                    def get(path):
                        response = original_get(path)
                        return {"data": [exact], "next_cursor": ""} if path == exact_path else response

                    client.get = get
                    client.calls.clear()
                    current, health = self.collect(client, (TASK,), previous, now=NOW + 1)
                    self.assertTrue(health["available"])
                    self.assertEqual(client.calls.count(exact_path), 1, "The current root must be checked once")
                    self.assertEqual(current[TASK]["status"], "disconnected")
                    self.assertNotIn("_completion_reply_id", current[TASK])
                    self.assertFalse(current[TASK]["pending_review"])
                    store.apply([current[TASK]], NOW + 1)
                    saved = store.get(original["key"])
                    self.assertEqual(saved["status"], "disconnected")
                    self.assertEqual(saved["event_id"], original["event_id"])
                    self.assertFalse(saved["notification_eligible"])
                    snapshot = store.snapshot()
                    self.assertEqual(snapshot["sessions"], [])
                    self.assertEqual([item["id"] for item in snapshot["background"]], [TASK])
                    self.assertEqual(snapshot["counts"]["ready"], 0)
                finally:
                    store.close()

    def test_failed_exact_root_refresh_cannot_resolve_or_reroute_saved_active_status(self):
        exact_path = f"/v1/code/channels/{CHANNEL}/threads/{THREAD}?limit=1"
        cases = ((status, failure) for status in ("needs_input", "working")
                 for failure in ("unavailable", "wrong_channel", "wrong_thread"))
        for status, failure in cases:
            with self.subTest(status=status, failure=failure), tempfile.TemporaryDirectory() as folder:
                with patch("board_store.time.time", return_value=NOW - 3600):
                    store = BoardStore(Path(folder) / "board.sqlite3")
                try:
                    client = FakeClient(thread=root(thread_status=status,
                        thread_any_session_working=status == "working",
                        thread_waits_on_live_prompt=status == "needs_input"))
                    previous, _ = self.collect(client)
                    store.apply([previous[TASK]], NOW)
                    original = store.get("claude:" + TASK)
                    # The timeline is not the authoritative root receipt.
                    client.thread.update(thread_status="resolved", thread_any_session_working=False,
                                         thread_waits_on_live_prompt=True)
                    if failure == "unavailable":
                        client.fail.add(exact_path)
                    else:
                        wrong_identity = dict(client.thread)
                        if failure == "wrong_channel":
                            wrong_identity["channel_id"] = "chan_other123456"
                        else:
                            wrong_identity["thread_root_id"] = "cmsg_other123456"
                        original_get = client.get

                        def get(path):
                            response = original_get(path)
                            return {"data": [wrong_identity], "next_cursor": ""} if path == exact_path else response

                        client.get = get
                    client.calls.clear()
                    current, health = self.collect(client, (TASK,), previous, now=NOW + 1)
                    self.assertEqual(client.calls.count(exact_path), 1)
                    self.assertFalse(health["available"])
                    self.assertIn(TASK, current)
                    self.assertTrue(current[TASK]["metadata_only"])
                    store.apply([current[TASK]], NOW + 1)
                    saved = store.get(original["key"])
                    self.assertEqual(saved["status"], original["status"])
                    self.assertEqual(saved["event_id"], original["event_id"])
                    self.assertEqual(saved["reviewed_event"], original["reviewed_event"])
                    self.assertEqual(saved["notification_eligible"], original["notification_eligible"])
                    snapshot = store.snapshot()
                    self.assertEqual([item["id"] for item in snapshot["sessions"]], [TASK])
                    self.assertEqual(snapshot["background"], [])
                    self.assertEqual(snapshot["counts"]["ready"], 0)
                finally:
                    store.close()

    def test_unverified_resolution_preserves_existing_verified_ready_and_its_preferences(self):
        for preference in (None, "reviewed", "snoozed"):
            with self.subTest(preference=preference), tempfile.TemporaryDirectory() as folder:
                clock = [NOW - 3600]
                with patch("board_store.time.time", side_effect=lambda: clock[0]):
                    path = Path(folder) / "board.sqlite3"
                    store = BoardStore(path)
                    try:
                        client = self.idle_reply_client()
                        first, _ = self.collect(client)
                        clock[0] = NOW
                        store.apply([first[TASK]], NOW)
                        original = store.get("claude:" + TASK)
                        if preference == "reviewed":
                            store.review(original["key"], original["event_id"])
                        elif preference == "snoozed":
                            store.snooze(original["key"], original["event_id"], now=NOW)
                        acknowledged = store.get(original["key"])
                        client.thread.update(thread_status="resolved", thread_waits_on_live_prompt=True)
                        client.messages.clear()
                        for at in (NOW + 1, NOW + 2):
                            clock[0] = at
                            unknown, _ = self.collect(client, (TASK,), now=at)
                            self.assertEqual(unknown[TASK]["status"], "disconnected")
                            self.assertNotIn("_completion_reply_id", unknown[TASK])
                            store.apply([unknown[TASK]], at)
                            current = store.get(original["key"])
                            for field in ("status", "event_id", "preview", "preview_kind", "project_reply_id",
                                          "reviewed_event", "reviewed_at", "snoozed_until", "notification_eligible"):
                                self.assertEqual(current[field], acknowledged[field], field)
                            self.assertEqual(current["status"], "ready")
                            store.close()
                            store = BoardStore(path)
                    finally:
                        store.close()

    def test_legacy_resolved_review_baselines_once_including_build66_intermediate_binding(self):
        for intermediate in ("legacy", "build66", "working"):
            with self.subTest(intermediate=intermediate), tempfile.TemporaryDirectory() as folder:
                client = self.idle_reply_client(thread_status="resolved")
                first, _ = self.collect(client)
                legacy = self.legacy_ready(first[TASK], client, "resolved")
                path = Path(folder) / "board.sqlite3"
                with patch("board_store.time.time", return_value=NOW - 3600):
                    store = BoardStore(path)
                store.apply([legacy], NOW)
                before = store.get("claude:" + TASK)
                with patch("board_store.time.time", return_value=NOW):
                    store.review(before["key"], before["event_id"])
                if intermediate == "build66":
                    # Exact persisted66 shape: a canonical ID binding was
                    # written, while the old resolved review marker remained.
                    normalized = BoardStore.normalize(first[TASK], NOW + 1)
                    extra = json.loads(normalized["extra"])
                    extra["project_reply_event"] = normalized["event_id"]
                    with store.connect() as db:
                        db.execute("UPDATE sessions SET event_id=?,extra=? WHERE key=?",
                                   (normalized["event_id"], json.dumps(extra), before["key"]))
                elif intermediate == "working":
                    client.thread.update(thread_status="working", thread_any_session_working=True)
                    working, _ = self.collect(client, (TASK,))
                    store.apply([working[TASK]], NOW + 1)
                store.close()
                store = BoardStore(path)
                client.thread.update(thread_status="resolved", thread_any_session_working=False)
                settled, _ = self.collect(client, (TASK,))
                store.apply([settled[TASK]], NOW + 2)
                recovered = store.get(before["key"])
                self.assertEqual(recovered["event_id"], before["event_id"])
                self.assertEqual(recovered["reviewed_event"], before["event_id"])
                self.assertEqual(recovered["reviewed_at"], NOW)
                self.assertFalse(recovered["notification_eligible"])
                for record in (recovered, json.loads(store._db.execute("SELECT extra FROM sessions WHERE key=?", (before["key"],)).fetchone()[0])):
                    self.assertEqual(record["project_reply_event"], before["event_id"])
                    self.assertEqual(record["project_reply_identity_version"], 1)
                    self.assertEqual(record["project_reply_baseline"], "legacy_resolved_review")
                client.thread.update(thread_status="working", thread_any_session_working=True)
                working, _ = self.collect(client, (TASK,))
                store.apply([working[TASK]], NOW + 3)
                self.assertEqual(store.get(before["key"])["project_reply_identity_version"], 1)
                store.close()
                store = BoardStore(path)
                client.thread.update(thread_status="resolved", thread_any_session_working=False)
                settled, _ = self.collect(client, (TASK,))
                store.apply([settled[TASK]], NOW + 4)
                self.assertEqual(store.snapshot()["history"][0]["event_id"], before["event_id"])
                self.assertEqual(store.snapshot()["history"][0]["project_reply_identity_version"], 1)
                # Same time/count/text, but an actually different verified ID.
                # Repeated polls must not run the upgrade baseline again.
                client.messages[0]["id"] = "cmsg_different_after_baseline"
                for elapsed in (5, 6, 7):
                    newer, _ = self.collect(client, (TASK,))
                    newer[TASK]["project_reply_identity_version"] = 0
                    newer[TASK]["project_reply_baseline"] = "legacy_resolved_review"
                    store.apply([newer[TASK]], NOW + elapsed)
                    current = store.get(before["key"])
                    self.assertNotEqual(current["event_id"], before["event_id"])
                    self.assertTrue(current["notification_eligible"])
                    self.assertEqual(current["project_reply_identity_version"], 1)
                    self.assertNotIn("project_reply_baseline", current)
                    store.close()
                    store = BoardStore(path)
                store.close()

    def test_legacy_resolved_baseline_rejects_post_ack_reply_restore_and_wrong_revision(self):
        for change in ("post_ack_reply", "restored", "revision", "snoozed_only"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                client = self.idle_reply_client(thread_status="resolved")
                first, _ = self.collect(client)
                legacy = self.legacy_ready(first[TASK], client, "resolved")
                with patch("board_store.time.time", return_value=NOW - 3600):
                    store = BoardStore(Path(folder) / "board.sqlite3")
                store.apply([legacy], NOW)
                before = store.get("claude:" + TASK)
                if change == "snoozed_only":
                    store.snooze(before["key"], before["event_id"], now=NOW)
                else:
                    with patch("board_store.time.time", return_value=NOW - 20 if change == "post_ack_reply" else NOW):
                        store.review(before["key"], before["event_id"])
                if change == "restored":
                    store.restore(before["key"], before["event_id"])
                elif change == "revision":
                    client.thread["reply_count"] = "6"
                current, _ = self.collect(client, (TASK,))
                store.apply([current[TASK]], NOW + 1)
                after = store.get(before["key"])
                self.assertNotEqual(after["event_id"], before["event_id"])
                self.assertNotIn("project_reply_baseline", after)
                self.assertTrue(after["notification_eligible"])
                if change == "snoozed_only":
                    self.assertIsNone(after["reviewed_event"])
                store.close()

    def test_alias_migration_rejects_wrong_scope_revision_or_message_and_respects_restore(self):
        for change in ("unverified", "thread", "channel", "timestamp", "message", "aliases", "restored"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                client = self.idle_reply_client()
                first, _ = self.collect(client)
                legacy = self.legacy_ready(first[TASK], client)
                with patch("board_store.time.time", return_value=NOW - 3600):
                    store = BoardStore(Path(folder) / "board.sqlite3")
                store.apply([legacy], NOW)
                before = store.get("claude:" + TASK)
                store.review(before["key"], before["event_id"])
                if change == "restored":
                    store.restore(before["key"], before["event_id"])
                # Reproduce an old aggregate-only event replacing that ID.
                store.apply([self.legacy_ready(first[TASK], client, "resolved")], NOW + 1)
                current = dict(first[TASK])
                if change == "unverified":
                    current["project_reply_verified"] = False
                elif change == "thread":
                    current["project_thread_id"] = "cmsg_otherthread123"
                elif change == "channel":
                    current["project_channel_id"] = "chan_other123456"
                elif change == "timestamp":
                    current["_project_reply_revision"] = [THREAD, NOW + 1, "5"]
                elif change == "message":
                    current["project_reply_id"] = current["_completion_reply_id"] = "cmsg_different123"
                elif change == "aliases":
                    current["_project_id_event_aliases"] = current["_project_event_aliases"][2:4]
                store.apply([current], NOW + 2)
                after = store.get(before["key"])
                self.assertNotEqual(after["event_id"], before["event_id"])
                self.assertEqual(after["reviewed_event"], None if change == "restored" else before["event_id"])
                store.close()

    def test_new_user_input_never_reuses_an_older_idle_completion(self):
        client = self.idle_reply_client()
        rows, _ = self.collect(client)
        client.thread.update(last_reply_at=NOW, reply_count="6")
        client.messages.append({"id": "cmsg_user123456", "created_at": NOW, "body": "",
                                "author_account_id": "account-fixture", "channel_id": CHANNEL, "thread_root_id": THREAD})
        fresh, _ = self.collect(client, (TASK,), rows)
        self.assertEqual(fresh[TASK]["status"], "disconnected")
        self.assertNotIn("_completion_reply_id", fresh[TASK])

    def test_idle_completion_never_overrides_work_or_pending_input(self):
        for fields, expected in (({"thread_any_session_working": True}, "cooking"),
                                 ({"thread_status": "needs_input"}, "needs_you"),
                                 ({"thread_waits_on_live_prompt": True}, "needs_you"),
                                 ({"open_decisions": [{"id": "decision"}]}, "disconnected"),
                                 ({"bound_sessions": [{"status_bucket": "blocked"}]}, "disconnected")):
            client = self.idle_reply_client()
            client.thread.update(fields)
            rows, _ = self.collect(client, (TASK,))
            self.assertEqual(rows[TASK]["status"], expected)

    def test_idle_completion_requires_complete_matching_unchanged_thread(self):
        for failure in ("wrong_thread", "last_reply_changed", "incomplete", "malformed_cursor", "no_reply"):
            client = self.idle_reply_client()
            original_get = client.get
            count = 0

            def get(path):
                nonlocal count
                page = original_get(path)
                if "/threads/" in path:
                    count += 1
                    if failure == "wrong_thread":
                        return {"data": [client.thread, {**client.messages[0], "thread_root_id": "cmsg_other123456"}]}
                    if failure == "last_reply_changed" and "limit=1" == path.split("?")[-1]:
                        return {"data": [{**client.thread, "last_reply_at": NOW}]}
                    if failure == "incomplete":
                        return {**page, "next_cursor": "page-" + str(count)}
                    if failure == "malformed_cursor":
                        return {**page, "next_cursor": []}
                    if failure == "no_reply":
                        return {"data": [client.thread]}
                return page

            client.get = get
            with self.subTest(failure=failure):
                self.assertEqual(_idle_thread_completion(client, CHANNEL, client.thread), {})

    def newest_page_client(self, before=900, after=0):
        client = self.idle_reply_client()
        client.thread["reply_count"] = "1"
        actual_reply = client.messages[0]
        records = [reply(id=f"cmsg_notice_before_{i:04}", created_at=NOW - 2000 + i,
                         channel_id=CHANNEL, thread_root_id=THREAD, server_notice=True)
                   for i in range(before)]
        records.append(actual_reply)
        records.extend(reply(id=f"cmsg_notice_after_{i:04}", created_at=NOW - 9 + i / 100,
                             channel_id=CHANNEL, thread_root_id=THREAD, server_notice=True)
                       for i in range(after))
        original_get = client.get

        def get(path):
            if "/threads/" not in path:
                return original_get(path)
            client.calls.append(path)
            query = parse_qs(urlsplit(path).query)
            if query == {"limit": ["1"]}:
                return {"data": [client.thread]}
            if query.get("newest_first") != ["true"]:
                raise AssertionError("A completion check must request the provider's recent page.")
            offset = int(query.get("cursor", ["older-0"])[0].removeprefix("older-"))
            end = len(records) - offset
            start = max(0, end - 100)
            return {"data": [client.thread, *records[start:end]],
                    "next_cursor": f"older-{offset + 100}" if start else None}

        client.get = get
        return client, records

    def test_hundreds_of_old_server_notices_cannot_hide_the_current_reply(self):
        client, _ = self.newest_page_client()
        rows, health = self.collect(client, (TASK,))
        self.assertTrue(health["available"])
        self.assertEqual(rows[TASK]["status"], "ready")
        self.assertEqual(rows[TASK]["_completion_reply_id"], client.messages[0]["id"])
        self.assertEqual(rows[IDENT]["background_reason"], "project_overview")
        self.assertEqual(len([path for path in client.calls if "/threads/" in path]), 2)

    def test_recent_server_notices_are_skipped_within_the_same_bounded_page_budget(self):
        client, _ = self.newest_page_client(after=250)
        result = _idle_thread_completion(client, CHANNEL, client.thread)
        self.assertEqual(result["_completion_reply_id"], client.messages[0]["id"])
        self.assertEqual(len(client.calls), 4)  # Three recent pages and a final root confirmation.

    def test_equal_timestamp_author_on_previous_page_keeps_completion_unconfirmed(self):
        client, records = self.newest_page_client(before=1, after=99)
        records.insert(1, {"id": "cmsg_equal_user123", "created_at": NOW - 10,
                           "channel_id": CHANNEL, "thread_root_id": THREAD,
                           "author_account_id": "fixture-account", "body": ""})
        self.assertEqual(_idle_thread_completion(client, CHANNEL, client.thread), {})
        self.assertEqual(len(client.calls), 2)

    def test_mid_pagination_work_prompt_or_revision_change_prevents_old_completion(self):
        for changes in ({"thread_status": "working", "thread_any_session_working": True},
                        {"open_decisions": [{"id": "fixture-prompt"}]},
                        {"last_reply_at": NOW, "reply_count": "2"}):
            with self.subTest(changes=changes):
                client, _ = self.newest_page_client(before=1, after=99)
                original_get = client.get

                def changed_middle_page(path):
                    page = original_get(path)
                    if "cursor=" in path:
                        page["data"] = [{**page["data"][0], **changes}, *page["data"][1:]]
                    return page

                client.get = changed_middle_page
                self.assertEqual(_idle_thread_completion(client, CHANNEL, client.thread), {})
                self.assertEqual(len(client.calls), 2)

    def test_recent_page_cap_and_invalid_order_never_manufacture_completion(self):
        client, _ = self.newest_page_client(after=900)
        self.assertEqual(_idle_thread_completion(client, CHANNEL, client.thread), {})
        self.assertEqual(len(client.calls), 8)
        client, _ = self.newest_page_client(before=10)
        original_get = client.get

        def reversed_page(path):
            page = original_get(path)
            if "newest_first" in path:
                page["data"] = [page["data"][0], *reversed(page["data"][1:])]
            return page

        client.get = reversed_page
        self.assertEqual(_idle_thread_completion(client, CHANNEL, client.thread), {})

    def test_current_task_replaces_overview_in_main_queue_without_changing_status(self):
        client = FakeClient(status="working", thread=root(thread_any_session_working=True))
        rows, _ = self.collect(client)
        self.assertEqual(rows[IDENT]["status"], "cooking")
        self.assertEqual(rows[IDENT]["background_reason"], "project_overview")
        self.assertEqual(rows[IDENT]["project_channel_id"], CHANNEL)
        self.assertEqual(rows[IDENT]["project_role"], "overview")
        self.assertEqual(rows[TASK]["project_role"], "thread")
        self.assertEqual(rows[TASK]["project_thread_id"], THREAD)
        self.assertNotIn("background_reason", rows[TASK])

    def test_different_overview_status_does_not_duplicate_current_task(self):
        client = FakeClient(status="blocked", thread=root(thread_any_session_working=True))
        rows, _ = self.collect(client)
        self.assertEqual(rows[IDENT]["status"], "needs_you")
        self.assertEqual(rows[IDENT]["background_reason"], "project_overview")
        self.assertEqual(rows[TASK]["status"], "cooking")

    def test_tracked_ready_task_with_no_native_unread_still_takes_precedence(self):
        client = self.idle_reply_client(thread_status="resolved")
        rows, _ = self.collect(client, (TASK,))
        self.assertTrue(rows[TASK]["discovery_eligible"])
        self.assertEqual(rows[IDENT]["background_reason"], "project_overview")

    def test_only_old_background_or_idle_tasks_leave_coordinator_on_board(self):
        for task in (None, root(last_reply_at=NOW - 100000),
                     root(thread_status="idle", has_unread=False)):
            with self.subTest(task=task):
                rows, _ = self.collect(FakeClient(thread=task), (TASK,))
                self.assertNotIn("background_reason", rows[IDENT])

    def test_coordinator_live_permission_is_independent_of_active_task(self):
        client = FakeClient(thread=root(thread_any_session_working=True))
        client.session["requires_action_details_list"] = [{"type": "tool_permission", "session_id": SESSION}]
        rows, _ = self.collect(client)
        self.assertNotIn("background_reason", rows[IDENT])
        self.assertEqual(rows[IDENT]["status"], "needs_you")
        self.assertEqual(rows[TASK]["status"], "cooking")

    def test_child_or_unknown_permission_scope_does_not_duplicate_thread_attention(self):
        for detail, bound in (({"request_id": "request-1"}, []),
                              ({"session_id": "cse_child123456"}, [{"id": "cse_child123456"}]),
                              ({"session_id": SESSION, "thread_id": THREAD}, []),
                              ({"session_id": SESSION}, [{"id": SESSION}])):
            with self.subTest(detail=detail, bound=bound):
                client = FakeClient(thread=root(bound_sessions=bound))
                client.session["requires_action_details_list"] = [detail]
                rows, _ = self.collect(client)
                self.assertEqual(rows[IDENT]["background_reason"], "project_overview")
                self.assertEqual(rows[TASK]["status"], "needs_you")

    def test_live_permission_identity_changes_revision_without_resetting_normal_events(self):
        client = FakeClient(thread=root(thread_any_session_working=True))
        initial, _ = self.collect(client)
        client.session["requires_action_details_list"] = []
        empty, _ = self.collect(client)
        self.assertEqual(initial[IDENT]["event_id"], empty[IDENT]["event_id"])
        with tempfile.TemporaryDirectory() as folder:
            store = BoardStore(Path(folder) / "board.sqlite3")
            store.apply(initial.values(), NOW)
            overview = store.get("claude:" + IDENT)
            store.review(overview["key"], overview["event_id"])
            # The native status and last_event_at need not change when an
            # actual new permission request replaces an already reviewed wait.
            client.session["requires_action_details_list"] = [{"request_id": "permission-1", "session_id": SESSION,
                                                               "label": "Allow check"}]
            prompt, _ = self.collect(client)
            store.apply(prompt.values(), NOW + 1)
            fresh = store.get(overview["key"])
            self.assertNotEqual(initial[IDENT]["event_id"], prompt[IDENT]["event_id"])
            self.assertTrue(fresh["notification_eligible"])
            self.assertFalse(fresh.get("background_reason"))
            client.session["requires_action_details_list"][0]["label"] = "Updated wording"
            unchanged, _ = self.collect(client)
            self.assertEqual(prompt[IDENT]["event_id"], unchanged[IDENT]["event_id"])
            client.session["requires_action_details_list"][0]["request_id"] = "permission-2"
            newer, _ = self.collect(client)
            self.assertNotEqual(prompt[IDENT]["event_id"], newer[IDENT]["event_id"])

    def test_partial_reads_preserve_known_background_route_after_restart_until_healthy_recovery(self):
        client = FakeClient(thread=root(thread_any_session_working=True))
        rows, _ = self.collect(client)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "board.sqlite3"
            store = BoardStore(path)
            store.apply(rows.values(), NOW)
            client.fail.update({"/v1/code/channels/" + CHANNEL + "/timeline?limit=100",
                                "/v1/code/channels/" + CHANNEL + "/threads/" + THREAD + "?limit=1"})
            # A source cache may be empty after a service restart. The explicit
            # uncertainty signal preserves the board's stored routing anyway.
            partial, health = self.collect(client, (IDENT, TASK))
            self.assertFalse(health["available"])
            self.assertTrue(partial[IDENT]["background_routing_uncertain"])
            restarted = BoardStore(path)
            restarted.apply(partial.values(), NOW + 20)
            overview = restarted.get("claude:" + IDENT)
            self.assertEqual(overview["background_reason"], "project_overview")
            self.assertFalse(overview["notification_eligible"])
            self.assertEqual(restarted.snapshot()["counts"]["needs_you"], 0)
            client.fail.clear()
            client.thread = root(thread_status="idle", has_unread=False)
            recovered, health = self.collect(client, (IDENT, TASK))
            self.assertTrue(health["available"])
            self.assertNotIn("background_routing_uncertain", recovered[IDENT])
            restarted.apply(recovered.values(), NOW + 40)
            self.assertFalse(restarted.get("claude:" + IDENT).get("background_reason"))
            self.assertEqual(restarted.snapshot()["counts"]["needs_you"], 1)

    def test_proven_own_permission_or_newer_known_reply_remains_visible_during_partial_reads(self):
        client = FakeClient(thread=root(thread_any_session_working=True))
        rows, _ = self.collect(client)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "board.sqlite3"
            store = BoardStore(path)
            store.apply(rows.values(), NOW)
            client.fail.update({"/v1/code/channels/" + CHANNEL + "/timeline?limit=100",
                                "/v1/code/channels/" + CHANNEL + "/threads/" + THREAD + "?limit=1"})
            client.session["requires_action_details_list"] = [{"request_id": "own-permission", "session_id": SESSION}]
            partial, health = self.collect(client, (IDENT, TASK), rows)
            self.assertFalse(health["available"])
            self.assertNotIn("background_routing_uncertain", partial[IDENT])
            store.apply(partial.values(), NOW + 20)
            self.assertFalse(store.get("claude:" + IDENT).get("background_reason"))
            self.assertEqual(store.snapshot()["counts"]["needs_you"], 1)
            # A healthy timeline can also establish an actual independent reply
            # relative to the last known task activity while its root read fails.
            client.session["requires_action_details_list"] = []
            client.fail.remove("/v1/code/channels/" + CHANNEL + "/timeline?limit=100")
            client.thread = None
            client.messages = [reply(created_at=NOW, thread_root_id="cmsg_reply123456")]
            partial, health = self.collect(client, (IDENT, TASK), rows)
            self.assertTrue(health["available"])
            self.assertTrue(health["coverage_limited"])
            self.assertNotIn("background_routing_uncertain", partial[IDENT])

    def test_newer_top_level_coordinator_reply_is_independent(self):
        client = FakeClient(thread=root(), messages=[reply(created_at=NOW, thread_root_id="cmsg_reply123456")])
        rows, _ = self.collect(client)
        self.assertNotIn("background_reason", rows[IDENT])
        # A heartbeat after a stale reply is not a separate request for input.
        client.messages[0]["created_at"] = NOW - 20
        client.session["last_event_at"] = NOW + 10
        rows, _ = self.collect(client)
        self.assertEqual(rows[IDENT]["background_reason"], "project_overview")
        # A reply attached to this task is not an independent top-level reply.
        client.messages[0].update(created_at=NOW, thread_root_id=THREAD)
        rows, _ = self.collect(client)
        self.assertEqual(rows[IDENT]["background_reason"], "project_overview")

    def test_newer_top_level_user_input_can_start_independent_coordinator_work(self):
        message = {"id": "cmsg_input123456", "author_account_id": "user_12345678",
                   "created_at": NOW, "body": "Check the project settings", "has_thread": False}
        client = FakeClient(status="working", thread=root(thread_any_session_working=True), messages=[message])
        rows, _ = self.collect(client)
        self.assertNotIn("background_reason", rows[IDENT])
        self.assertEqual(rows[IDENT]["status"], "cooking")
        message["thread_root_id"] = THREAD
        rows, _ = self.collect(client)
        self.assertEqual(rows[IDENT]["background_reason"], "project_overview")

    def test_multiple_task_roots_are_kept_individually_with_one_background_overview(self):
        client = FakeClient(thread=root(thread_any_session_working=True))
        second = root(id="cmsg_second123456", thread_root_id="cmsg_second123456", thread_any_session_working=True)
        client.messages = [second]
        rows, _ = self.collect(client)
        self.assertEqual(rows[IDENT]["background_reason"], "project_overview")
        self.assertEqual({r["project_thread_id"] for r in rows.values() if r.get("project_role") == "thread"},
                         {THREAD, second["id"]})
        self.assertTrue(all("background_reason" not in r for r in rows.values() if r.get("project_role") == "thread"))

    def test_timeline_timeout_does_not_disconnect_other_project(self):
        client = FakeClient(thread=root(thread_any_session_working=True))
        client.account_scope = "b"*64
        broken = dict(client.channel, id="chan_other123456", channel_session_id="cse_other123456")
        original_get = client.get
        def get(path):
            if path == "/v1/code/channels?scope=all":
                return {"data": [client.channel, broken]}
            if path.startswith("/v1/code/channels/chan_other123456/") or path.endswith("cse_other123456"):
                raise ProjectUnavailable("Timed out.")
            return original_get(path)
        client.get = get
        rows, health = self.collect(client)
        self.assertTrue(health["available"] and health["coverage_limited"])
        self.assertEqual(health["_failed_channels"], [broken["id"]])
        self.assertEqual(rows[TASK]["status"], "cooking")
        self.assertEqual(rows[TASK]["project_scope"], "b"*64)

    def test_overlap_is_scoped_to_native_channel_id_not_title(self):
        client = FakeClient(thread=root(thread_any_session_working=True))
        other_channel = dict(client.channel, id="chan_other123456", channel_session_id="cse_other123456")
        original_get = client.get
        def get(path):
            if path == "/v1/code/channels?scope=all":
                return {"data": [client.channel, other_channel]}
            if path == "/v1/code/sessions/cse_other123456":
                return {"response_shape": dict(client.session, id="cse_other123456")}
            if path.startswith("/v1/code/channels/chan_other123456/"):
                return {"data": []}
            return original_get(path)
        client.get = get
        rows, _ = self.collect(client)
        self.assertEqual(rows[IDENT]["background_reason"], "project_overview")
        self.assertNotIn("background_reason", rows["project:chan_other123456"])

    def test_replying_to_overview_replaces_stale_attention_with_current_task(self):
        client = FakeClient(status="blocked", messages=[reply(created_at=NOW - 100)])
        rows, _ = self.collect(client)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "board.sqlite3"
            store = BoardStore(path)
            store.apply(rows.values(), NOW)
            before = store.snapshot()
            self.assertEqual(before["counts"]["needs_you"], 1)
            self.assertTrue(before["sessions"][0]["notification_eligible"])
            # Reading/opening a row alone never acknowledges or changes it.
            store.get("claude:" + IDENT)
            self.assertEqual(store.snapshot()["counts"]["needs_you"], 1)
            # A native response starts the real task. The overview may retain
            # blocked and receive a newer aggregate timestamp during that turn.
            client.thread = root(thread_any_session_working=True, thread_status="working")
            client.session["last_event_at"] = NOW + 10
            rows, _ = self.collect(client, (IDENT,))
            store.apply(rows.values(), NOW + 10)
            after = BoardStore(path).snapshot()
            self.assertEqual([r["id"] for r in after["sessions"]], [TASK])
            self.assertEqual(after["counts"]["cooking"], 1)
            self.assertEqual(after["counts"]["needs_you"], 0)
            self.assertFalse(any(r["notification_eligible"] for r in after["sessions"]))
            self.assertEqual(after["background"][0]["id"], IDENT)
            self.assertEqual(after["background"][0]["status"], "needs_you")
            self.assertFalse(after["background"][0]["notification_eligible"])

    def test_overlap_counts_alerts_reviews_snooze_and_manual_placement_survive_restart(self):
        client = self.idle_reply_client(thread_status="resolved", has_unread=True)
        rows, _ = self.collect(client)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "board.sqlite3"
            store = BoardStore(path)
            store.apply(rows.values(), NOW)
            snapshot = store.snapshot()
            self.assertEqual([r["id"] for r in snapshot["sessions"]], [TASK])
            self.assertEqual(snapshot["counts"]["ready"], 1)
            self.assertEqual(sum(snapshot["counts"].values()), 1)
            self.assertEqual([r["id"] for r in snapshot["background"]], [IDENT])
            self.assertFalse(store.get("claude:" + IDENT)["notification_eligible"])
            task = store.get("claude:" + TASK)
            store.snooze(task["key"], task["event_id"])
            store.review(task["key"], task["event_id"])
            client.thread["has_unread"] = False
            rows, _ = self.collect(client, (TASK,))
            store.apply(rows.values(), NOW + 1)
            restarted = BoardStore(path)
            snapshot = restarted.snapshot()
            self.assertFalse(snapshot["sessions"], "Reviewing a task must not reveal its stale project overview")
            self.assertEqual([r["id"] for r in snapshot["history"]], [TASK])
            self.assertEqual(sum(snapshot["counts"].values()), 0)
            self.assertGreater(restarted.get(task["key"])["snoozed_until"], 0)
            restarted.move("claude:" + IDENT, "board")
            manual = restarted.snapshot()["sessions"][0]
            self.assertEqual(manual["id"], IDENT)
            self.assertEqual(manual["source_background_reason"], "project_overview")
            self.assertTrue(manual["notification_eligible"])
            restarted.move("claude:" + IDENT, "auto")
            self.assertFalse(restarted.snapshot()["sessions"])
            restarted.restore(task["key"], task["event_id"])
            self.assertEqual([r["id"] for r in restarted.snapshot()["sessions"]], [TASK])
            self.assertFalse(restarted.get(task["key"])["notification_eligible"], "Snooze remains attached to the task revision")

    def test_exact_task_caption_link_and_identity(self):
        rows, _ = self.collect(FakeClient(thread=root()))
        task = rows[TASK]
        self.assertEqual(task["title"], "Test project · Choose the final layout")
        self.assertEqual(task["open_url"], "claude://code/project/" + CHANNEL + "?thread=" + THREAD)
        self.assertEqual(task["key"], "claude:" + TASK)
        self.assertEqual(task["source_kind"], "project")

    def test_native_task_title_matches_desktop_without_using_its_status(self):
        rows, _ = self.collect(FakeClient(thread=root(thread_status="idle", bound_sessions=[{
            "title": "Check keyboard navigation", "status_bucket": "completed"}])), [TASK])
        self.assertEqual(rows[TASK]["title"], "Test project · Check keyboard navigation")
        self.assertEqual(rows[TASK]["status"], "disconnected")

    def test_idle_unread_thread_does_not_imply_completion(self):
        client = FakeClient(thread=root(thread_status="idle", has_unread=True))
        rows, _ = self.collect(client)
        self.assertNotIn(TASK, rows)
        rows, _ = self.collect(client, [TASK])
        self.assertEqual(rows[TASK]["status"], "disconnected")
        self.assertFalse(rows[TASK]["discovery_eligible"])

    def test_thread_working_is_explicit_even_if_coordinator_completed(self):
        rows, _ = self.collect(FakeClient(status="completed", thread=root(thread_status="idle", thread_any_session_working=True)))
        self.assertEqual(rows[IDENT]["status"], "ready")
        self.assertEqual(rows[TASK]["status"], "cooking")

    def test_explicit_working_thread_does_not_depend_on_optional_aggregate_flag(self):
        for aggregate in (False, None):
            with self.subTest(aggregate=aggregate):
                rows, _ = self.collect(FakeClient(thread=root(thread_status="working",
                    thread_any_session_working=aggregate, last_reply_at=NOW - 100000)))
                self.assertEqual(rows[TASK]["status"], "cooking")
                self.assertNotIn("background_reason", rows[TASK])

    def test_resume_supersedes_old_attention_in_the_same_thread(self):
        for fields in ({"thread_status": "working", "thread_any_session_working": False},
                       {"thread_status": "needs_input", "thread_any_session_working": True}):
            with self.subTest(fields=fields), tempfile.TemporaryDirectory() as folder:
                client = FakeClient(thread=root())
                before, _ = self.collect(client)
                with patch("board_store.time.time", return_value=NOW - 3600):
                    store = BoardStore(Path(folder) / "board.sqlite3")
                store.apply(before.values(), NOW)
                self.assertEqual(store.snapshot()["counts"]["needs_you"], 1)
                client.thread.update(fields)
                resumed, _ = self.collect(client, (TASK,), before)
                store.apply(resumed.values(), NOW + 1)
                current = store.snapshot()
                self.assertEqual([row["id"] for row in current["sessions"]], [TASK])
                self.assertEqual(current["counts"]["needs_you"], 0)
                self.assertEqual(current["counts"]["cooking"], 1)

    def test_live_thread_prompt_is_not_hidden_by_another_working_session(self):
        rows, _ = self.collect(FakeClient(thread=root(thread_status="working",
            thread_any_session_working=True, thread_waits_on_live_prompt=True,
            bound_sessions=[{"id": "cse_working123", "status_bucket": "working"},
                            {"id": "cse_blocked123", "status_bucket": "blocked"}])))
        self.assertEqual(rows[TASK]["status"], "needs_you")

    def test_bound_worker_state_alone_cannot_overwrite_authoritative_thread_state(self):
        for thread_status, expected in (("needs_input", "needs_you"), ("idle", "disconnected"),
                                        ("resolved", "disconnected"), ("unknown", "disconnected")):
            with self.subTest(thread_status=thread_status):
                rows, _ = self.collect(FakeClient(thread=root(thread_status=thread_status,
                    bound_sessions=[{"id": "cse_worker123", "status_bucket": "working"}])), (TASK,))
                self.assertEqual(rows[TASK]["status"], expected)

    def test_status_observation_time_is_separate_from_message_time_and_not_renewed_by_cache(self):
        client = FakeClient(thread=root(thread_status="working", last_reply_at=NOW - 100))
        source = ClaudeProjectSource(revision_reader=lambda: "fixture")
        with patch("claude_project_source._fetch", side_effect=lambda at, cutoff, tracked, previous:
                   _collect(at, cutoff, tracked, previous, client)) as fetch:
            first, _ = source.scan(NOW, NOW - 3600)
            cached, _ = source.scan(NOW + 1, NOW - 3600)
            refreshed, _ = source.scan(NOW + 14.99, NOW - 3600)
        task = next(row for row in first if row["id"] == TASK)
        self.assertEqual(task["updated_at"], NOW - 100)
        self.assertEqual(task["project_status_observed_at"], NOW)
        self.assertEqual(next(row for row in cached if row["id"] == TASK)["project_status_observed_at"], NOW)
        self.assertEqual(next(row for row in refreshed if row["id"] == TASK)["project_status_observed_at"], NOW + 14.99)
        self.assertEqual(fetch.call_count, 2)

    def test_old_resolved_unread_thread_is_pending_review(self):
        client = self.idle_reply_client(thread_status="resolved", last_reply_at=NOW - 100000, has_unread=True)
        client.messages[0]["created_at"] = NOW - 100000
        rows, _ = self.collect(client)
        self.assertEqual(rows[TASK]["status"], "ready")
        self.assertTrue(rows[TASK]["pending_review"])
        self.assertTrue(rows[TASK]["discovery_eligible"])
        self.assertEqual(rows[TASK]["background_reason"], "older_project_thread")
        self.assertEqual(rows[TASK]["updated_at"], NOW - 100000)

    def test_old_needs_input_thread_is_background_without_live_prompt(self):
        rows, _ = self.collect(FakeClient(thread=root(last_reply_at=NOW - 100000)))
        self.assertEqual(rows[TASK]["status"], "needs_you")
        self.assertEqual(rows[TASK]["background_reason"], "older_project_thread")
        self.assertTrue(rows[TASK]["discovery_eligible"])

    def test_old_read_idle_thread_remains_accessible_in_background(self):
        rows, _ = self.collect(FakeClient(thread=root(thread_status="idle", has_unread=False,
                                                       last_reply_at=NOW - 100000)))
        self.assertEqual(rows[TASK]["status"], "disconnected")
        self.assertEqual(rows[TASK]["background_reason"], "older_project_thread")
        self.assertTrue(rows[TASK]["discovery_eligible"])
        self.assertFalse(rows[TASK]["pending_review"])

    def test_old_working_or_live_prompt_threads_remain_on_board(self):
        for fields in ({"thread_any_session_working": True}, {"thread_waits_on_live_prompt": True}):
            with self.subTest(fields=fields):
                rows, _ = self.collect(FakeClient(thread=root(last_reply_at=NOW - 100000, **fields)))
                self.assertNotIn("background_reason", rows[TASK])
                self.assertTrue(rows[TASK]["discovery_eligible"])

    def test_older_thread_classification_survives_tracking_and_new_source(self):
        client = FakeClient(thread=root(last_reply_at=NOW - 100000))
        for tracked in ((), (TASK,)):
            rows, _ = self.collect(client, tracked)
            self.assertEqual(rows[TASK]["background_reason"], "older_project_thread")

    def test_real_activity_after_activation_clears_background(self):
        client = FakeClient(thread=root(last_reply_at=NOW - 100000))
        older, _ = self.collect(client)
        client.thread["last_reply_at"] = NOW - 5
        newer, _ = self.collect(client, (TASK,), older)
        self.assertNotIn("background_reason", newer[TASK])
        self.assertTrue(newer[TASK]["discovery_eligible"])

    def test_cutoff_is_board_activation_not_fixed_recent_age(self):
        client = FakeClient(thread=root(last_reply_at=NOW - 10000))
        rows, _ = _collect(NOW, NOW - 20000, set(), {}, client)
        task = next(row for row in rows if row["id"] == TASK)
        self.assertNotIn("background_reason", task)
        rows, _ = _collect(NOW, NOW - 5000, set(), {}, client)
        task = next(row for row in rows if row["id"] == TASK)
        self.assertEqual(task["background_reason"], "older_project_thread")

    def test_old_read_ready_coordinator_is_not_new_discovery(self):
        rows, _ = self.collect(FakeClient(status="review_ready", unread=False))
        self.assertEqual(rows[IDENT]["status"], "ready")
        self.assertFalse(rows[IDENT]["pending_review"])
        self.assertFalse(rows[IDENT]["discovery_eligible"])

    def test_heartbeat_and_poll_time_do_not_change_lifecycle(self):
        client = FakeClient(thread=root())
        first, _ = self.collect(client)
        client.session["updated_at"] = NOW + 500
        second, _ = _collect(NOW + 500, NOW, set(), {}, client)
        second = {row["id"]: row for row in second}
        for ident in (IDENT, TASK):
            self.assertEqual(first[ident]["updated_at"], second[ident]["updated_at"])
            self.assertEqual(first[ident]["event_id"], second[ident]["event_id"])

    def test_original_reply_preview_and_question_are_literal(self):
        message = reply(body="Please choose A or B.\nBoth versions are ready.")
        rows, _ = self.collect(FakeClient(thread=root(), messages=[message]))
        self.assertEqual(rows[TASK]["preview"], message["body"])
        self.assertEqual(rows[TASK]["preview_kind"], "reply")
        self.assertEqual(rows[TASK]["preview_at"], NOW - 10)

    def test_generated_summary_and_tool_or_notice_are_not_previews(self):
        client = FakeClient(thread=root(thread_preview="Native task caption"), messages=[reply(server_notice=True)])
        client.session["post_turn_summary"] = {"description": "A generated summary"}
        rows, _ = self.collect(client)
        self.assertNotIn("preview", rows[TASK])
        self.assertNotIn("preview", rows[IDENT])

    def test_user_after_assistant_prevents_old_reply_preview(self):
        messages = [reply(), {"id": "cmsg_user123456", "author_account_id": "account", "created_at": NOW, "body": "One more change"}]
        rows, _ = self.collect(FakeClient(thread=root(), messages=messages))
        self.assertNotIn("preview", rows[TASK])

    def test_server_notice_after_final_reply_does_not_replace_handoff(self):
        messages = [reply(), reply(id="cmsg_notice123456", created_at=NOW, server_notice=True, body="System notice")]
        rows, _ = self.collect(FakeClient(thread=root(), messages=messages))
        self.assertEqual(rows[TASK]["preview"], "Which layout should I use?")

    def test_unchanged_event_reuses_bounded_preview_without_thread_read(self):
        client = FakeClient(thread=root(), messages=[reply()])
        first, _ = self.collect(client)
        client.calls.clear()
        second, _ = self.collect(client, previous=first)
        self.assertEqual(second[TASK]["preview"], first[TASK]["preview"])
        self.assertFalse(any("/threads/" in path for path in client.calls))

    def test_missing_coordinator_is_partial_health_not_child_ready(self):
        client = FakeClient(thread=root())
        client.fail.add("/v1/code/sessions/" + SESSION)
        rows, health = self.collect(client)
        self.assertNotIn(IDENT, rows)
        self.assertEqual(rows[TASK]["status"], "needs_you")
        self.assertFalse(health["available"])

    def test_tracked_old_thread_is_fetched_beyond_timeline_page(self):
        client = FakeClient(thread=root(thread_status="idle", has_unread=False))
        original_get = client.get
        def get(path):
            if "/timeline?" in path:
                return {"data": []}
            return original_get(path)
        client.get = get
        rows, _ = self.collect(client, [TASK])
        self.assertIn(TASK, rows)
        self.assertFalse(rows[TASK]["discovery_eligible"])

    def test_expanded_timeline_finds_active_root_and_keeps_old_history_off_board(self):
        client = FakeClient(status="working")
        discarded = "cmsg_olderhistory123"
        pages = {"": ([], "older+1"), "older+1": ([], "older/2"),
                 "older/2": ([root(created_at=NOW - 100000, last_reply_at=NOW - 100000,
                                   thread_status="working", thread_any_session_working=True),
                              root(id=discarded, thread_root_id=discarded, last_reply_at=NOW - 100000)], None)}

        def get(path):
            if "/timeline?" not in path:
                return FakeClient.get(client, path)
            client.calls.append(path)
            cursor = parse_qs(urlsplit(path).query).get("cursor", [""])[0]
            page, next_cursor = pages[cursor]
            return {"data": page, "next_cursor": next_cursor}

        client.get = get
        rows, health = self.collect(client)
        self.assertTrue(health["available"])
        self.assertEqual(rows[TASK]["status"], "cooking")
        self.assertNotIn("background_reason", rows[TASK])
        self.assertEqual(rows[IDENT]["background_reason"], "project_overview")
        self.assertNotIn(IDENT + ":thread:" + discarded, rows)
        self.assertEqual(sum("/timeline?" in path for path in client.calls), 3)

    def test_deep_timeline_cursor_rotates_while_recent_page_remains_visible(self):
        client = FakeClient(status="working")
        cursors = {"": "second", "second": "third", "third": "fourth", "fourth": None}

        def get(path):
            if "/timeline?" not in path:
                return FakeClient.get(client, path)
            client.calls.append(path)
            cursor = parse_qs(urlsplit(path).query).get("cursor", [""])[0]
            return {"data": [root(thread_status="working")] if cursor == "fourth" else [],
                    "next_cursor": cursors[cursor]}

        client.get = get
        rows, first = self.collect(client)
        self.assertNotIn(TASK, rows)
        self.assertTrue(first["available"])
        self.assertTrue(first["coverage_limited"])
        self.assertEqual(first["_timeline_cursors"], {CHANNEL: "fourth"})
        client.calls.clear()
        rows, second = self.collect(client, previous={"__project_scan__": first}, now=NOW + 15)
        self.assertEqual(rows[TASK]["status"], "cooking")
        self.assertEqual(second["_timeline_cursors"], {})
        self.assertEqual([urlsplit(path).query for path in client.calls if "/timeline?" in path],
                         ["limit=100", "limit=100&cursor=fourth"])

    def test_coordinator_reference_discovers_hidden_active_thread_and_verified_reply(self):
        client = self.idle_reply_client(in_timeline=False, thread_any_session_working=True)
        reference = reply(id="cmsg_reference123", channel_id=CHANNEL, created_at=NOW - 3,
                          has_thread=True, thread_root_id="cmsg_reference123",
                          referenced_thread_ids=[THREAD, THREAD, None, "invalid", "cmsg_reference123"])
        foreign = dict(reference, channel_id="chan_other123", referenced_thread_ids=["cmsg_foreignref123"])

        def get(path):
            if "/timeline?" in path:
                return {"data": [reference, foreign]}
            return FakeClient.get(client, path)

        client.get = get
        with tempfile.TemporaryDirectory() as folder:
            with patch("board_store.time.time", return_value=NOW - 3600):
                store = BoardStore(Path(folder) / "board.sqlite3")
            try:
                rows, health = self.collect(client)
                self.assertTrue(health["available"])
                self.assertEqual(rows[TASK]["status"], "cooking")
                self.assertEqual(sum(f"/threads/{THREAD}?limit=1" in path for path in client.calls), 1)
                self.assertFalse(any("/threads/cmsg_foreignref123" in path for path in client.calls))
                store.apply([rows[TASK]], NOW)
                client.thread["thread_any_session_working"] = False
                completed, _ = self.collect(client, [TASK], rows, now=NOW + 15)
                store.apply([completed[TASK]], NOW + 15)
                self.assertEqual([(row["id"], row["status"]) for row in store.snapshot()["sessions"]], [(TASK, "ready")])
                self.assertEqual(completed[TASK]["project_reply_id"], client.messages[0]["id"])
            finally:
                store.close()

    def test_recent_reply_reference_finds_true_root_and_preserves_uncertain_background_card(self):
        client = FakeClient(status="working", thread=root(thread_status="idle", thread_any_session_working=False,
            has_unread=False, last_reply_at=NOW - 100000, thread_preview="Native task caption"))
        message = reply(channel_id=CHANNEL, thread_root_id=THREAD, created_at=NOW - 1)
        foreign = reply(id="cmsg_otherreply123", channel_id="chan_other123", thread_root_id="cmsg_otherroot123", created_at=NOW)
        notice = reply(id="cmsg_noticereply123", channel_id=CHANNEL, thread_root_id="cmsg_noticeroot123",
                       created_at=NOW, server_notice=True)

        def get(path):
            if "/timeline?" in path:
                return {"data": [message, foreign, notice]}
            return FakeClient.get(client, path)

        client.get = get
        rows, health = self.collect(client)
        self.assertTrue(health["available"])
        self.assertEqual(rows[TASK]["title"], "Test project · Native task caption")
        self.assertEqual(rows[TASK]["status"], "disconnected")
        self.assertFalse(rows[TASK]["pending_review"])
        self.assertEqual(rows[TASK]["updated_at"], NOW - 100000)
        self.assertEqual(rows[TASK]["last_activity_at"], NOW - 1)
        self.assertEqual(rows[TASK]["background_reason"], "unconfirmed_project_thread")
        self.assertFalse(any("cmsg_otherroot123" in path or "cmsg_noticeroot123" in path for path in client.calls))
        with tempfile.TemporaryDirectory() as folder:
            with patch("board_store.time.time", return_value=NOW - 3600):
                store = BoardStore(Path(folder) / "board.sqlite3")
            try:
                store.apply([rows[TASK]], NOW)
                self.assertEqual([item["id"] for item in store.snapshot()["background"]], [TASK])
                later, _ = self.collect(client, [TASK], now=NOW + 86400)
                store.apply([later[TASK]], NOW + 86400)
                self.assertEqual([item["id"] for item in store.snapshot()["background"]], [TASK])
                self.assertEqual(store.snapshot()["sessions"], [])
                client.thread["thread_any_session_working"] = True
                while_recent, _ = self.collect(client, [TASK], now=NOW + 16)
                self.assertEqual(while_recent[TASK]["status"], "cooking")
                self.assertNotIn("background_reason", while_recent[TASK])
                resumed, _ = self.collect(client, [TASK], now=NOW + 86415)
                store.apply([resumed[TASK]], NOW + 86415)
                self.assertEqual([(item["id"], item["status"]) for item in store.snapshot()["sessions"]],
                                 [(TASK, "cooking")])
            finally:
                store.close()

    def test_exact_status_budget_rotates_and_failed_discovery_keeps_confirmed_rows_healthy(self):
        client = FakeClient(status="working")
        roots = {f"cmsg_fixture{index:03}": root(id=f"cmsg_fixture{index:03}", thread_root_id=f"cmsg_fixture{index:03}",
                                                thread_status="working") for index in range(9)}
        tracked = {IDENT + ":thread:" + ident for ident in roots}
        exact_requests = []

        def get(path):
            if "/timeline?" in path:
                return {"data": []}
            if "/threads/" in path:
                ident = urlsplit(path).path.rsplit("/", 1)[-1]
                exact_requests.append(ident)
                if ident == sorted(roots)[0]:
                    raise ProjectUnavailable("Fixture optional root failure")
                return {"data": [roots[ident]]}
            return FakeClient.get(client, path)

        client.get = get
        prior = {}
        for poll in range(3):
            start = len(exact_requests)
            rows, health = self.collect(client, tracked, prior, now=NOW + poll * 15)
            self.assertTrue(health["available"])
            self.assertTrue(health["coverage_limited"])
            self.assertTrue(all(row["status"] == "cooking" for row in rows.values()))
            self.assertLessEqual(len(exact_requests), (poll + 1) * 4)
            failed = {IDENT + ":thread:" + ident for ident in exact_requests[start:] if ident == sorted(roots)[0]}
            self.assertEqual(set(health["_deferred_thread_ids"]), tracked - rows.keys() - failed)
            prior = {**rows, "__project_scan__": health}
        self.assertEqual(set(exact_requests), roots.keys())

    def test_preview_page_without_end_never_exports_old_reply(self):
        class ManyPages:
            def get(self, path):
                return {"data": [reply()], "next_cursor": "same-cursor"}
        self.assertEqual(_thread_preview(ManyPages(), CHANNEL, root(), "needs_you"), {})

    def test_response_redirect_and_arbitrary_origin_are_rejected(self):
        from privacy_network import ProviderRequestError
        with patch("claude_project_source.read_provider_json", side_effect=ProviderRequestError("redirect")):
            with self.assertRaisesRegex(ProjectUnavailable, "redirected"):
                _Client("test-token").get("/v1/code/channels?scope=all")
        for path in ("https://other.invalid/", "//other.invalid/", "/v1/messages", "/v1/code/sessions/nope"):
            with self.assertRaises(ProjectUnavailable):
                _Client("test-token").get(path)

    def test_source_caches_and_read_failure_marks_health_unavailable(self):
        source = ClaudeProjectSource(revision_reader=lambda: "fixture")
        with patch("claude_project_source._fetch", return_value=([{ "id": IDENT}], {"available": True})) as fetch:
            first = source.scan(NOW, NOW - 3600)
            first[0].clear()
            self.assertEqual(len(source.scan(NOW + 1, 0)[0]), 1)
            self.assertEqual(fetch.call_count, 1)
        with patch("claude_project_source._fetch", side_effect=ProjectUnavailable("Unavailable")):
            rows, health = source.scan(NOW + 20, NOW)
            self.assertEqual(rows, [])
            self.assertFalse(health["available"])

    def test_auth_requires_exact_active_account_org_scope_and_expiry(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / "config.json").write_text(json.dumps({"lastKnownAccountUuid": "account-a", "oauth:tokenCacheV2": base64.b64encode(b"v10dummy").decode()}))
            def entry(token, expires=NOW * 1000 + 5000):
                return {"token": token, "expiresAt": expires}
            key = "acct:account-a|region:org-a:https://api.anthropic.com:"
            cache = {key + "user:profile": entry("profile-only"),
                     key + "user:sessions:claude_code": entry("correct"),
                     "acct:account-b|region:org-a:https://api.anthropic.com:user:sessions:claude_code": entry("wrong-account"),
                     "acct:account-a|region:org-b:https://api.anthropic.com:user:sessions:claude_code": entry("wrong-org"),
                     key + "user:sessions:claude_code user:inference": entry("expired", NOW * 1000 - 1)}
            with patch("claude_project_source._keychain_password", return_value=b"test"), patch("claude_project_source._active_claude_org", return_value="org-a"), patch("claude_project_source._decrypt_chromium", return_value=json.dumps(cache).encode()):
                self.assertEqual(_session_token(path, NOW), "correct")
                del cache[key + "user:sessions:claude_code"]
            with patch("claude_project_source._keychain_password", return_value=b"test"), patch("claude_project_source._active_claude_org", return_value="org-a"), patch("claude_project_source._decrypt_chromium", return_value=json.dumps(cache).encode()):
                with self.assertRaisesRegex(ProjectUnavailable, "unavailable or expired"):
                    _session_token(path, NOW)
            del cache[key + "user:sessions:claude_code user:inference"]
            with patch("claude_project_source._keychain_password", return_value=b"test"), patch("claude_project_source._active_claude_org", return_value="org-a"), patch("claude_project_source._decrypt_chromium", return_value=json.dumps(cache).encode()):
                with self.assertRaisesRegex(ProjectUnavailable, "does not include Code-project access"):
                    _session_token(path, NOW)


if __name__ == "__main__":
    unittest.main()
