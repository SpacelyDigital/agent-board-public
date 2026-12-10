#!/usr/bin/env python3
"""Local-only status collector and display feed. Requires Python 3.9+, no packages."""

import argparse
import copy
import hashlib
import json
import logging
import os
import plistlib
import re
import secrets
import select
import signal
import socket
import socketserver
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from local_quota import ClaudeLocalQuota, STALE_SECONDS, parse_codex_observation

from board_store import BoardStore, Conflict, saved_desktop_identity, valid_desktop_chat_id
from claude_source import ClaudeSource
from codex_source import CodexSource
from chat_links import (DESKTOP_CHAT_ID, DESKTOP_CHAT_ID_PREFIX, DESKTOP_CHAT_URLS,
                        chat_url, open_command, UnsupportedChatLink)

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger("agent-board")
SNAPSHOT_LOCK_TIMEOUT = 1.0
# Claude Desktop names a project worker this until its thread gets a title.
UNTITLED_PROJECT_WORKER = "Local session (from a project)"
# Local sessions tied to their project threads; a link never changes.
PROJECT_LINK_LIMIT = 4096
# Off-screen states are inferred only once the Claude reader has matched local
# sessions to their threads, or after this long if it never finishes.
PROJECT_LINKS_GRACE = 5 * 60
STATUS_HEARTBEAT_SECONDS = 15.0
PROJECT_HEARTBEAT_SECONDS = 45.0


def _runtime_build_label():
    if not getattr(sys, "frozen", False):
        return "Development build"
    try:
        executable = Path(sys.executable)
        contents = executable.parent.parent
        if executable.parent.name != "MacOS" or contents.name != "Contents":
            return "Version unavailable"
        with (contents / "Info.plist").open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            return "Version unavailable"
        info = plistlib.loads(raw)
        version, build = info.get("CFBundleShortVersionString"), info.get("CFBundleVersion")
        if (not isinstance(version, str) or len(version) > 32
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,2}", version)
                or not isinstance(build, str) or not re.fullmatch(r"[1-9][0-9]{0,8}", build)):
            return "Version unavailable"
        return f"Version {version} (build {build})"
    except Exception:
        return "Version unavailable"


# Capture the running package's identity once, rather than reading a replacement
# bundle later and labeling an older collector with the newer build number.
BUILD_LABEL = _runtime_build_label()


class _UnselectedSource:
    def __init__(self, provider):
        self.provider = provider


class SnapshotBusy(OSError):
    """A state publication is still in progress."""


