"""Read ChatGPT conversation identities from the desktop app's local catalog.

Only catalog metadata is selected. The catalog is a cache, so an absent status
does not mean a completed reply and its presence does not prove a live network
connection. Conversation bodies, credentials and provider writes are unused.
"""

from __future__ import annotations

from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import time

from chat_links import DESKTOP_CHAT_ID, DESKTOP_CHAT_ID_PREFIX, DESKTOP_CHAT_URLS


MAX_ROWS = 5000
QUERY_SECONDS = 0.5
SNAPSHOT_MAX_AGE = 15


def _timestamp(value, now):
    return (float(value) if type(value) in (int, float) and math.isfinite(value)
            and 0 < value <= now + 2 else None)


class ChatGPTSource:
    provider = "chatgpt"
    name = "ChatGPT"
    source_id = "chatgpt_chats"

    def __init__(self, catalog_path: Path | None = None):
        self.path = (Path(catalog_path) if catalog_path is not None else
                     Path.home() / ".codex/sqlite/codex.db")
        self.latest_metadata: dict[str, dict] = {}
        self.tracked_ids: set[str] = set()
        self.available = False
        self.observed_at = None
        self.coverage_limited = False
        self._page_after = None
        self.priority_ids = set()

    def _read(self, now):
        deadline = time.monotonic() + QUERY_SECONDS
        with closing(sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True,
                                     timeout=QUERY_SECONDS)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            select = """SELECT thread_id, display_title, source_created_at, source_updated_at,
                chatgpt_async_status, observation_sequence, source_recency_at, host_id
                FROM local_thread_catalog WHERE source_kind='chatgpt' AND missing_candidate=0"""
            order = " ORDER BY source_recency_at DESC, source_updated_at DESC, thread_id, host_id"
            rows = db.execute(select + order + " LIMIT ?", (MAX_ROWS + 1,)).fetchall()
            self.coverage_limited = len(rows) > MAX_ROWS
            if self.coverage_limited:
                # Read the newest rows every time. Rotate the remainder so an
                # inactive catalog cannot permanently starve an older known chat.
                head_count = max(1, MAX_ROWS // 2)
                head = rows[:head_count]
                after = self._page_after or self._position(head[-1])
                tail_count = MAX_ROWS - head_count
                tail = db.execute(select + """
                    AND (-COALESCE(source_recency_at,0), -COALESCE(source_updated_at,0), thread_id, host_id)
                       > (?, ?, ?, ?)""" + order + " LIMIT ?", (*after, tail_count + 1)).fetchall()
                self._page_after = self._position(tail[tail_count - 1]) if tail_count and len(tail) > tail_count else None
                rows = head + tail[:tail_count]
                pending = sorted(self.priority_ids)[:256]
                if pending:
                    rows += db.execute(select + " AND thread_id IN (SELECT value FROM json_each(?))"
                                       + order + " LIMIT ?", (json.dumps(pending), 1024)).fetchall()
            else:
                self._page_after = None
        result = {}
        for row in rows:
            raw_id = row["thread_id"]
            if not isinstance(raw_id, str) or not DESKTOP_CHAT_ID.fullmatch(raw_id.lower()):
                continue
            updated = _timestamp(row["source_updated_at"], now)
            created = _timestamp(row["source_created_at"], now)
            if updated is None:
                continue
            title = row["display_title"]
            if (not isinstance(title, str) or len(title) > 4096
                    or any(0xd800 <= ord(char) <= 0xdfff for char in title)):
                continue
            title = " ".join(title.split())[:160] or "ChatGPT chat"
            ident = DESKTOP_CHAT_ID_PREFIX + raw_id.lower()
            state = row["chatgpt_async_status"]
            state = state if type(state) is int else None
            sequence = row["observation_sequence"]
            sequence = sequence if type(sequence) is int and sequence >= 0 else 0
            candidate = {"id": ident, "title": title, "source_updated_at": updated,
                         "source_created_at": created, "async_status": state,
                         "observation_sequence": sequence}
            previous = result.get(ident)
            # A ChatGPT UUID is the conversation identity across hosts. A
            # conflicting equally recent cache entry cannot prove its state.
            if previous and previous["source_updated_at"] == updated:
                if previous["async_status"] != state:
                    candidate["async_status"] = None
                if previous["observation_sequence"] > sequence:
                    candidate["title"] = previous["title"]
            if previous is None or previous["source_updated_at"] <= updated:
                result[ident] = candidate
        return result

    @staticmethod
    def _position(row):
        return (-(row["source_recency_at"] or 0), -(row["source_updated_at"] or 0), row["thread_id"], row["host_id"])

    @staticmethod
    def _fields(item):
        ident = item["id"]
        return {"key": "chatgpt:" + ident, "provider": "chatgpt", "source_kind": "desktop_chat",
                "id": ident, "title": item["title"], "can_open": True,
                "open_label": "Open ChatGPT", "open_kind": "url",
                "open_url": DESKTOP_CHAT_URLS["chatgpt"] + ident[len(DESKTOP_CHAT_ID_PREFIX):]}

    def scan(self, now, cutoff):
        try:
            current = self._read(now)
            # The catalog has no per-row observation timestamp. Even a cached
            # STREAMING or UNREAD enum cannot establish a live response. Only
            # refresh names and links of already tracked records here; a
            # separate exact-ID status reader owns their lifecycle.
            observations = [{**self._fields(item), "status": "disconnected",
                "updated_at": item["source_updated_at"],
                "event_id": f"chatgpt-catalog:{ident}:{item['source_updated_at']}",
                "metadata_only": True, "discovery_eligible": False,
                "detail": "No current reply status was recorded."}
                for ident, item in current.items() if ident in self.tracked_ids]
            self.latest_metadata = current
            self.available = True
            self.observed_at = now
            return observations, self.health()
        except (OSError, ValueError, TypeError, sqlite3.DatabaseError):
            self.latest_metadata.clear()
            self._page_after = None
            self.coverage_limited = False
            self.available = False
            return [], self.health()

    def open_chats(self, now):
        if (not self.available or self.observed_at is None
                or not 0 <= now - self.observed_at <= SNAPSHOT_MAX_AGE):
            return {}
        return {ident: {**self._fields(item), "open_only": True, "catalog_only": True, "status": "disconnected",
                       "updated_at": item["source_updated_at"], "notification_eligible": False,
                       "detail": "Saved in ChatGPT. No current reply status was confirmed."}
                for ident, item in self.latest_metadata.items()}

    def recent_chats(self, limit=12):
        """Bound the candidate set for a separate exact-ID status request."""
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("Choose between 1 and 50 recent chats.")
        return [dict(item) for item in sorted(self.latest_metadata.values(),
                    key=lambda item: (item["source_updated_at"], item["id"]), reverse=True)[:limit]]

    def health(self):
        return {"id": self.source_id, "name": "ChatGPT chats", "available": self.available,
                "coverage_limited": self.coverage_limited,
                "detail": ("Reading the newest ChatGPT chats and checking older catalog pages." if self.coverage_limited else
                           "Reading saved ChatGPT conversations from the local catalog."
                           if self.available else "The local ChatGPT conversation catalog could not be read."),
                "last_seen": self.observed_at if self.available else None}
