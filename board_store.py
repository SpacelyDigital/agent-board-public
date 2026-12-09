"""The board owns acknowledgements, never the providers' conversations."""

import hashlib
import fcntl
import json
import math
import re
import os
import shutil
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from chat_links import DESKTOP_CHAT_ID, DESKTOP_CHAT_ID_PREFIX

STATUSES = {"cooking", "needs_you", "ready", "disconnected"}
CHATGPT_WINDOW_ID = re.compile(r"window:[0-9a-f]{32}\Z")
OBSERVATION_PERSIST_SECONDS = 60
HISTORY_PAGE_SIZE = 100
SAVED_PROJECT_ID = re.compile(r"project:chan_[A-Za-z0-9_]{6,120}(?::thread:cmsg_[A-Za-z0-9_]{6,120})?\Z")


def saved_desktop_identity(provider, ident):
    if provider not in ("chatgpt", "claude") or not isinstance(ident, str):
        return False
    if ident.startswith(DESKTOP_CHAT_ID_PREFIX):
        return DESKTOP_CHAT_ID.fullmatch(ident[len(DESKTOP_CHAT_ID_PREFIX):]) is not None
    return provider == "claude" and SAVED_PROJECT_ID.fullmatch(ident) is not None


def valid_desktop_chat_id(provider, ident):
    return isinstance(ident, str) and (
        DESKTOP_CHAT_ID.fullmatch(ident) is not None
        or provider == "chatgpt" and CHATGPT_WINDOW_ID.fullmatch(ident) is not None)


class Conflict(Exception):
    pass


class BoardStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._db = None
        self._saved_count_cache = None
        self._closed = False
        self._observed_at = {}
        self._pending_observations = {}
        self._pending_codex_activity = {}
        self._last_freshness_checkpoint = None
        self.recovery_notice = None
        # Independent app launches must not both quarantine the same database.
        with self._initialization_lock():
            self._private_database_files()
            try:
                try:
                    self._initialize()
                except sqlite3.DatabaseError as exc:
                    self._close_connection()
                    # Busy/full/permission/IO failures do not mean that owner
                    # data is corrupt. Only explicit corruption permits recovery.
                    if getattr(exc, "sqlite_errorcode", 0) & 0xff not in (11, 26):
                        raise
                    self._recover_corrupt_database()
                    self._initialize()
                if hasattr(self._db, "setconfig") and hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
                    self._db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, False)
                self._retire_legacy_chatgpt_windows()
                with self.connect() as db:
                    self._observed_at.update(db.execute("SELECT key, observed_at FROM session_freshness"))
            except BaseException:
                self._close_connection()
                raise

    def _retire_legacy_chatgpt_windows(self):
        """Keep pre-verification window observations without replaying their alerts."""
        marker = "chatgpt_provider_identity_v2"
        with self.connect() as db:
            if db.execute("SELECT 1 FROM metadata WHERE key=?", (marker,)).fetchone():
                return
            rows = [row for row in db.execute("SELECT * FROM sessions WHERE provider='chatgpt'")
                    if row["id"].startswith(DESKTOP_CHAT_ID_PREFIX)
                    and CHATGPT_WINDOW_ID.fullmatch(row["id"][len(DESKTOP_CHAT_ID_PREFIX):])
                    and self._extra(row["extra"]).get("source_kind") == "desktop_chat"]
            if rows:
                # These IDs were created from a window and title, without proof
                # of the selected product. They cannot safely be merged by title.
                recovery = self._new_recovery_directory()
                backup_path = recovery / "board-before-chat-identity-repair.sqlite3"
                descriptor = os.open(backup_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                os.close(descriptor)
                backup = sqlite3.connect(backup_path)
                try:
                    db.backup(backup)
                finally:
                    backup.close()
                for row in rows:
                    extra = self._extra(row["extra"])
                    extra["legacy_identity_unverified"] = True
                    db.execute("UPDATE sessions SET extra=? WHERE key=?", (json.dumps(extra), row["key"]))
            db.execute("INSERT INTO metadata VALUES (?,?)", (marker, str(time.time())))

    @contextmanager
    def _initialization_lock(self):
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(self.path.parent / ".board-initialize.lock", flags, 0o600)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise PermissionError("The board initialization lock is not a private regular file.")
            os.fchmod(descriptor, 0o600)
            # A second process may be starting or recovering the same board. A
            # deadline avoids an indefinite launch hang if that process stalls.
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Another Agent Board process is initializing the local database. Retry after it exits.")
                    time.sleep(0.05)
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def _private_database_files(self):
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.path) + suffix)
            flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            if not suffix:
                flags |= os.O_CREAT
            try:
                descriptor = os.open(path, flags, 0o600)
            except FileNotFoundError:
                if suffix:
                    continue
                raise
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                    raise PermissionError("The board database must be your own regular private file.")
                os.fchmod(descriptor, 0o600)
            finally:
                os.close(descriptor)

    def _new_recovery_directory(self):
        recovery_root = self.path.parent / "recovery"
        recovery_root.mkdir(mode=0o700, exist_ok=True)
        info = recovery_root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise PermissionError("The board recovery directory must be your own private directory.")
        os.chmod(recovery_root, 0o700)
        recovery = recovery_root / (datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])
        recovery.mkdir(mode=0o700)
        return recovery

    def _recover_corrupt_database(self):
        self._close_connection()
        recovery = self._new_recovery_directory()
        copies = recovery / "copies"
        copies.mkdir(mode=0o700)
        originals = [Path(str(self.path) + suffix) for suffix in ("", "-wal", "-shm")
                     if Path(str(self.path) + suffix).exists()]
        versions = {}
        for original in originals:
            before = original.stat()
            versions[original] = (before.st_ino, before.st_size, before.st_mtime_ns)
            destination = copies / original.name
            with original.open("rb") as source, destination.open("xb") as target:
                os.fchmod(target.fileno(), 0o600)
                shutil.copyfileobj(source, target)
                target.flush()
                os.fsync(target.fileno())
        for original, version in versions.items():
            after = original.stat()
            if (after.st_ino, after.st_size, after.st_mtime_ns) != version:
                raise OSError("The damaged database changed during recovery. The original files were not replaced.")
        replacement = recovery / "replacement.sqlite3"
        replacement_store = BoardStore(replacement)
        notice = ("The local board database was damaged. A new board was created, and the original files "
                  f"were preserved at {recovery}. Reviewed and renamed states may need to be restored from a backup.")
        try:
            with replacement_store.connect() as db:
                db.execute("INSERT OR REPLACE INTO metadata VALUES ('recovery_notice', ?)", (notice,))
        finally:
            # Flush and close the replacement WAL before moving its main file.
            replacement_store.close()
        moved = []
        try:
            for original in originals:
                destination = recovery / original.name
                os.replace(original, destination)
                moved.append((original, destination))
            os.replace(replacement, self.path)
        except OSError:
            # Completed copies remain available even if restoring a moved file
            # also fails. Never open a fresh board after an incomplete recovery.
            for original, destination in reversed(moved):
                os.replace(destination, original)
            raise

    @staticmethod
    def _extra(value):
        try:
            result = json.loads(value)
            if not isinstance(result, dict):
                return {}
            normalized = BoardStore._normalize_extra(result)
            revision = BoardStore._history_revision(result.get("history_revision"))
            if revision:
                normalized["history_revision"] = revision
            if result.get("codex_live_turn") is True:
                normalized["codex_live_turn"] = True
            attention = result.get("attention_since")
            if BoardStore._finite_number(attention):
                normalized["attention_since"] = attention
            # This binding is assigned only by apply after verified reply
            # evidence. Decode it from owned stored state, but never accept it
            # through _normalize_extra on a new source observation.
            reply_event = result.get("project_reply_event")
            reply_id = normalized.get("project_reply_id")
            if (normalized.get("source_kind") == "project" and normalized.get("project_role") == "thread"
                    and isinstance(reply_id, str) and re.fullmatch(r"cmsg_[A-Za-z0-9_]{6,120}", reply_id)
                    and isinstance(reply_event, str) and re.fullmatch(r"[0-9a-f]{24}", reply_event)):
                normalized["project_reply_event"] = reply_event
                if type(result.get("project_reply_identity_version")) is int and result["project_reply_identity_version"] == 1:
                    normalized["project_reply_identity_version"] = 1
                if result.get("project_reply_baseline") == "legacy_resolved_review":
                    normalized["project_reply_baseline"] = "legacy_resolved_review"
            return normalized
        except (ValueError, TypeError, RecursionError):
            return {}

    def _initialize(self):
        with self.connect() as db:
            # Confirm structural integrity before schema creation or migration
            # can modify a damaged owner database.
            check = db.execute("PRAGMA quick_check(1)").fetchone()
            if check is None or check[0] != "ok":
                failure = sqlite3.DatabaseError("The local board database failed its integrity check.")
                failure.sqlite_errorcode = 11
                raise failure
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS desktop_visits (
                    provider TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, last_seen REAL NOT NULL,
                    PRIMARY KEY (provider, id));
                CREATE TABLE IF NOT EXISTS background_sessions (
                    key TEXT PRIMARY KEY, reason TEXT NOT NULL, added_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS session_freshness (
                    key TEXT PRIMARY KEY, observed_at REAL NOT NULL
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS transcript_checkpoints (
                    key TEXT PRIMARY KEY, revision TEXT NOT NULL
                ) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS session_preferences (
                    key TEXT PRIMARY KEY, title_override TEXT,
                    placement TEXT NOT NULL DEFAULT 'auto',
                    snoozed_until REAL NOT NULL DEFAULT 0, snoozed_event TEXT
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    key TEXT PRIMARY KEY, provider TEXT NOT NULL, id TEXT NOT NULL,
                    title TEXT NOT NULL, cwd TEXT NOT NULL, status TEXT NOT NULL,
                    detail TEXT NOT NULL, started_at REAL, updated_at REAL NOT NULL,
                    observed_at REAL NOT NULL, event_id TEXT NOT NULL,
                    reviewed_event TEXT, reviewed_at REAL, can_open INTEGER NOT NULL,
                    extra TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS sessions_saved_desktop_ids
                ON sessions(provider, id) WHERE id GLOB 'desktop_chat:*' OR id GLOB 'project:*';
                CREATE INDEX IF NOT EXISTS sessions_reviewed_order
                ON sessions(COALESCE(reviewed_at, 0) DESC, key DESC)
                WHERE reviewed_event = event_id;
            """)
            activated = db.execute("SELECT value FROM metadata WHERE key='activated_at'").fetchone()
            if activated is None:
                self.activated_at = time.time()
                db.execute("INSERT INTO metadata VALUES ('activated_at', ?)", (str(self.activated_at),))
            else:
                try:
                    self.activated_at = float(activated[0])
                    valid = math.isfinite(self.activated_at) and self.activated_at >= 0
                except (TypeError, ValueError, OverflowError):
                    valid = False
                if not valid:
                    # Repair only the invalid discovery timestamp. Existing
                    # chats/preferences remain intact, with a complete backup.
                    recovery = self._new_recovery_directory()
                    backup_path = recovery / "board-before-metadata-repair.sqlite3"
                    descriptor = os.open(backup_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                    os.close(descriptor)
                    backup = sqlite3.connect(backup_path)
                    try:
                        db.backup(backup)
                    finally:
                        backup.close()
                    self.activated_at = time.time()
                    notice = ("The board's saved start time was invalid and has been reset. Existing chats and "
                              f"preferences were kept, and a local database backup was preserved at {backup_path}.")
                    old_notice = db.execute("SELECT value FROM metadata WHERE key='recovery_notice'").fetchone()
                    if old_notice and isinstance(old_notice[0], str):
                        notice = old_notice[0] + " " + notice
                    db.execute("UPDATE metadata SET value=? WHERE key='activated_at'", (str(self.activated_at),))
                    db.execute("INSERT OR REPLACE INTO metadata VALUES ('recovery_notice', ?)", (notice,))
            notice = db.execute("SELECT value FROM metadata WHERE key='recovery_notice'").fetchone()
            self.recovery_notice = notice[0] if notice and isinstance(notice[0], str) else None
            # Older v1 rows could open only the Claude app. Retire that fallback
            # even if their source files have since disappeared. A current source
            # scan will restore a real link when it finds the desktop session.
            for row in db.execute("SELECT * FROM sessions WHERE provider='claude'").fetchall():
                extra = self._extra(row["extra"])
                if extra.get("open_kind") != "app":
                    continue
                title = row["title"]
                project = Path(row["cwd"]).name
                slug = re.sub(r"[^a-z0-9]+", "-", project.casefold()).strip("-")
                generic = title.casefold().startswith("remote control session") or (slug and re.fullmatch(re.escape(slug) + r"-[a-z0-9]{1,8}", title.casefold()))
                if generic and row["updated_at"] > 0:
                    label = project.replace("-", " ").replace("_", " ").capitalize() or "Claude"
                    title = label + " · " + datetime.fromtimestamp(row["started_at"] or row["updated_at"]).strftime("%b %d, %I:%M %p").replace(", 0", ", ")
                    extra["title_source"] = "last_known_activity"
                extra.update(open_kind="unavailable", open_error="The original desktop session mapping is no longer available.")
                extra.pop("open_url", None)
                db.execute("UPDATE sessions SET title=?,can_open=0,extra=? WHERE key=?", (title, json.dumps(extra), row["key"]))

    @contextmanager
    def connect(self):
        with self.lock:
            if self._closed:
                raise sqlite3.ProgrammingError("The board database is closed.")
            if self._db is None:
                self._db = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
                self._db.row_factory = sqlite3.Row
                self._db.create_function("saved_identity", 2, saved_desktop_identity, deterministic=True)
                # A failed integrity check must not checkpoint or delete the
                # original WAL before corruption recovery preserves its bytes.
                if hasattr(self._db, "setconfig") and hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
                    self._db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
                # Keep owner actions durable on power loss. Avoiding redundant
                # writes removes churn without weakening synchronous commits.
                self._db.execute("PRAGMA synchronous=FULL")
                self._db.execute("PRAGMA temp_store=MEMORY")
            db = self._db
            with db:
                yield db

    def _close_connection(self):
        with self.lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    def close(self):
        with self.lock:
            if self._pending_codex_activity and not self._closed:
                with self.connect() as db:
                    self._persist_codex_activity(db, self._pending_codex_activity)
                self._pending_codex_activity.clear()
            self._close_connection()
            self._closed = True

    @staticmethod
    def _persist_codex_activity(db, pending):
        # Another collector may have updated even the same turn. Compare the
        # original value before writing. Bind a JSON literal to keep exactly
        # the Python float used by other row writes across SQLite versions.
        db.executemany("""UPDATE sessions SET extra=json_set(extra, '$.last_activity_at', json(?))
                          WHERE key=? AND event_id=?
                            AND json_extract(extra, '$.last_activity_at') IS ?""",
                       ((json.dumps(stamp), key, event, original)
                        for key, (event, original, stamp) in pending.items()))

    @staticmethod
    def _changed(previous, values):
        if previous is None:
            return True
        for field, value in values.items():
            if field == "observed_at" or previous[field] == value:
                continue
            if field == "extra":
                try:
                    if json.loads(previous[field]) == json.loads(value):
                        continue
                except (ValueError, TypeError, RecursionError):
                    pass
            return True
        return False

    def _fresh_row(self, row):
        if row is None:
            return None
        result = dict(row)
        result["observed_at"] = max(row["observed_at"], self._observed_at.get(row["key"], 0))
        return result

    def record_desktop_visits(self, visits):
        """Remember exact window identities independently of their transient activity."""
        if visits:
            with self.connect() as db:
                db.executemany("""INSERT INTO desktop_visits (provider, id, title, last_seen) VALUES (?,?,?,?)
                    ON CONFLICT(provider,id) DO UPDATE SET title=excluded.title,last_seen=excluded.last_seen
                    WHERE excluded.last_seen >= desktop_visits.last_seen
                    AND (excluded.title != desktop_visits.title OR excluded.last_seen >= desktop_visits.last_seen + 3600)""", visits)

    def apply(self, observations, now=None):
        now = now if now is not None else time.time()
        with self.lock:
            flush = self._last_freshness_checkpoint is not None and now - self._last_freshness_checkpoint >= OBSERVATION_PERSIST_SECONDS
            pending_activity = self._pending_codex_activity.copy()
            with self.connect() as db:
                observed = self._apply(db, observations, now, pending_activity)
                if flush:
                    # A confirmation belongs to its own session. Never advance a
                    # missing or unavailable row when checkpointing its neighbors.
                    pending = dict(self._pending_observations)
                    for key, stamp in observed.items():
                        pending[key] = max(pending.get(key, 0), stamp)
                    db.executemany("""INSERT INTO session_freshness VALUES (?,?)
                        ON CONFLICT(key) DO UPDATE SET observed_at=excluded.observed_at
                        WHERE excluded.observed_at > session_freshness.observed_at""", pending.items())
                    self._persist_codex_activity(db, pending_activity)
                    pending_activity.clear()
            # Failed transactions must neither advance confidence nor consume a retry.
            self._pending_codex_activity = pending_activity
            for key, stamp in observed.items():
                if stamp > self._observed_at.get(key, 0):
                    self._observed_at[key] = stamp
                    if not flush:
                        self._pending_observations[key] = stamp
            if flush:
                self._pending_observations.clear()
            if flush or self._last_freshness_checkpoint is None:
                self._last_freshness_checkpoint = now

    @classmethod
    def _read_checkpoint(cls, value):
        try:
            return cls._history_revision(json.loads(value))
        except (TypeError, ValueError, RecursionError):
            return None

    def _save_revision(self, db, key, extra, prior, previous):
        # File progress changes with every tool append. Keep its exact durable
        # restart anchor out of the much larger display rows and preview pages.
        revision = extra.pop("history_revision", None)
        if revision is not None:
            if revision != prior or (previous and "history_revision" in self._extra(previous["extra"])):
                db.execute("""INSERT INTO transcript_checkpoints VALUES (?,?)
                    ON CONFLICT(key) DO UPDATE SET revision=excluded.revision""",
                    (key, json.dumps(revision, separators=(",", ":"))))
        elif prior is not None:
            db.execute("DELETE FROM transcript_checkpoints WHERE key=?", (key,))

    def _apply(self, db, observations, now, pending_activity):
        observed = {}
        background = {row["key"]: row["reason"] for row in db.execute("SELECT key,reason FROM background_sessions")}
        for source in observations:
            obs = self.normalize(source, now)
            if obs is None:
                continue
            previous = db.execute("""SELECT s.*, c.revision AS saved_revision FROM sessions s
                LEFT JOIN transcript_checkpoints c ON c.key=s.key WHERE s.key=?""", (obs["key"],)).fetchone()
            resolved_thread = source.get("_project_thread_resolved") is True and source.get("metadata_only") is True
            if previous is None:
                if source.get("discovery_eligible") is False:
                    continue
                # Start with work in progress and events since this board was enabled.
                # Opening the board never imports years of completed conversations.
                fresh_event = obs["updated_at"] >= self.activated_at
                active_work = obs["status"] in ("cooking", "needs_you") and now - obs["updated_at"] < 86400
                confirmed_live = source.get("confirmed_live") is True and obs["status"] in ("cooking", "needs_you")
                pending_review = source.get("source_kind") == "project" and source.get("pending_review") is True and obs["status"] == "ready"
                project_history = source.get("source_kind") == "project" and source.get("background_reason") in (
                    "older_project_thread", "project_overview", "unconfirmed_project_thread")
                if not (fresh_event or active_work or confirmed_live or pending_review or project_history):
                    continue
            # Routing is decided by the source. A later valid Desktop
            # mapping can move an ordinary chat back to the main board.
            if previous and resolved_thread:
                # Apply this route only when fresh resolution retires active
                # work below. An unverified reply cannot reroute a Ready card.
                pass
            elif source.get("background_reason"):
                reason = str(source["background_reason"])[:200]
                if background.get(obs["key"]) != reason:
                    db.execute("""INSERT INTO background_sessions VALUES (?,?,?)
                        ON CONFLICT(key) DO UPDATE SET reason=excluded.reason""",
                        (obs["key"], reason, now))
                    background[obs["key"]] = reason
            elif source.get("background_routing_uncertain") is not True and obs["key"] in background:
                db.execute("DELETE FROM background_sessions WHERE key=?", (obs["key"],))
                background.pop(obs["key"])
            if previous and source.get("history_checking") is True:
                # Indexing confidence is independent of the last lifecycle.
                # In particular, never manufacture a turn or lose its review
                # and snooze identities while older records are being read.
                extra = self._extra(previous["extra"])
                extra["history_checking"] = True
                extra["history_checking_detail"] = obs["detail"]
                if previous["status"] in ("ready", "needs_you"):
                    if extra.get("history_quiet_event") != previous["event_id"]:
                        extra["history_quiet_at"] = now
                    extra["history_quiet_event"] = previous["event_id"]
                values = {"extra": json.dumps(extra)}
                if self._changed(previous, values):
                    db.execute("UPDATE sessions SET extra=?,observed_at=? WHERE key=?",
                               (values["extra"], now, obs["key"]))
                observed[obs["key"]] = now
                continue
            source_extra = self._extra(obs["extra"])
            previous_extra = self._extra(previous["extra"]) if previous else {}
            same_reply_event = self._verified_project_reply_event(db, previous, obs, source, source_extra, previous_extra)
            if same_reply_event is not None:
                obs["event_id"] = same_reply_event
            same_project = (obs["provider"] == "claude" and source_extra.get("source_kind") == "project"
                and source_extra.get("project_role") == "thread"
                and source_extra.get("project_thread_id") == previous_extra.get("project_thread_id")
                and source_extra.get("project_channel_id") == previous_extra.get("project_channel_id"))
            if self._verified_project_reply(source, obs, source_extra):
                source_extra["project_reply_event"] = obs["event_id"]
                source_extra["project_reply_identity_version"] = 1
            elif same_project and previous_extra.get("project_reply_id") and previous_extra.get("project_reply_event"):
                # A working/blocked observation is not a new completed reply.
                # Retain only the last verified reply binding through that work.
                source_extra["project_reply_id"] = previous_extra["project_reply_id"]
                source_extra["project_reply_event"] = previous_extra["project_reply_event"]
                for field in ("project_reply_identity_version", "project_reply_baseline"):
                    if field in previous_extra:
                        source_extra[field] = previous_extra[field]
            obs["extra"] = json.dumps(source_extra)
            revision = source_extra.get("history_revision")
            prior_revision = (self._read_checkpoint(previous["saved_revision"]) if previous and previous["saved_revision"]
                              else previous_extra.get("history_revision"))
            verified_live = (obs["provider"] == "codex" and obs["status"] == "cooking"
                             and bool(source_extra.get("turn_id")) and obs["updated_at"] > 0
                             and (source.get("codex_live_turn") is True or bool(revision)))
            if verified_live:
                # Set the rollback fence when the active suffix is first seen.
                # A full check of the same turn keeps that fence. A different
                # lifecycle or turn still establishes its own replacement rules.
                if source.get("codex_live_turn") is True and not revision:
                    if prior_revision:
                        source_extra["history_revision"] = prior_revision
                    source_extra["codex_live_turn"] = True
                elif (previous and previous["event_id"] == obs["event_id"]
                      and previous_extra.get("codex_live_turn") and previous["status"] == "cooking"):
                    source_extra["codex_live_turn"] = True
                obs["extra"] = json.dumps(source_extra)
            if (obs["provider"] == "codex" and previous_extra.get("codex_live_turn") is True
                    and obs["status"] == "ready" and obs["updated_at"] < previous["updated_at"]):
                # A rebased, fully read history can expose an older completion
                # while a newer observed turn is still running. Do not replay it.
                continue
            same_history_bytes = bool(revision and prior_revision
                and revision["size"] == prior_revision.get("size")
                and revision["sha256"] == prior_revision.get("sha256"))
            rebased = bool(revision and prior_revision and not same_history_bytes
                           and revision["generation"] != prior_revision.get("generation"))
            project_observed = source.get("project_status_observed_at")
            fresh_project_status = bool(previous and obs["provider"] == "claude"
                and source_extra.get("source_kind") == previous_extra.get("source_kind") == "project"
                and self._finite_number(project_observed)
                and 0 <= now - project_observed <= 35
                and project_observed >= max(previous["observed_at"],
                                            self._observed_at.get(obs["key"], 0),
                                            observed.get(obs["key"], 0)))
            channel = source_extra.get("project_channel_id")
            thread = source_extra.get("project_thread_id")
            awaiting_resolution = (previous and previous["status"] in ("cooking", "needs_you", "disconnected")
                                   and background.get(obs["key"]) != "resolved_project_thread")
            if (resolved_thread and fresh_project_status and same_project
                    and previous_extra.get("project_role") == "thread"
                    and isinstance(channel, str) and isinstance(thread, str)
                    and obs["id"] == f"project:{channel}:thread:{thread}"
                    and obs["status"] == "disconnected" and awaiting_resolution):
                # Resolution closes the outstanding work. Keep the previous
                # event, review and snooze identities until real work resumes.
                # The prior work can be disconnected after a partial scan.
                for field in ("attention_since", "preview", "preview_kind", "preview_at"):
                    previous_extra.pop(field, None)
                db.execute("UPDATE sessions SET status=?,detail=?,started_at=NULL,extra=?,observed_at=? WHERE key=?",
                           (obs["status"], obs["detail"], json.dumps(previous_extra), now, obs["key"]))
                reason = "resolved_project_thread"
                if background.get(obs["key"]) != reason:
                    db.execute("""INSERT INTO background_sessions VALUES (?,?,?)
                        ON CONFLICT(key) DO UPDATE SET reason=excluded.reason""", (obs["key"], reason, now))
                    background[obs["key"]] = reason
                observed[obs["key"]] = now
                continue
            current_project_work = (fresh_project_status and source.get("confirmed_live") is True
                                    and source.get("metadata_only") is not True
                                    and obs["status"] in ("cooking", "needs_you"))
            if current_project_work and obs["updated_at"] < previous["updated_at"]:
                # Project last_reply_at describes a message, not when work
                # resumed or a live prompt appeared. A bounded fresh status
                # read may supersede old attention without moving message
                # time backwards. Ready and local-history reads still use
                # the existing older-event protection below.
                obs["updated_at"] = previous["updated_at"]
            older = previous is not None and obs["updated_at"] < previous["updated_at"]
            if previous and obs["provider"] == "codex" and source_extra.get("turn_id"):
                compacted = source_extra.get("compacted_history") is True
                if (compacted and previous["status"] == "disconnected" and not previous_extra.get("turn_id")
                        and previous["event_id"] == self._event_signature("unknown:" + obs["id"], "disconnected")):
                    # Older builds used the index mtime for a missing raw log. A
                    # proven terminal can predate that placeholder; keep the user's
                    # prior acknowledgement when repairing its lifecycle identity.
                    older = False
                    db.execute("UPDATE sessions SET reviewed_event=? WHERE key=? AND reviewed_event=?",
                               (obs["event_id"], obs["key"], previous["event_id"]))
                    db.execute("UPDATE session_preferences SET snoozed_event=? WHERE key=? AND snoozed_event=?",
                               (obs["event_id"], obs["key"], previous["event_id"]))
                elif ((compacted or previous_extra.get("compacted_history") is True)
                      and obs["status"] == previous["status"] and source_extra["turn_id"] == previous_extra.get("turn_id")):
                    # Index timestamps can be less precise than log timestamps.
                    # The final outcome of this turn has already been recorded.
                    obs["event_id"] = previous["event_id"]
                    obs["updated_at"] = max(obs["updated_at"], previous["updated_at"])
                    older = False
                    for field in ("preview", "preview_kind", "preview_at"):
                        if compacted and previous_extra.get(field):
                            source_extra[field] = previous_extra[field]
                    source_extra["compacted_history"] = True
                    source_extra["notification_eligible"] = False
                    obs["extra"] = json.dumps(source_extra)
            if older and verified_live and previous["status"] == "disconnected" and not previous_extra.get("turn_id"):
                # On a fresh board the provisional row's updated_at is the
                # file mtime. An actual turn can have started hours earlier.
                # Match the reader's original unknown-event identity, including
                # rows saved by prior builds. A genuine prior lifecycle retains
                # its timestamp ordering through a later verification delay.
                placeholder = self._event_signature("unknown:" + obs["id"], "disconnected")
                if previous_extra.get("history_checking") is True and previous["event_id"] == placeholder:
                    older = False
            if previous and (source.get("metadata_only") is True or (older and not rebased)):
                # A title or desktop-session mapping can improve while the
                # source's lifecycle record is older than a cached state.
                # Refresh display/navigation metadata without reverting work
                # status, turn identity, or the owner's acknowledgement.
                extra = self._extra(previous["extra"])
                if revision:
                    extra["history_revision"] = revision
                    if obs["event_id"] == previous["event_id"]:
                        extra.pop("history_checking", None)
                        extra.pop("history_checking_detail", None)
                    elif not prior_revision:
                        # Older installations have no physical checkpoint.
                        # Establish one without claiming that a conflicting
                        # backdated lifecycle supersedes the cached turn.
                        extra["history_checking"] = True
                        extra["history_checking_detail"] = "The current local history conflicts with a newer saved status. Waiting for confirmed new activity."
                        if previous["status"] in ("ready", "needs_you"):
                            extra["history_quiet_event"] = previous["event_id"]
                            extra.setdefault("history_quiet_at", now)
                for field in ("open_url", "open_label", "open_kind", "title_source", "open_error", "project_name", "project_channel_id", "project_role", "project_thread_id", "project_scope"):
                    if field in source_extra:
                        extra[field] = source_extra[field]
                    else:
                        extra.pop(field, None)
                if revision:
                    self._save_revision(db, obs["key"], extra, prior_revision, previous)
                values = {"title": obs["title"], "cwd": obs["cwd"],
                          "can_open": obs["can_open"], "extra": json.dumps(extra)}
                if self._changed(previous, values):
                    db.execute("UPDATE sessions SET title=?,cwd=?,can_open=?,extra=? WHERE key=?",
                               (*values.values(), obs["key"]))
                continue
            extra = self._extra(obs["extra"])
            if previous:
                old_extra = self._extra(previous["extra"])
                if old_extra.get("history_quiet_event") == obs["event_id"]:
                    extra["history_quiet_event"] = old_extra["history_quiet_event"]
                    extra["history_quiet_at"] = old_extra.get("history_quiet_at", now)
            if obs["status"] in ("ready", "needs_you"):
                old_extra = self._extra(previous["extra"]) if previous else {}
                extra["attention_since"] = (old_extra.get("attention_since", previous["updated_at"])
                    if previous and previous["event_id"] == obs["event_id"] else obs["updated_at"])
            self._save_revision(db, obs["key"], extra, prior_revision, previous)
            obs["extra"] = json.dumps(extra)
            if (previous and obs["provider"] == "codex" and obs["status"] == "cooking"
                    and previous["status"] == "cooking" and previous["event_id"] == obs["event_id"]
                    and "last_activity_at" in extra and "last_activity_at" in previous_extra
                    and extra["last_activity_at"] != previous_extra["last_activity_at"]):
                # A tool append advances file activity within an unchanged turn.
                # Keep the exact live value and fold activity-only writes into
                # the periodic transaction. Real card/confidence changes below
                # still commit immediately, alongside the transcript checkpoint.
                comparable = dict(extra, last_activity_at=previous_extra["last_activity_at"])
                if not self._changed(previous, dict(obs, extra=json.dumps(comparable))):
                    pending_activity[obs["key"]] = (obs["event_id"], previous_extra["last_activity_at"],
                                                     extra["last_activity_at"])
                    observed[obs["key"]] = now
                    continue
            pending_activity.pop(obs["key"], None)
            if self._changed(previous, obs):
                db.execute("""
                    INSERT INTO sessions
                    (key,provider,id,title,cwd,status,detail,started_at,updated_at,observed_at,event_id,can_open,extra)
                    VALUES (:key,:provider,:id,:title,:cwd,:status,:detail,:started_at,:updated_at,:observed_at,:event_id,:can_open,:extra)
                    ON CONFLICT(key) DO UPDATE SET
                      title=excluded.title, cwd=excluded.cwd, status=excluded.status,
                      detail=excluded.detail, started_at=excluded.started_at,
                      updated_at=excluded.updated_at, observed_at=excluded.observed_at,
                      event_id=excluded.event_id, can_open=excluded.can_open, extra=excluded.extra
                """, obs)
            observed[obs["key"]] = now

        return observed

    @staticmethod
    def _verified_project_reply(source, obs, extra):
        thread, reply = extra.get("project_thread_id"), extra.get("project_reply_id")
        revision = source.get("_project_reply_revision")
        if (obs["provider"] != "claude" or obs["status"] != "ready"
                or source.get("project_reply_verified") is not True
                or source.get("metadata_only") is True
                or extra.get("source_kind") != "project" or extra.get("project_role") != "thread"
                or not isinstance(thread, str) or not re.fullmatch(r"cmsg_[A-Za-z0-9_]{6,120}", thread)
                or not isinstance(reply, str) or not re.fullmatch(r"cmsg_[A-Za-z0-9_]{6,120}", reply)
                or reply != source.get("_completion_reply_id")
                or not isinstance(revision, list) or len(revision) != 3 or revision[0] != thread
                or extra.get("preview_at") != obs["updated_at"]
                or extra.get("preview_kind") != "reply" or not extra.get("preview")):
            return False
        try:
            raw_stamp = revision[1]
            if isinstance(raw_stamp, str) and len(raw_stamp) <= 100:
                stamp = datetime.fromisoformat(raw_stamp.replace("Z", "+00:00")).timestamp()
            elif BoardStore._finite_number(raw_stamp):
                stamp = raw_stamp / 1000 if raw_stamp > 100_000_000_000 else raw_stamp
            else:
                return False
            if stamp != obs["updated_at"]:
                return False
        except (ValueError, OverflowError, OSError):
            return False
        count = revision[2]
        return bool(count is None or type(count) is int and count >= 0 or isinstance(count, str)
                    and re.fullmatch(r"[0-9]{1,12}", count))

    def _verified_project_reply_event(self, db, previous, obs, source, extra, previous_extra):
        """Keep an exact acknowledged assistant reply across old event formats.

        Old idle-completion events included the assistant message ID. A legacy
        resolved Review can establish a first-ID baseline only for its exact
        native revision and a reply already created by the acknowledgement.
        A preserved ID-bearing Review/Snooze can also recover an old event
        that resurfaced when only the aggregate thread status changed.
        """
        if (previous is None or not self._verified_project_reply(source, obs, extra)
                or previous["provider"] != "claude" or previous_extra.get("source_kind") != "project"
                or previous_extra.get("project_role") != "thread"):
            return None
        thread, reply = extra.get("project_thread_id"), extra.get("project_reply_id")
        if (thread != previous_extra.get("project_thread_id")
                or extra.get("project_channel_id") != previous_extra.get("project_channel_id")
                or previous_extra.get("project_reply_id") not in (None, reply)):
            return None
        binding = previous_extra.get("project_reply_event")
        prefix = "claude:" + obs["id"] + ":ready:"

        def normalized_aliases(name, limit):
            values = source.get(name)
            if not isinstance(values, list) or not 1 <= len(values) <= limit:
                return set()
            if any(not isinstance(value, str) or not value.startswith(prefix)
                   or not re.fullmatch(r"[0-9a-f]{24}", value[len(prefix):]) for value in values):
                return set()
            return {hashlib.sha256((value + ":ready").encode()).hexdigest()[:24] for value in values}

        aliases = normalized_aliases("_project_event_aliases", 6)
        id_aliases = normalized_aliases("_project_id_event_aliases", 2)
        # Reconstruct the historical encoding from the verified proof. A
        # caller-supplied alias list alone cannot bind a different message.
        revision = source["_project_reply_revision"]
        def legacy(values):
            raw = prefix + hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:24]
            return hashlib.sha256((raw + ":ready").encode()).hexdigest()[:24]
        expected_ids = {legacy([*revision, "idle", False, waiting, reply]) for waiting in (False, None)}
        expected_aliases = expected_ids | {legacy([*revision, "resolved", working, waiting])
                                           for working in (False, None) for waiting in (False, None)}
        if id_aliases != expected_ids or aliases != expected_aliases:
            return None
        if (previous_extra.get("project_reply_identity_version") != 1
                and previous["updated_at"] == obs["updated_at"]
                and previous["reviewed_event"] in aliases - id_aliases
                and self._finite_number(previous["reviewed_at"])
                and obs["updated_at"] <= previous["reviewed_at"]):
            # No old assistant ID is asserted. This is the first verified ID
            # baseline for a native revision the owner had already reviewed.
            # Versioning every binding prevents this upgrade rule from later
            # acknowledging a different ID with reused provider metadata.
            extra["project_reply_baseline"] = "legacy_resolved_review"
            return previous["reviewed_event"]
        if previous_extra.get("project_reply_id") == reply and isinstance(binding, str) and re.fullmatch(r"[0-9a-f]{24}", binding):
            if previous_extra.get("project_reply_baseline") == "legacy_resolved_review":
                extra["project_reply_baseline"] = "legacy_resolved_review"
            return binding
        if previous["status"] == "ready" and previous["event_id"] in id_aliases:
            return previous["event_id"]
        if obs["updated_at"] != previous["updated_at"]:
            return None
        if previous["status"] == "ready" and previous["event_id"] not in aliases:
            return None
        if (previous["reviewed_event"] in id_aliases and self._finite_number(previous["reviewed_at"])
                and previous["reviewed_at"] >= obs["updated_at"]):
            return previous["reviewed_event"]
        preference = db.execute("SELECT snoozed_event FROM session_preferences WHERE key=?", (obs["key"],)).fetchone()
        if preference is not None and preference["snoozed_event"] in id_aliases:
            return preference["snoozed_event"]
        return None

    @staticmethod
    def _event_signature(raw_event, status):
        return hashlib.sha256((raw_event + ":" + status).encode("utf-8", errors="surrogatepass")).hexdigest()[:24]

    @staticmethod
    def normalize(source, now):
        if not isinstance(source, dict):
            return None
        provider = source.get("provider")
        if provider not in ("codex", "claude", "chatgpt") or not isinstance(source.get("status"), str) or source["status"] not in STATUSES:
            return None
        ident = str(source.get("id", ""))
        if not ident or len(ident) > 200 or any(0xd800 <= ord(char) <= 0xdfff for char in ident):
            return None
        unlinked = False
        if source.get("source_kind") == "desktop_chat":
            desktop_id = ident[len(DESKTOP_CHAT_ID_PREFIX):]
            if (provider not in ("claude", "chatgpt") or not ident.startswith(DESKTOP_CHAT_ID_PREFIX)
                    or not valid_desktop_chat_id(provider, desktop_id)):
                return None
            unlinked = CHATGPT_WINDOW_ID.fullmatch(desktop_id) is not None
            if unlinked and (not isinstance(source.get("title"), str) or not source["title"].strip()):
                return None
        elif provider == "chatgpt":
            return None
        try:
            updated = float(source["updated_at"])
            started = float(source["started_at"]) if source.get("started_at") else None
            if not math.isfinite(updated) or (started is not None and not math.isfinite(started)):
                return None
        except (TypeError, ValueError, KeyError, OverflowError):
            return None
        raw_event = str(source.get("event_id") or f"{updated}:{source['status']}")
        if len(raw_event) > 4096:
            return None
        # A status change is a new revision even if a source reuses its event ID.
        event_id = BoardStore._event_signature(raw_event, source["status"])
        extra = BoardStore._normalize_extra(source)
        if unlinked:
            extra.pop("open_url", None)
        key = source["provider"] + ":" + ident
        if extra.get("source_kind") == "desktop_project_index":
            if provider != "claude" or not SAVED_PROJECT_ID.fullmatch(ident) or ":thread:" not in ident:
                return None
            key = "claude:index:" + ident
        elif provider == "claude" and ident.startswith("project:") and extra.get("project_scope"):
            key = "claude:project:" + extra["project_scope"] + ":" + ident[len("project:"):]
        return {
            "key": key,
            "provider": source["provider"], "id": ident,
            "title": BoardStore._text(source.get("title") or "Untitled conversation", 500),
            "cwd": BoardStore._text(source.get("cwd") or "", 2000),
            "status": source["status"], "detail": BoardStore._text(source.get("detail") or "", 1000),
            "updated_at": updated, "started_at": started, "observed_at": now,
            "event_id": event_id, "can_open": int(not unlinked and bool(source.get("can_open"))),
            "extra": json.dumps(extra),
        }

    @staticmethod
    def _text(value, limit):
        return str(value)[:limit].encode("utf-8", errors="replace").decode("utf-8")

    @staticmethod
    def _normalize_extra(source):
        result = {}
        for field in ("turn_id", "open_label", "open_kind", "open_url", "open_error", "title_source", "project_name", "project_channel_id", "project_role", "project_thread_id", "project_reply_id", "preview", "preview_kind", "source_kind", "history_checking_detail", "history_quiet_event"):
            if field in source and isinstance(source[field], str):
                result[field] = BoardStore._text(source[field], 2400 if field == "preview" else 2000)
        scope = source.get("project_scope")
        if source.get("source_kind") == "project" and isinstance(scope, str) and re.fullmatch(r"[a-f0-9]{64}", scope):
            result["project_scope"] = scope
        for field in ("last_activity_at", "preview_at", "history_quiet_at"):
            value = source.get(field)
            if BoardStore._finite_number(value):
                result[field] = value
        if source.get("compacted_history") is True:
            result["compacted_history"] = True
        if type(source.get("notification_eligible")) is bool:
            result["notification_eligible"] = source["notification_eligible"]
        if type(source.get("status_inferred")) is bool:
            result["status_inferred"] = source["status_inferred"]
        if type(source.get("history_checking")) is bool:
            result["history_checking"] = source["history_checking"]
        if type(source.get("legacy_identity_unverified")) is bool:
            result["legacy_identity_unverified"] = source["legacy_identity_unverified"]
        revision = BoardStore._verified_history_revision(source)
        if revision:
            result["history_revision"] = revision
        return result

    @staticmethod
    def _verified_history_revision(source):
        # This authority is produced by the local transcript reader after a
        # complete index. Metadata/live-only observations cannot assert it.
        if (source.get("provider") not in ("claude", "codex") or source.get("source_kind", "local") != "local"
                or source.get("history_verified") is not True or source.get("history_checking") is True
                or source.get("metadata_only") is True):
            return None
        return BoardStore._history_revision(source.get("history_revision"))

    @staticmethod
    def _history_revision(value):
        if (not isinstance(value, dict) or type(value.get("size")) is not int or not 0 <= value["size"] < 2 ** 63
                or any(not isinstance(value.get(field), str)
                       or not re.fullmatch(r"[0-9a-f]{64}", value[field])
                       for field in ("file_id", "sha256", "generation"))):
            return None
        return {field: value[field] for field in ("file_id", "size", "sha256", "generation")}

    @staticmethod
    def _finite_number(value):
        try:
            return type(value) in (float, int) and math.isfinite(value)
        except OverflowError:
            return False

    @staticmethod
    def decorate(row, preference=None, now=None):
        item = dict(row)
        item.update(BoardStore._extra(item.pop("extra")))
        item.pop("history_revision", None)  # Internal file checkpoint, not board content.
        item.pop("codex_live_turn", None)
        item["can_open"] = bool(item["can_open"])
        item["automatic_title"] = item["title"]
        item["source_background_reason"] = item.get("background_reason")
        preference = dict(preference) if preference else {}
        if preference.get("title_override"):
            item["title"] = preference["title_override"]
            item["title_override"] = preference["title_override"]
        placement = preference.get("placement", "auto")
        item["placement_override"] = placement
        if placement == "board":
            item.pop("background_reason", None)
        elif placement == "background":
            item["background_reason"] = "manual"
        if item.get("legacy_identity_unverified"):
            item["background_reason"] = "unverified_chat_identity"
            item["status"] = "disconnected"
            item["detail"] = "An older window reading could not verify this chat's identity. It is preserved locally outside conversation lists."
        item["snoozed_until"] = (preference.get("snoozed_until", 0)
            if preference.get("snoozed_event") == item["event_id"] else 0)
        item["history_checking"] = item.get("history_checking") is True
        if item["history_checking"]:
            item["confirmed_status"] = item["status"]
            item["status"] = "disconnected"
            item["detail"] = item.get("history_checking_detail", "Checking local chat history before confirming its status.")
            for field in ("preview", "preview_kind", "preview_at"):
                item.pop(field, None)
        quiet_reconfirmation = (item.get("history_quiet_event") == item["event_id"]
            and (not item["snoozed_until"] or item["snoozed_until"] <= item.get("history_quiet_at", 0)))
        item["reconfirmation_silent"] = bool(quiet_reconfirmation)
        project = item.get("source_kind") == "project" and item.get("project_role") in ("thread", "overview")
        source_allows_alert = item.pop("notification_eligible", not project) is True
        item["notification_eligible"] = bool(source_allows_alert and not item.get("background_reason")
            and not item["history_checking"]
            and item["reviewed_event"] != item["event_id"]
            and item["status"] in ("ready", "needs_you")
            and item["snoozed_until"] <= (now if now is not None else time.time()))
        return item

    @staticmethod
    def _visible_session(scope, hidden_desktop_providers, index_keys=()):
        # This filter runs before counting or paging so hidden rows never leak
        # through totals, cursors or an otherwise empty page.
        parts = ["""COALESCE(CASE WHEN json_valid(s.extra) THEN
            json_extract(s.extra, '$.legacy_identity_unverified') END, 0) <> 1"""]
        args = []
        if hidden_desktop_providers:
            providers = tuple(sorted(hidden_desktop_providers))
            slots = ",".join("?" for _ in providers)
            parts.append(f"""(s.provider NOT IN ({slots}) OR (s.id NOT GLOB 'desktop_chat:*' AND COALESCE(
                CASE WHEN json_valid(s.extra) THEN json_extract(s.extra, '$.source_kind') END, '') <> 'desktop_chat'))""")
            args.extend(providers)
        if scope is not False:
            allow_index = " OR s.key IN (" + ",".join("?" for _ in index_keys) + ")" if index_keys else ""
            # Sidebar project threads keep their last listed state while their
            # project is off screen; the server marks those rows as last seen.
            parts.append("(s.provider <> 'claude' OR s.id NOT GLOB 'project:*' OR s.key GLOB ?"
                         " OR s.key GLOB 'claude:index:*'" + allow_index + ")")
            args.append("claude:project:" + scope + ":*" if isinstance(scope, str) and re.fullmatch(r"[0-9a-f]{64}", scope) else "")
            args.extend(index_keys)
        return " AND ".join(parts), args

    def _joined_item(self, row):
        item = self._fresh_row(row)
        preference = {field: item.pop("pref_" + field) for field in
                      ("title_override", "placement", "snoozed_until", "snoozed_event")}
        item = self.decorate(item, {field: value for field, value in preference.items() if value is not None})
        pending = self._pending_codex_activity.get(item["key"])
        if pending:
            event, original, latest = pending
            if item["event_id"] == event and item.get("last_activity_at") == original:
                item["last_activity_at"] = latest
        return item

    def snapshot(self, hidden_desktop_providers=(), reviewed_before=None, project_scope=False, working_keys=(), index_keys=()):
        visible, args = self._visible_session(project_scope, hidden_desktop_providers, index_keys)
        columns = """s.*,b.reason AS background_reason,p.title_override AS pref_title_override,
            p.placement AS pref_placement,p.snoozed_until AS pref_snoozed_until,p.snoozed_event AS pref_snoozed_event"""
        tables = """ FROM sessions s LEFT JOIN background_sessions b ON b.key=s.key
            LEFT JOIN session_preferences p ON p.key=s.key """
        on_board = "(COALESCE(p.placement, 'auto') <> 'background' AND (p.placement IS 'board' OR b.key IS NULL))"
        current_filter = "s.reviewed_event IS NOT s.event_id OR NOT " + on_board
        reviewed = "s.reviewed_event = s.event_id AND " + on_board
        if working_keys:
            # An exact active thread's old review remains durable. Route it
            # before paging so it is visible even beneath hundreds of reviews.
            slots = ",".join("?" for _ in working_keys)
            current_filter = f"s.key IN ({slots}) OR " + current_filter
            reviewed += f" AND s.key NOT IN ({slots})"
            args = [*working_keys, *args]
        history_query = tables + " WHERE " + reviewed + " AND " + visible
        with self.connect() as db:
            # Only current and background rows are decoded on every poll.
            current = [self._joined_item(row) for row in db.execute(
                "SELECT " + columns + tables + " WHERE (" + current_filter + ") AND " + visible
                + " ORDER BY s.updated_at DESC, s.key", args)]
            total = db.execute("SELECT COUNT(*)" + history_query, args).fetchone()[0]
            cursor = " AND (COALESCE(s.reviewed_at, 0),s.key) < (?,?)" if reviewed_before else ""
            page = [self._joined_item(row) for row in db.execute(
                "SELECT " + columns + history_query + cursor
                + " ORDER BY COALESCE(s.reviewed_at, 0) DESC,s.key DESC LIMIT ?",
                [*args, *(reviewed_before or ()), HISTORY_PAGE_SIZE + 1])]
        active, background = [], []
        counts = {status: 0 for status in STATUSES}
        for item in current:
            if item.get("background_reason"):
                background.append(item)
            else:
                counts[item["status"]] += 1
                active.append(item)
        priority = {"needs_you": 0, "ready": 1, "disconnected": 2, "cooking": 3}
        active.sort(key=lambda x: (priority[x["status"]], x["updated_at"], x["key"]))
        history = page[:HISTORY_PAGE_SIZE]
        next_cursor = [history[-1]["reviewed_at"] or 0, history[-1]["key"]] if len(page) > len(history) else None
        return {"sessions": active, "history": history, "history_total": total,
                "history_next": next_cursor, "background": background, "counts": counts,
                "started_at": self.activated_at, "recovery_notice": self.recovery_notice}

    def saved_desktop_keys(self, keys):
        pairs = tuple(sorted(set(keys)))
        if not pairs:
            return set()
        result = set()
        with self.connect() as db:
            for offset in range(0, len(pairs), 200):
                batch = pairs[offset:offset + 200]
                slots = ",".join("(?,?)" for _ in batch)
                args = [value for pair in batch for value in pair]
                result.update(tuple(row) for row in db.execute(f"""SELECT provider,id FROM desktop_visits
                    WHERE (provider,id) IN ({slots})
                    UNION SELECT provider,id FROM sessions WHERE (provider,id) IN ({slots})
                    AND CASE WHEN json_valid(extra) THEN COALESCE(json_extract(extra,'$.legacy_identity_unverified'),0)=0
                        ELSE 0 END""", args * 2))
        return result

    @staticmethod
    def _saved_project_alias_titles(db, page):
        """Recognize the same project route saved before and after scope keys shipped."""
        pairs = [r for r in page if r["provider"] == "claude" and r["id"].startswith("project:")
                 and r["legacy_count"] == 2]
        if not pairs:
            return {}
        keys = [r[k] for r in pairs for k in ("first_key", "last_key")]
        # The page supplies at most two primary keys per route. Read routing
        # metadata only for those pairs, never previews or saved sign-ins.
        columns = """key,id,title,updated_at,json_extract(extra,'$.project_scope') AS scope,
            json_extract(extra,'$.source_kind') AS kind,json_extract(extra,'$.open_url') AS route,
            json_extract(extra,'$.project_name') AS project"""
        entries = {r["key"]: r for r in db.execute("SELECT " + columns + " FROM sessions "
                   "WHERE json_valid(extra) AND key IN (" + ",".join("?" for _ in keys) + ")", keys)}
        titles = {}
        for pair in pairs:
            ident = pair["id"]
            old_key = "claude:" + ident
            old = entries.get(old_key)
            scoped = entries.get(pair["last_key"] if pair["first_key"] == old_key else pair["first_key"])
            if old is None or scoped is None:
                continue
            scope = scoped["scope"]
            channel, _, thread = ident.removeprefix("project:").partition(":thread:")
            route = "claude://code/project/" + channel + ("?thread=" + thread if thread else "")
            if (old["scope"] is None and isinstance(scope, str) and re.fullmatch(r"[a-f0-9]{64}", scope)
                    and scoped["key"] == "claude:project:" + scope + ":" + ident[len("project:"):]
                    and old["kind"] == scoped["kind"] == "project"
                    and old["route"] == scoped["route"] == route and old["updated_at"] <= scoped["updated_at"]
                    and old["title"] and old["title"] == scoped["title"]
                    and old["project"] and old["project"] == scoped["project"]):
                # Both records independently attest only the same public name
                # and exact deep link. Keep both sets of private preferences out.
                titles[ident] = old["title"]
        return titles

    def saved_desktop_archive(self, current=(), *, include_rows=False, provider=None, before=None, ident=None):
        """Project private records into a read-only archive, outside the event and action feeds."""
        current = tuple(sorted(set(current)))
        reserved = "(id GLOB 'desktop_chat:*' OR id GLOB 'project:*')"
        # Fetch identity and time only while the archive is closed. Never fetch
        # titles, previews, account scope or event details for its collapsed count.
        legacy = f"""FROM sessions s WHERE {reserved} AND key NOT GLOB 'claude:index:*' AND saved_identity(provider,id)
            AND CASE WHEN json_valid(extra) THEN COALESCE(json_extract(extra,'$.legacy_identity_unverified'),0)=0
                ELSE 0 END"""
        if provider:
            legacy += " AND provider=?"
        if ident:
            legacy += " AND id=?"
        visit_filter = " WHERE saved_identity(provider,id)" + (" AND provider=?" if provider else "")
        if ident:
            visit_filter += " AND id=?"
        identities = f"""WITH candidates(provider,id,updated_at) AS
            (SELECT provider,id,updated_at {legacy}
             UNION ALL SELECT provider,id,last_seen FROM desktop_visits {visit_filter}),
            saved AS (SELECT provider,id,MAX(updated_at) AS last_seen FROM candidates GROUP BY provider,id)"""
        args = ([provider] if provider else []) + ([ident] if ident else [])
        args *= 2
        where = ""
        if current:
            pairs = ",".join("(?,?)" for _ in current)
            where = f" WHERE (provider,id) NOT IN ({pairs})"
            args.extend(value for pair in current for value in pair)
        with self.connect() as db:
            if not include_rows:
                version = (db.total_changes, db.execute("PRAGMA data_version").fetchone()[0], current)
                if self._saved_count_cache and self._saved_count_cache[0] == version:
                    return self._saved_count_cache[1]
                count = db.execute(identities + " SELECT COUNT(*) FROM saved" + where, args).fetchone()[0]
                self._saved_count_cache = (version, count)
                return count
            if before:
                where += (" AND " if where else " WHERE ") + "(last_seen,provider||':'||id) < (?,?)"
                args.extend(before)
            # Join only the selected page. Separate keys for different prior
            # project scopes can share the same public ID. Never combine those
            # private names, review flags or project names into one identity.
            selected = (", page AS (SELECT * FROM saved" + where +
                " ORDER BY last_seen DESC,provider||':'||id DESC LIMIT ?)")
            page = db.execute(identities + selected + """
                SELECT a.provider,a.id,a.last_seen,v.title AS visit_title,v.last_seen AS visited_at,
                    COUNT(s.key) AS legacy_count, MIN(s.key) AS first_key, MAX(s.key) AS last_key,
                    MAX(COALESCE(p.title_override,s.title)) AS prior_title,
                    MAX(CASE WHEN json_valid(s.extra) THEN json_extract(s.extra,'$.project_name') END) AS project,
                    MAX(s.reviewed_event=s.event_id) AS reviewed,
                    MAX(CASE WHEN p.snoozed_event=s.event_id THEN p.snoozed_until END) AS snoozed_until
                FROM page a LEFT JOIN desktop_visits v ON (v.provider,v.id)=(a.provider,a.id)
                LEFT JOIN sessions s ON (s.provider,s.id)=(a.provider,a.id) AND s.key NOT GLOB 'claude:index:*'
                    AND (s.id GLOB 'desktop_chat:*' OR s.id GLOB 'project:*')
                    AND CASE WHEN json_valid(s.extra) THEN COALESCE(json_extract(s.extra,'$.legacy_identity_unverified'),0)=0 ELSE 0 END
                LEFT JOIN session_preferences p ON p.key=s.key
                GROUP BY a.provider,a.id ORDER BY a.last_seen DESC,a.provider||':'||a.id DESC""",
                [*args, HISTORY_PAGE_SIZE + 1]).fetchall()
            alias_titles = self._saved_project_alias_titles(db, page[:HISTORY_PAGE_SIZE])
            indexed = self.get_many("claude:index:" + row["id"] for row in page[:HISTORY_PAGE_SIZE]
                                    if row["provider"] == "claude" and row["id"].startswith("project:"))
        rows = []
        for item in page[:HISTORY_PAGE_SIZE]:
            ident = item["id"]
            unique = item["legacy_count"] <= 1
            current_title = item["visit_title"] if unique and item["visited_at"] == item["last_seen"] else None
            default_title = "Saved chat"
            if ident.startswith("project:"):
                default_title = "Claude project thread" if ":thread:" in ident else "Claude project"
            alias_title = alias_titles.get(ident)
            rows.append({"provider": item["provider"], "id": ident, "can_open": unique or bool(alias_title),
                         "title": current_title or (unique and item["prior_title"]) or alias_title or default_title,
                         "project": item["project"] if unique and isinstance(item["project"], str) else None,
                         "updated_at": item["last_seen"], "reviewed": bool(unique and item["reviewed"]),
                         "snoozed_until": item["snoozed_until"] if unique else None})
            past = indexed.get("claude:index:" + ident)
            if past and past["status"] in ("cooking", "needs_you"):
                rows[-1]["last_observed_status"] = past["status"]
                rows[-1]["last_observed_at"] = past["observed_at"]
        last = page[HISTORY_PAGE_SIZE - 1] if len(page) > HISTORY_PAGE_SIZE else None
        return {"rows": rows, "next": [last["last_seen"], last["provider"] + ":" + last["id"]] if last else None}

    def get(self, key):
        return self.get_many((key,)).get(key)

    def get_many(self, keys):
        """Read a scan's saved states together, including in-memory freshness."""
        keys = tuple(dict.fromkeys(keys))
        result = {}
        with self.lock, self.connect() as db:
            for offset in range(0, len(keys), 900):
                batch = keys[offset:offset + 900]
                rows = db.execute("""SELECT s.*,b.reason AS background_reason,
                    p.title_override AS pref_title_override,p.placement AS pref_placement,
                    p.snoozed_until AS pref_snoozed_until,p.snoozed_event AS pref_snoozed_event
                    FROM sessions s LEFT JOIN background_sessions b ON b.key=s.key
                    LEFT JOIN session_preferences p ON p.key=s.key WHERE s.key IN ("""
                    + ",".join("?" for _ in batch) + ")", batch)
                for row in rows:
                    result[row["key"]] = self._joined_item(row)
        return result

    def rename(self, key, title):
        if title is not None:
            if not isinstance(title, str):
                raise ValueError("Enter a chat name.")
            title = self._text(" ".join(title.split()), 161)
            if not title or len(title) > 160 or any(ord(char) < 32 for char in title):
                raise ValueError("Use a name between 1 and 160 characters.")
        with self.lock, self.connect() as db:
            if not db.execute("SELECT 1 FROM sessions WHERE key=?", (key,)).fetchone():
                raise KeyError(key)
            db.execute("""INSERT INTO session_preferences (key,title_override) VALUES (?,?)
                ON CONFLICT(key) DO UPDATE SET title_override=excluded.title_override""", (key, title))

    def move(self, key, placement):
        if placement not in ("board", "background", "auto"):
            raise ValueError("Choose Board, Background, or automatic placement.")
        with self.lock, self.connect() as db:
            if not db.execute("SELECT 1 FROM sessions WHERE key=?", (key,)).fetchone():
                raise KeyError(key)
            db.execute("""INSERT INTO session_preferences (key,placement) VALUES (?,?)
                ON CONFLICT(key) DO UPDATE SET placement=excluded.placement""", (key, placement))
            if placement == "board":
                db.execute("UPDATE sessions SET reviewed_event=NULL,reviewed_at=NULL WHERE key=?", (key,))

    def snooze(self, key, event_id, minutes=10, now=None):
        if type(minutes) is not int or minutes not in (0, 10):
            raise ValueError("Snooze is available for 10 minutes.")
        with self.lock, self.connect() as db:
            row = db.execute("SELECT * FROM sessions WHERE key=?", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            if row["event_id"] != event_id or row["status"] not in ("ready", "needs_you"):
                raise Conflict("This conversation changed. Snooze its latest reply instead.")
            until = (now if now is not None else time.time()) + minutes * 60 if minutes else 0
            db.execute("""INSERT INTO session_preferences (key,snoozed_until,snoozed_event) VALUES (?,?,?)
                ON CONFLICT(key) DO UPDATE SET snoozed_until=excluded.snoozed_until,snoozed_event=excluded.snoozed_event""",
                (key, until, event_id))

    def review(self, key, event_id):
        with self.lock, self.connect() as db:
            row = db.execute("SELECT * FROM sessions WHERE key=?", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            if row["status"] == "cooking":
                raise Conflict("This conversation is working again. Review its next reply when it finishes.")
            if not event_id or row["event_id"] != event_id:
                raise Conflict("This conversation changed. The board has refreshed; review the latest status.")
            db.execute("UPDATE sessions SET reviewed_event=event_id,reviewed_at=? WHERE key=?", (time.time(), key))

    def restore(self, key, event_id):
        with self.lock, self.connect() as db:
            row = db.execute("SELECT event_id, reviewed_event FROM sessions WHERE key=?", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            if not event_id or event_id != row["event_id"] or row["reviewed_event"] not in (None, event_id):
                raise Conflict("This conversation changed. Choose the latest reviewed reply to restore.")
            if row["reviewed_event"] is not None:
                db.execute("UPDATE sessions SET reviewed_event=NULL,reviewed_at=NULL WHERE key=?", (key,))

    def session_ids(self, provider, candidates=None):
        if candidates is not None:
            candidates = tuple(candidates)
            if not candidates:
                return set()
            placeholders = ",".join("?" for _ in candidates)
            with self.lock, self.connect() as db:
                rows = db.execute("SELECT id FROM sessions WHERE provider=? AND id IN (" + placeholders + ")",
                                  (provider, *candidates))
                return {row["id"] for row in rows}
        with self.lock, self.connect() as db:
            return {row["id"] for row in db.execute("SELECT id FROM sessions WHERE provider=?", (provider,))}

    def transcript_revision(self, ident, provider="claude"):
        if provider not in ("claude", "codex"):
            return None
        with self.lock, self.connect() as db:
            key = provider + ":" + ident
            row = db.execute("""SELECT s.extra,c.revision FROM sessions s
                LEFT JOIN transcript_checkpoints c ON c.key=s.key WHERE s.key=?""", (key,)).fetchone()
            if not row:
                return None
            return self._read_checkpoint(row["revision"]) if row["revision"] else self._extra(row["extra"]).get("history_revision")

    def set_background_sessions(self, provider, reasons, now=None):
        """Route internal sessions separately without deleting chats or reviews."""
        if provider not in ("claude", "codex"):
            return
        with self.lock, self.connect() as db:
            existing = {row["id"]: row["reason"] for row in db.execute(
                "SELECT s.id,b.reason FROM sessions s LEFT JOIN background_sessions b ON b.key=s.key WHERE s.provider=?",
                (provider,))}
            for ident, reason in reasons.items():
                key = provider + ":" + str(ident)
                reason = str(reason)[:200]
                if str(ident) not in existing or existing[str(ident)] == reason:
                    continue
                db.execute("""INSERT INTO background_sessions (key,reason,added_at)
                    SELECT key,?,? FROM sessions WHERE key=?
                    ON CONFLICT(key) DO UPDATE SET reason=excluded.reason""",
                    (reason, now if now is not None else time.time(), key))
                existing[str(ident)] = reason

    def tracked_project_keys(self):
        with self.connect() as db:
            return {row["key"] for row in db.execute("SELECT key FROM sessions WHERE provider='claude' AND id LIKE 'project:%'")}

    def mark_unavailable(self, provider, detail, present_keys=None, source_kind=None, project_scope=None):
        # Keep completed replies and reviewed rows. Only unreviewed live work
        # loses confirmation; a healthy scan can limit this to missing sessions.
        present_keys = set(present_keys) if present_keys is not None else set()
        with self.lock, self.connect() as db:
            rows = db.execute("""
                SELECT key,event_id,extra FROM sessions
                WHERE provider=? AND status IN ('cooking','needs_you')
                  AND (reviewed_event IS NULL OR reviewed_event <> event_id)
            """, (provider,)).fetchall()
            for row in rows:
                if self._extra(row["extra"]).get("history_checking") is True:
                    continue
                if source_kind is not None and self._extra(row["extra"]).get("source_kind", "local") != source_kind:
                    continue
                if source_kind == "project" and self._extra(row["extra"]).get("project_scope") != project_scope:
                    continue
                if row["key"] in present_keys:
                    continue
                event = hashlib.sha256((row["event_id"] + ":disconnected").encode()).hexdigest()[:24]
                pending = self._pending_codex_activity.get(row["key"])
                extra = row["extra"]
                if pending:
                    fields = self._extra(extra)
                    active_event, original, latest = pending
                    if row["event_id"] == active_event and fields.get("last_activity_at") == original:
                        extra = json.dumps(dict(fields, last_activity_at=latest))
                db.execute("UPDATE sessions SET status='disconnected',detail=?,event_id=?,extra=? WHERE key=?",
                           (detail, event, extra, row["key"]))
