"""Exercise new desktop identities through native receipts and the running collector's HTTP API."""

import http.client
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import quote
from uuid import UUID

import server


class DesktopCatalogCapacityTests(unittest.TestCase):
    LAUNCH = "ABCDEF12-3456-4789-8123-123456789ABC"
    TOKEN = "a" * 64

    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.folder = Path(fixture.name).resolve()
        token = self.folder / (".collector-access-" + self.LAUNCH)
        token.write_text(self.TOKEN)
        token.chmod(0o600)
        self.lease = server.NativeLaunchFiles(self.folder, self.LAUNCH, token, self.TOKEN, parent_lifetime=True)
        self.addCleanup(self.lease.cleanup)
        self.paths = {provider: self.folder / (provider + "-chat-status-" + self.LAUNCH + ".json")
                      for provider in ("claude", "chatgpt")}
        claude = server.ClaudeDesktopChatSource(self.lease, self.paths["claude"], self.LAUNCH)
        chatgpt = server.ChatGPTDesktopChatSource(self.lease, self.paths["chatgpt"], self.LAUNCH)
        with patch.object(server, "CodexSource"), patch.object(server, "ClaudeSource"):
            self.monitor = server.Monitor(self.folder, claude_chat_source=claude, chatgpt_chat_source=chatgpt,
                                          source_grants={"codex": False, "claude": False, "claude_desktop": False})
        self.monitor.sources = []
        self.addCleanup(self.monitor.store.close)
        self.http = server.BoardHTTPServer(("127.0.0.1", 0), server.Handler)
        self.http.monitor = self.monitor
        self.http.access_token = self.TOKEN
        thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        def close_http():
            self.http.shutdown()
            self.http.server_close()
            thread.join(2)

        self.addCleanup(close_http)

    @staticmethod
    def row(number, status="listed", *, title=None):
        return {"id": str(UUID(int=number)), "title": title or f"Disposable desktop chat {number}", "status": status}

    def publish(self, provider, rows):
        receipt = json.dumps({"observed_at": time.time(), "chats": rows}, ensure_ascii=False).encode()
        staged = self.folder / (provider + "-staged")
        staged.write_bytes(receipt)
        staged.chmod(0o600)
        staged.replace(self.paths[provider])
        return len(receipt)

    def request(self, path="/api/state", *, open_key=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)
        headers = {"X-Agent-Board-Access": self.TOKEN}
        try:
            if open_key is None:
                connection.request("GET", path, headers=headers)
            else:
                headers["X-Agent-Board-Token"] = self.monitor.token
                connection.request("POST", "/api/sessions/" + quote(open_key, safe="") + "/open",
                                   body=b"", headers=headers)
            response = connection.getresponse()
            return response.status, json.load(response)
        finally:
            connection.close()

    def state(self):
        status, board = self.request()
        self.assertEqual(status, 200)
        return board

    def test_births_after_reader_start_are_published_without_displacing_live_rows(self):
        live_id = self.row(1, "cooking")["id"]
        live_key = "desktop_chat:" + live_id
        self.publish("claude", [self.row(1, "cooking")])
        self.publish("chatgpt", [])
        self.monitor.scan()
        initial = self.state()
        self.assertEqual([(row["provider"], row["id"]) for row in initial["sessions"]], [("claude", live_key)])
        self.assertFalse(initial.get("sidebar_chats"))
        self.assertEqual(initial["saved_count"], 0)

        claude_births = [self.row(i, title=f"Chat {i} " + "雪🌿" * 75) for i in range(100, 220)]
        chatgpt_births = [self.row(i) for i in range(100, 180)]
        project = {"id": "project:chan_fixture:thread:cmsg_fixture", "title": "Working project", "status": "index_working"}
        self.assertGreater(self.publish("claude", [self.row(1, "cooking"), project, *claude_births]), 65_536)
        self.publish("chatgpt", chatgpt_births)
        self.monitor.scan()

        board = self.state()
        catalog = {(row["provider"], row["id"]) for row in board["sidebar_chats"]}
        expected = {(provider, "desktop_chat:" + row["id"])
                    for provider, rows in (("claude", claude_births), ("chatgpt", chatgpt_births))
                    for row in rows}
        self.assertEqual(catalog, expected)
        self.assertEqual(len(catalog), 200)
        self.assertEqual(len(board["sidebar_chats"]), len(catalog))
        self.assertEqual({row["id"] for row in board["sessions"]}, {live_key, project["id"]})
        self.assertTrue(all(row["status"] == "cooking" for row in board["sessions"]))
        self.assertEqual(board["attention_count"], 0)
        self.assertEqual(board["saved_count"], 0)
        last = claude_births[-1]["id"]
        key = "claude:desktop_chat:" + last
        status, link = self.request(open_key=key)
        self.assertEqual(status, 200)
        self.assertEqual(link["native_open_url"], "https://claude.ai/chat/" + last)

        self.publish("claude", [self.row(1, "cooking"), project])
        self.monitor.scan()
        self.assertEqual(self.request(open_key=key)[0], 404)
        self.assertEqual({row["provider"] for row in self.state()["sidebar_chats"]}, {"chatgpt"})
        self.assertEqual(self.state()["saved_count"], 0)

    def test_overlapping_large_catalogs_keep_provider_scope_and_validate_the_bound(self):
        # These two providers can expose the same UUID. Their scoped keys stay distinct.
        # Exercise both the increased receipt bound and the combined SQLite lookup.
        rows = [self.row(i) for i in range(1, 513)]
        self.publish("claude", rows)
        self.publish("chatgpt", rows)
        self.monitor.scan()
        board = self.state()
        pairs = {(row["provider"], row["id"]) for row in board["sidebar_chats"]}
        self.assertEqual(len(pairs), 1024)
        self.assertEqual(len(board["sidebar_chats"]), len(pairs))
        self.assertFalse(board["sessions"] or board["background"] or board["attention_count"] or board["saved_count"])

        # One over-cap provider receipt fails closed without suppressing the other.
        self.publish("claude", [self.row(i) for i in range(1, server.DesktopChatSource.MAX_CHATS + 2)])
        self.monitor.scan()
        catalog = self.state()["sidebar_chats"]
        self.assertEqual(len(catalog), 512)
        self.assertTrue(all(row["provider"] == "chatgpt" for row in catalog))


if __name__ == "__main__":
    unittest.main()
