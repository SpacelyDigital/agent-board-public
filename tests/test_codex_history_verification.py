"""Reproduce Codex stale-ready and source-scope failures with synthetic files."""

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import tracemalloc
import unittest
from unittest.mock import patch

from board_store import BoardStore
from codex_source import CodexSource
from local_quota import parse_codex_observation


class CodexHistoryVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.now = time.time()
        self.identifier = "11111111-1111-4111-8111-111111111111"
        self.path = self.root / "sessions" / time.strftime("%Y/%m/%d", time.gmtime(self.now)) / "rollout-fixture.jsonl"
        self.path.parent.mkdir(parents=True)
        self.database = self.root / "state_5.sqlite"
        with sqlite3.connect(self.database) as database:
            database.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER, title TEXT)")
            database.execute("INSERT INTO threads VALUES (?,?,?,?)", (self.identifier, str(self.path), int(self.now), "Disposable Codex fixture"))
        self.source = CodexSource(self.root, confine_paths=True)
        self.append({"type": "session_meta", "payload": {"id": self.identifier, "thread_source": "user", "cwd": "/fixture"}})

    def append(self, *records):
        with self.path.open("ab") as stream:
            for record in records:
                stream.write(json.dumps(record, ensure_ascii=False).encode() + b"\n")

    def event(self, kind, turn="turn-1", timestamp=None, **fields):
        return {"type": "event_msg", "timestamp": timestamp or self.now,
                "payload": {"type": kind, "turn_id": turn, **fields}}

    def scan(self, source=None):
        observations, health = (source or self.source).scan(self.now + 1, self.now - 3600)
        self.assertTrue(health["available"])
        self.assertEqual(len(observations), 1)
        return observations[0]

    def drain(self, source=None, limit=1200):
        source = source or self.source
        for _ in range(limit):
            observation = self.scan(source)
            self.assertLessEqual(sum(cursor.buffer_size for cursor in source._cursors.values()), 16 * 1024 * 1024)
            if all(cursor.phase == "idle" for cursor in source._cursors.values()):
                return observation
        self.fail("The bounded Codex history verification did not finish")

    def ready(self):
        self.append(self.event("task_started", timestamp=self.now - 5), self.event("task_complete", timestamp=self.now - 1))
        result = self.drain()
        self.assertEqual(result["status"], "ready")
        return result

    def test_scan_never_opens_symlinked_index_through_archive_exclusion(self):
        outside = self.root / "unselected.sqlite"
        self.database.replace(outside)
        self.database.symlink_to(outside)
        with patch("codex_source.sqlite3.connect", side_effect=AssertionError("Unselected index must not be opened")):
            observations, health = self.source.scan(self.now, self.now - 60)
        self.assertTrue(all(row["status"] == "disconnected" for row in observations))

    def test_partial_new_turn_cannot_reuse_confirmed_ready(self):
        previous = self.ready()
        record = json.dumps(self.event("task_started", "turn-2")).encode()
        with self.path.open("ab") as stream:
            stream.write(record[:-1])
        incomplete = self.scan()
        self.assertEqual(incomplete["status"], "disconnected")
        self.assertTrue(incomplete["history_checking"])
        self.assertFalse(incomplete["history_verified"])
        self.assertNotIn("history_revision", incomplete)
        with self.path.open("ab") as stream:
            stream.write(record[-1:] + b"\n")
        cooking = self.drain()
        self.assertEqual(cooking["status"], "cooking")
        self.assertEqual(cooking["turn_id"], "turn-2")
        self.assertNotEqual(cooking["event_id"], previous["event_id"])

    def test_unindexed_duplicate_identity_never_alternates_verified_status(self):
        self.ready()
        self.database.unlink()
        duplicate = self.path.with_name("rollout-conflicting-copy.jsonl")
        duplicate.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": self.identifier, "thread_source": "user"}}) + "\n" +
            json.dumps(self.event("task_started", "other-turn")) + "\n")
        event_ids = set()
        for _ in range(6):
            observation = self.scan()
            self.assertEqual(observation["status"], "disconnected")
            self.assertTrue(observation["history_checking"])
            self.assertFalse(observation["history_verified"])
            self.assertNotIn("history_revision", observation)
            self.assertNotIn("local_rate_limits", observation)
            self.assertEqual(observation["preview"], "")
            event_ids.add(observation["event_id"])
        self.assertEqual(len(event_ids), 1)
        duplicate.unlink()
        restored = self.drain()
        self.assertEqual(restored["status"], "ready")
        self.assertTrue(restored["history_verified"])

    def test_distinct_unindexed_identities_retain_independent_status(self):
        self.ready()
        self.database.unlink()
        other_id = "22222222-2222-4222-8222-222222222222"
        other = self.path.with_name("rollout-other-chat.jsonl")
        other.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": other_id, "thread_source": "user"}}) + "\n" +
            json.dumps(self.event("task_started", "other-turn")) + "\n")
        for _ in range(4):
            observations, health = self.source.scan(self.now + 1, self.now - 3600)
            self.assertTrue(health["available"])
            self.assertEqual({row["id"]: row["status"] for row in observations},
                             {self.identifier: "ready", other_id: "cooking"})
            self.assertTrue(all(row["history_verified"] for row in observations))

    def test_same_inode_rewrite_growth_and_cold_revision_invalidate_stale_ready(self):
        previous = self.ready()
        inode = self.path.stat().st_ino
        self.path.write_text(json.dumps({"type": "session_meta", "payload": {"id": self.identifier}}) + "\n")
        self.append(self.event("task_started", "replacement", timestamp=self.now - 50),
                    {"type": "turn_context", "payload": {"padding": "x" * 1500000}})
        self.assertEqual(self.path.stat().st_ino, inode)
        rewritten = self.drain()
        self.assertEqual(rewritten["status"], "cooking")
        self.assertNotEqual(rewritten["history_revision"]["generation"], previous["history_revision"]["generation"])
        cold = CodexSource(self.root, confine_paths=True)
        cold.revision_lookup = lambda identifier: previous["history_revision"]
        cold_result = self.drain(cold)
        self.assertEqual(cold_result["history_revision"], rewritten["history_revision"])

    def test_identical_atomic_replacement_keeps_generation_warm_and_cold(self):
        previous = self.ready()
        replacement = self.path.with_suffix('.replacement')
        replacement.write_bytes(self.path.read_bytes())
        replacement.replace(self.path)
        current = self.drain()
        self.assertNotEqual(current['history_revision']['file_id'], previous['history_revision']['file_id'])
        self.assertEqual(current['history_revision']['generation'], previous['history_revision']['generation'])
        self.assertEqual(current['event_id'], previous['event_id'])
        cold = CodexSource(self.root, confine_paths=True)
        cold.revision_lookup = lambda identifier: previous['history_revision']
        self.assertEqual(self.drain(cold)['history_revision'], current['history_revision'])

    def test_replacement_with_verified_identical_prefix_and_append_keeps_generation(self):
        previous = self.ready()
        replacement = self.path.with_suffix('.replacement')
        replacement.write_bytes(self.path.read_bytes())
        replacement.replace(self.path)
        self.append(self.event('task_complete', 'older-turn', timestamp=self.now - 50))
        current = self.drain()
        self.assertNotEqual(current['history_revision']['sha256'], previous['history_revision']['sha256'])
        self.assertEqual(current['history_revision']['generation'], previous['history_revision']['generation'])
        cold = CodexSource(self.root, confine_paths=True)
        cold.revision_lookup = lambda identifier: previous['history_revision']
        self.assertEqual(self.drain(cold)['history_revision'], current['history_revision'])

    def test_more_than_tail_limit_of_new_data_cannot_hide_new_turn(self):
        self.ready()
        self.append(self.event("task_started", "turn-2"), {"type": "response_item", "timestamp": self.now,
                    "payload": {"type": "function_call_output", "call_id": "fixture-tool", "output": "x" * (10 * 1024 * 1024)}})
        with patch("claude_source.TRANSCRIPT_POLL_BYTES", 256 * 1024):
            pending = self.scan()
            self.assertTrue(pending["history_checking"])
            self.assertNotEqual(pending["status"], "ready")
            complete = self.drain()
        self.assertEqual(complete["status"], "cooking")
        self.assertEqual(complete["turn_id"], "turn-2")
        self.append(self.event("task_complete", "turn-2"))
        self.assertEqual(self.drain()["status"], "ready")

    def test_large_changing_indexed_history_keeps_a_verified_live_turn_visible(self):
        previous = self.ready()
        with patch("board_store.time.time", return_value=self.now - 100):
            store = BoardStore(self.root / "board.sqlite3")
        self.addCleanup(store.close)
        store.apply([previous], self.now + 1)
        key = "codex:" + self.identifier
        store.review(key, store.get(key)["event_id"])
        source = CodexSource(self.root, confine_paths=True)
        source.revision_lookup = lambda identifier: store.transcript_revision(identifier, "codex")
        padding = {"type": "response_item", "timestamp": self.now,
                   "payload": {"type": "function_call_output", "output": "x" * 4096}}
        self.append(*([padding] * 10), self.event("task_started", "live"))
        with patch("claude_source.TRANSCRIPT_POLL_BYTES", 501), patch("codex_source.LIVE_SUFFIX_BYTES", 8192):
            for poll in range(6):
                self.append(padding)
                observation = self.scan(source)
                store.apply([observation], self.now + 1)
                saved = store.get(key)
                self.assertEqual(saved["status"], "cooking")
                self.assertFalse(saved["history_checking"])
                self.assertEqual(saved["turn_id"], "live")
                self.assertEqual(store.transcript_revision(self.identifier, "codex"), previous["history_revision"])
                self.assertTrue(observation["codex_live_turn"])
                self.assertFalse(observation["history_verified"])
            queued = dict(previous, updated_at=self.now - 20, event_id="old-token",
                          history_revision=dict(previous["history_revision"], generation="a" * 64, sha256="b" * 64))
            store.apply([queued], self.now + 1)
            self.assertEqual(store.get(key)["status"], "cooking")
            self.assertEqual(self.scan(source)["status"], "cooking")
            self.append(self.event("task_complete", "live", timestamp=self.now + .2))
            ended = self.scan(source)
            self.assertFalse(ended.get("codex_live_turn"))
            self.assertEqual(ended["status"], "disconnected")
        finished = self.drain(source)
        self.assertEqual(finished["status"], "ready")
        self.assertTrue(finished["history_verified"])

    def test_five_growing_histories_keep_independent_turns_until_their_own_transition(self):
        padding = {"type": "turn_context", "payload": {"padding": "x" * 32000}}
        step = {"type": "response_item", "timestamp": self.now,
                "payload": {"type": "function_call_output", "call_id": "step", "output": "ok"}}
        def append(path, *records):
            with path.open("ab") as stream:
                for record in records:
                    stream.write(json.dumps(record).encode() + b"\n")

        chats = {self.identifier: self.path}
        for i in range(4):
            ident = "concurrent-" + str(i)
            path = self.path.with_name("rollout-" + ident + ".jsonl")
            chats[ident] = path
            with sqlite3.connect(self.database) as database:
                database.execute("INSERT INTO threads VALUES (?,?,?,?)", (ident, str(path), int(self.now), ident))
            append(path, {"type": "session_meta", "payload": {"id": ident, "thread_source": "user"}})
        for ident, path in chats.items():
            append(path, padding, self.event("task_started", ident), padding)

        def statuses():
            observations, _ = self.source.scan(self.now + 2, self.now - 3600)
            self.assertEqual(len(observations), len(chats))
            return {item["id"]: item["status"] for item in observations}

        done, stopped, replaced, *active = chats
        with patch("claude_source.TRANSCRIPT_POLL_BYTES", 128):
            for _ in range(6):
                for path in chats.values():
                    append(path, step)
                self.assertEqual(statuses(), dict.fromkeys(chats, "cooking"))
            append(chats[done], self.event("task_complete", done, timestamp=self.now + 1))
            append(chats[stopped], self.event("turn_aborted", stopped, timestamp=self.now + 1))
            chats[replaced].write_text(json.dumps({"type": "session_meta", "payload": {
                "id": "other-thread", "thread_source": "user"}}) + "\n")
            for _ in range(4):
                for ident in active:
                    append(chats[ident], step)
                state = statuses()
                self.assertEqual([state[ident] for ident in active], ["cooking", "cooking"])
                self.assertNotEqual(state[done], "cooking")
                self.assertEqual([state[stopped], state[replaced]], ["disconnected", "disconnected"])
        for _ in range(20):
            state = statuses()
            if state[done] == "ready":
                break
        self.assertEqual(state[done], "ready")
        self.assertEqual([state[ident] for ident in active], ["cooking", "cooking"])
        self.assertEqual([state[stopped], state[replaced]], ["disconnected", "disconnected"])

    def test_cold_growing_turn_with_compaction_is_verified_and_rewrites_revoke_it(self):
        padding = {"type": "turn_context", "payload": {"unused": "x" * 61440}}
        compaction = {"type": "compacted", "payload": {"replacement_history": [
            {"content": "x" * 900} for _ in range(1600)]}}
        self.append(*([padding] * 8), self.event("task_started", "long-cold-turn"))
        self.append(compaction, *([padding] * 65))
        step = {"type": "token_usage_record", "payload": {"count": 1}}
        with patch("claude_source.TRANSCRIPT_POLL_BYTES", 256):
            for _ in range(30):
                self.append(step)
                obs = self.scan()
                if obs.get("codex_live_turn"):
                    break
            self.assertEqual(obs["status"], "cooking")
            self.assertEqual(obs["turn_id"], "long-cold-turn")
            self.assertFalse(obs["history_verified"])
            for _ in range(3):
                self.append(step)
                self.assertTrue(self.scan().get("codex_live_turn"))
            # Replace a same-size in-turn lifecycle event and grow the same inode.
            # The old live proof cannot establish the new turn's state.
            content = self.path.read_bytes().replace(b'"task_started"', b'"task_aborted"')
            with self.path.open("r+b") as out:
                out.write(content)
            self.append(step)
            for _ in range(12):
                obs = self.scan()
                self.assertFalse(obs.get("codex_live_turn"))
                self.assertNotEqual(obs["status"], "ready")

    def test_live_turn_handoff_and_multiscan_hash_never_mix_file_revisions(self):
        from codex_source import _LiveBudget

        self.append(self.event("task_started", "tracking"))
        def check(budget_bytes):
            budget = _LiveBudget(time.monotonic() + 1, remaining=budget_bytes)
            state, _, error = self.source._read(self.path, identifier=self.identifier, live_budget=budget)
            self.assertIsNone(error)
            self.assertGreaterEqual(budget.remaining, 0)
            return self.source._observation({"id": self.identifier}, state, self.now, self.now)

        with patch("claude_source.TRANSCRIPT_POLL_BYTES", 8), patch("codex_source.MAX_TAIL_BYTES", 5000), \
                patch("codex_source.LIVE_SUFFIX_BYTES", 4000):
            self.assertTrue(check(64000)["codex_live_turn"])
            self.append({"type": "turn_context", "payload": {"padding": "a" * 6000}})
            self.assertTrue(check(64000)["codex_live_turn"])
            receipt = self.source._live_receipts[self.path]
            self.append({"type": "turn_context", "payload": {"padding": "a" * 20000}})
            self.assertTrue(check(4096)["codex_live_turn"])
            self.assertIs(self.source._live_receipts[self.path], receipt)
            initial_time = receipt.checked_at
            # A large turn can finish validation in slices against one
            # unchanging revision, even when it exceeds an entire poll.
            for _ in range(25):
                check(4096)
                if self.source._live_receipts[self.path] is not receipt:
                    break
            renewed = self.source._live_receipts[self.path]
            self.assertIsNot(renewed, receipt)
            self.assertGreater(renewed.checked_at, initial_time)
            self.assertEqual(renewed.signature[2], self.path.stat().st_size)
            self.assertTrue(check(4096)["codex_live_turn"])

            # The first verification slice is read before the rewrite. A
            # following append must not let its old bytes certify the rest.
            self.append({"type": "turn_context", "payload": {"step": 1}})
            check(4096)
            partial = self.source._cold_turns[self.path]
            self.assertGreater(partial.verify_offset, partial.start)
            content = self.path.read_bytes().replace(b'"task_started"', b'"task_aborted"')
            with self.path.open("r+b") as out:
                out.write(content)
            self.append({"type": "turn_context", "payload": {"step": 2}})
            renewed.checked_at -= 30
            for _ in range(30):
                row = check(4096)
                self.assertFalse(row.get("codex_live_turn"))
                self.assertNotEqual(row["status"], "ready")

            self.path.write_bytes(b'{"type":"session_meta","payload":{"id":"wrong"}}\n')
            self.assertFalse(check(4096).get("codex_live_turn"))

    def test_full_cursor_hands_fresh_identity_and_state_to_bounded_growth(self):
        from codex_source import _LiveBudget
        from claude_source import _TranscriptBudget

        self.append(self.event("task_started", "first-full"),
                    {"type": "turn_context", "payload": {"pad": "a" * 32000}})
        self.assertTrue(self.drain()["history_verified"])
        prior = self.source._live_receipts[self.path]
        self.assertFalse(prior.head_size)  # Full verification finished before any tail reader.
        prior.checked_at -= 30
        self.assertTrue(self.scan()["history_verified"])
        self.assertLess(time.monotonic() - prior.checked_at, 1)

        def read(parse_bytes, digest_bytes):
            parser = _TranscriptBudget()
            parser.remaining = 8
            budget = _LiveBudget(time.monotonic() + 1, remaining=parse_bytes)
            budget.hash_budget = _LiveBudget(budget.deadline, remaining=digest_bytes)
            state, _, error = self.source._read(self.path, parser, self.identifier, budget)
            self.assertIsNone(error)
            self.assertGreaterEqual(budget.remaining, 0)
            self.assertGreaterEqual(budget.hash_budget.remaining, 0)
            return state

        with patch("codex_source.LIVE_SUFFIX_BYTES", 256), patch("codex_source.MAX_TAIL_BYTES", 1024):
            step = {"type": "turn_context", "payload": {"pad": "b" * 900}}
            self.append(step)
            # Exhaust the digest allowance after consuming the appended records.
            # Grace reports the last confirmed turn without extending its time.
            deferred = read(8000, 500)
            self.assertTrue(deferred.live_check_deferred)
            checked_at = prior.checked_at
            self.assertTrue(read(8000, 500).live_check_deferred)
            self.assertEqual(prior.checked_at, checked_at)
            self.assertTrue(read(8000, 64000).live_suffix)
            for _ in range(8):
                self.append(step)
                state = read(8000, 64000)
                self.assertEqual(state.status, "cooking")
                self.assertTrue(state.live_suffix)
                self.assertFalse(state.live_check_deferred)
            self.append(self.event("turn_aborted", "first-full"))
            self.assertFalse(read(8000, 64000).live_suffix)
            self.assertNotIn(self.path, self.source._live_receipts)

    def test_full_history_anchor_recovers_the_current_turn_without_rehashing_old_tools(self):
        from codex_source import _LiveBudget
        from claude_source import _TranscriptBudget

        padding = {"type": "turn_context", "payload": {"pad": "a" * 450}}
        self.append(*([padding] * 180), self.event("task_started", "anchor"), *([padding] * 25))
        self.assertTrue(self.drain()["history_verified"])
        prior = self.source._live_receipts[self.path]
        self.assertGreater(prior.verified_turn_start, 80000)
        self.append(padding)
        with patch("codex_source.LIVE_SUFFIX_BYTES", 2000), patch("codex_source.MAX_TAIL_BYTES", 5000):
            for _ in range(12):
                parser = _TranscriptBudget()
                parser.remaining = 8
                live = _LiveBudget(time.monotonic() + 1, remaining=6000)
                live.hash_budget = _LiveBudget(live.deadline, remaining=20000)
                state, _, _ = self.source._read(self.path, parser, self.identifier, live)
                self.assertEqual(state.status, "cooking")
                receipt = self.source._live_receipts[self.path]
                if receipt.head_size:
                    break
            self.assertEqual(receipt.turn_offset, prior.verified_turn_start)
            self.assertEqual(receipt.signature[2], self.path.stat().st_size)
            self.assertFalse(state.live_check_deferred)

    @patch("codex_source.APPEND_CHECK_MIN_BYTES", 8192)
    def test_small_working_appends_coalesce_reads_without_renewing_lifecycle(self):
        self.append(self.event("task_started"), {"type": "turn_context", "payload": {"padding": "a" * 60000}})
        initial = self.drain()
        cursor = self.source._cursors[self.path]
        proof = self.source._live_receipts[self.path]
        append = {"type": "response_item", "timestamp": self.now, "payload": {"type": "function_call_output"}}
        with patch.object(cursor, "advance", wraps=cursor.advance) as advance:
            for _ in range(5):
                self.append(append)
                row = self.scan()
                self.assertEqual(row["status"], "cooking")
                self.assertEqual(row["event_id"], initial["event_id"])
                self.assertIn("Checking newer activity", row["detail"])
                self.assertFalse(row["history_verified"])
                self.assertNotIn("history_revision", row)
                self.assertIs(proof, self.source._live_receipts[self.path])
            advance.assert_not_called()
            proof.checked_at -= 9
            refreshed = self.scan()
            self.assertEqual(refreshed["status"], "cooking")
            self.assertTrue(refreshed["history_verified"])
            self.assertEqual(advance.call_count, 1)
            self.assertEqual(refreshed["history_revision"]["size"], self.path.stat().st_size)
            self.append(self.event("approval_requested", timestamp=self.now + 1))
            requested = self.scan()
            self.assertEqual(requested["status"], "needs_you")
            self.assertTrue(requested["history_verified"])
            self.assertEqual(advance.call_count, 2)

    @patch("codex_source.APPEND_CHECK_MIN_BYTES", 8192)
    def test_append_probes_check_exact_identity_and_terminal_integrity(self):
        self.append(self.event("task_started"), self.event("task_started", "newer", self.now + 1),
                    {"type": "turn_context", "payload": {"padding": "a" * 20000}})
        first = self.drain()
        self.append({"type": "turn_context", "payload": {"step": 1}})
        pending = self.scan()
        self.assertFalse(pending["history_verified"])
        # Change the actual active anchor, keeping the inode and adding a neutral record.
        data = self.path.read_bytes().replace(b'"newer"', b'"other"')
        with self.path.open("r+b") as handle:
            handle.write(data)
        self.append({"type": "turn_context", "payload": {"step": 2}})
        updated = self.drain()
        self.assertEqual(updated["turn_id"], "other")
        self.assertNotEqual(updated["history_revision"]["generation"], first["history_revision"]["generation"])

        # A middle rewrite leaves both landmarks intact. A terminal appended
        # after it must read and validate that middle before it can notify.
        data = self.path.read_bytes().replace(b'"turn_context"', b'"turn_contex!"', 1)
        with self.path.open("r+b") as handle:
            handle.write(data)
        self.append(self.event("task_complete", "other", self.now + 2))
        row = self.drain()
        self.assertEqual(row["status"], "ready")
        self.assertTrue(row["history_verified"])
        self.assertEqual(row["history_revision"]["sha256"], hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertNotEqual(row["history_revision"]["generation"], updated["history_revision"]["generation"])
        self.path.write_text('{"type":"session_meta","payload":{"id":"different"}}\n')
        self.assertNotEqual(self.scan()["status"], "ready")

    @patch("codex_source.APPEND_CHECK_MIN_BYTES", 8192)
    def test_unobserved_middle_rewrite_expires_on_its_original_deadline(self):
        self.append(self.event("task_started", timestamp=self.now - 2))
        filler = {"type": "turn_context", "payload": {"padding": "x" * 16000}}
        self.append(filler)
        hidden_end = self.event("task_complete", timestamp=self.now - 1)
        encoded = json.dumps(hidden_end).encode()
        slot = self.path.stat().st_size
        with self.path.open("ab") as stream:
            placeholder = b'{"type":"turn_context","payload":{}}'.ljust(len(encoded))
            stream.write(placeholder + b"\n")
        self.append(filler)
        first = self.drain()
        clock = self.source._live_receipts[self.path].checked_at
        with self.path.open("r+b") as stream:
            stream.seek(slot)
            stream.write(encoded)
        with patch("codex_source.time.monotonic", return_value=clock + 2):
            self.append({"type": "turn_context", "payload": {"step": 1}})
            pending = self.scan()
            self.assertFalse(pending["history_verified"])
            self.assertEqual(pending["event_id"], first["event_id"])
            self.assertIn("Checking newer activity", pending["detail"])
        with patch("codex_source.time.monotonic", return_value=clock + 8):
            final = self.scan()
        self.assertTrue(final["history_verified"])
        self.assertEqual(final["status"], "ready")
        self.assertEqual(final["history_revision"]["sha256"], hashlib.sha256(self.path.read_bytes()).hexdigest())

    def test_alternating_turn_proofs_keep_one_card_and_durable_completion(self):
        store = BoardStore(self.root / "fixture-board.sqlite3")
        self.addCleanup(store.close)
        key = "codex:" + self.identifier
        self.source.revision_lookup = lambda ident: store.transcript_revision(ident, "codex")
        self.append(self.event("task_started", "active"))
        first = self.drain()
        store.apply([first], self.now + 1)
        writes = []
        store._db.set_trace_callback(lambda sql: writes.append(sql) if sql.lstrip().startswith(
            ("INSERT INTO sessions", "UPDATE sessions")) else None)
        for tick in range(10):
            self.append({"type": "turn_context", "payload": {"step": tick}})
            with patch("claude_source.TRANSCRIPT_POLL_BYTES", 8):
                suffix = self.scan()
                self.assertTrue(suffix["codex_live_turn"])
                self.assertEqual(suffix["event_id"], first["event_id"])
                store.apply([suffix], self.now + 2 + tick)
            full = self.drain()
            self.assertTrue(full["history_verified"])
            store.apply([full], self.now + 2 + tick)
            self.assertEqual(store.transcript_revision(self.identifier, "codex"), full["history_revision"])
        self.assertLessEqual(len(writes), 1)
        self.append(self.event("task_complete", "active", timestamp=self.now + 14))
        done = self.drain()
        store.apply([done], self.now + 14)
        final = store.get(key)
        self.assertEqual(final["status"], "ready")
        self.assertTrue(final["notification_eligible"])
        self.assertEqual(final["event_id"], store.normalize(done, self.now + 14)["event_id"])
        store.close()
        reopened = BoardStore(store.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.get(key)["event_id"], final["event_id"])
        self.assertEqual(reopened.transcript_revision(self.identifier, "codex"), done["history_revision"])

    def test_cold_turn_larger_than_production_poll_budget_eventually_verifies(self):
        from codex_source import LIVE_POLL_BYTES
        self.append(self.event("task_started", "big"))
        padding = {"type": "turn_context", "payload": {"padding": "x"*65536}}
        self.append(*([padding] * (LIVE_POLL_BYTES // 65536 + 8)))
        with patch("claude_source.TRANSCRIPT_POLL_BYTES", 32):
            for _ in range(45):
                row = self.scan()
                self.assertNotEqual(row["status"], "ready")
                if row.get("codex_live_turn"):
                    break
            self.assertEqual(row["status"], "cooking")
            self.append(self.event("turn_aborted", "big"))
            self.assertFalse(self.scan().get("codex_live_turn"))

    def test_long_turns_release_parser_slots_for_sibling_histories(self):
        from codex_source import _LiveBudget
        paths = []
        for i in range(5):
            ident = "large-sibling-" + str(i)
            path = self.path.with_name("rollout-" + ident + ".jsonl")
            records = [
                {"type": "session_meta", "payload": {"id": ident, "thread_source": "user"}},
                self.event("task_started", ident),
                {"type": "turn_context", "payload": {"padding": "x"*60000}}]
            if i == 0:
                records.append(self.event("turn_aborted", ident))
            path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in records))
            paths.append((ident, path))
        proven = set()
        with patch("claude_source.TRANSCRIPT_POLL_BYTES", 16), patch("codex_source.MAX_TAIL_BYTES", 2000), \
                patch("codex_source.LIVE_SUFFIX_BYTES", 2000), patch("codex_source.LIVE_COLD_CACHE_LIMIT", 2):
            for ring in range(80):
                budget = _LiveBudget(time.monotonic()+1, remaining=32000)
                for ident, path in paths[ring%5:] + paths[:ring%5]:
                    state, _, _ = self.source._read(path, identifier=ident, live_budget=budget)
                    if state.live_suffix:
                        proven.add(ident)
                self.assertLessEqual(len(self.source._cold_turns), 2)
                if len(proven) == 4:
                    break
        self.assertEqual(proven, {ident for ident, _ in paths[1:]})

    def test_pending_large_turn_checks_consume_a_terminal_append_before_using_grace(self):
        from codex_source import _LiveBudget

        self.append(self.event("task_started"))
        with patch("claude_source.TRANSCRIPT_POLL_BYTES", 8), patch("codex_source.MAX_TAIL_BYTES", 1000):
            self.assertTrue(self.scan()["codex_live_turn"])
            self.append({"type": "turn_context", "payload": {"padding": "x" * 9000}})
            s, _, _ = self.source._read(self.path, identifier=self.identifier,
                                         live_budget=_LiveBudget(time.monotonic()+1,remaining=10400))
            self.assertTrue(s.live_check_deferred)
            self.append(self.event("task_complete"))
            s, _, _ = self.source._read(self.path, identifier=self.identifier,
                                         live_budget=_LiveBudget(time.monotonic()+1,remaining=4096))
            self.assertFalse(s.live_suffix)
            self.assertTrue(s.history_checking)

    def test_quiet_fully_verified_long_turn_stays_cooking_on_append_but_not_on_rewrite(self):
        store = BoardStore(self.root / "fixture-board.sqlite3")
        self.addCleanup(store.close)
        source = self.source
        source.revision_lookup = lambda ident: store.transcript_revision(ident, "codex")
        self.append(self.event("task_started", "quiet-resume"),
                    {"type": "compacted", "payload": {"saved": "x" * 1_400_077}},
                    *[{"type": "turn_context", "payload": {"padding": "x" * 61440}} for _ in range(55)])
        key = "codex:" + self.identifier
        def apply():
            observation = self.scan()
            store.apply([observation], self.now + 1)
            return observation, store.get(key)

        with patch("claude_source.TRANSCRIPT_POLL_BYTES", 256):
            for _ in range(16):
                observation, saved = apply()
                if observation.get("codex_live_turn"):
                    break
            self.assertTrue(observation.get("codex_live_turn"))
            self.assertEqual(saved["status"], "cooking")
        for _ in range(18):
            observation, saved = apply()
            self.assertEqual(saved["status"], "cooking")
            if observation.get("history_verified"):
                break
        self.assertTrue(observation.get("history_verified"))
        self.assertEqual(source._cursors[self.path].phase, "idle")
        step = {"type": "turn_context", "payload": {"new_tool": True}}
        with patch("claude_source.TRANSCRIPT_POLL_BYTES", 256):
            self.append(step)
            observation, saved = apply()
            self.assertTrue(observation.get("codex_live_turn"))
            self.assertEqual(saved["status"], "cooking")
            self.assertFalse(saved["history_checking"])
            self.assertFalse(saved["notification_eligible"])
            changed = self.path.read_bytes().replace(b'"task_started"', b'"task_aborted"')
            with self.path.open("r+b") as handle:
                handle.write(changed)
            self.append(step)
            for _ in range(6):
                observation, saved = apply()
                self.assertFalse(observation.get("codex_live_turn"))
                self.assertEqual(saved["status"], "disconnected")
                self.assertFalse(saved["notification_eligible"])

    def test_append_racing_history_and_suffix_checks_preserves_the_actual_turn(self):
        from claude_source import _TranscriptCursor
        from codex_source import _live_suffix

        self.append(self.event("task_started"))
        original_advance = _TranscriptCursor.advance
        step = {"type": "turn_context", "payload": {"step": "progress"}}
        def append_during_history(cursor, *args):
            self.append(step)
            return original_advance(cursor, *args)

        with patch("claude_source.TRANSCRIPT_POLL_BYTES", 16):
            with patch.object(_TranscriptCursor, "advance", append_during_history):
                self.assertTrue(self.scan()["codex_live_turn"])

            def racing_suffix(event):
                def verify(*args):
                    if verifier.call_count == 1:
                        self.append(event)
                    return _live_suffix(*args)
                return verify
            for event, working in [(step, True), (self.event("task_complete"), False)]:
                with patch("codex_source._live_suffix", side_effect=racing_suffix(event)) as verifier:
                    self.assertEqual(bool(self.scan().get("codex_live_turn")), working)
                    self.assertEqual(verifier.call_count, 2)

    def test_deferred_live_check_expires_and_never_confirms_replaced_or_terminal_work(self):
        from codex_source import _LiveBudget
        self.append(self.event("task_started"))
        ident, source = self.identifier, self.source
        with patch("claude_source.TRANSCRIPT_POLL_BYTES", 16):
            self.assertTrue(self.scan()["codex_live_turn"])
            anchor = source._live_receipts[self.path]
            self.append({"type": "turn_context", "payload": {"step": 2}})
            def read(budget):
                state, _, _ = source._read(self.path, identifier=ident, live_budget=budget)
                return state
            self.assertTrue(read(_LiveBudget(0)).live_check_deferred)
            anchor.checked_at -= 30
            self.assertFalse(read(_LiveBudget(0)).live_suffix)
            self.assertTrue(self.scan()["codex_live_turn"])
            self.append(self.event("task_complete"))
            self.assertFalse(self.scan().get("codex_live_turn"))
            self.assertFalse(read(_LiveBudget(0)).live_suffix)

    def test_live_suffix_rejects_partial_wrong_identity_or_rewritten_current_turn(self):
        self.ready()
        self.append(self.event("task_started", "live"))
        with patch("claude_source.TRANSCRIPT_POLL_BYTES", 100):
            source = CodexSource(self.root, confine_paths=True)
            self.assertTrue(self.scan(source)["codex_live_turn"])
            started = self.path.read_bytes()
            with self.path.open("ab") as file:
                file.write(b'{"type":"event_msg"')
            partial = self.scan(source)
            self.assertFalse(partial.get("codex_live_turn"))
            self.path.write_bytes(started.replace(self.identifier.encode(), b"0" * len(self.identifier)))
            self.assertFalse(self.scan(source).get("codex_live_turn"))
            self.path.write_bytes(started)
            self.assertTrue(self.scan(source)["codex_live_turn"])
            self.path.write_bytes(started.replace(b"task_started", b"task_aborted"))
            self.append({"type": "turn_context", "payload": {"padding": "x" * 8000}})
            self.assertFalse(self.scan(source).get("codex_live_turn"))

    def test_large_metadata_image_and_tool_records_are_bounded_and_preserve_identity(self):
        with self.path.open("wb") as stream:
            stream.write(b'{"type":"session_meta","payload":{"base_instructions":"')
            for _ in range(1024):
                stream.write(b"A" * 65536)
            stream.write(('\",\"id\":\"' + self.identifier + '\",\"thread_source\":\"user\"}}\n').encode())
        self.append(self.event("task_started"), {"type": "response_item", "timestamp": self.now,
                    "payload": {"type": "function_call_output", "output": "PRIVATE-TOOL" * 1000000}},
                    self.event("task_complete", last_agent_message="Finished the synthetic large-history check."))
        tracemalloc.start()
        try:
            warm = self.drain()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 16 * 1024 * 1024)
        self.assertEqual(warm["status"], "ready")
        self.assertEqual(warm["id"], self.identifier)
        self.assertNotIn("PRIVATE-TOOL", json.dumps(warm))
        cold = self.drain(CodexSource(self.root, confine_paths=True))
        self.assertEqual(cold["history_revision"], warm["history_revision"])

    def test_canonical_first_metadata_survives_fork_history_and_rollback_clears_ready(self):
        self.append({"type": "session_meta", "payload": {"id": "copied-parent", "thread_source": "subagent"}},
                    self.event("task_started"), self.event("task_complete"))
        self.assertEqual(self.drain()["status"], "ready")
        self.append({"type": "event_msg", "timestamp": self.now + .1,
                     "payload": {"type": "thread_rolled_back", "num_turns": 1}})
        rolled_back = self.drain()
        self.assertEqual(rolled_back["status"], "disconnected")
        self.assertIn("history", rolled_back["detail"])
        self.append(self.event("task_started", "after-rollback", self.now + .2),
                    self.event("task_complete", "after-rollback", self.now + .3))
        self.assertEqual(self.drain()["status"], "ready")

    def test_nonindexed_copy_cannot_replace_unreadable_indexed_rollout(self):
        self.ready()
        copy = self.path.with_name("rollout-old-copy.jsonl")
        copy.write_bytes(self.path.read_bytes())
        self.path.unlink()
        observations, health = self.source.scan(self.now, self.now - 3600)
        self.assertTrue(health["available"])
        self.assertTrue(health["coverage_limited"])
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0]["status"], "disconnected")
        self.assertIn("is missing", observations[0]["detail"])
        self.assertIn("1 indexed history file is missing", health["detail"])
        # Existing files that fail the read do not become missing-file claims.
        copy.rename(self.path)
        with patch.object(self.source, "_rollout_path", side_effect=PermissionError):
            rows, health = self.source.scan(self.now, self.now - 3600)
        self.assertTrue(health["coverage_limited"])
        self.assertIn("could not be read", health["detail"])
        self.assertNotIn("missing", health["detail"])
        self.assertEqual(rows[0]["status"], "disconnected")

    def test_missing_canonical_metadata_cannot_certify_an_indexed_chat(self):
        self.path.write_text(json.dumps(self.event("task_complete")) + "\n")
        observation = self.drain()
        self.assertEqual(observation["status"], "disconnected")
        self.assertTrue(observation["history_checking"])
        self.assertFalse(observation["history_verified"])

    def test_corrupt_complete_records_cannot_grant_ready_and_valid_replacement_recovers(self):
        self.ready()
        for bad in (b'not-json', b'{"type":"event_msg","type":"session_meta"}',
                    b'{"type":"turn_context","payload":{"hidden":NaN}}'):
            with self.subTest(record=bad):
                original = self.path.read_bytes()
                with self.path.open("ab") as stream:
                    stream.write(bad + b"\n")
                self.append(self.event("task_complete"))
                corrupt = self.drain()
                self.assertTrue(corrupt["history_checking"])
                self.assertEqual(corrupt["status"], "disconnected")
                self.path.write_bytes(original)
                self.assertEqual(self.drain()["status"], "ready")

    def test_consumer_exception_after_state_mutation_cannot_commit_ready_on_later_poll(self):
        original = self.path.read_bytes()
        with self.path.open("ab") as stream:
            stream.write(json.dumps(self.event("task_complete", turn="\ud800")).encode() + b"\n")
        for _ in range(5):
            observed = self.scan()
            self.assertEqual(observed["status"], "disconnected")
            self.assertTrue(observed["history_checking"])
            self.assertFalse(observed["history_verified"])
        self.path.write_bytes(original)
        self.append(self.event("task_started", "valid"), self.event("task_complete", "valid"))
        self.assertEqual(self.drain()["status"], "ready")

    def test_local_rate_limit_projection_retains_only_verified_safe_fields(self):
        raw = {"limit_id": "codex", "primary": {"used_percent": 12.5, "window_minutes": 10080,
                "resets_at": int(self.now + 86400), "email": "PRIVATE-ACCOUNT"},
               "secondary": {"used_percent": 90, "window_minutes": 300, "resets_at": int(self.now + 900)},
               "credits": {"balance": "PRIVATE-CREDITS"}, "plan_type": "PRIVATE-PLAN"}
        self.append(self.event("token_count", rate_limits=raw), self.event("task_complete"))
        observation = self.drain()
        self.assertEqual(observation["local_rate_limits"]["primary"]["window_minutes"], 10080)
        self.assertNotIn("PRIVATE", json.dumps(observation))
        with self.path.open("ab") as stream:
            stream.write(b'{"type":"response_item","payload":')
        checking = self.scan()
        self.assertTrue(checking["history_checking"])
        self.assertNotIn("local_rate_limits", checking)

    def test_invalid_present_quota_bucket_cannot_become_legacy_default(self):
        for identifier in ("x" * 129, 17, True, ["private-model"]):
            with self.subTest(identifier=type(identifier).__name__):
                self.path.write_text(json.dumps({"type": "session_meta", "payload": {"id": self.identifier}}) + "\n")
                self.append(self.event("token_count", rate_limits={"limit_id": identifier,
                    "primary": {"used_percent": 10, "window_minutes": 10080, "resets_at": int(self.now + 600)}}))
                observed = self.drain(CodexSource(self.root, confine_paths=True))
                self.assertEqual(observed["local_rate_limits"]["limit_id"], "")

    def test_verified_large_rollout_projects_credits_and_newer_absence_clears_them(self):
        limits = {"limit_id": "codex", "credits": {"balance": "-1.125", "has_credits": False,
                                                   "unlimited": False, "account_id": "PRIVATE-ACCOUNT"}}
        # This takes the streaming projection path rather than normal json.loads.
        self.append(self.event("token_count", rate_limits=limits, unrelated="x" * (1024 * 1024)))
        observed = self.drain()
        self.assertTrue(observed["history_verified"])
        self.assertNotIn("PRIVATE-ACCOUNT", json.dumps(observed))
        reading = parse_codex_observation(observed["local_rate_limits"], observed["local_rate_limits_at"], now=self.now + 1)
        self.assertTrue(reading["available"])
        self.assertEqual(reading["windows"], [])
        self.assertEqual(reading["credits"], {"amount": -1.125, "unit": "credits", "observed_at": self.now})

        self.append(self.event("token_count", timestamp=self.now + 1, rate_limits={
            "limit_id": "codex", "primary": {"used_percent": 0, "window_minutes": 10080,
                                               "resets_at": int(self.now + 600)}}))
        observed = self.drain()
        reading = parse_codex_observation(observed["local_rate_limits"], observed["local_rate_limits_at"], now=self.now + 1)
        self.assertEqual(reading["windows"][0]["remaining_percent"], 100)
        self.assertNotIn("credits", reading)


if __name__ == "__main__":
    unittest.main()
