"""Load the single host feed explicitly selected in the direct Mac app."""
import json
import os
from pathlib import Path
import stat
import threading

from codex_host_presence import FILENAME, VERSION, MAX_ROWS, MAX_BYTES, clean, valid_id

CONFIG = "remote-codex-folder.json"
FRESH_SECONDS = 60
OFFLINE_SECONDS = 7*86400


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)


def _read(directory, filename, maximum, *, private, previous=None):
    """Reopen and revalidate on every poll, reading bytes only when they changed."""
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= maximum
                    or private and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600)):
                raise ValueError
            signature = _signature(info)
            contents = None
            if signature != previous:
                raw = source.read(maximum + 1)
                if len(raw) != info.st_size:
                    raise ValueError
                contents = json.loads(raw)
            current = os.stat(filename, dir_fd=parent, follow_symlinks=False)
            named_parent = os.stat(directory, follow_symlinks=False)
            opened_parent = os.fstat(parent)
            if (signature != _signature(current) or signature != _signature(os.fstat(fd))
                    or (opened_parent.st_dev, opened_parent.st_ino) != (named_parent.st_dev, named_parent.st_ino)):
                raise ValueError
            return signature, contents
    finally:
        os.close(parent)


def _validate_feed(data):
    name, captured, entries = clean(data["host"], 64), data["captured_at"], data["threads"]
    if (data["version"] != VERSION or not name or type(captured) is not int or captured <= 0
            or type(data["available"]) is not bool or type(data["truncated"]) is not bool
            or not isinstance(entries, list) or len(entries) > MAX_ROWS):
        raise ValueError
    items = {}
    for entry in entries:
        ident, title = entry["id"], clean(entry["title"], 160)
        if not valid_id(ident) or not title or ident in items:
            raise ValueError
        work = entry.get("working_since")
        if work is not None and (type(work) not in (int, float) or not 0 < work <= captured + 1):
            raise ValueError
        items[ident] = (title, work)
    return name, captured, items, data["available"], data["truncated"]


def _offline(detail, name=None, seen=None):
    return {"id": "remote_codex_host", "provider": "codex", "name": f"Codex on {name}" if name else "Remote Codex host",
            "available": False, "observed": 0, "updated_at": seen, "last_seen": seen, "detail": detail}


class CodexHostReader:
    def __init__(self, data):
        self.data = data
        self.lock = threading.Lock()
        self.feed = None
        self.folder = None
        self.signature = None
        self.problem = None
        self.name = None
        self.seen = None

    def refresh(self):
        # Only the worker performs filesystem reads. A slow share cannot block
        # a dashboard read, and cannot extend the timestamp in the last receipt.
        folder = signature = feed = problem = None
        try:
            _, config = _read(self.data, CONFIG, 8192, private=True)
        except FileNotFoundError:
            config = None
        except (OSError, ValueError, RecursionError):
            config = None
            problem = "The saved Codex host folder selection could not be read. Choose the folder again."
        else:
            if not isinstance(config, dict):
                problem = "The saved Codex host folder selection is invalid. Choose the folder again."
        if isinstance(config, dict):
            candidate = config.get("folder")
            if (not isinstance(candidate, str) or not candidate.startswith("/") or len(candidate)>4096
                    or ".." in Path(candidate).parts):
                problem = "The saved Codex host folder selection is invalid. Choose the folder again."
            else:
                folder = candidate
                with self.lock:
                    previous = self.signature if self.folder == folder else None
                    previous_feed = self.feed
                try:
                    signature, contents = _read(folder, FILENAME, MAX_BYTES, private=False, previous=previous)
                    feed = previous_feed if previous == signature else _validate_feed(contents)
                except OSError:
                    problem = "The host feed could not be read. Check that the folder is available and the companion is running."
                except (ValueError, KeyError, TypeError, RecursionError):
                    problem = "The selected folder contains an invalid Codex host feed. Waiting for a valid update."
        with self.lock:
            if folder != self.folder or folder is None:
                self.name = self.seen = None
            self.folder, self.problem, self.feed = folder, problem, feed
            self.signature = signature if feed else None
            if feed:
                self.name = feed[0]
                self.seen = feed[1]

    def rows(self,now):
        with self.lock:
            feed, problem, name, seen = self.feed, self.problem, self.name, self.seen
        if not feed:
            return [], _offline(problem, name, seen if seen and seen<=now else None) if problem else None
        name,captured,entries,available,truncated=feed
        age=now-captured
        if age < 0:
            return [], _offline("The host reading is dated in the future. Check the clocks on both computers.", name)
        if age >= OFFLINE_SECONDS:
            return [], _offline("The last Codex host reading expired. Check the companion and shared folder.", name, captured)
        fresh=available and age<=FRESH_SECONDS
        rows=[]
        for ident,(title,started) in entries.items():
            row={"provider":"codex","id":ident,"title":title,"source_kind":"remote_codex_host",
                 "host_label":name,"captured_at":captured,"can_open":False,"saved":False}
            if fresh and started is not None:
                row.update(key="codex:host:"+ident, status="cooking",cwd="",project=name,
                           updated_at=started,started_at=started,event_id="remote-working:"+str(started),
                           visible_only=True,notification_eligible=False,attention_eligible=False,
                           source_unavailable=False,detail=f"Codex on {name} reports an active turn.")
            rows.append(row)
        detail=("The host is checking its most recent Codex threads." if fresh else
                "Waiting for an updated Codex reading from the host.")
        if truncated:
            detail=f"The host exceeded the {MAX_ROWS:,}-chat catalog limit. Its partial inventory is unavailable."
        return rows,{"id":"remote_codex_host","provider":"codex","name":f"Codex on {name}",
                     "available":fresh,"observed":len(rows),"updated_at":captured,"last_seen":captured,"detail":detail}
