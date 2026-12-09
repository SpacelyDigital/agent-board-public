#!/usr/bin/env python3
"""Exercise concurrent growing Codex histories through a disposable collector's board API."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]


def record(kind, *, stamp=None, **payload):
    return (json.dumps({"type": kind, "timestamp": time.time() if stamp is None else stamp,
                        "payload": payload}) + "\n").encode()


def append(path, message):
    with path.open("ab") as handle:
        handle.write(message)


def seed(codex, size):
    folder = codex / "sessions" / time.strftime("%Y/%m/%d", time.gmtime())
    folder.mkdir(parents=True)
    paths = {}
    padding = record("response_item", type="function_call_output", call_id="old", output="x" * 2048)
    block = padding * 256
    with sqlite3.connect(codex / "state_5.sqlite") as db:
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, updated_at INTEGER, "
                   "title TEXT, cwd TEXT, archived INTEGER, thread_source TEXT, agent_path TEXT)")
        for index in range(5):
            ident = str(uuid.UUID(int=index + 1))
            path = folder / ("rollout-" + ident + ".jsonl")
            with path.open("wb") as handle:
                handle.write(record("session_meta", id=ident, thread_source="user", cwd="/fixture"))
                while handle.tell() < size:
                    handle.write(block)
                # A real long turn can have started long before the first poll.
                started = time.time() - 1800 if index == 4 else time.time()
                handle.write(record("event_msg", stamp=started, type="task_started", turn_id=ident))
                # Production turns can contain compaction records larger than
                # one MiB and predate the most recent two MiB of tool output.
                if index == 4:
                    start_offset = handle.tell()
                    handle.write(record("compacted", replacement_history=[
                        {"content": "x" * 900} for _ in range(1600)]))
                    while handle.tell() - start_offset < 8 * 1024 ** 2 - 130000:
                        handle.write(padding)
            db.execute("INSERT INTO threads VALUES (?,?,?,?,?,0,'user',NULL)",
                       (ident, str(path), int(time.time()), "Concurrent fixture " + str(index), "/fixture"))
            paths[ident] = path
    return paths


@contextmanager
def collector(command, root, data, codex, claude, interval):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    token = secrets.token_hex(32)
    tokenfile = root / ("token-" + uuid.uuid4().hex)
    tokenfile.touch(mode=0o600)
    tokenfile.write_text(token)
    home = root / "home"
    home.mkdir(mode=0o700, exist_ok=True)
    flags = ["--port", str(port), "--data-dir", str(data), "--codex-root", str(codex), "--claude-root",
             str(claude), "--no-usage", "--no-projects", "--interval", str(interval),
             "--instance-id", "fixture-" + uuid.uuid4().hex, "--access-token-file", str(tokenfile)]
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "TMPDIR": str(root),
           "LANG": "en_US.UTF-8", "PYTHONNOUSERSITE": "1"}
    with (root / "collector.log").open("ab") as log:
        process = subprocess.Popen(command + flags, cwd=home, env=env, stdin=subprocess.DEVNULL,
                                   stdout=log, stderr=subprocess.STDOUT)
        try:
            yield process, urllib.request.Request("http://127.0.0.1:" + str(port) + "/api/state",
                                                 headers={"X-Agent-Board-Access": token})
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)


def exercise(args, report):
    runnable = [str(args.collector.resolve())] if args.collector else [sys.executable, str(ROOT / "server.py")]
    if args.collector:
        with args.collector.open("rb") as binary:
            report["collector_sha256"] = hashlib.file_digest(binary, "sha256").hexdigest()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with tempfile.TemporaryDirectory(prefix="agent-board-concurrent-") as folder:
        root = Path(folder).resolve()
        codex, claude, data = root / "codex", root / "claude", root / "data"
        (claude / "projects").mkdir(parents=True)
        data.mkdir(mode=0o700)
        paths = seed(codex, args.mib * 1024 ** 2)
        report["history_sizes"] = [path.stat().st_size for path in paths.values()]
        done, interrupted, replaced, *active = paths
        ready_events = set()
        step_number = 0
        for phase in ("growing", "restart"):
            last = None
            polls = 0
            stable = 0
            warmed = False
            growing_polls = 0
            end = time.monotonic() + args.timeout
            with collector(runnable, root, data, codex, claude, args.interval) as (process, request):
                while time.monotonic() < end:
                    if process.poll() is not None:
                        raise AssertionError("Collector exited during the " + phase + " phase")
                    try:
                        with opener.open(request, timeout=3) as response:
                            state = json.load(response)
                    except OSError:
                        time.sleep(.1)
                        continue
                    health = next((s for s in state["sources"] if s["id"] == "codex"), {})
                    stamp = health.get("updated_at")
                    if not stamp or stamp == last:
                        time.sleep(.08)
                        continue
                    last = stamp
                    polls += 1
                    rows = {row["id"]: row for row in state["sessions"]}
                    if not warmed and set(rows) == set(paths) - {active[-1]} and polls <= 12:
                        # The first launch can omit unconfirmed chats that
                        # predate activation until it has a working observation.
                        growing_keys = list(rows) if phase == "growing" else [active[0]]
                        if any(rows[key]["status"] != "cooking" for key in growing_keys):
                            raise AssertionError("Another growing chat disappeared during cold discovery")
                        append(paths[active[-1]], record("turn_context", progress=polls))
                        continue
                    if set(rows) != set(paths):
                        raise AssertionError("A completed Codex scan did not expose all five fixture chats")
                    status = {key: row["status"] for key, row in rows.items()}
                    eligible = [key for key, row in rows.items() if row.get("notification_eligible")]
                    report["polls"].append({"phase": phase, "number": polls,
                                            "states": [status[key] for key in paths],
                                            "eligible_count": len(eligible)})
                    # A cold collector may need several bounded scans before
                    # the long final chat obtains its first live proof.
                    if not warmed:
                        if status[active[-1]] != "cooking":
                            if polls > 12 or status[active[-1]] != "disconnected" or active[-1] in eligible:
                                raise AssertionError("Cold long-running turn failed to obtain verified Cooking")
                            others = [i for i in paths if i != active[-1]] if phase == "growing" else [active[0]]
                            if any(status[i] != "cooking" for i in others):
                                raise AssertionError("Another working chat disappeared during cold recovery")
                            append(paths[active[-1]], record("response_item", type="function_call",
                                                           name="fixture_step", call_id="warming"))
                            continue
                        warmed = True
                    growing_polls += 1
                    growing = phase == "growing" and growing_polls <= 9
                    continuing = list(paths) if growing else active
                    for key in continuing:
                        if status[key] != "cooking" or rows[key].get("source_unavailable") or rows[key].get("history_checking"):
                            raise AssertionError(f"Working fixture {list(paths).index(key) + 1} lost Cooking in {phase} poll {polls}")
                    if any(key != done for key in eligible) or (growing and eligible):
                        raise AssertionError("A fixture offered an unverified completion notification")
                    if not growing:
                        if status[interrupted] != "disconnected" or status[replaced] != "disconnected":
                            raise AssertionError("An interrupted or replaced chat retained an active status")
                        if status[done] == "ready":
                            ready_events.add(rows[done]["event_id"])
                            if eligible != [done] or len(ready_events) != 1:
                                raise AssertionError("A completion was lost or generated a new identity")
                            stable += 1
                        elif status[done] != "disconnected" or eligible:
                            raise AssertionError("Completion was reported before its history was verified")
                        else:
                            stable = 0
                    if stable >= 3:
                        break
                    progress = record("response_item", type="function_call", name="fixture_step",
                                      call_id="step-" + str(step_number))
                    step_number += 1
                    for key in continuing:
                        append(paths[key], progress)
                    if growing and growing_polls == 3:
                        # Cross the fast parser's eight-MiB threshold after a
                        # verified start. The card must not disappear during
                        # transfer to the bounded streaming verifier.
                        append(paths[active[-1]], record("turn_context", progress="x"*250000))
                    if growing and growing_polls == 9:
                        append(paths[done], record("event_msg", type="task_complete", turn_id=done))
                        append(paths[interrupted], record("event_msg", type="turn_aborted", turn_id=interrupted))
                        replacement = paths[replaced].with_suffix(".new")
                        replacement.write_bytes(record("session_meta", id="unrelated", thread_source="user"))
                        os.replace(replacement, paths[replaced])
                else:
                    raise AssertionError("Timed out waiting for verified completion during " + phase)
        report["completion_events"] = len(ready_events)
        report["passed"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collector", type=Path, help="Frozen collector executable. Defaults to source.")
    parser.add_argument("--mib", type=int, default=84)
    parser.add_argument("--interval", type=float, default=2)
    parser.add_argument("--timeout", type=float, default=900, help="Maximum seconds per launch.")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not 1 <= args.mib <= 256 or not .2 <= args.interval <= 5 or args.timeout < 5:
        parser.error("Use 1 to 256 MiB per chat, a 0.2 to 5 second interval and a timeout of at least 5 seconds.")
    report = {"edition": "packaged" if args.collector else "source", "interval": args.interval,
              "polls": [], "passed": False}
    try:
        exercise(args, report)
    finally:
        if args.output:
            args.output.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({"passed": report["passed"], "polls": len(report["polls"]), "output": str(args.output)}))


if __name__ == "__main__":
    main()
