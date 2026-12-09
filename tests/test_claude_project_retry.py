import unittest
from unittest.mock import patch

from claude_project_source import ClaudeProjectSource, ProjectUnavailable, _Client
from privacy_network import ProviderRequestError


class ClaudeProjectRetryTests(unittest.TestCase):
    def test_rate_limit_stops_follow_up_requests_in_the_same_scan(self):
        client = _Client("test-token")
        route = "/v1/code/channels?scope=all"
        with patch("claude_project_source.time.monotonic", side_effect=[5, 5, 6, 96]), patch(
            "claude_project_source.read_provider_json",
            side_effect=[ProviderRequestError("http", 429, retry_after=90), {"data": []}],
        ) as read:
            with self.assertRaises(ProjectUnavailable) as limited:
                client.get(route)
            self.assertEqual(limited.exception.retry_after, 90)
            with self.assertRaises(ProjectUnavailable) as deferred:
                client.get(route)
            self.assertEqual(deferred.exception.retry_after, 89)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(client.get(route), {"data": []})
            self.assertEqual(read.call_count, 2)

    def test_rate_limit_defers_later_scans_for_partial_and_total_failures(self):
        for partial in (True, False):
            with self.subTest(partial=partial):
                source = ClaudeProjectSource(revision_reader=lambda: "fixture")
                rows = [{"id": "fixture", "project_status_observed_at": 100}]
                outcome = ((rows, {"available": True, "_retry_after": 90}) if partial else
                           ProjectUnavailable("Temporarily limited.", retry_after=90))
                with patch("claude_project_source._fetch", side_effect=[outcome, ([], {"available": True})]) as fetch:
                    self.assertEqual(source.scan(100, 0)[0], rows if partial else [])
                    expired_rows, health = source.scan(175, 0)
                    self.assertEqual(expired_rows, [])
                    self.assertFalse(health["available"])
                    self.assertEqual(fetch.call_count, 1)
                    self.assertEqual(source.scan(190, 0)[0], [])
                    self.assertEqual(fetch.call_count, 2)

    def test_workspace_change_during_retry_hides_old_titles_and_keeps_retry_deadline(self):
        current = ["one"]
        source = ClaudeProjectSource(revision_reader=lambda: current[0])
        old = ([{"id": "project:fixture", "title": "Private"}], {"available": True, "_retry_after": 600,
                "_account_scope": "a"*64})
        new = ([], {"available": True, "_account_scope": "b"*64})
        with patch("claude_project_source._fetch", side_effect=[old, new]) as fetch:
            self.assertTrue(source.scan(100, 0)[0])
            current[0] = "two"
            rows, health = source.scan(105, 0)
            self.assertFalse(rows or health.get("_account_scope") or health["available"])
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(source.scan(700, 0), new)
            self.assertEqual(fetch.call_args.args[-1]["__project_scan__"], {})

    def test_discovery_progress_survives_a_failed_poll(self):
        source = ClaudeProjectSource(revision_reader=lambda: "fixture")
        progress = {"_root_checks": {"fixture": {"thread": 100}},
                    "_timeline_cursors": {"fixture": "opaque-page"}}
        with patch("claude_project_source._fetch", side_effect=[([], progress),
                   ProjectUnavailable("Temporarily unavailable."), ([], {"available": True})]) as fetch:
            for at in (100, 115, 130):
                source.scan(at, 0)
            self.assertEqual(fetch.call_args.args[-1]["__project_scan__"], progress)