class Monitor:
    def __init__(self, data_dir, codex_root=None, claude_root=None, interval=2, usage_enabled=False, projects_enabled=False,
                 claude_desktop_root=None, sandbox=False, source_grants=None, store_profile=False, sample_mode=False,
                 claude_chat_source=None, chatgpt_chat_source=None, local_sources_only=False):
        self.local_sources_only = not sandbox
        if usage_enabled or projects_enabled:
            raise ValueError("Account sources are unavailable in this edition.")
        if store_profile and not sandbox:
            raise ValueError("The Store profile requires sandbox source access.")
        desktop_chat_sources = {provider: reader for provider, reader in
                                (("claude", claude_chat_source), ("chatgpt", chatgpt_chat_source))
                                if reader is not None}
        if self.local_sources_only:
            for provider, reader in desktop_chat_sources.items():
                expected = ClaudeDesktopChatSource if provider == "claude" else ChatGPTDesktopChatSource
                if type(reader) is not expected:
                    raise ValueError("Only local desktop observations are supported in this edition.")
                reader.visible_only = True
                if provider == "chatgpt":
                    reader.allow_window_ids = False
        if desktop_chat_sources and (sandbox or store_profile or sample_mode
                                     or any(root is not None for root in
                                            (codex_root, claude_root, claude_desktop_root))):
            raise ValueError("Desktop chat status requires a direct native launch.")
        if source_grants is None:
            # Explicit-root model fixtures predate the native grant bridge.
            # The packaged entry always supplies its validated three grants.
            source_grants = dict.fromkeys(("codex", "claude", "claude_desktop"), True)
        if (not isinstance(source_grants, dict) or set(source_grants) != {"codex", "claude", "claude_desktop"}
                or any(type(value) is not bool for value in source_grants.values())):
            raise ValueError("Source grants must be the validated folder-access choices.")
        if type(sample_mode) is not bool:
            raise ValueError("Sample mode must be an explicit choice.")
        if sample_mode and (not sandbox or not store_profile or any(source_grants.values())
                            or usage_enabled or projects_enabled):
            raise ValueError("Sample mode requires the Store sandbox with every provider source disabled.")
        if sandbox and any(value is None for value in (codex_root, claude_root, claude_desktop_root)):
            raise ValueError("Sandbox monitoring requires explicit authorized source folders.")
        source_allowed = {"codex": not sandbox or source_grants["codex"],
                          "claude": not sandbox or source_grants["claude"] and source_grants["claude_desktop"]}
        board_directory = Path(data_dir)
        if sample_mode:
            # A separate directory also separates SQLite's initialization lock,
            # recovery files and preferences from the live board.
            if not board_directory.is_absolute() or ".." in board_directory.parts:
                raise ValueError("Sample data requires a regular private directory.")
            system_aliases = {Path("/var"): Path("/private/var"), Path("/tmp"): Path("/private/tmp")}
            for ancestor in (board_directory, *board_directory.parents):
                if ancestor.is_symlink() and (ancestor not in system_aliases
                                               or ancestor.resolve() != system_aliases[ancestor]
                                               or ancestor.lstat().st_uid != 0):
                    raise ValueError("Sample data requires a regular private directory.")
            board_directory = board_directory.resolve()
            board_directory = board_directory / "sample-board"
            board_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = board_directory.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o700):
                raise ValueError("Sample data requires a regular private directory.")
        self.store = BoardStore(board_directory / "board.sqlite3")
        self.remote_catalog = None
        self.host_reader = None
        if not (sandbox or sample_mode or store_profile):
            from remote_codex_catalog import RemoteCodexCatalog
            from codex_host_reader import CodexHostReader
            self.remote_catalog = RemoteCodexCatalog(board_directory)
            self.host_reader = CodexHostReader(board_directory)
        self.sandbox = sandbox
        self.store_profile = store_profile
        self.sample_mode = sample_mode
        self.desktop_chat_sources = desktop_chat_sources
        self.hidden_desktop_providers = (set(DESKTOP_CHAT_URLS) if self.local_sources_only else
                                         DESKTOP_CHAT_URLS.keys() - desktop_chat_sources.keys())
        self.sources = [] if sample_mode else [
            _UnselectedSource("codex") if not source_allowed["codex"] else
            CodexSource(codex_root, confine_paths=sandbox or self.local_sources_only, snapshot_parent=board_directory),
            _UnselectedSource("claude") if not source_allowed["claude"] else
            ClaudeSource(claude_root, desktop_root=Path(claude_desktop_root),
                         desktop_scope_root=Path(claude_desktop_root),
                         allow_commands=False, confine_paths=True) if sandbox else
            ClaudeSource(claude_root, allow_commands=not self.local_sources_only, confine_paths=self.local_sources_only)]
        self.interval = interval
        self.health = []
        self.source_completed = {}
        self.desktop_views = {}
        self.active_project_workers = {}
        self.project_worker_threads = {}
        self.project_thread_active_at = {}
        self.project_links_ready = False
        self.project_links_since = time.time()
        self.lock = threading.RLock()
        # This lock never covers storage or provider reads, so a stalled scan
        # cannot also prevent the HTTP endpoint from reporting stale health.
        self.refresh_lock = threading.Lock()
        self.refresh_state = {name: {"completed": time.monotonic(), "failed": False}
                              for name in ("status", "projects")}
        self.stop = threading.Event()
        self.last_scan = None
        self.token = secrets.token_urlsafe(32)
        self.project_source = None
        self.project_scope = None
        self.project_recheck = threading.Event()
        self.project_failed_channels = set()
        self.project_confirmed = set()
        self.project_receipt_times = {}
        self.project_channels = set()
        self.project_health = ({"id": "claude_projects", "name": "Claude projects", "available": False,
                                "detail": "Claude project status is connecting.", "last_seen": None}
                               if self.project_source else None)
        # Usage has its own worker and lock. Network or Keychain delays cannot
        # prevent the local conversation board from refreshing or being reviewed.
        self.usage_source = None
        self.usage_lock = threading.Lock()
        self.local_claude_quota = (ClaudeLocalQuota(claude_root or Path.home() / ".claude")
                                  if (sandbox or self.local_sources_only) and not store_profile and source_grants["claude"] else None)
        self.local_codex_usage = None
        self.local_codex_granted = (sandbox or self.local_sources_only) and source_grants["codex"]
        self.usage = [{"id": provider, "name": name, "available": False, "stale": False,
                       "loading": self.usage_source is not None, "updated_at": None, "windows": [],
                       "error": None if self.usage_source is not None else (
                           "Account usage is unavailable in this sandbox preview while provider integration is being verified."
                           if sandbox else "Account usage is turned off or unavailable for these sources.")}
                      for provider, name in (("claude", "Claude"), ("codex", "Codex"))]
        if self.sample_mode:
            with self.store.lock, self.store.connect() as db:
                keys = {row[0] for row in db.execute("SELECT key FROM sessions")}
            if keys != {"codex:sample-codex", "claude:sample-claude"}:
                self.advance_samples("reset")
            self.scan()
            sample_now = time.time()
            self.usage = [
                {"id": "codex", "name": "Codex", "source": "sample", "sample": True,
                 "available": True, "updated_at": None, "stale": False, "loading": False,
                 "windows": [{"id": "weekly", "remaining_percent": 64, "reset_at": sample_now + 259200}]}
            ]

    def advance_samples(self, action):
        """Change only the two built-in examples in the isolated sample store."""
        if not self.sample_mode:
            raise ValueError("Sample controls are unavailable on the live board.")
        if not isinstance(action, str) or action not in {"cooking", "needs_you", "ready", "reset"}:
            raise ValueError("Choose Cooking, Needs you, Ready, or Reset samples.")
        with self.lock:
            now = time.time()
            with self.store.lock, self.store.connect() as db:
                row = db.execute("SELECT value FROM metadata WHERE key='sample_sequence'").fetchone()
                sequence = (int(row[0]) + 1 if row and isinstance(row[0], str) and len(row[0]) <= 12
                            and row[0].isascii() and row[0].isdigit() else 1)
                if action == "reset":
                    for table in ("sessions", "session_preferences", "background_sessions"):
                        db.execute("DELETE FROM " + table)
                latest = db.execute("SELECT max(updated_at) FROM sessions").fetchone()[0]
                if BoardStore._finite_number(latest):
                    now = max(now, latest + .000001)
                now = max(now, self.store.activated_at)
                db.execute("INSERT OR REPLACE INTO metadata VALUES ('sample_sequence', ?)", (str(sequence),))
            status = "cooking" if action == "reset" else action
            details = {"cooking": "This sample agent is working.",
                       "needs_you": "This sample chat is waiting for your input.",
                       "ready": "Your sample reply is ready to review."}
            preview = ("This is a sample reply. You can review, rename or snooze this chat without changing your real board."
                       if status == "ready" else "")
            self.store.apply([{"provider": provider, "id": "sample-" + provider,
                               "title": "Sample " + name + " chat", "cwd": "Sample project",
                               "status": status, "detail": details[status], "source_kind": "sample",
                               "event_id": "sample:" + str(sequence), "updated_at": now, "started_at": now,
                               "can_open": False, "preview": preview, "preview_kind": "assistant"}
                              for provider, name in (("codex", "Codex"), ("claude", "Claude"))], now)
            self.scan()

    def _refresh_result(self, name, success):
        with self.refresh_lock:
            self.refresh_state[name]["failed"] = not success
            if success:
                self.refresh_state[name]["completed"] = time.monotonic()

    @staticmethod
    def _warn(message, *args):
        # The same storage outage can also make the collector log unwritable.
        # Logging must never become a second failure in a recovery handler.
        try:
            LOG.warning(message, *args)
        except Exception:
            pass

    def refresh_health(self):
        """In-memory collector health, independent of conversation timestamps."""
        now = time.monotonic()
        with self.refresh_lock:
            result = {name: not state["failed"] and 0 <= now - state["completed"] <= limit
                      for name, state in self.refresh_state.items()
                      for limit in (max(STATUS_HEARTBEAT_SECONDS, self.interval * 3)
                                    if name == "status" else PROJECT_HEARTBEAT_SECONDS,)}
        return result

    def _health_snapshot(self):
        fresh = self.refresh_health()
        local = copy.deepcopy(self.health)
        if not fresh["status"]:
            if not local:
                local = [{"id": provider, "name": name, "last_seen": None}
                         for provider, name in (("codex", "Codex"), ("claude", "Claude Code"))]
                local.extend({"id": source.source_id, "name": source.name + " chats", "last_seen": None}
                             for source in self.desktop_chat_sources.values())
            for item in local:
                item.update(available=False, refresh_pending=item.get("available") is True, detail="Conversation status is not refreshing. Its last saved state is unconfirmed.")
        for item in local:
            completed = self.source_completed.get(item["id"])
            if completed is not None and time.monotonic() - completed > max(STATUS_HEARTBEAT_SECONDS, self.interval * 3):
                item.update(available=False, refresh_pending=item.get("refresh_pending", item.get("available") is True), detail="This source has not finished a recent check.")
        project = copy.deepcopy(self.project_health)
        if project and not fresh["projects"]:
            project.update(available=False, detail="Claude project status is not refreshing. Its last saved state is unconfirmed.")
        return local + ([project] if project else [])

    def scan(self):
        # Synchronous pass for samples and explicit callers. Production sources have independent workers.
        try:
            self._scan()
        except Exception:
            self._refresh_result("status", False)
            self._warn("Conversation refresh failed; retrying without recording source contents.")
        else:
            self._refresh_result("status", True)

    def _scan(self):
        if self.sample_mode:
            with self.lock:
                self._sample_health()
            return
        for source in self.sources:
            self._refresh_source(source)
        for source in self.desktop_chat_sources.values():
            self._refresh_source(source, desktop=True)

    def _sample_health(self):
        self.last_scan = time.time()
        self.health = [{"id": "samples", "name": "Sample data", "available": True, "sample": True,
                        "detail": "Sample data only. Real provider folders and accounts are not accessed.",
                        "last_seen": self.last_scan}]

    def _publish_health(self, status, successful):
        ident = status["id"]
        for index, previous in enumerate(self.health):
            if previous["id"] == ident:
                self.health[index] = status
                break
        else:
            self.health.append(status)
        self.source_completed[ident] = time.monotonic()
        if successful:
            self.last_scan = time.time()

    def _refresh_source(self, source, desktop=False):
        provider = source.provider if desktop or isinstance(source, _UnselectedSource) else (
            "codex" if isinstance(source, CodexSource) else "claude")
        ident = source.source_id if desktop else provider
        name = source.name + " chats" if desktop else ("Codex" if provider == "codex" else "Claude Code")
        try:
            if desktop:
                status = source.scan(self.store, time.time())
                # The reader owns its mutable working set. Serve the last completed
                # view while it performs the next catalog query or account check.
                view = copy.copy(source)
                view.cooking = dict(source.cooking)
                if hasattr(source, "latest_metadata"):
                    # Source adapters replace normalized row dictionaries on refresh.
                    view.latest_metadata = dict(source.latest_metadata)
                if hasattr(source, "idle"):
                    view.idle = dict(source.idle)
                with self.lock:
                    self.desktop_views[provider] = view
                    self._publish_health(status, True)
                    if provider == "claude" and self.project_source is not None and self.project_scope is None:
                        if getattr(view, "ownership_checked_at", None) is not None:
                            self.project_recheck.set()
            elif isinstance(source, _UnselectedSource):
                detail = ("Choose the Codex folder in Setup and Permissions to connect this source."
                          if provider == "codex" else
                          "Choose both Claude folders in Setup and Permissions to connect this source.")
                with self.lock:
                    self.store.mark_unavailable(provider, detail, source_kind="local" if provider == "claude" else None)
                    self._publish_health({"id": ident, "name": name, "available": False,
                                          "detail": detail, "last_seen": None}, True)
                if (self.sandbox or self.local_sources_only) and provider == "codex":
                    self.refresh_local_usage([], time.time())
            else:
                self._scan_local_source(source, provider)
        except Exception:
            self._warn("%s source scan failed; retrying without recording source contents.", ident)
            with self.lock:
                if desktop:
                    self.desktop_views.pop(provider, None)
                previous = next((item for item in self.health if item["id"] == ident), {})
                self._publish_health({"id": ident, "name": name, "available": False,
                                      "detail": "Session data could not be read. Retrying automatically.",
                                      "last_seen": previous.get("last_seen")}, False)

    def _scan_local_source(self, source, provider):
        now = time.time()
        local_codex_readings = []
        worker_proofs = {}
        source.revision_lookup = lambda ident, provider=provider: self.store.transcript_revision(ident, provider)
        if provider == "claude":
            source.tracked_ids = {ident for ident in self.store.session_ids("claude")
                                  if not ident.startswith(("project:", DESKTOP_CHAT_ID_PREFIX))}
        observations, status = source.scan(now, self.store.activated_at)
        if (self.sandbox or self.local_sources_only) and provider == "codex":
            for observation in observations:
                if observation.get("history_checking") is True:
                    continue
                reading = parse_codex_observation(observation.get("local_rate_limits"),
                                                  observation.get("local_rate_limits_at"), now=now)
                if reading is not None:
                    local_codex_readings.append(reading)
        with self.lock:
            self.store.set_background_sessions(provider, getattr(source, "background_reasons", {}), now)
            self.store.apply(observations, now)
            status = dict(status)
            status.setdefault("id", provider)
            status.setdefault("name", "Codex" if provider == "codex" else "Claude Code")
            status.setdefault("last_seen", now)
            if not status.get("available"):
                self.store.mark_unavailable(provider, "The source is unavailable. Its last working state is unconfirmed.", source_kind="local" if provider == "claude" else None)
            else:
                present_keys = set()
                normalized_rows = [(observation, self.store.normalize(observation, now))
                                   for observation in observations]
                saved_rows = self.store.get_many(normalized["key"] for _, normalized in normalized_rows
                                                 if normalized is not None)
                for observation, normalized in normalized_rows:
                    checking = observation.get("history_checking") is True
                    if observation.get("metadata_only") is True and not checking:
                        continue
                    if normalized is not None:
                        stored = saved_rows.get(normalized["key"])
                        if (stored and normalized["updated_at"] < stored["updated_at"] and not checking
                                and not (observation.get("confirmed_live") is True
                                         and normalized["status"] == stored["status"])):
                            continue
                        present_keys.add(normalized["key"])
                        if (provider == "claude" and stored and observation.get("project_worker_active_until")
                                and stored["event_id"] == normalized["event_id"]):
                            worker_proofs[stored["key"]] = (stored["event_id"], observation["project_worker_active_until"])
                self.store.mark_unavailable(provider,
                    "This conversation was not found in the latest source scan. Its last working state is unconfirmed.",
                    present_keys=present_keys, source_kind="local" if provider == "claude" else None)
            if provider == "claude":
                self.active_project_workers = worker_proofs
                links = {observation["key"]: observation["project_thread_key"] for observation in observations
                         if isinstance(observation.get("key"), str)
                         and isinstance(observation.get("project_thread_key"), str)
                         and observation["project_thread_key"].startswith("claude:index:project:")}
                if links:
                    merged = dict(self.project_worker_threads)
                    merged.update(links)
                    self.project_worker_threads = dict(list(merged.items())[-PROJECT_LINK_LIMIT:])
                if status.get("available") and not any(observation.get("history_checking") is True
                                                       for observation in observations
                                                       if isinstance(observation, dict)):
                    # Every history the reader sees is indexed, background
                    # sessions included, so each local project session is
                    # matched to its thread. The source's own count leaves
                    # background sessions out.
                    self.project_links_ready = True
            self._publish_health(status, True)
        if (self.sandbox or self.local_sources_only) and provider == "codex":
            self.refresh_local_usage(local_codex_readings, now)

    def refresh_local_usage(self, readings, now):
        """Expose provider observations already on this Mac, without account access."""
        if readings and self.local_codex_granted:
            newest = max(readings, key=lambda reading: reading["updated_at"])
            if self.local_codex_usage is None or newest["updated_at"] >= self.local_codex_usage["updated_at"]:
                self.local_codex_usage = copy.deepcopy(newest)
        if self.local_codex_usage is not None and self.local_codex_granted:
            codex = copy.deepcopy(self.local_codex_usage)
            expired = any(window["reset_at"] <= now for window in codex["windows"])
            codex["stale"] = now - codex["updated_at"] > STALE_SECONDS or expired or not readings
            codex["error"] = ("Waiting for another verified local usage reading."
                              if codex["stale"] else None)
            if "credits" in codex:
                codex["credits"]["stale"] = now - codex["credits"]["observed_at"] > STALE_SECONDS or not readings
        else:
            codex = {"id": "codex", "name": "Codex", "source": "local_record", "available": False,
                     "updated_at": None, "stale": False, "loading": False, "windows": [],
                     "error": ("Waiting for a local Codex session to report weekly usage."
                               if self.local_codex_granted else "Choose the Codex folder to show local usage.")}
        claude = (self.local_claude_quota.scan(now) if self.local_claude_quota else
                  {"id": "claude", "name": "Claude", "source": "local_export", "available": False,
                   "updated_at": None, "stale": False, "loading": False, "windows": [],
                   "error": ("Not available in the App Store edition." if self.store_profile else
                             "Choose the Claude Sessions folder to read its local usage export.")})
        with self.usage_lock:
            self.usage = [claude, codex]

    def run(self):
        while not self.stop.is_set():
            try:
                self.scan()
            except Exception:
                # Keep the retry loop alive even if a future scan wrapper has
                # a bug. Error reporting here remains entirely in memory.
                self._refresh_result("status", False)
                self._warn("Conversation collector interrupted; retrying without recording source contents.")
            self.stop.wait(self.interval)

    def request_stop(self):
        self.stop.set()
        self.project_recheck.set()

    def workers(self):
        from functools import partial
        if self.sample_mode:
            yield "sample-collector", self.run
        else:
            for source in self.sources:
                ident = source.provider if isinstance(source, _UnselectedSource) else ("codex" if isinstance(source, CodexSource) else "claude")
                yield "local-" + ident, partial(self.run_source, source, False)
            for provider, source in self.desktop_chat_sources.items():
                yield "chat-" + provider, partial(self.run_source, source, True)
        if self.host_reader is not None:
            yield "remote-codex-host", self.run_codex_host
        yield "usage-collector", self.run_usage
        yield "claude-project-collector", self.run_projects

    def run_source(self, source, desktop):
        while not self.stop.is_set():
            started = time.monotonic()
            self._refresh_source(source, desktop)
            self._refresh_result("status", True)
            self.stop.wait(max(0, self.interval - (time.monotonic() - started)))

    def run_codex_host(self):
        while not self.stop.is_set():
            self.host_reader.refresh()
            self.stop.wait(2)

    def run_usage(self):
        if self.usage_source is None:
            return
        while not self.stop.is_set():
            try:
                result = self.usage_source.scan(time.time())
                if not isinstance(result, list):
                    raise ValueError("Invalid usage update")
                with self.usage_lock:
                    self.usage = copy.deepcopy(result)
            except Exception:
                self._warn("Usage refresh failed; clearing readings until retry.")
                with self.usage_lock:
                    for item in self.usage:
                        item.update(available=False, loading=False, windows=[], updated_at=None,
                                    stale=False, error="Usage could not be refreshed.")
                        item.pop("credits", None)
            self.stop.wait(60)

    def _claude_ownership_receipt(self):
        with self.lock:
            view = self.desktop_views.get("claude")
            if view is not None and getattr(view, "ownership_checked_at", None) is not None:
                return view.ownership_scope(), view.ownership_checked_at
        return None, None

    def scan_projects(self):
        if self.project_source is None:
            return
        try:
            self._scan_projects()
        except Exception:
            self._refresh_result("projects", False)
            self._warn("Project refresh failed; retrying without recording source contents.")
        else:
            self._refresh_result("projects", True)

    def _scan_projects(self):
        # Cloud account reads never hold the lock used by local status and UI
        # actions. The result is applied atomically after its bounded request.
        with self.lock:
            self.project_source.tracked_ids = self.store.tracked_project_keys()
        now = time.time()
        observations, health = self.project_source.scan(now, self.store.activated_at)
        self._publish_projects(observations, health)

    def _publish_projects(self, observations, health):
        scope = health.pop("_account_scope", None)
        if not isinstance(scope, str) or not re.fullmatch(r"[0-9a-f]{64}", scope):
            scope = None
        observations = [row for row in observations if scope and row.get("project_scope") == scope]
        failed_channels = set(health.pop("_failed_channels", ()))
        channels = set(health.pop("_visible_channels", ()))
        deferred = health.pop("_deferred_thread_ids", [])
        for field in ("_root_checks", "_timeline_cursors", "_retry_after"):
            health.pop(field, None)
        with self.lock:
            received_at = time.time()
            self.store.apply(observations, received_at)
            present = {normalized["key"] for row in observations
                       if (normalized := self.store.normalize(row, received_at)) is not None}
            prefix = "claude:project:" + scope + ":" if scope else "claude:project:"
            for ident in deferred:
                if isinstance(ident, str) and ident.startswith("project:"):
                    key = prefix + ident[len("project:"):]
                    if key in self.project_source.tracked_ids:
                        present.add(key)
            if scope:
                self.store.mark_unavailable("claude", "The project's working state could not be confirmed in the latest check.",
                                            present_keys=present, source_kind="project", project_scope=scope)
            self.project_scope = scope
            self.project_channels = channels
            self.project_failed_channels = failed_channels
            self.project_confirmed = {row["id"] for row in observations
                                      if row.get("metadata_only") is not True and
                                      0 <= received_at - row.get("project_status_observed_at", 0) <= 35}
            self.project_receipt_times = {row["id"]: row["project_status_observed_at"] for row in observations
                                          if row["id"] in self.project_confirmed}
            self.project_health = health

    def run_projects(self):
        if self.project_source is None:
            return
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                self.scan_projects()
            except Exception:
                self._refresh_result("projects", False)
                self._warn("Project collector interrupted; retrying without recording source contents.")
            # Keep a start-to-start cadence. Slow history verification must
            # not add another full polling interval to the visible state lag.
            due = started + 15
            while not self.stop.is_set():
                delay = max(0, due - time.monotonic())
                if not delay or not self.project_recheck.wait(delay):
                    break
                self.project_recheck.clear()
                if self.stop.is_set():
                    break
                try:
                    with self.lock:
                        waiting = self.project_scope is None
                    if waiting:
                        rows, health = self.project_source.recheck_ownership(time.time())
                        if health.get("_account_scope"):
                            self._publish_projects(rows, health)
                except Exception:
                    self._warn("Project ownership recheck failed; waiting for the scheduled refresh.")

    def _visible_project_work(self, now, desktop_scope):
        if not desktop_scope or desktop_scope != self.project_scope:
            return set()
        view = self.desktop_views.get("claude")
        scope, observed, working = getattr(view, "project_work", (None, 0, ()))
        if scope != desktop_scope or not 0 <= now - observed <= DesktopChatSource.DISPLAY_GRACE or not working:
            return set()
        keys = ("claude:project:" + scope + ":" + ident[len("project:"):] for ident in working)
        return {key for key, row in self.store.get_many(keys).items()
                if row.get("source_kind") == "project" and row.get("project_role") == "thread"
                and row.get("project_scope") == scope and row["id"] in working
                and row.get("project_channel_id") in self.project_channels
                and row["id"] == f"project:{row.get('project_channel_id')}:thread:{row.get('project_thread_id')}"}

    @staticmethod
    def _apply_visible_project_work(snapshot, working_keys):
        if not working_keys:
            return
        for group in ("sessions", "background"):
            for row in list(snapshot[group]):
                if row["key"] not in working_keys:
                    continue
                old_status = row["status"]
                row.update(status="cooking", detail="Claude is working in this project thread.",
                           notification_eligible=False, _desktop_project_work=True)
                for field in ("attention_since", "preview", "preview_kind", "preview_at"):
                    row.pop(field, None)
                if group == "sessions":
                    snapshot["counts"][old_status] -= 1
                    snapshot["counts"]["cooking"] += 1
                elif group == "background" and row.get("placement_override") != "background":
                    row.pop("background_reason", None)
                    snapshot[group].remove(row)
                    snapshot["sessions"].append(row)
                    snapshot["counts"]["cooking"] += 1

    def _project_links_ready(self, now):
        return self.project_links_ready or not 0 <= now - self.project_links_since < PROJECT_LINKS_GRACE

    def _linked_thread_keys(self, now, index_keys):
        """Off-screen threads whose local session is working, or just stopped
        after work that a review has not seen yet."""
        links = self.project_worker_threads
        keys = {links[key] for key, proof in self.active_project_workers.items()
                if key in links and now < proof[1]}
        window = DesktopChatSource.INDEX_WORKER_SETTLE + 30
        recent = {thread: stamp for thread, stamp in self.project_thread_active_at.items()
                  if 0 <= now - stamp <= window and thread not in keys and thread not in index_keys}
        if recent:
            keys.update(thread for thread, row in self.store.get_many(recent).items()
                        if row.get("reviewed_event") == row.get("event_id")
                        and (row.get("reviewed_at") or 0) < recent[thread])
        return {key for key in keys if key not in index_keys}

    def _project_thread_work(self, snapshot, now):
        """Local sessions on this Mac that belong to sidebar project threads.

        A thread's wakes name its project and thread, so its local session is
        tied to the exact sidebar row. That session's live state is the best
        evidence of the thread's work while Claude shows a different project.
        """
        links = self.project_worker_threads
        threads = {}
        if not links:
            return threads
        for group in ("sessions", "background", "history"):
            for row in snapshot[group]:
                thread = links.get(row.get("key"))
                if not thread or row.get("provider") != "claude":
                    continue
                proof = self.active_project_workers.get(row["key"])
                active = bool(proof and row.get("status") == "cooking" and proof[0] == row.get("event_id")
                              and now < proof[1])
                info = threads.setdefault(thread, {"active": False, "busy": False, "last": 0.0,
                                                   "active_at": 0.0, "workers": set()})
                info["active"] = info["active"] or active
                # A session that may still be working (its proof lapsed for a
                # moment, or its history is being checked) settles nothing.
                info["busy"] = info["busy"] or row.get("status") == "cooking" or row.get("history_checking") is True
                if BoardStore._finite_number(row.get("updated_at")):
                    info["last"] = max(info["last"], float(row["updated_at"]))
                info["workers"].add(row["key"])
        seen = self.project_thread_active_at
        for thread, info in threads.items():
            if info["active"]:
                seen[thread] = now
            info["active_at"] = seen.get(thread, 0.0)
        if len(seen) > PROJECT_LINK_LIMIT:
            for thread in sorted(seen, key=seen.get)[:len(seen) - PROJECT_LINK_LIMIT]:
                del seen[thread]
        return threads

    def _record_index_inference(self, row, status, stamp, detail, generation):
        """Save a lifecycle step inferred for an off-screen sidebar thread.

        Saving it, rather than only showing it, keeps Review, History and the
        thread's next real state consistent. What Claude lists later wins.
        """
        view = self.desktop_views.get("claude")
        window = getattr(view, "window_fields", None)
        change = {"provider": "claude", "id": row["id"], "title": row.get("title") or "Claude project thread",
                  **(window(row["id"]) if callable(window) else {}),
                  "source_kind": "desktop_project_index", "status": status, "event_id": generation,
                  "turn_id": generation, "updated_at": stamp, "detail": detail,
                  "confirmed_live": False, "notification_eligible": False}
        try:
            self.store.apply([change], time.time())
            saved = self.store.get(row["key"])
        except Exception:
            self._warn("Could not save the state of an off-screen project thread.")
            return None
        if not saved or saved.get("turn_id") != generation or saved.get("status") != status:
            return None
        update = {"status": status, "event_id": saved["event_id"], "turn_id": generation,
                  "updated_at": saved["updated_at"], "detail": saved.get("detail") or detail}
        if saved.get("attention_since"):
            update["attention_since"] = saved["attention_since"]
        return update

    @staticmethod
    def _retain_project_index(snapshot, view, index_keys, now, threads=None, record=None, ready=True):
        """Keep sidebar project threads steady and truthful while off screen.

        Claude Desktop only exposes the sidebar of the project it is showing.
        Switching projects, scrolling, or one slow read used to drop every other
        project's thread from the board. Waiting and ready threads now keep their
        last listed state, labelled with when they were last seen, until Claude
        lists them again, the owner reviews them, or INDEX_RETAIN passes.

        Working is different: it ends on its own. A thread whose local session
        on this Mac is working shows Cooking from that session. When that
        session stops, the thread moves to Ready, also after a review when the
        session did new work. Without a local session, a thread last seen
        working moves to Unconfirmed after INDEX_COOKING_RETAIN, so Cooking
        never shows work nobody can see. Nothing is inferred until the reader
        has matched sessions to threads (ready), or while a session may still
        be working.
        """
        seen = getattr(view, "index_seen", {}) if view is not None else {}
        retain = getattr(view, "INDEX_RETAIN", DesktopChatSource.INDEX_RETAIN)
        cooking_retain = getattr(view, "INDEX_COOKING_RETAIN", DesktopChatSource.INDEX_COOKING_RETAIN)
        slack = getattr(view, "INDEX_WORKER_SLACK", DesktopChatSource.INDEX_WORKER_SLACK)
        settle = getattr(view, "INDEX_WORKER_SETTLE", DesktopChatSource.INDEX_WORKER_SETTLE)
        threads = threads or {}
        counts = snapshot["counts"]

        def clock(stamp):
            moment, today = time.localtime(stamp), time.localtime(now)
            if (moment.tm_year, moment.tm_yday) == (today.tm_year, today.tm_yday):
                return time.strftime("%-I:%M %p", moment).lower()
            return time.strftime("%b %-d, %-I:%M %p", moment).replace("AM", "am").replace("PM", "pm")

        def stopped_at(row):
            # An inferred Ready step remembers when its session stopped, so a
            # later stop of the same thread's work replaces it.
            turn = str(row.get("turn_id") or "")
            if row["status"] != "ready" or not turn.startswith("stopped:"):
                return None
            try:
                value = float(turn.partition(":")[2])
            except ValueError:
                return None
            return value if BoardStore._finite_number(value) and value > 0 else None

        def unconfirmed_since(row):
            # An inferred Unconfirmed step remembers when Claude last showed
            # the thread working, so a local session found later can settle it.
            # Build 117 saved the time of the inference instead, which equals
            # the row's own time; such a step has no reference (0).
            turn = str(row.get("turn_id") or "")
            if row["status"] != "disconnected" or not turn.startswith("unconfirmed:"):
                return None
            try:
                value = float(turn.partition(":")[2])
            except ValueError:
                return None
            if not BoardStore._finite_number(value) or value <= 0:
                return None
            saved = row.get("updated_at")
            return 0.0 if BoardStore._finite_number(saved) and abs(value - float(saved)) < 0.001 else value

        def set_status(row, status, **fields):
            if row["status"] != status:
                counts[row["status"]] -= 1
                counts[status] += 1
            if status not in ("ready", "needs_you"):
                for field in ("attention_since", "preview", "preview_kind", "preview_at"):
                    row.pop(field, None)
            row.update(status=status, **fields)

        for group in ("sessions", "history", "background"):
            for row in snapshot[group]:
                if row.get("source_kind") == "desktop_project_index" and isinstance(row.get("title"), str):
                    # Rows saved by earlier builds still carry the sidebar's label.
                    row["title"] = DesktopChatSource.strip_index_title(row["title"]) or row["title"]
        for row in list(snapshot["sessions"]):
            if row.get("source_kind") != "desktop_project_index" or row["key"] in index_keys:
                continue
            since = unconfirmed_since(row)
            last = seen.get(row["id"]) or since or row.get("observed_at") or row.get("updated_at") or 0
            work = threads.get(row["key"])
            recent = bool(work and work["active_at"] and 0 <= now - work["active_at"] <= settle)
            settled = bool(work and not work["active"] and not work["busy"] and now - work["last"] >= settle)
            if work and (work["active"] or (recent and not settled)):
                set_status(row, "cooking", detail="Claude is working in this thread on this Mac.",
                           index_stale=False, worker_linked=True, notification_eligible=False)
                continue
            reviewed = row.get("reviewed_event") == row.get("event_id")
            update = None
            if record is not None and ready and (not work or settled):
                updated = row.get("updated_at") or 0
                reviewed_at = (row.get("reviewed_at") or 0) if reviewed else 0
                stopped = stopped_at(row)
                # The work the card shows has ended, a later session of this
                # thread stopped after the one it shows, or newer work has run
                # and ended since. A review only yields to work after it.
                ended = work and work["last"] > reviewed_at and (
                    (row["status"] == "cooking" and work["last"] >= last - slack)
                    or (since is not None and work["last"] >= since - slack)
                    or (stopped is not None and work["last"] > stopped + 1)
                    or work["active_at"] > max(updated, reviewed_at))
                if ended:
                    # Stamped no earlier than the last time it was seen working,
                    # so this step is saved once.
                    update = record(row, "ready", max(work["last"], work["active_at"], updated),
                                    f"Claude stopped working at {clock(work['last'])}. "
                                    "Open the project in Claude to see whether it needs you.",
                                    f"stopped:{work['last']:.6f}")
                elif row["status"] == "cooking" and not 0 <= now - last <= cooking_retain:
                    update = record(row, "disconnected", max(now, updated),
                                    f"Claude last showed this thread working at {clock(last)}. "
                                    "Open the project in Claude to refresh it.", f"unconfirmed:{last:.6f}")
            if update:
                set_status(row, update.pop("status"), **update)
            elif reviewed:
                # Shown only while its session worked; it returns to History.
                snapshot["sessions"].remove(row)
                counts[row["status"]] -= 1
                continue
            unconfirmed = unconfirmed_since(row) is not None
            # While evidence is still due (right after launch, or from a
            # session that may still be working), a working card stays put.
            pending = not ready or bool(work and not settled)
            limit = cooking_retain if row["status"] == "cooking" and not pending else retain
            if ((row["status"] not in ("cooking", "needs_you", "ready") and not unconfirmed)
                    or not 0 <= now - last <= limit):
                snapshot["sessions"].remove(row)
                counts[row["status"]] -= 1
                row["background_reason"] = "project_thread_not_listed"
                snapshot["background"].append(row)
                continue
            detail = row.get("detail") or ""
            if "Open the project in Claude" not in detail:
                detail = f"{detail} Last seen in Claude at {clock(last)}; open the project in Claude to refresh it."
            row.update(index_stale=True, notification_eligible=False, last_listed_at=last, detail=detail.strip())

    def _show_local_project_work(self, snapshot, now):
        if not self.active_project_workers:
            return
        # Only a positive, current lifecycle shows a worker. Most workers are
        # tied to their thread by its wakes; a different working project cannot
        # prove that it owns a worker without that link.
        workers = []
        for row in snapshot["background"]:
            proof = self.active_project_workers.get(row["key"])
            if (proof and row.get("source_background_reason") == "internal_project_worker"
                    and row.get("placement_override") == "auto" and not row.get("source_unavailable")
                    and row["status"] == "cooking" and proof[0] == row["event_id"] and now < proof[1]):
                row["active_project_worker"] = True
                workers.append(row)
        if not workers:
            return
        # An unlinked titled worker shares its thread's title. Hide it only when
        # that exact thread already shows on the board, so a card never swaps
        # places because some other project is working.
        def fold(title):
            return " ".join(str(title or "").split()).casefold()
        on_board = {fold(row.get("title")) for row in snapshot["sessions"]
                    if row.get("source_kind") in ("project", "visible_project", "desktop_project_index")
                    and row["status"] == "cooking" and not row.get("index_stale")}
        # A worker tied to its thread by the thread's wakes: that thread's card
        # carries the work, and an untitled worker can borrow the thread's title.
        links = self.project_worker_threads
        threads_on_board = {row["key"] for row in snapshot["sessions"]
                            if row.get("source_kind") == "desktop_project_index"}
        thread_titles = {row["key"]: row["title"] for group in ("sessions", "history", "background")
                         for row in snapshot[group]
                         if row.get("source_kind") == "desktop_project_index" and isinstance(row.get("title"), str)}
        untitled = []
        for row in list(workers):
            thread = links.get(row["key"])
            if thread in threads_on_board:
                workers.remove(row)
                continue
            if (thread and thread_titles.get(thread)
                    and fold(row.get("title")) in ("", fold(UNTITLED_PROJECT_WORKER))):
                row["title"] = thread_titles[thread]
        for row in workers:
            title = fold(row.get("title"))
            if not title or title == fold(UNTITLED_PROJECT_WORKER):
                untitled.append(row)
            elif title not in on_board:
                snapshot["background"].remove(row)
                row.pop("background_reason", None)
                snapshot["sessions"].append(row)
                snapshot["counts"]["cooking"] += 1
        if untitled:
            snapshot["sessions"].append({
                "key": "summary:claude-project-workers", "id": "active-project-workers",
                "provider": "claude", "source_kind": "project_worker_summary",
                "title": "Claude is working in a local project session" if len(untitled) == 1
                         else f"Claude is working in {len(untitled)} project sessions",
                "status": "cooking", "updated_at": min(item["updated_at"] for item in untitled),
                "open_label": "Show sessions", "can_open": False,
                "detail": "Open Background to see the individual local project sessions.",
                "notification_eligible": False, "source_unavailable": False})
            snapshot["counts"]["cooking"] += 1

    def snapshot(self, reviewed_before=None):
        if not self.lock.acquire(timeout=SNAPSHOT_LOCK_TIMEOUT):
            raise SnapshotBusy("The local collector is still refreshing.")
        try:
            now = time.time()
            desktop_scopes = {provider: source.ownership_scope() for provider, source in self.desktop_views.items()
                              if hasattr(source, "ownership_scope")}
            working_keys = self._visible_project_work(now, desktop_scopes.get("claude"))
            view = self.desktop_views.get("claude")
            index = view.current_index(now) if view and self.local_sources_only else {}
            index_keys = {"claude:index:" + ident for ident in index}
            # A reviewed off-screen thread whose session on this Mac is working
            # again returns to the board, like any thread with new work.
            linked = self._linked_thread_keys(now, index_keys) if self.local_sources_only else set()
            snapshot = self.store.snapshot(hidden_desktop_providers=self.hidden_desktop_providers,
                                           project_scope=self.project_scope, reviewed_before=reviewed_before,
                                           working_keys=tuple(sorted(set(working_keys) | linked)),
                                           index_keys=tuple(sorted(index_keys)))
            for provider, source in self.desktop_views.items():
                if self.local_sources_only:
                    for item in source.visible_chats(now).values():
                        if item["status"] == "cooking":
                            snapshot["sessions"].append(item)
                            snapshot["counts"]["cooking"] += 1
                        else:
                            snapshot["background"].append(item)
                else:
                    idle = source.open_chats(now)
                    saved = self.store.session_ids(provider, candidates=idle)
                    snapshot["background"].extend(item for ident, item in idle.items() if ident not in saved)
            threads = self._project_thread_work(snapshot, now)
            self._retain_project_index(snapshot, view, index_keys, now, threads,
                                       self._record_index_inference if self.local_sources_only else None,
                                       ready=self._project_links_ready(now))
            self._apply_visible_project_work(snapshot, working_keys)
            sources = self._health_snapshot()
            source_health = {source.get("id"): source for source in sources}
            for group in ("sessions", "history", "background"):
                for item in snapshot[group]:
                    if self.sample_mode:
                        item.update({"sample": True, "can_open": False, "source_unavailable": False,
                                     "source_unavailable_detail": "", "notification_eligible": False})
                        continue
                    source_id = item["provider"]
                    desktop_chat = self.desktop_views.get(source_id) if item.get("source_kind") == "desktop_chat" else None
                    if item.get("source_kind") == "desktop_project_index":
                        item["visible_only"] = True
                        item["notification_eligible"] = bool(item.get("notification_eligible") and view
                                                            and item["id"] in view.announced_waits)
                    if (item.get("source_kind") == "desktop_chat" or item.get("visible_only")) and source_id in self.desktop_chat_sources:
                        source_id = self.desktop_chat_sources[source_id].source_id
                    elif source_id == "claude" and (item.get("source_kind") == "project"
                                                   or item["id"].startswith("project:")):
                        source_id = "claude_projects"
                    health = source_health.get(source_id)
                    unavailable = health is None or health.get("available") is not True
                    detail = health.get("detail") if health else None
                    if health is None or health.get("refresh_pending"):
                        item["refresh_pending"] = True
                    if (source_id == "claude_projects" and self.project_scope and
                            (item.get("project_channel_id") not in self.project_channels or
                             (item.get("project_channel_id") in self.project_failed_channels and
                              item["id"] not in self.project_confirmed))):
                        unavailable = True
                        detail = "This project could not be confirmed in the latest check."
                    owns_saved_event = getattr(desktop_chat, "owns_saved_event", None)
                    if (callable(owns_saved_event) and not item.get("catalog_only")
                            and not owns_saved_event(item, desktop_scopes.get(item["provider"]))):
                        unavailable = True
                        detail = "This saved chat belongs to a different or unconfirmed sign-in."
                        item["notification_eligible"] = False
                    if (desktop_chat is not None and not unavailable and item["status"] == "cooking"
                            and item["id"] not in desktop_chat.cooking):
                        unavailable = True
                        detail = f"This chat was not observed in the latest {desktop_chat.name} status check."
                    needs_input = getattr(desktop_chat, "needs_input", None)
                    if (not unavailable and item["status"] == "needs_you" and callable(needs_input)
                            and not needs_input(item["id"])):
                        unavailable = True
                        detail = "Claude did not confirm that this chat still needs input."
                        item["notification_eligible"] = False
                    if item.pop("_desktop_project_work", False):
                        # A matching open thread is live even if a neighboring
                        # cloud request timed out. This path never confirms Ready.
                        unavailable = False
                    elif source_id == "claude_projects" and item.get("notification_eligible"):
                        item["notification_eligible"] = bool(not unavailable and
                            0 <= now - self.project_receipt_times.get(item["id"], 0) <= 35)
                    item["source_unavailable"] = unavailable
                    item["source_unavailable_detail"] = (
                        " ".join(detail.split())[:240] if isinstance(detail, str) and detail.strip()
                        else "The source is unavailable. This is its last saved state."
                    ) if unavailable else ""
            self._show_local_project_work(snapshot, now)
            # Both clients count the same actionable events. Sample replies can
            # be reviewed in the window, but never deliver real notifications.
            for item in snapshot["sessions"]:
                item["attention_eligible"] = bool(
                    item["status"] in ("ready", "needs_you") and not item.get("source_unavailable")
                    and item.get("snoozed_until", 0) <= now and (self.sample_mode or item.get("notification_eligible") or item.get("source_kind") == "desktop_project_index"))
            snapshot["attention_count"] = sum(item["attention_eligible"] for item in snapshot["sessions"])
            snapshot.update({"sources": sources, "now": now, "last_scan": self.last_scan,
                             "monitor_ready": any(src.get("available") is True for src in sources) or (self.last_scan is not None and self.refresh_health()["status"]),
                             "csrf_token": self.token, "poll_interval": self.interval, "sample_mode": self.sample_mode,
                             "store_profile": self.store_profile})
            if self.local_sources_only:
                current = {(row["provider"], row["id"]) for group in ("sessions", "background")
                           for row in snapshot[group] if row.get("visible_only")} | {("claude", ident) for ident in index}
                snapshot["saved_count"] = self.store.saved_desktop_archive(current)
                listed = [row for source in self.desktop_views.values() for row in source.listed_chats(now).values()]
                if listed:
                    saved = self.store.saved_desktop_keys((row["provider"], row["id"]) for row in listed)
                    snapshot["sidebar_chats"] = [
                        {**row, "saved": (row["provider"], row["id"]) in saved}
                        for row in listed if (row["provider"], row["id"]) not in current
                    ]
                if self.remote_catalog is not None:
                    remote_rows = self.remote_catalog.rows(now)
                    if remote_rows:
                        local = self.store.session_ids("codex", (row["id"] for row in remote_rows))
                        additional = [row for row in remote_rows if row["id"] not in local]
                        if additional:
                            snapshot.setdefault("sidebar_chats", []).extend(additional)
                if self.host_reader is not None:
                    remote_rows, health = self.host_reader.rows(now)
                    if health:
                        snapshot["sources"].append(health)
                    if remote_rows:
                        local = set()
                        for start in range(0,len(remote_rows),500):
                            local.update(self.store.session_ids("codex", (row["id"] for row in remote_rows[start:start+500])))
                        shared_ids = {row["id"] for row in remote_rows}
                        listed = [row for row in snapshot.get("sidebar_chats", [])
                                  if row["provider"] != "codex" or row["id"] not in shared_ids]
                        for row in remote_rows:
                            if row["id"] in local:
                                continue
                            if row.get("status") == "cooking":
                                snapshot["sessions"].append(row)
                                snapshot["counts"]["cooking"] += 1
                            else:
                                listed.append(row)
                        snapshot["sidebar_chats"] = listed
            with self.usage_lock:
                snapshot["usage"] = copy.deepcopy(self.usage)
            view = self.desktop_views.get("claude")
            if self.local_sources_only and view and view.available and view.weekly_usage:
                reading = view.weekly_usage
                if now <= reading["stale_at"] and view.observed_at >= now - view.MAX_AGE:
                    for index, local in enumerate(snapshot["usage"]):
                        if local["id"] == "claude" and (not local.get("available") or local.get("stale")
                                                      or reading["updated_at"] >= (local.get("updated_at") or 0)):
                            snapshot["usage"][index] = copy.deepcopy(reading)
            return snapshot
        except (sqlite3.DatabaseError, OSError):
            # A failed read cannot leave the last successful footer claiming
            # connected while the store is unavailable. No DB fallback here.
            self._refresh_result("status", False)
            self._refresh_result("projects", False)
            raise
        finally:
            self.lock.release()

    def saved_desktop_page(self, provider=None, before=None, ident=None):
        if not self.local_sources_only or self.sample_mode:
            raise KeyError("saved")
        with self.lock:
            now = time.time()
            current = {(provider_id, key) for provider_id, view in self.desktop_views.items()
                       for key in (*view.visible_chats(now), *view.current_index(now))}
            return self.store.saved_desktop_archive(current, include_rows=True, provider=provider, before=before, ident=ident)

    def indexed_project(self, key):
        with self.lock:
            view = self.desktop_views.get("claude")
            ident = key.removeprefix("claude:index:")
            if not view or not ident.startswith("project:"):
                return None
            row = self.store.get(key)
            # Off-screen threads stay on the board with their last state, so
            # their cards keep working: open, Review, snooze, rename and move.
            # The link names the project and thread, not the visible window.
            if row is None or row.get("source_kind") != "desktop_project_index":
                return None
            return row

    def open_desktop_chat(self, key):
        with self.lock:
            provider, _, ident = key.partition(":")
            source = self.desktop_views.get(provider)
            if source is None:
                return None
            now = time.time()
            if self.local_sources_only:
                return source.visible_chats(now).get(ident) or source.listed_chats(now).get(ident)
            return source.open_chats(now).get(ident)


class BoardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32
    max_connections = 32
    request_timeout = 5

    def server_bind(self):
        self._connections = threading.BoundedSemaphore(self.max_connections)
        self._warning_lock = threading.Lock()
        self._next_request_warning = 0
        # HTTPServer resolves its own address after binding. This loopback-only
        # service must start even when the Mac's reverse-DNS resolver is stalled.
        socketserver.TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = self.server_address[1]

    def process_request(self, request, client_address):
        # A stalled local client must not create an unbounded number of threads.
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentBoard"
    sys_version = ""

    def version_string(self):
        return self.server_version

    def do_OPTIONS(self):
        if not self.valid_host():
            return self.respond(403, {"error": "Use the local dashboard address."})
        return self.respond(405, {"error": "This method is not supported."})

    def handle(self):
        self.connection.settimeout(self.server.request_timeout)
        # Socket inactivity timeouts alone still permit an endless trickle of
        # header bytes. The deadline includes the initial request line.
        deadline = threading.Timer(self.server.request_timeout, self.expire_request)
        deadline.daemon = True
        self._header_deadline = deadline
        deadline.start()
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            deadline.cancel()

    def expire_request(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def parse_request(self):
        try:
            return super().parse_request()
        finally:
            self._header_deadline.cancel()

    def log_message(self, fmt, *args):
        if len(args) > 1 and str(args[1]).startswith(("4", "5")):
            # Rejected traffic can contain private chat IDs or terminal control
            # bytes. Neither its contents nor unlimited log lines are useful.
            with self.server._warning_lock:
                now = time.monotonic()
                if now >= self.server._next_request_warning:
                    LOG.warning("A local dashboard request was rejected (HTTP %s).", args[1])
                    self.server._next_request_warning = now + 5

    @property
    def monitor(self):
        return self.server.monitor

    def valid_host(self):
        port = self.server.server_port
        return self.headers.get_all("Host", []) in ([f"127.0.0.1:{port}"], [f"localhost:{port}"])

    def authorized_display(self):
        token = getattr(self.server, "access_token", None)
        return token is None or self.matches_header("X-Agent-Board-Access", token)

    def matches_header(self, name, token):
        if len(self.headers.get_all(name, [])) != 1:
            return False
        try:
            supplied = self.headers.get(name, "").encode("ascii")
        except UnicodeEncodeError:
            return False
        return secrets.compare_digest(supplied, token.encode("ascii"))

    def request_path(self):
        # This server accepts only origin-form local paths, never proxy URLs.
        if not self.path.startswith("/") or self.path.startswith("//"):
            raise ValueError("Use a local dashboard path.")
        return urlsplit(self.path).path

    def respond(self, code, body, kind="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            try:
                body = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except (TypeError, ValueError, UnicodeError):
                code = 503
                body = b'{"error":"The local board state could not be read. Quit and reopen Agent Board, or restore a local backup."}'
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; media-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    @staticmethod
    def page_cursor(query, key):
        if key not in query:
            return None
        values = query[key]
        if len(values) != 1 or len(values[0]) > 2048:
            raise ValueError()
        cursor = json.loads(values[0])
        if (not isinstance(cursor, list) or len(cursor) != 2
                or not BoardStore._finite_number(cursor[0]) or not 0 <= cursor[0] < 253402300800
                or not isinstance(cursor[1], str) or not 1 <= len(cursor[1]) <= 512
                or any(0xd800 <= ord(c) <= 0xdfff for c in cursor[1])):
            raise ValueError()
        return cursor

    def do_GET(self):
        if not self.valid_host():
            return self.respond(403, {"error": "Use the local dashboard address."})
        try:
            path = self.request_path()
        except ValueError:
            return self.respond(400, {"error": "Use a local dashboard path."})
        if path.startswith("/api/") and not self.authorized_display():
            return self.respond(403, {"error": "Open this board in the Agent Board app."})
        if path == "/api/health":
            return self.respond(200, {"ok": True, "app": "agent-board", "instance_id": getattr(self.server, "instance_id", None),
                                      "last_scan": self.monitor.last_scan, "collectors": self.monitor.refresh_health()})
        if path in ("/api/state", "/api/saved"):
            try:
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                if path == "/api/saved":
                    if not getattr(self.monitor, "local_sources_only", False):
                        return self.respond(404, {"error": "Saved desktop history is unavailable."})
                    provider = query.get("provider", [None])
                    if set(query) - {"provider", "before"} or len(provider) != 1 or provider[0] not in (None, "claude", "chatgpt"):
                        raise ValueError()
                    return self.respond(200, self.monitor.saved_desktop_page(provider[0], self.page_cursor(query, "before")))
                cursor = self.page_cursor(query, "reviewed_before")
                return self.respond(200, self.monitor.snapshot(reviewed_before=cursor) if cursor else self.monitor.snapshot())
            except (ValueError, RecursionError):
                return self.respond(400, {"error": "That history page could not be opened."})
            except SnapshotBusy:
                return self.respond(503, {"error": "The board is updating. Please retry shortly."})
            except (sqlite3.DatabaseError, OSError):
                return self.respond(503, {"error": "Local board storage is unavailable. Retry, or quit and reopen Agent Board."})
        if self.monitor.store_profile and path in ("/icons/claude.svg", "/icons/codex.svg"):
            return self.respond(404, {"error": "Page not found."})
        assets = {"/": ("index.html", "text/html; charset=utf-8"),
                  "/index.html": ("index.html", "text/html; charset=utf-8"),
                  "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                  "/style.css": ("style.css", "text/css; charset=utf-8"),
                  "/palettes.css": ("palettes.css", "text/css; charset=utf-8"),
                  "/themes.js": ("themes.js", "text/javascript; charset=utf-8"),
                  "/effects.js": ("effects.js", "text/javascript; charset=utf-8"),
                  "/effects.css": ("effects.css", "text/css; charset=utf-8"),
                  "/icons/claude.svg": ("icons/claude.svg", "image/svg+xml"),
                  "/icons/codex.svg": ("icons/codex.svg", "image/svg+xml"),
                  "/designs/": ("designs/index.html", "text/html; charset=utf-8"),
                  "/designs/designs.css": ("designs/designs.css", "text/css; charset=utf-8"),
                  "/designs/designs.js": ("designs/designs.js", "text/javascript; charset=utf-8"),
                  "/colors/": ("colors/index.html", "text/html; charset=utf-8"),
                  "/colors/colors.css": ("colors/colors.css", "text/css; charset=utf-8"),
                  "/colors/colors.js": ("colors/colors.js", "text/javascript; charset=utf-8"),
                  "/about/": ("about/index.html", "text/html; charset=utf-8"),
                  "/about/about.css": ("about/about.css", "text/css; charset=utf-8"),
                  "/about/about.js": ("about/about.js", "text/javascript; charset=utf-8"),
                  "/about/ko-fi.svg": ("about/ko-fi.svg", "image/svg+xml"),
                  "/about/ko-fi.png": ("about/ko-fi.png", "image/png")}
        if self.monitor.store_profile:
            assets["/about/privacy/"] = ("about/privacy.html", "text/html; charset=utf-8")
        for sound in ("soft-ding", "chime", "bell", "glass", "marimba", "arcade", "radar", "space-signal", "pop", "fart"):
            assets["/sounds/" + sound + ".wav"] = ("sounds/" + sound + ".wav", "audio/wav")
        if path not in assets:
            return self.respond(404, {"error": "Page not found."})
        name, kind = assets[path]
        try:
            content = (ROOT / "static" / name).read_bytes()
            if self.monitor.store_profile and kind.startswith("text/html"):
                # A fixed presentation marker covers the board and generated
                # theme examples without introducing a user-controlled value.
                content = content.replace(b"<html ", b'<html data-provider-marks="off" ', 1)
            if name == "about/index.html":
                # About describes the running build, including its storage and
                # credential boundaries, without exposing a user's file path.
                content = content.replace(b"<!-- runtime-build -->", BUILD_LABEL.encode("ascii"))
                content = content.replace(b" data-direct-only", b" hidden" if self.monitor.sandbox else b"")
                content = content.replace(b" data-sandbox-only hidden", b"" if self.monitor.sandbox else b" hidden")
                content = content.replace(b" data-store-excluded", b" hidden" if self.monitor.store_profile else b"")
            return self.respond(200, content, kind)
        except FileNotFoundError:
            return self.respond(503, {"error": "The dashboard files are unavailable."})

    def do_POST(self):
        if not self.valid_host():
            return self.respond(403, {"error": "Use the local dashboard address."})
        if not self.authorized_display():
            return self.respond(403, {"error": "Open this board in the Agent Board app."})
        origins = self.headers.get_all("Origin", [])
        origin = self.headers.get("Origin")
        allowed = (f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}")
        if len(origins) > 1 or (origin and origin not in allowed) or not self.matches_header("X-Agent-Board-Token", self.monitor.token):
            return self.respond(403, {"error": "Refresh the dashboard before trying again."})
        try:
            if self.headers.get_all("Transfer-Encoding", []) or len(self.headers.get_all("Content-Length", [])) > 1:
                raise ValueError()
            length = int(self.headers.get("Content-Length", 0))
            if length < 0 or length > 16384:
                return self.respond(413, {"error": "Request is too large."})
            remaining = length
            chunks = []
            deadline = time.monotonic() + self.server.request_timeout
            while remaining:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    raise TimeoutError()
                self.connection.settimeout(timeout)
                chunk = self.rfile.read1(remaining)
                if not chunk:
                    raise ValueError()
                chunks.append(chunk)
                remaining -= len(chunk)
            def unique_fields(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError()
                    result[key] = value
                return result
            body = json.loads(b"".join(chunks) or b"{}",
                              object_pairs_hook=unique_fields if self.monitor.sample_mode else None)
            if not isinstance(body, dict):
                raise ValueError()
        except TimeoutError:
            return self.respond(408, {"error": "The request timed out. Retry the action."})
        except (ValueError, UnicodeDecodeError, RecursionError):
            return self.respond(400, {"error": "Request must contain a JSON object."})
        try:
            pieces = self.request_path().split("/")
        except ValueError:
            return self.respond(400, {"error": "Use a local dashboard path."})
        if pieces == ["", "api", "saved", "open"]:
            if not getattr(self.monitor, "local_sources_only", False):
                return self.respond(404, {"error": "Saved desktop history is unavailable."})
            provider, ident = body.get("provider"), body.get("id")
            if set(body) != {"provider", "id"} or not saved_desktop_identity(provider, ident):
                return self.respond(400, {"error": "Choose a saved conversation."})
            try:
                rows = self.monitor.saved_desktop_page(provider, ident=ident)["rows"]
                if not rows or not rows[0]["can_open"]:
                    return self.respond(404, {"error": "This saved conversation is no longer available."})
                if ident.startswith(DESKTOP_CHAT_ID_PREFIX):
                    data = {"id": ident, "provider": provider, "source_kind": "desktop_chat",
                            "open_url": DESKTOP_CHAT_URLS[provider] + ident[len(DESKTOP_CHAT_ID_PREFIX):]}
                else:
                    parts = ident.split(":")
                    url = "claude://code/project/" + parts[1] + ("?thread=" + parts[3] if len(parts) == 4 else "")
                    data = {"id": ident, "provider": provider, "open_url": url}
                return self.respond(200, {"provider": provider, "native_open_url": chat_url(data)})
            except (sqlite3.DatabaseError, OSError):
                return self.respond(503, {"error": "Saved desktop history is unavailable."})
        if pieces == ["", "api", "samples", "advance"]:
            if not self.monitor.sample_mode:
                return self.respond(404, {"error": "Sample controls are unavailable on the live board."})
            if set(body) != {"action"}:
                return self.respond(400, {"error": "Choose one sample action."})
            try:
                self.monitor.advance_samples(body["action"])
            except ValueError as exc:
                return self.respond(400, {"error": str(exc)})
            except (OSError, sqlite3.DatabaseError):
                return self.respond(503, {"error": "Sample board storage is unavailable. Retry or reset the sample board."})
            return self.respond(200, {"ok": True})
        if len(pieces) != 5 or pieces[1:3] != ["api", "sessions"]:
            return self.respond(404, {"error": "Action not found."})
        key, action = unquote(pieces[3]), pieces[4]
        try:
            provider, _, ident = key.partition(":")
            local_window = None
            if provider == "claude" and ident.startswith("index:"):
                local_window = self.monitor.indexed_project(key)
                if local_window is None:
                    raise KeyError(key)
            elif getattr(self.monitor, "local_sources_only", False) and ident.startswith((DESKTOP_CHAT_ID_PREFIX, "project:")):
                local_window = self.monitor.open_desktop_chat(key) if action == "open" else None
                if local_window is None:
                    raise KeyError(key)
            elif provider in self.monitor.hidden_desktop_providers and ident.startswith(DESKTOP_CHAT_ID_PREFIX):
                raise KeyError(key)
            elif provider == "claude" and ident.startswith("project:"):
                owner = getattr(self.monitor, "project_scope", None)
                if not owner or not ident.startswith("project:" + owner + ":"):
                    raise KeyError(key)
            # Storage compares the displayed event atomically. Provider scans
            # run separately, so a slow source cannot hold a user's action open.
            if action == "review":
                self.monitor.store.review(key, body.get("event_id"))
            elif action == "restore":
                self.monitor.store.restore(key, body.get("event_id"))
            elif action == "rename":
                self.monitor.store.rename(key, body.get("title"))
            elif action == "move":
                self.monitor.store.move(key, body.get("placement"))
            elif action == "snooze":
                self.monitor.store.snooze(key, body.get("event_id"), body.get("minutes", 10))
            elif action == "open":
                if self.monitor.sample_mode:
                    return self.respond(409, {"error": "Sample chats cannot open a provider app."})
                session = local_window or self.monitor.store.get(key)
                if session is None:
                    session = self.monitor.open_desktop_chat(key)
                if session is None:
                    raise KeyError(key)
                if not session["can_open"]:
                    return self.respond(409, {"error": "Opening this conversation is not supported yet."})
                if self.monitor.sandbox or local_window is not None:
                    return self.respond(200, {"ok": True, "native_open_url": chat_url(session),
                                              "provider": session["provider"]})
                if sys.platform != "darwin":
                    return self.respond(409, {"error": "Opening conversations requires the Mac app."})
                command = open_command(session)
                subprocess.run(command, check=True, timeout=8, capture_output=True)
            else:
                return self.respond(404, {"error": "Action not found."})
        except Conflict as exc:
            return self.respond(409, {"error": str(exc)})
        except UnsupportedChatLink as exc:
            return self.respond(409, {"error": str(exc)})
        except ValueError as exc:
            return self.respond(400, {"error": str(exc)})
        except KeyError:
            return self.respond(404, {"error": "This conversation is no longer on the board."})
        except (OSError, subprocess.SubprocessError):
            return self.respond(502, {"error": "The app could not be opened. You can retry or open it from the Dock."})
        except sqlite3.DatabaseError:
            return self.respond(503, {"error": "Local board storage is unavailable. Retry, or quit and reopen Agent Board."})
        return self.respond(200, {"ok": True})


def read_access_token(path):
    """Read the native launcher secret without following a substituted symlink."""
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or info.st_size > 128):
            raise ValueError("The display access file must be owned by you and private (mode 0600).")
        token = os.read(descriptor, 129).decode("ascii").strip()
        if len(token) != 64 or any(char not in "0123456789abcdef" for char in token):
            raise ValueError("The display access file is invalid.")
        return token
    finally:
        os.close(descriptor)


class NativeLaunchFiles:
    """Remove only this validated native launch's unchanged private files.

    The open private-directory descriptor and file fingerprints prevent a
    subsequent launch, shared file, symlink, modified file or moved checkpoint
    from being mistaken for this collector's disposable launch material.
    No directory is created, and failed validation confers no cleanup rights.
    """

    def __init__(self, data_dir, instance_id, token_path, token, manifest_path=None, *, parent_lifetime=False, manifest_fingerprint=None):
        self.directory = None
        self.entries = {}
        self.path = None
        self.identity = None
        self.launch_lock = None
        self.launch_lock_name = None
        self.launch_lock_identity = None
        if not parent_lifetime or not isinstance(instance_id, str) or not isinstance(token, str):
            return
        try:
            if str(uuid.UUID(instance_id)).lower() != instance_id.lower():
                return
            path = Path(data_dir)
            if not path.is_absolute() or ".." in path.parts or path.is_symlink():
                return
            path = path.resolve(strict=True)
            token_path = Path(token_path)
            token_name = ".collector-access-" + instance_id
            if token_path != path / token_name:
                return
            descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            self.directory, self.path = descriptor, path
            info = os.fstat(descriptor)
            if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid():
                self.cleanup()
                return
            self.identity = (info.st_dev, info.st_ino)
            captured = self._read(token_name, 128)
            if captured is None or captured[0].decode("ascii").strip() != token:
                self.cleanup()
                return
            self.entries[token_name] = captured[1]
            self._hold_launch_lock(instance_id)
            self.capture_manifest(manifest_path, manifest_fingerprint)
        except (OSError, ValueError, TypeError, UnicodeError):
            # In particular, an invalid access-token read must not authorize
            # deletion of a similarly named source file or checkpoint.
            self.entries.clear()
            self.cleanup()

    def _hold_launch_lock(self, instance_id):
        import fcntl
        name = ".collector-launch-" + instance_id + ".lock"
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                 dir_fd=self.directory)
        except FileNotFoundError:
            return  # Older native launches have no marker; never sweep them.
        try:
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size != 0):
                raise ValueError("Invalid private launch marker.")
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            current = os.stat(name, dir_fd=self.directory, follow_symlinks=False)
            if (current.st_dev, current.st_ino, current.st_mode, current.st_uid, current.st_nlink, current.st_size) != (
                    info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink, info.st_size):
                raise ValueError("Private launch marker changed.")
            self.launch_lock, self.launch_lock_name = descriptor, name
            self.launch_lock_identity = (info.st_dev, info.st_ino)
            descriptor = None
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def capture_manifest(self, manifest_path, fingerprint):
        if self.directory is None or manifest_path is None:
            return
        token_names = [name for name in self.entries if name.startswith(".collector-access-")]
        if len(token_names) != 1:
            return
        instance_id = token_names[0][len(".collector-access-"):]
        name = ".source-bookmarks-" + instance_id + ".json"
        if Path(manifest_path) == self.path / name:
            captured = self._read(name, 262_144)
            if captured is not None and captured[1] == fingerprint:
                self.entries[name] = captured[1]

    def _read(self, name, limit):
        descriptor = None
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=self.directory)
            before = os.fstat(descriptor)
            if (not stat.S_ISREG(before.st_mode) or stat.S_IMODE(before.st_mode) != 0o600
                    or before.st_uid != os.getuid() or before.st_nlink != 1 or before.st_size > limit):
                return None
            raw = bytearray()
            while len(raw) <= limit:
                chunk = os.read(descriptor, min(65_536, limit + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
            after = os.fstat(descriptor)
            signature = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
            if len(raw) > limit or signature(before) != signature(after):
                return None
            return bytes(raw), signature(after) + (hashlib.sha256(raw).digest(),)
        except OSError:
            return None
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def cleanup(self):
        removed = []
        if self.directory is None:
            return removed
        try:
            current = self.path.lstat()
            if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != self.identity:
                return removed
            for name, expected in self.entries.items():
                captured = self._read(name, 262_144)
                if captured is None or captured[1] != expected:
                    continue
                latest = os.stat(name, dir_fd=self.directory, follow_symlinks=False)
                if (latest.st_dev, latest.st_ino) != expected[:2]:
                    continue
                os.unlink(name, dir_fd=self.directory)
                removed.append(name)
        except OSError:
            pass
        finally:
            if self.launch_lock is not None:
                try:
                    import fcntl
                    fcntl.flock(self.launch_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    current = self.path.lstat()
                    captured = self._read(self.launch_lock_name, 0)
                    instance_id = self.launch_lock_name[len(".collector-launch-"):-len(".lock")]
                    names = (".collector-access-" + instance_id, ".source-bookmarks-" + instance_id + ".json",
                             "claude-chat-status-" + instance_id + ".json", ".claude-chat-status-" + instance_id + ".tmp",
                             "chatgpt-chat-status-" + instance_id + ".json", ".chatgpt-chat-status-" + instance_id + ".tmp")
                    def absent(name):
                        try:
                            os.stat(name, dir_fd=self.directory, follow_symlinks=False)
                            return False
                        except FileNotFoundError:
                            return True
                    if (stat.S_ISDIR(current.st_mode) and (current.st_dev, current.st_ino) == self.identity
                            and stat.S_IMODE(current.st_mode) == 0o700 and current.st_uid == os.getuid()
                            and captured is not None and captured[1][:2] == self.launch_lock_identity
                            and all(absent(name) for name in names)):
                        os.unlink(self.launch_lock_name, dir_fd=self.directory)
                except (OSError, ValueError):
                    pass
                finally:
                    os.close(self.launch_lock)
                    self.launch_lock = None
            os.close(self.directory)
            self.directory = None
            self.entries.clear()
        return removed


def validate_native_chat_launch(launch_files, instance_id):
    if (not isinstance(instance_id, str) or str(uuid.UUID(instance_id)).upper() != instance_id
            or launch_files.directory is None or ".collector-access-" + instance_id not in launch_files.entries):
        raise ValueError("Chat monitoring requires the native launch identity.")


class LateDesktopStatus(ValueError):
    """A well-formed status file that is late or repeats an older reading."""


class DesktopChatSource:
    """Confirm only Cooking followed by Idle in consecutive observed snapshots."""

    MAX_AGE = 12
    EMPTY_MAX_AGE = 75
    # Display state survives a slow or failed window read for this long. Only
    # lifecycle confirmations (Cooking -> Ready, new waits) need MAX_AGE.
    DISPLAY_GRACE = 60
    # A project thread that scrolled out of the sidebar, or belongs to a
    # project not shown right now, keeps its last listed state this long.
    INDEX_RETAIN = 12 * 3600
    # Working is only believable while Claude shows it. An off-screen thread
    # that last looked busy leaves Cooking after this long.
    INDEX_COOKING_RETAIN = 10 * 60
    # A local session that ended this long before the sidebar last showed its
    # thread working cannot explain that work.
    INDEX_WORKER_SLACK = 120
    # A linked session must stay stopped this long before its thread moves to
    # Ready, so a moment between steps never reads as the end of the work.
    INDEX_WORKER_SETTLE = 60
    INDEX_TITLE_SUFFIX = re.compile(r"\s+(?:Connected|Not connected|Disconnected|Paused|Offline"
                                    r"|Using your [A-Za-z][\w-]{0,24}(?: [A-Za-z][\w-]{0,24})?)$")

    @classmethod
    def strip_index_title(cls, title):
        """Drop the labels the sidebar shows after a thread's title."""
        for _ in range(3):
            stripped = cls.INDEX_TITLE_SUFFIX.sub("", title)
            if stripped == title:
                break
            title = stripped
        return title
    MAX_BYTES = 8_388_608
    MAX_CHATS = 4096
    DIAGNOSTIC_FLAGS = {"deadline_reached", "request_limit_reached"}
    DIAGNOSTIC_COUNTS = {
        "apps", "windows", "visible_windows", "web_areas", "page_urls", "shell_urls",
        "accepted_shells", "navigation_landmarks", "history_landmarks", "history_links",
        "current_links", "current_link_urls", "walk_limits", "role_failures", "searched_history_links",
        "recognized_pages", "text_inputs", "composers", "stop_controls", "idle_controls", "classifications",
        "complete_idle_scopes", "incomplete_control_scopes", "child_count_unavailable",
        "incomplete_child_batches", "empty_child_values",
        "child_truncations", "child_count_mismatches", "child_copy_failures", "depth_truncations",
        "max_child_count", "control_read_failures", "control_child_failures", "control_depth_truncations",
        "max_control_child_count",
    }

    def __init__(self, launch_files, path, instance_id):
        self.visible_only = False
        validate_native_chat_launch(launch_files, instance_id)
        name = self.provider + "-chat-status-" + instance_id + ".json"
        token_name = ".collector-access-" + instance_id
        if (launch_files.directory is None or token_name not in launch_files.entries
                or path != launch_files.path / name):
            raise ValueError("Desktop chat status requires this launch's private file.")
        self.launch_files = launch_files
        self.filename = name
        self.source_id = self.provider + "_chats"
        self.cooking = {}
        self.idle = {}
        self.listed = {}
        self.observed_at = None
        self.content_hash = None
        self.weekly_usage = None
        self.indexed = {}
        self.index_seen = {}
        self.announced_waits = set()
        self.available = False

    @staticmethod
    def unique_object(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("Duplicate status fields.")
        return value

    def valid_snapshot_shape(self, value):
        if (isinstance(value, dict) and self.provider == "claude" and self.visible_only and
                set(value) == {"observed_at", "chats", "weekly_usage"}):
            return True
        if isinstance(value, dict) and set(value) == {"observed_at", "chats"}:
            return True
        if not isinstance(value, dict) or set(value) != {"observed_at", "chats", "diagnostics"}:
            return False
        diagnostics = value["diagnostics"]
        return (isinstance(diagnostics, dict) and len(diagnostics) <= 40
                and diagnostics.keys() <= self.DIAGNOSTIC_COUNTS | self.DIAGNOSTIC_FLAGS
                and all(type(number) is int and 0 <= number <= (1 if key in self.DIAGNOSTIC_FLAGS else 10_000)
                        for key, number in diagnostics.items()))

    def read_snapshot(self, now):
        directory = self.launch_files.path.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or stat.S_IMODE(directory.st_mode) != 0o700
                or directory.st_uid != os.getuid()
                or (directory.st_dev, directory.st_ino) != self.launch_files.identity):
            raise ValueError("Desktop chat status directory changed.")
        captured = self.launch_files._read(self.filename, self.MAX_BYTES)
        if captured is None:
            raise ValueError("Desktop chat status is unavailable.")
        raw, fingerprint = captured
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=self.unique_object)
        if not self.valid_snapshot_shape(value):
            raise ValueError("Invalid desktop chat status.")
        observed = value["observed_at"]
        rows = value["chats"]
        age_limit = self.EMPTY_MAX_AGE if self.visible_only and rows == [] else self.MAX_AGE
        if (not BoardStore._finite_number(observed) or not now - age_limit <= observed <= now + 2
                or not isinstance(rows, list) or len(rows) > self.MAX_CHATS):
            if BoardStore._finite_number(observed) and isinstance(rows, list) and len(rows) <= self.MAX_CHATS:
                raise LateDesktopStatus("Expired desktop chat status.")
            raise ValueError("Invalid or expired desktop chat status.")
        chats = {}
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"id", "title", "status"}:
                raise ValueError("Invalid desktop chat.")
            ident, title, status = row["id"], row["title"], row["status"]
            if (not isinstance(ident, str) or ident in chats or not isinstance(title, str)
                    or len(title) > 500 or any(0xd800 <= ord(char) <= 0xdfff for char in title)):
                raise ValueError("Invalid desktop chat.")
            if status == "listed":
                key = ident if ident.startswith("project:") else DESKTOP_CHAT_ID_PREFIX + ident
                if not self.visible_only or not saved_desktop_identity(self.provider, key):
                    raise ValueError("Invalid sidebar chat.")
                title = " ".join(title.split())
                if not title:
                    raise ValueError("Invalid sidebar chat.")
                chats[ident] = (title, status)
                continue
            if (self.provider == "claude" and re.fullmatch(
                    r"project:chan_[A-Za-z0-9_]{6,120}:thread:cmsg_[A-Za-z0-9_]{6,120}", ident)):
                index_state = self.visible_only and status in ("index_working", "index_needs_input", "index_ready",
                                                               "index_idle", "index_resolved", "index_unconfirmed")
                if (not index_state and status not in ("cooking", "open")) or len(title) > 160:
                    raise ValueError("Invalid desktop project thread.")
                title = " ".join(title.split())
                if index_state:
                    # The sidebar row also carries the thread's connection label.
                    title = self.strip_index_title(title)
                chats[ident] = (title or "Claude project thread", status)
                continue
            open_route = status == "open" and DESKTOP_CHAT_ID.fullmatch(ident)
            if not valid_desktop_chat_id(self.provider, ident) or (not open_route and status not in ("cooking", "idle")):
                raise ValueError("Invalid desktop chat.")
            title = " ".join(title.split())
            if not title and not DESKTOP_CHAT_ID.fullmatch(ident):
                raise ValueError("An unlinked desktop chat requires an observed title.")
            chats[ident] = (title or f"{self.name} chat", status)
        weekly = value.get("weekly_usage")
        desktop_usage = None
        if isinstance(weekly, dict) and set(weekly) in ({"used_percent", "observed_at"}, {"used_percent", "observed_at", "reset_label"}):
            used, seen, reset = weekly.get("used_percent"), weekly.get("observed_at"), weekly.get("reset_label")
            if (BoardStore._finite_number(used) and 0 <= used <= 100 and BoardStore._finite_number(seen)
                    and now - 30 <= seen <= now + 2 and (reset is None or isinstance(reset, str)
                    and re.fullmatch(r"Resets (Mon|Tue|Wed|Thu|Fri|Sat|Sun) (1[0-2]|[1-9]):[0-5][0-9] [AP]M", reset))):
                desktop_usage = {"id": "claude", "name": "Claude", "source": "desktop_control",
                                 "available": True, "stale": False, "updated_at": seen, "stale_at": seen + 30,
                                 "windows": [{"id": "weekly", "label": "Weekly", "remaining_percent": 100 - used,
                                              "reset_at": None, "reset_label": reset}]}
        return observed, fingerprint[-1], chats, desktop_usage

    def scan(self, store, now):
        try:
            observed, content_hash, chats, weekly_usage = self.read_snapshot(now)
            if self.observed_at is not None:
                if observed < self.observed_at or (observed == self.observed_at and content_hash != self.content_hash):
                    raise LateDesktopStatus("Desktop chat status is out of order.")
                if observed == self.observed_at:
                    return self.health()
            prior = (self.cooking if self.observed_at is not None
                     and observed - self.observed_at <= self.MAX_AGE else {})
            indexed = {ident: (title, state) for ident, (title, state) in chats.items() if state.startswith("index_")}
            consecutive = self.available and self.observed_at is not None and observed - self.observed_at <= self.MAX_AGE
            announced_waits = {ident for ident, (_, state) in indexed.items()
                               if state in ("index_needs_input", "index_ready") and consecutive
                               and (self.indexed.get(ident, (None, None))[1] == "index_working"
                                    or ident in self.announced_waits and self.indexed.get(ident, (None, None))[1] == state)}
            observations, cooking, idle, listed = [], {}, {}, {}
            for ident, (title, state) in chats.items():
                if state == "listed":
                    key = ident if ident.startswith("project:") else DESKTOP_CHAT_ID_PREFIX + ident
                    listed[key] = title
                    continue
                if ident in indexed:
                    if state in ("index_idle", "index_resolved", "index_unconfirmed"):
                        listed[ident] = title
                    continue
                if ident.startswith("project:"):
                    if self.visible_only:
                        if state == "cooking":
                            started = prior.get(ident, (observed, ""))[0]
                            cooking[ident] = (started, title)
                        else:
                            idle[ident] = title
                    continue
                session_id = DESKTOP_CHAT_ID_PREFIX + ident
                previous = prior.get(session_id)
                if previous and not DESKTOP_CHAT_ID.fullmatch(ident) and previous[1] != title:
                    previous = None
                if state == "cooking":
                    started = previous[0] if previous else observed
                    cooking[session_id] = (started, title)
                    status, updated, detail = "cooking", started, f"{self.name} Desktop is responding."
                else:
                    idle[session_id] = title
                    if previous is None:
                        continue
                    started = previous[0]
                    status, updated, detail = "disconnected", observed, f"{self.name} Desktop is idle. A final reply has not been confirmed."
                observations.append({"provider": self.provider, "source_kind": "desktop_chat", "id": session_id,
                                     "title": title, "status": status, "detail": detail, "started_at": started,
                                     "updated_at": updated, "event_id": f"desktop-chat:{ident}:{started}",
                                     "confirmed_live": state == "cooking", **self.link_fields(ident)})
            if self.visible_only:
                # The archive retains exact identities and titles only. Activity and
                # notification eligibility always come from the current receipt.
                visits = [(self.provider, ident, title, observed)
                          for ident, title in idle.items()]
                visits.extend((self.provider, ident, title, observed)
                              for ident, (_, title) in cooking.items())
                if indexed:
                    self.record_index(store, indexed, observed, announced_waits)
                    visits.extend((self.provider, ident, title, observed) for ident, (title, _) in indexed.items())
                store.record_desktop_visits(visits)
            elif observations:
                store.apply(observations, now)
            self.cooking, self.idle, self.listed = cooking, idle, listed
            self.announced_waits = announced_waits
            self.indexed = indexed
            for ident in indexed:
                self.index_seen[ident] = observed
            self.weekly_usage = weekly_usage
            self.observed_at, self.content_hash = observed, content_hash
            self.available = True
        except LateDesktopStatus:
            # A slow window read (the reader has a 2.2 s budget) must not empty
            # the board. Keep the last good observation on display for
            # DISPLAY_GRACE; it cannot confirm a new reply because observed_at
            # does not advance. Unsafe or malformed files still fail closed.
            if not (self.available and self.observed_at is not None
                    and 0 <= now - self.observed_at <= self.DISPLAY_GRACE):
                self._forget()
        except (OSError, ValueError, RecursionError, sqlite3.DatabaseError):
            self._forget()
        return self.health()

    def _forget(self):
        # Loss of observation breaks the lifecycle without rewriting a
        # saved reply or its Review acknowledgement.
        self.cooking.clear()
        self.idle.clear()
        self.listed.clear()
        self.weekly_usage = None
        self.indexed = {}
        self.announced_waits = set()
        self.available = False

    def record_index(self, store, indexed, observed, announced_waits):
        previous = store.get_many("claude:index:" + ident for ident in indexed)
        changes = []
        for ident, (title, state) in indexed.items():
            prior = previous.get("claude:index:" + ident)
            active = state in ("index_needs_input", "index_working", "index_ready")
            if not active and prior is None:
                continue
            status = {"index_working": "cooking", "index_needs_input": "needs_you",
                      "index_ready": "ready"}.get(state, "disconnected")
            # Agent Board infers Unconfirmed while a thread is off screen; what
            # Claude lists replaces it, even when Claude also shows no work.
            inferred = bool(prior) and str(prior.get("turn_id") or "").startswith("unconfirmed:")
            if prior and prior["status"] == status and prior["automatic_title"] == title and not inferred:
                continue
            same = prior and prior["status"] == status and not inferred
            stamp = prior["updated_at"] if same else observed
            # Only the provider's explicit transitions start a new event. Reopening
            # the index or restarting the app must not advance a wait or undo Review.
            generation = prior["turn_id"] if same else str(stamp)
            detail = {"cooking": "Claude lists this project thread as working.",
                      "needs_you": "Claude lists this project thread under Waiting on you.",
                      "ready": "Claude lists this project thread as ready for review.",
                      "disconnected": "Claude no longer lists this thread as waiting or working."}[status]
            changes.append({"provider": "claude", "id": ident, "title": title, **self.window_fields(ident),
                            "source_kind": "desktop_project_index", "status": status, "event_id": generation,
                            "turn_id": generation, "updated_at": stamp, "detail": detail,
                            "confirmed_live": active, "notification_eligible": ident in announced_waits})
        if changes:
            store.apply(changes, observed)

    def current_index(self, now):
        if not self.available or self.observed_at is None or not 0 <= now - self.observed_at <= self.DISPLAY_GRACE:
            return {}
        return {ident: state for ident, (_, state) in self.indexed.items()
                if state in ("index_working", "index_needs_input", "index_ready")}

    def open_chats(self, now):
        if not self.available or self.observed_at is None or not now - self.DISPLAY_GRACE <= self.observed_at <= now + 2:
            return {}
        return {ident: {"key": self.provider + ":" + ident, "provider": self.provider, "id": ident,
                        "title": title, "open_only": True, "status": "disconnected",
                        "detail": f"This conversation is open in {self.name}.",
                        "updated_at": self.observed_at, "notification_eligible": False,
                        **self.window_fields(ident)}
                for ident, title in self.idle.items()}

    def visible_chats(self, now):
        """Only the current local window can disclose its title and exact link."""
        if (not self.visible_only or not self.available or self.observed_at is None
                or not 0 <= now - self.observed_at <= self.DISPLAY_GRACE):
            return {}
        rows = self.open_chats(now)
        for row in rows.values():
            row["visible_only"] = True
        for ident, (started, title) in self.cooking.items():
            rows[ident] = {"key": self.provider + ":" + ident, "id": ident, "provider": self.provider,
                           "title": title, "visible_only": True, "status": "cooking", "started_at": started,
                           "updated_at": started, "event_id": "visible:" + ident + ":" + str(started),
                           "detail": f"{self.name} shows this conversation is working.",
                           "notification_eligible": False, **self.window_fields(ident)}
        return rows

    def listed_chats(self, now):
        if (not self.visible_only or not self.available or self.observed_at is None
                or not 0 <= now - self.observed_at <= self.MAX_AGE):
            return {}
        return {ident: {"provider": self.provider, "id": ident, "title": title, **self.window_fields(ident)}
                for ident, title in self.listed.items()}

    def window_fields(self, ident):
        if ident.startswith("project:"):
            channel, _, thread = ident.removeprefix("project:").partition(":thread:")
            url = "claude://code/project/" + channel
            return {"source_kind": "visible_project" if thread else "project_shortcut", "can_open": True,
                    "open_label": "Open Claude", "open_url": url + ("?thread=" + thread if thread else "")}
        return {"source_kind": "desktop_chat", **self.link_fields(ident[len(DESKTOP_CHAT_ID_PREFIX):])}

    def link_fields(self, ident):
        if DESKTOP_CHAT_ID.fullmatch(ident):
            return {"can_open": True, "open_url": DESKTOP_CHAT_URLS[self.provider] + ident,
                    "open_label": self.open_label}
        return {"can_open": False, "open_label": self.open_label,
                "open_error": "ChatGPT did not expose a verified link for this window."}

    def health(self):
        return {"id": self.source_id, "name": f"{self.name} chats", "available": self.available,
                "detail": (f"Monitoring observed {self.name} Desktop chats." if self.available
                           else f"{self.name} Desktop chat status could not be confirmed."),
                "last_seen": self.observed_at if self.available else None}


class ClaudeDesktopChatSource(DesktopChatSource):
    provider = "claude"
    name = "Claude"
    open_label = "Open Claude chat"

    def health(self):
        health = super().health()
        listed = {ident for ident in self.listed if ident.startswith("project:") and ":thread:" not in ident}
        watched = {ident.partition(":thread:")[0] for ident in self.indexed}
        missing = listed - watched
        if self.available and missing:
            count = len(missing)
            noun = "project has" if count == 1 else "projects have"
            health.update(coverage_limited=True,
                          detail=f"{count} listed Claude {noun} no verified thread list. Choose Watch Claude Projects in the Agent Board menu to open available lists.")
        elif self.available and self.indexed:
            health["detail"] = "Reading threads from open Claude project overviews. Closed projects can have other threads."
        elif self.available and not (self.cooking or self.idle or self.listed):
            health.update(waiting_for_chat=True, detail="No open Claude conversation was recognized in the latest check.")
        return health


class ChatGPTDesktopChatSource(DesktopChatSource):
    provider = "chatgpt"
    name = "ChatGPT"
    open_label = "Open ChatGPT"
    allow_window_ids = True
    def read_snapshot(self, now):
        observed, fingerprint, chats, weekly = super().read_snapshot(now)
        if not self.allow_window_ids:
            chats = {ident: value for ident, value in chats.items() if DESKTOP_CHAT_ID.fullmatch(ident)}
        return observed, fingerprint, chats, weekly

    def health(self):
        health = super().health()
        if self.available and self.listed and not (self.cooking or self.idle):
            health["detail"] = "Reading ChatGPT sidebar links. Open chat windows can also report activity."
        elif self.available and not (self.cooking or self.idle):
            health.update(waiting_for_chat=True, detail="No regular ChatGPT chat was recognized in the latest check.")
        return health


def parent_stdin_ended():
    """The native-only lifetime pipe carries no data; bytes or EOF mean stop."""
    try:
        readable, _, _ = select.select([0], [], [], 0)
        if not readable:
            return False
        os.read(0, 1)
        return True
    except (OSError, ValueError):
        return True


def watch_native_parent():
    try:
        # Use the raw descriptor. A daemon blocked on buffered sys.stdin can
        # hold its lock during interpreter finalization.
        os.read(0, 1)
    except OSError:
        pass
    os.kill(os.getpid(), signal.SIGTERM)


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8769)
    parser.add_argument("--data-dir", type=Path, default=ROOT / ".local")
    parser.add_argument("--codex-root", type=Path)
    parser.add_argument("--claude-root", type=Path)
    parser.add_argument("--claude-desktop-root", type=Path, help="Explicit authorized Claude Desktop support folder.")
    parser.add_argument("--claude-chat-status-file", type=Path, help="Private status file for an opted-in direct native launch.")
    parser.add_argument("--chatgpt-chat-status-file", type=Path, help="Private status file for opted-in ChatGPT chat monitoring.")
    parser.add_argument("--local-sources-only", action="store_true", help="Use local coding sessions and observed desktop windows.")
    parser.add_argument("--sandbox", action="store_true", help="Require sandbox source grants and disable unsupported account helpers.")
    parser.add_argument("--store-profile", action="store_true", help="Use the sandboxed Mac App Store presentation.")
    parser.add_argument("--sample-mode", action="store_true", help="Show isolated built-in samples without accessing providers.")
    parser.add_argument("--interval", type=float, default=2)
    parser.add_argument("--instance-id", default=None, help="Native launch identity used to verify the owned collector.")
    parser.add_argument("--access-token-file", type=Path, help="Private native display access file; required for packaged launches.")
    parser.add_argument("--parent-lifetime-stdin", action="store_true", help="Stop when the native owner's private stdin lifetime pipe closes.")
    parser.add_argument("--no-usage", dest="usage_enabled", action="store_false", help=argparse.SUPPRESS)
    parser.add_argument("--no-projects", dest="projects_enabled", action="store_false", help=argparse.SUPPRESS)
    parser.set_defaults(usage_enabled=False, projects_enabled=False)
    return parser, parser.parse_args(argv)


