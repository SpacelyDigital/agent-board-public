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
                source = ClaudeProjectSource()
                rows = [{"id": "fixture", "project_status_observed_at": 100}]
                outcome = ((rows, {"available": True, "_retry_after": 90}) if partial else
                           ProjectUnavailable("Temporarily limited.", retry_after=90))
                with patch("claude_project_source._fetch", side_effect=[outcome, ([], {"available": True})]) as fetch:
                    self.assertEqual(source.scan(100, 0)[0], rows if partial else [])
                    self.assertEqual(source.scan(175, 0)[0], rows if partial else [])
                    self.assertEqual(fetch.call_count, 1)
                    self.assertEqual(source.scan(190, 0)[0], [])
                    self.assertEqual(fetch.call_count, 2)

    def test_discovery_progress_survives_a_failed_poll(self):
        source = ClaudeProjectSource()
        progress = {"_root_checks": {"fixture": {"thread": 100}},
                    "_timeline_cursors": {"fixture": "opaque-page"}}
        with patch("claude_project_source._fetch", side_effect=[([], progress),
                   ProjectUnavailable("Temporarily unavailable."), ([], {"available": True})]) as fetch:
            for at in (100, 115, 130):
                source.scan(at, 0)
            self.assertEqual(fetch.call_args.args[-1]["__project_scan__"], progress)
