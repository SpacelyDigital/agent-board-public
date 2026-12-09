"""Import and display remote Codex identities from an explicit desktop catalog export."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
import uuid

FILENAME = "remote-codex-catalog.json"
MAX_ROWS = 500
MAX_BYTES = 256 * 1024
MAX_AGE = 7 * 86400


def _identifier(raw):
    if not isinstance(raw, str) or len(raw) != 36:
        return False
    try:
        return str(uuid.UUID(raw)) == raw
    except ValueError:
        return False


def _title(raw):
    if not isinstance(raw, str) or len(raw) > 1000:
        return ""
    return " ".join("".join(ch for ch in raw if ch.isprintable() or ch.isspace()).split())[:160]


def _recent(snapshot, captured_at, now):
    if type(captured_at) is not int or not 0 <= now - captured_at < MAX_AGE:
        raise ValueError("Choose a capture time within the last seven days.")
    if not isinstance(snapshot, dict) or snapshot.get("schemaVersion") != 4:
        raise ValueError("Expected a Codex desktop recent catalog.")
    threads, pinned = snapshot.get("threads"), snapshot.get("pinnedThreads")
    if not isinstance(threads, list) or not isinstance(pinned, list) or len(threads) + len(pinned) > MAX_ROWS:
        raise ValueError("The recent catalog is incomplete or too large.")
    rows = {}
    for item in pinned + threads:
        if not isinstance(item, dict):
            raise ValueError("Invalid desktop catalog entry.")
        host = item.get("hostId")
        if item.get("kind") != "codex" or not isinstance(host, str) or not host.startswith("remote-control:"):
            continue
        ident, title = item.get("id"), _title(item.get("title"))
        if not _identifier(ident) or not title or not re.fullmatch(r"remote-control:env_[A-Za-z0-9_-]{1,160}", host):
            raise ValueError("Invalid remote Codex identity.")
        # Keep host identity local to this import. Matching UUIDs from distinct
        # hosts have no verified shared routing, so omit that ambiguous row.
        scope = hashlib.sha256(host.encode()).hexdigest()
        if ident not in rows:
            rows[ident] = (scope, title)
        elif rows[ident] is not None and rows[ident][0] != scope:
            rows[ident] = None
    return {"version": 1, "source": "codex-desktop-recent", "captured_at": captured_at,
            "threads": [{"id": ident, "title": value[1]} for ident, value in rows.items() if value]}


def _directory(path):
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    info = os.fstat(directory)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(directory)
        raise ValueError("The Agent Board data folder must be private and owned by you.")
    return directory


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _valid_file(info):
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600 and 0 < info.st_size <= MAX_BYTES)


def import_recent(directory, raw, captured_at, now=None):
    now = time.time() if now is None else now
    catalog = _recent(raw, captured_at, now)
    payload = json.dumps(catalog, ensure_ascii=True, separators=(",", ":")).encode()
    if len(payload) > MAX_BYTES:
        raise ValueError("Remote catalog exceeds the supported size.")
    fd = _directory(directory)
    tmp = ".remote-catalog-" + secrets.token_hex(16)
    try:
        with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600,
                               dir_fd=fd), "wb") as out:
            out.write(payload)
        try:
            existing = os.stat(FILENAME, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not _valid_file(existing):
                raise ValueError("The existing catalog is not a private regular file.")
        os.replace(tmp, FILENAME, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        try:
            os.unlink(tmp, dir_fd=fd)
        except FileNotFoundError:
            pass
        os.close(fd)
    return len(catalog["threads"])


class RemoteCodexCatalog:
    def __init__(self, directory):
        self.directory = directory
        self.cached = None

    def rows(self, now):
        try:
            directory = _directory(self.directory)
            try:
                info = os.stat(FILENAME, dir_fd=directory, follow_symlinks=False)
                if not _valid_file(info):
                    raise ValueError
                sig = _signature(info)
                if self.cached is None or self.cached[0] != sig:
                    fd = os.open(FILENAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                    with os.fdopen(fd, "rb") as source:
                        if _signature(os.fstat(fd)) != sig:
                            raise ValueError
                        data = json.loads(source.read(MAX_BYTES + 1))
                        if _signature(os.fstat(fd)) != sig:
                            raise ValueError
                    entries, captured = data["threads"], data["captured_at"]
                    if (data["version"] != 1 or data["source"] != "codex-desktop-recent"
                            or type(captured) is not int or not isinstance(entries, list) or len(entries) > MAX_ROWS):
                        raise ValueError
                    rows = {}
                    for entry in entries:
                        ident, title = entry["id"], _title(entry["title"])
                        if not _identifier(ident) or not title or ident in rows:
                            raise ValueError
                        rows[ident] = {"provider": "codex", "id": ident, "title": title,
                                       "source_kind": "remote_codex_catalog", "can_open": False,
                                       "captured_at": captured, "saved": False}
                    self.cached = (sig, captured, tuple(rows.values()))
                if _signature(os.stat(FILENAME, dir_fd=directory, follow_symlinks=False)) != sig:
                    raise ValueError
                return self.cached[2] if 0 <= now - self.cached[1] < MAX_AGE else ()
            finally:
                os.close(directory)
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            self.cached = None
            return ()


def main():
    parser = argparse.ArgumentParser(description="Import remote identities from a Codex desktop list_threads recent JSON response on stdin.")
    parser.add_argument("--captured-at", required=True, type=int, help="Original capture time in Unix seconds.")
    parser.add_argument("--data-dir", type=Path,
                        default=Path.home() / "Library/Application Support/Agent Board/data")
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError("Input exceeds 2 MiB.")
        count = import_recent(args.data_dir, json.loads(raw), args.captured_at)
    except (OSError, TypeError, ValueError, RecursionError) as error:
        parser.exit(1, "Catalog import failed: " + str(error) + "\n")
    print(f"Imported {count} remote Codex chat identities.")


if __name__ == "__main__":
    main()