def main():
    parser, args = parse_arguments()
    args.store_profile = args.store_profile or os.environ.get("AGENT_BOARD_STORE_PROFILE") == "1"
    args.sandbox = args.sandbox or args.store_profile or os.environ.get("AGENT_BOARD_SANDBOX") == "1"
    if (args.claude_chat_status_file is not None or args.chatgpt_chat_status_file is not None) and (
            args.sandbox or args.store_profile or args.sample_mode
            or not args.parent_lifetime_stdin or not args.instance_id or args.access_token_file is None
            or any(root is not None for root in (args.codex_root, args.claude_root, args.claude_desktop_root))):
        parser.exit(2, "Desktop chat status requires a direct native launch.\n")
    if args.sample_mode and (not args.sandbox or not args.store_profile or args.usage_enabled or args.projects_enabled
                             or getattr(sys, "frozen", False) and os.environ.get("AGENT_BOARD_STORE_PROFILE") != "1"):
        parser.exit(2, "Sample mode requires the Store sandbox with account helpers disabled.\n")
    os.umask(0o077)
    # Start fixed, local-only diagnostics before bookmark validation or the
    # first protected read can wait for a macOS permission decision.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    LOG.info("startup phase=prepare")
    try:
        access_token = read_access_token(args.access_token_file) if args.access_token_file else None
    except (OSError, ValueError, UnicodeError):
        LOG.info("startup phase=access_file_failed")
        parser.exit(1, "The private display access file could not be read.\n")
    # Retain the native launch's shared lock before a grant resolution can
    # wait. Another launch may sweep only markers with no surviving holder.
    launch_files = NativeLaunchFiles(args.data_dir, args.instance_id, args.access_token_file, access_token,
                                    parent_lifetime=args.parent_lifetime_stdin)
    manifest_observation = {}
    source_grants = None
    if args.sandbox:
        # Do not accept a flag as authorization. Resolve the owner's private
        # transferable bookmarks in this helper before opening any provider file.
        from sandbox_sources import activate_source_bookmarks
        LOG.info("startup phase=verify_source_grants")
        try:
            if not access_token or not args.parent_lifetime_stdin:
                raise ValueError
            roots = {"codex": args.codex_root, "claude": args.claude_root,
                     "claude_desktop": args.claude_desktop_root}
            if any(root is None or not root.is_absolute() for root in roots.values()):
                raise ValueError
            source_grants = activate_source_bookmarks(os.environ.get("AGENT_BOARD_SOURCE_BOOKMARKS"),
                                                     expected_roots=roots, support=args.data_dir.parent, observation=manifest_observation,
                                                     require_unselected=args.sample_mode)
        except (OSError, ValueError, TypeError):
            launch_files.cleanup()
            LOG.info("startup phase=source_grants_failed")
            parser.exit(1, "The sandbox source grants could not be verified. Reopen Setup and Permissions.\n")
        LOG.info("startup phase=source_grants_verified")
        launch_files.capture_manifest(os.environ.get("AGENT_BOARD_SOURCE_BOOKMARKS"),
                                      manifest_observation.get("fingerprint"))
    monitor = None
    server = None
    workers = []
    stopping = threading.Event()
    def stop_server(signum, frame):
        if stopping.is_set():
            return
        stopping.set()
        if monitor is not None:
            monitor.request_stop()

        if server is not None:
            threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop_server)
    signal.signal(signal.SIGINT, stop_server)
    try:
        if args.parent_lifetime_stdin:
            # Detect an already-dead owner before constructing source readers.
            # The finally block still clears this validated launch's secrets.
            if parent_stdin_ended():
                return
            threading.Thread(target=watch_native_parent, daemon=True, name="native-parent-lifetime").start()
        if stopping.is_set():
            return
        try:
            claude_chat_source = (ClaudeDesktopChatSource(launch_files, args.claude_chat_status_file, args.instance_id)
                                  if args.claude_chat_status_file is not None else None)
            chatgpt_chat_source = (ChatGPTDesktopChatSource(launch_files, args.chatgpt_chat_status_file, args.instance_id)
                                   if args.chatgpt_chat_status_file is not None else None)
            if chatgpt_chat_source is not None:
                chatgpt_chat_source.allow_window_ids = False
        except ValueError:
            parser.exit(2, "Desktop chat status requires this launch's private file.\n")
        LOG.info("startup phase=construct_readers")
        monitor = Monitor(args.data_dir, args.codex_root, args.claude_root, max(0.5, args.interval),
                          args.usage_enabled, args.projects_enabled, args.claude_desktop_root, args.sandbox,
                          source_grants=source_grants, store_profile=args.store_profile, sample_mode=args.sample_mode,
                          claude_chat_source=claude_chat_source, chatgpt_chat_source=chatgpt_chat_source,
                          local_sources_only=args.local_sources_only)
        if stopping.is_set():
            return
        try:
            LOG.info("startup phase=bind_listener")
            server = BoardHTTPServer(("127.0.0.1", args.port), Handler)
        except OSError as exc:
            LOG.info("startup phase=listener_failed")
            parser.exit(1, f"Could not start Agent Board on port {args.port}: {exc}\n")
        server.monitor = monitor
        server.access_token = access_token
        server.instance_id = args.instance_id
        for name, target in monitor.workers():
            if stopping.is_set():
                return
            worker = threading.Thread(target=target, daemon=True, name=name)
            worker.start()
            workers.append(worker)
        if stopping.is_set():
            return
        LOG.info("startup phase=ready")
        LOG.info("Agent Board is listening at http://127.0.0.1:%s", server.server_port)
        server.serve_forever(poll_interval=0.5)
    finally:
        try:
            if monitor is not None:
                monitor.request_stop()
                for source in monitor.desktop_chat_sources.values():
                    close = getattr(source, "close", None)
                    if close is not None:
                        close()

            if server is not None:
                server.server_close()
            for worker in workers:
                worker.join(timeout=5)
        finally:
            try:
                if monitor is not None:
                    for source in monitor.sources:
                        close = getattr(source, "close", None)
                        if close is not None:
                            try:
                                close()
                            except Exception:
                                monitor._warn("Local source cleanup failed.")
                    monitor.store.close()
            finally:
                launch_files.cleanup()


if __name__ == "__main__":
    main()
