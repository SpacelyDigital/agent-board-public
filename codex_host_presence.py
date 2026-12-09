"""Opt-in, read-only resident publisher for Codex on an owner-selected host."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import time
import uuid

FILENAME = "agent-board-codex-host-v1.json"
PAGE_SIZE = 200
MAX_ROWS = 4096
MAX_BYTES = 12 * 1024 * 1024
VERSION = "agent-board-codex-host-v1"


def clean(value, limit):
    if not isinstance(value, str):
        return ""
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())[:limit]


def valid_id(value):
    try:
        return isinstance(value, str) and len(value) == 36 and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def regular(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024)):
        raise ValueError("Unsupported source file.")
    return info


def _db_signature(path):
    info = regular(path)
    return info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns


def _sidecars(path):
    found = {}
    for suffix in ("-wal","-shm","-journal"):
        try:
            found[suffix] = _db_signature(path.with_name(path.name+suffix))
        except FileNotFoundError:
            continue
    return found


class SourceDatabase:
    def __init__(self,root,name):
        self.path=root/name
        self.signature=_db_signature(self.path)
        sides=_sidecars(self.path)
        # A mode=ro open of a checkpointed WAL database can create -wal/-shm.
        # Immutable is safe here only for a stable source with no sidecars;
        # verify that condition again after the SELECT before publishing.
        self.immutable = not sides
        if not self.immutable and set(sides)!={"-wal","-shm"}:
            raise ValueError("The Codex database is changing.")
        self.sides={suffix:value[:2] for suffix,value in sides.items()}
        options="?mode=ro&immutable=1" if self.immutable else "?mode=ro"
        self.db=sqlite3.connect(self.path.as_uri()+options,uri=True,timeout=0.2)
        try:
            self.db.execute("PRAGMA query_only=ON")
            self.db.execute("PRAGMA trusted_schema=OFF")
            self.validate()
        except BaseException:
            self.db.close()
            raise

    def execute(self,*args):
        return self.db.execute(*args)

    def validate(self):
        actual=_db_signature(self.path)
        sides=_sidecars(self.path)
        if self.immutable:
            if actual!=self.signature or sides:
                raise ValueError("The checkpointed Codex database changed.")
        elif actual[:2]!=self.signature[:2] or {k:v[:2] for k,v in sides.items()}!=self.sides:
            raise ValueError("The Codex database was replaced.")

    def close(self):
        try:
            self.validate()
        finally:
            self.db.close()


def inventory(root, now):
    db = SourceDatabase(root, "state_5.sqlite")
    try:
        columns = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
        required = {"id","title","updated_at","archived","agent_path","thread_source"}
        if not required <= columns:
            raise ValueError("Unsupported Codex thread index.")
        name = "COALESCE(NULLIF(name,''),title)" if "name" in columns else "title"
        # Require the child exclusion as well as explicit root conditions. An
        # unsupported schema yields an unavailable source, never child tasks.
        # One SQLite read transaction supplies a stable traversal when threads
        # have equal timestamps or other clients insert/rename threads between
        # pages. Never silently replace the inventory with a partial snapshot.
        db.execute("BEGIN")
        rows = []
        cursor = None
        while True:
            after = "AND (updated_at,id) < (?,?)" if cursor else ""
            params = [*cursor,PAGE_SIZE] if cursor else [PAGE_SIZE]
            page = db.execute(f"""SELECT id,{name},updated_at FROM threads AS t
                WHERE archived=0 AND agent_path IS NULL AND COALESCE(thread_source,'') NOT IN
                ('review','subagent','guardian_review') AND NOT EXISTS
                (SELECT 1 FROM thread_spawn_edges e WHERE e.child_thread_id=t.id)
                {after} ORDER BY updated_at DESC,id DESC LIMIT ?""",params).fetchall()
            rows.extend(page)
            if len(rows)>MAX_ROWS:
                return [],True
            if len(page)<PAGE_SIZE:
                break
            cursor=(page[-1][2],page[-1][0])
    finally:
        db.close()
    chat_rows = []
    try:
        history = SourceDatabase(root,"thread_history_1.sqlite")
    except (OSError, ValueError, sqlite3.Error):
        history = None
    try:
        if history:
            history.execute("BEGIN")
        for ident, title, updated in rows[:MAX_ROWS]:
            if not valid_id(ident):
                continue
            row = {"id":ident, "title":clean(title,160) or "Codex chat"}
            if history and type(updated) in (int,float) and 0 <= now-updated <= 300:
                try:
                    turn = history.execute("""SELECT status, started_at, completed_at,
                        turn_id, root_turn_id FROM thread_turns INDEXED BY idx_thread_turns_page
                        WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1""",(ident,)).fetchone()
                except sqlite3.Error:
                    turn = None
                if turn:
                    state,start,end,turn_id,parent = turn
                    if (state == "inProgress" and end is None and valid_id(turn_id) and parent in (None,turn_id)
                            and type(start) in (float,int) and 0 < start <= now):
                        row["working_since"] = start
            chat_rows.append(row)
    finally:
        if history:
            history.close()
    return chat_rows, False


def write_feed(directory, feed):
    raw = json.dumps(feed,ensure_ascii=True,separators=(",",":")).encode()
    if len(raw)>MAX_BYTES:
        raise ValueError("Host catalog exceeds size limit.")
    target=directory/FILENAME
    try:
        regular(target)
    except FileNotFoundError:
        pass
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".agent-board-host-",delete=False) as f:
            temporary = Path(f.name)
            f.write(raw)
        os.replace(temporary,target)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def main():
    parser=argparse.ArgumentParser(description="Publish recent Codex thread metadata into a private shared folder.")
    parser.add_argument("--codex-root",type=Path,default=Path.home()/".codex")
    parser.add_argument("--shared-folder",type=Path,required=True)
    parser.add_argument("--host-label",required=True)
    parser.add_argument("--interval",type=int,default=5)
    parser.add_argument("--once",action="store_true")
    args=parser.parse_args()
    root=args.codex_root.expanduser().resolve(strict=True)
    shared=args.shared_folder.expanduser().resolve(strict=True)
    label=clean(args.host_label,64)
    if (not root.is_dir() or not shared.is_dir() or not label or not 1<=args.interval<=30
            or root==shared or root in shared.parents):
        parser.error("Choose existing separate Codex and shared folders, a host label, and an interval from 1 to 30 seconds.")
    last=None
    last_written=0.0
    while True:
        now=time.time()
        try:
            rows,truncated=inventory(root,now)
            available=not truncated
        except (OSError,ValueError,sqlite3.Error):
            # A locked/replaced index invalidates activity immediately. Retain
            # identities from the last good poll, and drop all working markers.
            previous=last[0] if last else []
            rows=[{"id":row["id"],"title":row["title"]} for row in previous]
            truncated,available=False,False
        state=(rows,truncated,available)
        if last!=state or time.monotonic()-last_written>=20 or args.once:
            try:
                write_feed(shared,dict(version=VERSION,host=label,captured_at=int(now),available=available,
                                       truncated=truncated,threads=rows))
                last,last_written=state,time.monotonic()
            except OSError:
                if args.once:
                    raise
        if args.once:
            return 0 if available else 1
        time.sleep(args.interval)


if __name__=="__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
