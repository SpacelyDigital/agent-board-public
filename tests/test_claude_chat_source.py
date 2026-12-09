import contextlib
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error

from claude_chat_source import (ClaudeChatAccountReader, FRESH_SECONDS, MAX_CHATS,
    MAX_METADATA_BYTES, _credentials, _fetch_snapshot, _read_json,
    credential_revision, helper_main, parse_conversations, read_account_chats)
from privacy_network import ProviderRequestError, RejectRedirects

CHAT = "11111111-1111-4111-8111-111111111111"
LEAF = "22222222-2222-4222-8222-222222222222"
ACCOUNT = "33333333-3333-4333-8333-333333333333"
ORG = "44444444-4444-4444-8444-444444444444"
SCOPE = "a" * 64
NOW = 1800000000.0


def row(**changes):
    return {"uuid": CHAT, "name": "  Fixture   conversation ", "platform": "CLAUDE_AI",
            "is_archived": False, "is_temporary": False, "created_at": NOW - 100,
            "updated_at": NOW - 5, "last_settled_at": NOW - 5,
            "current_leaf_message_uuid": LEAF, "live_status": None,
            "live_status_started_at": None, "needs_input": None,
            "needs_input_kind": None, "workspace_session_id": ORG, **changes}


def snapshot(**changes):
    return {"account_scope": SCOPE, "conversations": parse_conversations([row(**changes)], NOW)}


class MetadataParserTests(unittest.TestCase):
    def test_keeps_only_metadata_and_retains_regular_workspace_chat(self):
        data = row(summary="PRIVATE SUMMARY", settings={"tools": [{"description": "PRIVATE TOOL"}]},
                   latest_assistant_output_at=NOW - 1, latest_assistant_output_kind="artifact")
        result = parse_conversations([data], NOW)[CHAT]
        self.assertEqual(result["title"], "Fixture conversation")
        self.assertEqual(result["workspace_session_id"], ORG)
        self.assertEqual(result["last_settled_at"], NOW - 5)
        encoded = json.dumps(result)
        for excluded in ("PRIVATE", "summary", "settings", "latest_assistant_output"):
            self.assertNotIn(excluded, encoded)

    def test_observed_running_settled_and_rename_markers(self):
        before = parse_conversations([row()], NOW)[CHAT]
        active = parse_conversations([row(live_status="running", live_status_started_at=NOW - 2,
                                          updated_at=NOW - 2)], NOW)[CHAT]
        completed = parse_conversations([row(last_settled_at=NOW - 1, updated_at=NOW - 1,
                                              current_leaf_message_uuid=ACCOUNT)], NOW)[CHAT]
        renamed = parse_conversations([row(name="Renamed", updated_at=NOW,
            last_settled_at=NOW - 1, current_leaf_message_uuid=ACCOUNT)], NOW)[CHAT]
        self.assertEqual(active["live_status"], "running")
        self.assertEqual(active["last_settled_at"], before["last_settled_at"])
        self.assertEqual(active["current_leaf_message_uuid"], before["current_leaf_message_uuid"])
        self.assertIsNone(completed["live_status"])
        self.assertNotEqual(completed["last_settled_at"], before["last_settled_at"])
        self.assertNotEqual(completed["current_leaf_message_uuid"], before["current_leaf_message_uuid"])
        self.assertEqual(renamed["last_settled_at"], completed["last_settled_at"])
        self.assertEqual(renamed["current_leaf_message_uuid"], completed["current_leaf_message_uuid"])

    def test_unknown_status_and_explicit_input_are_preserved_not_guessed(self):
        result = parse_conversations([row(live_status="future_status", needs_input=True,
                                         needs_input_kind="permission")], NOW)[CHAT]
        self.assertEqual(result["live_status"], "future_status")
        self.assertIs(result["needs_input"], True)
        self.assertEqual(result["needs_input_kind"], "permission")
        self.assertEqual(parse_conversations([row(workspace_session_id="cse_example123")], NOW)[CHAT]["workspace_session_id"], "cse_example123")

    def test_archived_temporary_and_nonchat_are_excluded(self):
        for changes in ({"is_archived": True}, {"is_temporary": True}, {"platform": "CODE"},
                        {"is_archived": None}, {"is_temporary": None}, {"updated_at": NOW + 99}):
            self.assertEqual(parse_conversations([row(**changes)], NOW), {})

    def test_missing_status_in_any_eligible_row_is_incomplete(self):
        for missing in (("live_status",), ("needs_input",), ("live_status", "needs_input")):
            bad = row(uuid=ACCOUNT, name="PRIVATE TITLE")
            for field in missing:
                del bad[field]
            for rows in ([bad], [row(), bad]):
                with self.subTest(missing=missing, count=len(rows)), self.assertRaises(ProviderRequestError) as failure:
                    parse_conversations(rows, NOW)
                self.assertEqual(failure.exception.reason, "incomplete_status")
                self.assertNotIn("PRIVATE", str(failure.exception))
            bad["is_archived"] = True
            self.assertEqual(parse_conversations([bad], NOW), {})

    def test_partial_account_list_preserves_catalog_and_complete_sibling_observations(self):
        for missing in ("live_status", "needs_input"):
            with self.subTest(missing=missing):
                unknown = row(uuid=ACCOUNT, name="Unconfirmed chat", live_status="running", needs_input=True)
                del unknown[missing]
                active = row(live_status="running", live_status_started_at=NOW - 2)
                observations = parse_conversations([unknown, active], NOW, allow_incomplete=True)
                self.assertEqual(observations[ACCOUNT]["title"], "Unconfirmed chat")
                self.assertEqual(observations[ACCOUNT]["live_status"], "unavailable")
                self.assertIsNone(observations[ACCOUNT]["needs_input"])
                self.assertEqual(observations[CHAT]["live_status"], "running")

    def test_rejects_transcripts_duplicate_ids_bad_status_and_unbounded_lists(self):
        for bad in ({}, [None], [row()] * (MAX_CHATS + 1), [row(), row()],
                    [row(uuid="../secret")], [row(messages=[{"text": "PRIVATE"}])],
                    [row(needs_input="false")], [row(live_status={"private": "body"})]):
            with self.subTest(shape=type(bad).__name__), self.assertRaises(ProviderRequestError) as failure:
                parse_conversations(bad, NOW)
            self.assertNotIn("PRIVATE", str(failure.exception))


