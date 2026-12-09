"""Exercise a host-side publisher and the direct dashboard using disposable provider databases."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from codex_host_presence import FILENAME, SourceDatabase, inventory, write_feed
from codex_host_reader import CONFIG, FRESH_SECONDS, OFFLINE_SECONDS, _validate_feed
from server import Monitor


class CodexHostTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.codex=self.root/"codex"
        self.shared=self.root/"shared"
        self.data=self.root/"board"
        for p in (self.codex,self.shared,self.data):
            p.mkdir(mode=0o700)
        self.state=self.codex/"state_5.sqlite"
        self.history=self.codex/"thread_history_1.sqlite"
        with sqlite3.connect(self.state) as db:
            db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY,title,updated_at,archived,agent_path,thread_source)")
            db.execute("CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id)")
        with sqlite3.connect(self.history) as db:
            db.execute("CREATE TABLE thread_turns(thread_id,status,started_at,completed_at,turn_id,root_turn_id,rollout_ordinal)")
            db.execute("CREATE UNIQUE INDEX idx_thread_turns_page ON thread_turns(thread_id,rollout_ordinal)")
        self.monitor=Monitor(self.data,codex_root=self.root/"no-local-codex",claude_root=self.root/"no-local-claude")
        self.addCleanup(self.monitor.store.close)
        self.config=self.data/CONFIG
        self.config.write_text(json.dumps({"folder":str(self.shared)}))
        self.config.chmod(0o600)
        self.host=self.monitor.host_reader

    def add(self,label,active=True):
        ident=str(uuid.uuid4())
        with sqlite3.connect(self.state) as db:
            db.execute("INSERT INTO threads VALUES(?,?,?,0,NULL,'user')",(ident,label,int(time.time())))
        if active:
            with sqlite3.connect(self.history) as db:
                db.execute("INSERT INTO thread_turns VALUES(?,'inProgress',?,NULL,?,NULL,1)",
                           (ident,int(time.time())-1,str(uuid.uuid4())))
        return ident

    def publisher(self,*extra):
        return [sys.executable,str(Path(__file__).resolve().parents[1]/"codex_host_presence.py"),
                "--shared-folder",str(self.shared),"--codex-root",str(self.codex),
                "--host-label","Test PC","--interval","1",*extra]

    def test_resident_publisher_discovers_unknown_thread_and_updates_running_dashboard(self):
        proc=subprocess.Popen(self.publisher(),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        def stop():
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
        self.addCleanup(stop)
        deadline=time.monotonic()+6
        while not (self.shared/FILENAME).exists() and time.monotonic()<deadline: time.sleep(.05)
        self.assertEqual(json.loads((self.shared/FILENAME).read_text())["threads"],[])
        ident=self.add("New remote work")
        def observe(group):
            deadline=time.monotonic()+6
            while time.monotonic()<deadline:
                self.host.refresh()
                snap=self.monitor.snapshot()
                matches=[r for r in snap.get(group,[]) if r["id"]==ident]
                if matches: return matches,snap
                time.sleep(.1)
            self.fail("The remote dashboard did not refresh.")
        rows,snap=observe("sessions")
        self.assertEqual(len(rows),1)
        working=rows[0]
        self.assertEqual((working["status"],working["project"],working["title"]),("cooking","Test PC","New remote work"))
        self.assertFalse(working["notification_eligible"] or working["can_open"])
        self.assertFalse(snap["attention_count"])
        self.assertFalse(any(r["id"]==ident for r in snap.get("sidebar_chats",[])))
        with sqlite3.connect(self.history) as db:
            db.execute("UPDATE thread_turns SET status='completed',completed_at=? WHERE thread_id=?",(int(time.time()),ident))
        rows,snap=observe("sidebar_chats")
        self.assertEqual(len(rows),1)
        self.assertFalse(any(r["id"]==ident for r in snap["sessions"]))
        self.assertFalse(snap["attention_count"])
        self.config.unlink()
        self.host.refresh()
        self.assertFalse(self.host.rows(time.time())[0])

    def test_missing_invalid_future_and_expired_host_stay_visible_until_disconnect(self):
        def check(detail):
            snap = self.monitor.snapshot()
            source, = [item for item in snap["sources"] if item["id"] == "remote_codex_host"]
            self.assertFalse(source["available"])
            self.assertIn(detail, source["detail"])
            self.assertFalse(any(row.get("source_kind") == "remote_codex_host" for row in snap["sessions"]))
            return source

        self.host.refresh()
        check("could not be read")
        self.add("Working")
        subprocess.run(self.publisher("--once"), check=True)
        target = self.shared / FILENAME
        good = json.loads(target.read_text())
        with patch("codex_host_reader._validate_feed", wraps=_validate_feed) as decode:
            self.host.refresh()
            for _ in range(4):
                self.host.refresh()
            self.assertEqual(decode.call_count, 1)
            self.assertTrue(self.host.rows(time.time())[0][0].get("status") == "cooking")
        self.shared.rename(self.root / "gone")
        self.host.refresh()
        gone = check("could not be read")
        self.assertEqual(gone["name"], "Codex on Test PC")
        self.assertEqual(gone["last_seen"], good["captured_at"])
        (self.root / "gone").rename(self.shared)
        target.write_text("{")
        self.host.refresh()
        check("invalid Codex host feed")
        good["captured_at"] = int(time.time()) + 120
        write_feed(self.shared, good)
        self.host.refresh()
        self.assertIsNone(check("future")["last_seen"])
        good["captured_at"] = int(time.time()) - OFFLINE_SECONDS - 1
        good["threads"][0].pop("working_since")
        write_feed(self.shared, good)
        self.host.refresh()
        check("expired")
        self.config.write_text("null")
        self.host.refresh()
        check("selection is invalid")
        self.config.unlink()
        self.host.refresh()
        self.assertFalse(any(row["id"] == "remote_codex_host" for row in self.monitor.snapshot()["sources"]))

    def test_paginated_equal_times_and_read_only_busy_database_recovery(self):
        ids=[str(uuid.uuid4()) for _ in range(410)]
        stamp=int(time.time())
        with sqlite3.connect(self.state) as db:
            db.executemany("INSERT INTO threads VALUES(?,?,?,0,NULL,'user')",
                           [(ident,"Paged "+str(i),stamp) for i,ident in enumerate(ids)])
        before=self.state.read_bytes()
        actual,truncated=inventory(self.codex,stamp+1)
        self.assertFalse(truncated)
        self.assertEqual({r["id"] for r in actual},set(ids))
        self.assertEqual(self.state.read_bytes(),before)
        self.assertFalse(any(self.codex.glob("*-wal")))
        self.assertFalse(any(self.codex.glob("*-shm")))
        # An exclusive writer (including a Windows-sharing conflict) must
        # never be worked around by opening the source with write privileges.
        with sqlite3.connect(self.state) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            writer.execute("UPDATE threads SET title=title||' (uncommitted)' WHERE id=?",(ids[0],))
            locked=subprocess.run(self.publisher("--once"),check=False)
            self.assertNotEqual(locked.returncode,0)
            self.assertFalse(json.loads((self.shared/FILENAME).read_text())["available"])
            writer.rollback()
        subprocess.run(self.publisher("--once"),check=True)
        self.host.refresh()
        restored,health=self.host.rows(time.time())
        self.assertTrue(health["available"])
        self.assertEqual({r["id"] for r in restored},set(ids))

    def test_cleanly_closed_wal_never_creates_sidecars_and_rejects_checkpoint_race(self):
        self.add("Existing")
        for path in (self.state,self.history):
            writer=sqlite3.connect(path)
            writer.execute("PRAGMA journal_mode=WAL")
            writer.close()
        before={p.name:p.read_bytes() for p in self.codex.iterdir()}
        for _ in range(4):
            self.assertEqual(len(inventory(self.codex,time.time())[0]),1)
        self.assertEqual(before,{p.name:p.read_bytes() for p in self.codex.iterdir()})
        reader=SourceDatabase(self.codex,"state_5.sqlite")
        with sqlite3.connect(self.state) as writer:
            writer.execute("UPDATE threads SET title='Changed while reading'")
        with self.assertRaises(ValueError):
            reader.close()

    def test_recency_exclusions_untrusted_or_stale_source_and_local_precedence(self):
        good=self.add("Working")
        child=self.add("Child")
        archived=self.add("Archived")
        missing=self.add("No turn",active=False)
        stale=self.add("Old work")
        with sqlite3.connect(self.state) as db:
            db.execute("INSERT INTO thread_spawn_edges VALUES(?,?)",(good,child))
            db.execute("UPDATE threads SET archived=1 WHERE id=?",(archived,))
            db.execute("UPDATE threads SET updated_at=? WHERE id=?",(time.time()-600,stale))
        rows,_=inventory(self.codex,time.time())
        self.assertEqual({r["id"] for r in rows},{good,stale,missing})
        self.assertEqual([r["id"] for r in rows if "working_since" in r],[good])
        subprocess.run(self.publisher("--once"),check=True)
        self.host.refresh()
        expired,health=self.host.rows(time.time()+FRESH_SECONDS+2)
        self.assertFalse(health["available"])
        self.assertTrue(all("status" not in r for r in expired))
        self.monitor.store.apply([dict(provider="codex",id=good,title="Local lifecycle",
             can_open=True,status="cooking",updated_at=time.time(),event_id="local")])
        current=self.monitor.snapshot()
        self.assertEqual([r["title"] for r in current["sessions"] if r["id"]==good],["Local lifecycle"])
        path=self.shared/FILENAME
        path.unlink()
        path.symlink_to(self.config)
        self.host.refresh()
        self.assertFalse(self.host.rows(time.time())[0])
        with self.assertRaises(ValueError):
            write_feed(self.shared,{"test": 1})
