"""A remote names-only import stays out of the board's activity and notifications."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from remote_codex_catalog import FILENAME, MAX_AGE, RemoteCodexCatalog, import_recent
from server import Monitor

ONE = "11111111-1111-4111-8111-111111111111"
TWO = "22222222-2222-4222-8222-222222222222"


class RemoteCodexCatalogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.now = int(time.time())

    @staticmethod
    def row(ident, title, host="remote-control:env_test"):
        return dict(id=ident, title=title, hostId=host, kind="codex", status="active",
                    updatedAt=1, summary="EXCLUDED-DATA", cwd="EXCLUDED-PATH")

    @staticmethod
    def payload(*rows, pins=()):
        return dict(schemaVersion=4, pinnedThreads=list(pins), threads=list(rows))

    def test_cli_monitor_snapshot_refresh_duplicate_local_review_expiry_and_clear(self):
        source = self.payload(self.row(ONE, "Remote first"), self.row(TWO, "Remote second"),
                              self.row(ONE, "Local duplicate", "local"), pins=[self.row(ONE, "Remote first")])
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / "remote_codex_catalog.py"),
                               "--data-dir", str(self.directory), "--captured-at", str(self.now)],
                              input=json.dumps(source), capture_output=True, text=True, check=True)
        self.assertIn("2 remote", proc.stdout)
        destination = self.directory / FILENAME
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("EXCLUDED", destination.read_text())
        self.assertNotIn("env_test", destination.read_text())
        monitor = Monitor(self.directory, codex_root=self.directory / "codex",
                          claude_root=self.directory / "claude")
        self.addCleanup(monitor.store.close)
        snap = monitor.snapshot()
        self.assertEqual([r["id"] for r in snap["sidebar_chats"]], [ONE, TWO])
        self.assertTrue(all(not r["can_open"] and "status" not in r for r in snap["sidebar_chats"]))
        self.assertEqual((snap["attention_count"],snap["saved_count"],len(snap["sessions"])),(0,0,0))
        monitor.store.apply([dict(id=ONE, provider="codex", title="Local known lifecycle", status="ready",
                                  updated_at=time.time(), event_id="local-event", can_open=True)])
        self.assertEqual([r["id"] for r in monitor.snapshot()["sidebar_chats"]], [TWO])
        row = monitor.store.get("codex:" + ONE)
        monitor.store.review(row["key"], row["event_id"])
        self.assertEqual([r["id"] for r in monitor.snapshot()["sidebar_chats"]], [TWO])
        import_recent(self.directory,self.payload(self.row(TWO, "Updated name")),self.now)
        self.assertEqual(monitor.snapshot()["sidebar_chats"][0]["title"], "Updated name")
        self.assertFalse(monitor.remote_catalog.rows(self.now + MAX_AGE))
        destination.unlink()
        self.assertNotIn("sidebar_chats", monitor.snapshot())

    def test_rejects_conflicts_future_times_unsafe_files_and_store_profile(self):
        source = self.payload(self.row(ONE,"one"),self.row(ONE,"two","remote-control:env_second"),
                              self.row(TWO,"valid"))
        self.assertEqual(import_recent(self.directory,source,self.now), 1)
        reader = RemoteCodexCatalog(self.directory)
        self.assertEqual([r["id"] for r in reader.rows(self.now)], [TWO])
        with self.assertRaises(ValueError):
            import_recent(self.directory,source,self.now+60,now=self.now)
        file = self.directory / FILENAME
        file.chmod(0o644)
        self.assertFalse(reader.rows(self.now))
        file.unlink()
        outside = self.directory / "elsewhere"
        outside.write_text("leave intact")
        file.symlink_to(outside)
        self.assertFalse(reader.rows(self.now))
        with self.assertRaises(ValueError):
            import_recent(self.directory,source,self.now)
        self.assertEqual(outside.read_text(),"leave intact")
        preview = Monitor(self.directory, sandbox=True, store_profile=True, codex_root=self.directory / "codex",
                          claude_root=self.directory / "claude", claude_desktop_root=self.directory / "desktop",
                          source_grants=dict.fromkeys(("codex","claude","claude_desktop"), False))
        self.addCleanup(preview.store.close)
        self.assertIsNone(preview.remote_catalog)