class TransportTests(unittest.TestCase):
    class Response(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *args): self.close()

    def test_exact_get_without_proxy_redirect_or_cloudflare_cookies(self):
        route = "/api/organizations/" + ORG + "/chat_conversations?limit=100&is_archived=false&consistency=strong"
        with patch("urllib.request.OpenerDirector.open", return_value=self.Response(b"[]")) as opened:
            self.assertEqual(_read_json(route, ORG, "fixture-session", max_bytes=1024), [])
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, "https://claude.ai" + route)
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.get_header("Cookie"), "sessionKey=fixture-session; lastActiveOrg=" + ORG)
        self.assertLessEqual(opened.call_args.kwargs["timeout"], 5)
        with patch("urllib.request.build_opener") as build:
            build.return_value.open.return_value = self.Response(b"{}")
            _read_json("/api/account", ORG, "fixture", max_bytes=1024)
        self.assertEqual(build.call_args.args[0].proxies, {})
        redirect = next(handler for handler in build.call_args.args if isinstance(handler, RejectRedirects))
        with self.assertRaises(ProviderRequestError):
            redirect.redirect_request(None, None, 302, "", {}, "https://elsewhere.invalid")

    def test_rejects_routes_headers_and_size_changes(self):
        for route in ("https://elsewhere.invalid", "/api/organizations/" + ORG + "/chat_conversations/" + CHAT,
                      "/api/account?extra=true", "/api/account#fragment"):
            with self.assertRaises(ProviderRequestError):
                _read_json(route, ORG, "fixture", max_bytes=100)
        for cookie in ("", "fixture\nsecret", "fixture;other=value"):
            with self.assertRaises(ProviderRequestError):
                _read_json("/api/account", ORG, cookie, max_bytes=100)
        with patch("urllib.request.OpenerDirector.open", return_value=self.Response(b"x" * 101)):
            with self.assertRaises(ProviderRequestError):
                _read_json("/api/account", ORG, "fixture", max_bytes=100)
        with self.assertRaises(ProviderRequestError):
            _read_json("/api/account", ORG, "fixture", max_bytes=MAX_METADATA_BYTES + 1)

    def test_catalog_requires_exact_strong_consistency_and_existing_bounds(self):
        prefix = "/api/organizations/" + ORG + "/chat_conversations?"
        for query in ("limit=100&is_archived=false", "limit=100&is_archived=false&consistency=eventual",
                      "limit=100&is_archived=false&consistency=strong&consistency=eventual",
                      "limit=101&is_archived=false&consistency=strong",
                      "limit=100&is_archived=true&consistency=strong",
                      "limit=100&is_archived=false&consistency=strong&include_messages=true"):
            with self.subTest(query=query), patch("urllib.request.OpenerDirector.open") as opened:
                with self.assertRaises(ProviderRequestError):
                    _read_json(prefix + query, ORG, "fixture", max_bytes=1024)
                opened.assert_not_called()

    def test_rate_limit_and_errors_never_include_remote_body(self):
        error = urllib.error.HTTPError("https://claude.ai", 429, "PRIVATE", {"Retry-After": "600"}, io.BytesIO(b"PRIVATE"))
        with patch("urllib.request.OpenerDirector.open", side_effect=error):
            with self.assertRaises(ProviderRequestError) as failure:
                _read_json("/api/account", ORG, "fixture", max_bytes=100)
        self.assertEqual(failure.exception.status, 429)
        self.assertEqual(failure.exception.retry_after, 600)
        self.assertNotIn("PRIVATE", str(failure.exception))

    def test_account_verification_precedes_chat_read_and_detects_rotation(self):
        with patch("claude_chat_source.credential_revision", return_value="revision"), \
             patch("claude_chat_source._credentials", return_value=(ACCOUNT, ORG, "fixture")), \
             patch("claude_chat_source._read_json", side_effect=[{"uuid": ACCOUNT}, [row()]]) as read:
            result = read_account_chats(now=NOW)
        self.assertEqual(result["account_scope"], hashlib.sha256((ACCOUNT + "\0" + ORG).encode()).hexdigest())
        self.assertEqual(read.call_args_list[0].args[0], "/api/account")
        self.assertEqual(read.call_args_list[1].args[0], "/api/organizations/" + ORG +
                         "/chat_conversations?limit=100&is_archived=false&consistency=strong")
        self.assertEqual(read.call_args_list[1].kwargs["max_bytes"], MAX_METADATA_BYTES)
        with patch("claude_chat_source.credential_revision", return_value="revision"), \
             patch("claude_chat_source._credentials", return_value=(ACCOUNT, ORG, "fixture")), \
             patch("claude_chat_source._read_json", return_value={"uuid": ORG}) as read:
            with self.assertRaises(ProviderRequestError) as failure:
                read_account_chats(now=NOW)
        self.assertEqual(failure.exception.reason, "account_mismatch")
        self.assertEqual(read.call_count, 1)
        with patch("claude_chat_source.credential_revision", side_effect=["before", "after"]), \
             patch("claude_chat_source._credentials", return_value=(ACCOUNT, ORG, "fixture")), \
             patch("claude_chat_source._read_json", side_effect=[{"uuid": ACCOUNT}, [row()]]):
            with self.assertRaises(ProviderRequestError): read_account_chats(now=NOW)

    def test_incomplete_status_is_account_scoped_and_not_a_successful_empty_list(self):
        incomplete = row()
        del incomplete["live_status"]
        del incomplete["needs_input"]
        partial = parse_conversations([incomplete], NOW, allow_incomplete=True)
        for raw, expected in (([incomplete], {"error_code": "incomplete_status", "conversations": partial}),
                              ([], {"conversations": {}})):
            with patch("claude_chat_source.credential_revision", return_value="revision") as revision, \
                 patch("claude_chat_source._credentials", return_value=(ACCOUNT, ORG, "fixture")), \
                 patch("claude_chat_source._read_json", side_effect=[{"uuid": ACCOUNT}, raw]):
                result = read_account_chats(now=NOW)
            scope = hashlib.sha256((ACCOUNT + "\0" + ORG).encode()).hexdigest()
            self.assertEqual(result, {"account_scope": scope, **expected})
            self.assertEqual(revision.call_count, 2)
        with patch("claude_chat_source.credential_revision", side_effect=["before", "after"]), \
             patch("claude_chat_source._credentials", return_value=(ACCOUNT, ORG, "fixture")), \
             patch("claude_chat_source._read_json", side_effect=[{"uuid": ACCOUNT}, [incomplete]]):
            with self.assertRaises(ProviderRequestError) as failure:
                read_account_chats(now=NOW)
        self.assertEqual(failure.exception.reason, "authentication")


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        (self.folder / "config.json").write_text(json.dumps({"lastKnownAccountUuid": ACCOUNT}))
        with sqlite3.connect(self.folder / "Cookies") as connection:
            connection.execute("CREATE TABLE cookies(name TEXT,host_key TEXT,path TEXT,value TEXT,encrypted_value BLOB,expires_utc INTEGER)")
            connection.execute("INSERT INTO cookies VALUES ('sessionKey','.claude.ai','/','fixture-secret',X'',?)",
                (int((NOW + 1000 + 11644473600) * 1e6),))
            connection.execute("INSERT INTO cookies VALUES ('lastActiveOrg','.claude.ai','/',?,X'',0)", (ORG,))

    def test_local_revision_never_reads_keychain_and_changes_with_account_cookie_or_org(self):
        with patch("claude_chat_source._keychain_password", side_effect=AssertionError("no Keychain")):
            before = credential_revision(self.folder)
            self.assertRegex(before, r"^[0-9a-f]{64}$")
            with sqlite3.connect(self.folder / "Cookies") as connection:
                connection.execute("UPDATE cookies SET value='rotated-secret' WHERE name='sessionKey'")
            after = credential_revision(self.folder)
            self.assertNotEqual(before, after)
            (self.folder / "config.json").write_text(json.dumps({"lastKnownAccountUuid": ORG}))
            self.assertNotEqual(after, credential_revision(self.folder))

    def test_existing_session_only_expiry_and_header_validation(self):
        with patch("claude_chat_source._keychain_password", return_value=b"fixture") as keychain:
            result = _credentials(self.folder, NOW)
        self.assertEqual(result, (ACCOUNT, ORG, "fixture-secret"))
        keychain.assert_called_once_with("Claude Safe Storage")
        with patch("claude_chat_source._keychain_password", return_value=b"fixture"):
            with self.assertRaises(ProviderRequestError): _credentials(self.folder, NOW + 1001)
            with sqlite3.connect(self.folder / "Cookies") as connection:
                connection.execute("UPDATE cookies SET value='secret; injected=true' WHERE name='sessionKey'")
            with self.assertRaises(ProviderRequestError): _credentials(self.folder, NOW)

    def test_host_binding_removed_only_in_memory(self):
        with sqlite3.connect(self.folder / "Cookies") as connection:
            connection.execute("UPDATE cookies SET value='',encrypted_value=X'01' WHERE name='sessionKey'")
        with patch("claude_chat_source._keychain_password", return_value=b"fixture"), \
             patch("claude_chat_source._decrypt_chromium", return_value=hashlib.sha256(b".claude.ai").digest() + b"decrypted-fixture"):
            self.assertEqual(_credentials(self.folder, NOW)[2], "decrypted-fixture")


class CachedReaderTests(unittest.TestCase):
    def make_reader(self, fetcher):
        self.now = NOW
        self.revision = "one"
        reader = ClaudeChatAccountReader(fetcher=fetcher, revision_reader=lambda: self.revision, clock=lambda: self.now)
        self.addCleanup(reader.close)
        return reader

    def settle(self, reader):
        for _ in range(100):
            with reader._lock: busy = reader._busy
            if not busy: return
            time.sleep(.005)
        self.fail("reader worker did not settle")

    def test_nonblocking_snapshot_freshness_copies_and_active_cadence(self):
        started, release = threading.Event(), threading.Event()
        def fetch():
            started.set()
            release.wait(2)
            return snapshot(live_status="running", live_status_started_at=NOW - 1)
        reader = self.make_reader(fetch)
        before = time.monotonic()
        first = reader.scan(self.now)
        self.assertLess(time.monotonic() - before, .2)
        self.assertFalse(first["available"])
        self.assertTrue(started.wait(1))
        release.set(); self.settle(reader)
        current = reader.scan(self.now)
        self.assertTrue(current["fresh"])
        self.assertEqual(current["retry_at"], NOW + 5)
        current["conversations"][CHAT]["title"] = "mutated"
        self.assertNotEqual(reader.scan(self.now)["conversations"][CHAT]["title"], "mutated")
        # Prevent another fetch so this checks expiration of the last receipt.
        reader._next_at = NOW + 1000
        self.now += FRESH_SECONDS + .01
        self.assertEqual(reader.scan(self.now)["conversations"], {})
        self.assertFalse(reader.scan(self.now)["available"])

    def test_empty_account_is_available(self):
        reader = self.make_reader(lambda: {"account_scope": SCOPE, "conversations": {}})
        reader.scan(self.now); self.settle(reader)
        current = reader.scan(self.now)
        self.assertTrue(current["available"])
        self.assertEqual(current["conversations"], {})
        self.assertEqual(current["retry_at"], NOW + 10)

    def test_fresh_partial_status_keeps_verified_catalog_and_new_sibling_turn(self):
        missing = row()
        del missing["live_status"], missing["needs_input"]
        active = row(uuid=ACCOUNT, live_status="running", live_status_started_at=NOW - 2)
        data = {"account_scope": SCOPE, "error_code": "incomplete_status",
                "conversations": parse_conversations([missing, active], NOW, allow_incomplete=True)}
        results = iter((snapshot(live_status="running"), data))
        reader = self.make_reader(lambda: next(results))
        reader.scan(self.now); self.settle(reader)
        self.now += 5
        reader.scan(self.now); self.settle(reader)
        current = reader.scan(self.now)
        self.assertTrue(current["fresh"])
        self.assertEqual(current["observed_at"], self.now)
        self.assertEqual(current["error_code"], "incomplete_status")
        self.assertEqual(current["conversations"][CHAT]["live_status"], "unavailable")
        self.assertEqual(current["conversations"][ACCOUNT]["live_status"], "running")
        self.assertEqual(current["retry_at"], self.now + 5)

    def test_incomplete_status_retains_original_receipt_then_recovers_at_normal_cadence(self):
        results = iter((snapshot(live_status="running", live_status_started_at=NOW - 1),
                        {"account_scope": SCOPE, "error_code": "incomplete_status"},
                        snapshot(last_settled_at=NOW + 9, current_leaf_message_uuid=ACCOUNT)))
        reader = self.make_reader(lambda: next(results))
        reader.scan(self.now); self.settle(reader)
        self.now += 5
        reader.scan(self.now); self.settle(reader)
        retained = reader.scan(self.now)
        self.assertTrue(retained["fresh"])
        self.assertEqual(retained["observed_at"], NOW)
        self.assertEqual(retained["conversations"][CHAT]["live_status"], "running")
        self.assertEqual(retained["error_code"], "incomplete_status")
        self.assertEqual(retained["retry_at"], NOW + 10)
        self.now += 5
        reader.scan(self.now); self.settle(reader)
        recovered = reader.scan(self.now)
        self.assertEqual(recovered["observed_at"], NOW + 10)
        self.assertIsNone(recovered["error_code"])
        self.assertIsNone(recovered["conversations"][CHAT]["live_status"])
        self.assertEqual(recovered["retry_at"], NOW + 20)

    def test_repeated_incomplete_status_never_renews_freshness(self):
        value = [snapshot(live_status="running", live_status_started_at=NOW - 1)]
        reader = self.make_reader(lambda: value[0])
        reader.scan(self.now); self.settle(reader)
        value[0] = {"account_scope": SCOPE, "error_code": "incomplete_status"}
        for offset in (5, 10, 15, 20):
            self.now = NOW + offset
            reader.scan(self.now); self.settle(reader)
            result = reader.scan(self.now)
            self.assertEqual(result["observed_at"], NOW)
            self.assertEqual(result["fresh"], offset <= FRESH_SECONDS)
            if offset > FRESH_SECONDS:
                self.assertFalse(result["available"])
                self.assertEqual(result["conversations"], {})
            self.assertEqual(result["retry_at"], self.now + 5)

    def test_incomplete_normalized_helper_packet_uses_same_receipt_guard(self):
        value = [snapshot(live_status="running")]
        reader = self.make_reader(lambda: value[0])
        reader.scan(self.now); self.settle(reader)
        value[0] = snapshot()
        del value[0]["conversations"][CHAT]["needs_input"]
        self.now += 5
        reader.scan(self.now); self.settle(reader)
        result = reader.scan(self.now)
        self.assertEqual(result["error_code"], "incomplete_status")
        self.assertEqual(result["observed_at"], NOW)
        self.assertEqual(result["conversations"][CHAT]["live_status"], "running")
        self.assertEqual(result["retry_at"], NOW + 10)

    def test_initial_incomplete_status_is_unavailable_and_retries_at_idle_cadence(self):
        reader = self.make_reader(lambda: {"account_scope": SCOPE, "error_code": "incomplete_status"})
        reader.scan(self.now); self.settle(reader)
        result = reader.scan(self.now)
        self.assertFalse(result["available"])
        self.assertIsNone(result["observed_at"])
        self.assertEqual(result["conversations"], {})
        self.assertEqual(result["retry_at"], NOW + 10)

    def test_incomplete_status_cannot_retain_another_account_or_rotated_cookie(self):
        for change in ("scope", "cookie"):
            value = [snapshot(live_status="running", live_status_started_at=NOW - 1)]
            reader = self.make_reader(lambda: value[0])
            reader.scan(self.now); self.settle(reader)
            scope = "b" * 64 if change == "scope" else SCOPE
            value[0] = {"account_scope": scope, "error_code": "incomplete_status"}
            if change == "cookie":
                self.revision = "rotated"
            self.now += 5
            reader.scan(self.now); self.settle(reader)
            result = reader.scan(self.now)
            self.assertFalse(result["available"])
            self.assertIsNone(result["observed_at"])
            self.assertEqual(result["conversations"], {})
            value[0] = {"account_scope": scope, "conversations": {}}
            self.now += 10
            reader.scan(self.now); self.settle(reader)
            self.assertTrue(reader.scan(self.now)["available"])
            self.assertEqual(reader.scan(self.now)["conversations"], {})

    def test_incomplete_status_does_not_mask_revocation_or_rate_limit_floor(self):
        for error in ("authentication", "account_mismatch", "access_required"):
            value = [snapshot(live_status="running")]
            reader = self.make_reader(lambda: value[0])
            reader.scan(self.now); self.settle(reader)
            value[0] = {"account_scope": SCOPE, "error_code": "incomplete_status"}
            self.now += 5
            reader.scan(self.now); self.settle(reader)
            value[0] = {"error_code": error}
            self.now += 5
            reader.scan(self.now); self.settle(reader)
            self.assertFalse(reader.scan(self.now)["available"])
            self.assertIsNone(reader.scan(self.now)["observed_at"])
            self.assertEqual(reader.scan(self.now)["conversations"], {})
        value = [snapshot()]
        reader = self.make_reader(lambda: value[0])
        reader.scan(self.now); self.settle(reader)
        reader._rate_floor = 300
        value[0] = {"account_scope": SCOPE, "error_code": "incomplete_status"}
        self.now += 10
        reader.scan(self.now); self.settle(reader)
        self.assertEqual(reader.scan(self.now)["retry_at"], self.now + 300)

    def test_failed_worker_start_releases_slot_and_retries_without_restart(self):
        calls = []
        reader = self.make_reader(lambda: (calls.append(True), snapshot())[1])
        with patch("claude_chat_source.threading.Thread.start", side_effect=RuntimeError("PRIVATE resource error")) as start:
            result = reader.scan(self.now)
            self.assertFalse(reader._busy)
            self.assertFalse(result["available"])
            self.assertEqual(result["error_code"], "unavailable")
            self.assertNotIn("PRIVATE", json.dumps(result))
            self.now += 1
            reader.scan(self.now)
            self.assertEqual(start.call_count, 1)
        self.assertFalse(calls)
        self.now += 30
        reader.scan(self.now); self.settle(reader)
        self.assertEqual(len(calls), 1)
        self.assertTrue(reader.scan(self.now)["available"])

    def test_account_change_clears_rows_and_discards_inflight_old_result(self):
        release = threading.Event()
        reader = self.make_reader(lambda: (release.wait(2), snapshot())[1])
        reader.scan(self.now)
        self.revision = "two"
        self.assertEqual(reader.scan(self.now)["conversations"], {})
        release.set(); self.settle(reader)
        self.assertIsNone(reader._at)
        reader.scan(self.now); self.settle(reader)
        self.assertTrue(reader.scan(self.now)["fresh"])
        self.revision = None
        self.assertFalse(reader.scan(self.now)["available"])
        self.assertEqual(reader.scan(self.now)["conversations"], {})

    def test_429_retry_after_floor_survives_success_and_other_account_rotation(self):
        responses = iter([snapshot(), {"error_code": "rate_limited", "retry_after": 600}, snapshot()])
        reader = self.make_reader(lambda: next(responses))
        reader.scan(self.now); self.settle(reader)
        self.now += 10
        reader.scan(self.now); self.settle(reader)
        self.assertEqual(reader._next_at, self.now + 600)
        self.now += 600
        reader.scan(self.now); self.settle(reader)
        self.assertEqual(reader._next_at, self.now + 600)
        self.assertTrue(reader.scan(self.now)["fresh"])
        self.now += 16
        waiting = reader.scan(self.now)
        self.assertFalse(waiting["fresh"])
        self.assertTrue(waiting["catalog_verified"])
        self.assertIn(CHAT, waiting["catalog"])
        self.revision = None
        self.assertFalse(reader.scan(self.now)["catalog_verified"])
        self.revision = "other"
        switched = reader.scan(self.now)
        self.assertFalse(switched["catalog"] or switched["conversations"])
        self.assertEqual(switched["retry_at"], self.now + 584)


    def test_auth_failures_invalidate_fresh_cache_without_retry_loop(self):
        responses = iter([snapshot(), {"error_code": "authentication"}])
        reader = self.make_reader(lambda: next(responses))
        reader.scan(self.now); self.settle(reader)
        self.now += 10
        reader.scan(self.now); self.settle(reader)
        result = reader.scan(self.now)
        self.assertFalse(result["fresh"])
        self.assertEqual(result["conversations"], {})
        self.assertEqual(result["error_code"], "authentication")
        self.assertEqual(result["retry_at"], self.now + 300)

    def test_close_discards_late_response(self):
        release = threading.Event()
        reader = self.make_reader(lambda: (release.wait(2), snapshot())[1])
        reader.scan(self.now)
        reader.close()
        release.set(); self.settle(reader)
        self.assertFalse(reader.scan(self.now)["available"])
        self.assertEqual(reader.scan(self.now)["conversations"], {})

    def test_helper_errors_are_fixed_and_bounded(self):
        output = io.StringIO()
        with patch("claude_chat_source.read_account_chats", side_effect=RuntimeError("PRIVATE")), contextlib.redirect_stdout(output):
            helper_main()
        self.assertEqual(json.loads(output.getvalue()), {"error_code": "unavailable"})
        with patch("claude_chat_source.read_process", side_effect=ValueError("PRIVATE")) as process:
            self.assertEqual(_fetch_snapshot(), {"error_code": "unavailable"})
        self.assertIn("--read-claude-chats", process.call_args.args[0])
        self.assertLessEqual(process.call_args.kwargs["timeout"], 15)
        self.assertLessEqual(process.call_args.kwargs["max_output"], 512 * 1024)

    def test_unexpected_local_revision_failure_cannot_wedge_worker(self):
        reader = self.make_reader(lambda: snapshot())
        calls = iter(["one", RuntimeError("PRIVATE"), "one", "one", "one"])
        def revision():
            result = next(calls)
            if isinstance(result, Exception): raise result
            return result
        reader._revision_reader = revision
        reader.scan(self.now); self.settle(reader)
        self.assertFalse(reader._busy)
        self.assertIsNone(reader._at)
        reader.scan(self.now); self.settle(reader)
        self.assertTrue(reader.scan(self.now)["fresh"])
        reader._revision_reader = lambda: (_ for _ in ()).throw(RuntimeError("PRIVATE"))
        self.assertFalse(reader.scan(self.now)["fresh"])

    def test_malformed_helper_error_and_huge_retry_hint_are_bounded(self):
        reader = self.make_reader(lambda: {"error_code": {"private": "body"}, "retry_after": 10 ** 1000})
        reader.scan(self.now); self.settle(reader)
        result = reader.scan(self.now)
        self.assertEqual(result["error_code"], "invalid_response")
        self.assertEqual(result["retry_at"], self.now + 30)


if __name__ == "__main__":
    unittest.main()
