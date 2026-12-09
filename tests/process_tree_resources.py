#!/usr/bin/env python3
"""Measure a running macOS app and its descendants without reading their data or arguments.

For a release run, pass the native app PID and --require-name agent-board-collector.
Disk counters for processes that exit between samples cannot be attributed by this API.
"""
import argparse
import ctypes
import errno
import json
import math
from pathlib import Path
import sys
import time

from collector_disk_budget import RusageInfoV2

COUNTERS = ("ri_user_time", "ri_system_time", "ri_pkg_idle_wkups", "ri_interrupt_wkups",
            "ri_diskio_bytesread", "ri_diskio_byteswritten")
CHILD_COUNTERS = ("ri_child_user_time", "ri_child_system_time", "ri_child_pkg_idle_wkups",
                  "ri_child_interrupt_wkups")


class MacProcessCounters:
    def __init__(self):
        self.lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        self.lib.proc_listpids.argtypes = (ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int)
        self.lib.proc_name.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
        self.lib.proc_pid_rusage.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
        self.system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        self.system.mach_absolute_time.restype = ctypes.c_uint64
        timebase = (ctypes.c_uint32 * 2)()
        if self.system.mach_timebase_info(ctypes.byref(timebase)) != 0:
            raise OSError("Could not read the CPU clock timebase")
        self.seconds_per_tick = timebase[0] / timebase[1] / 1_000_000_000

    def tree(self, root):
        remaining = [root]
        observed = {}
        while remaining:
            pid = remaining.pop()
            if pid in observed:
                continue
            value = RusageInfoV2()
            if self.lib.proc_pid_rusage(pid, 2, ctypes.byref(value)) != 0:
                error = ctypes.get_errno()
                if pid != root and error in (errno.ESRCH, errno.ENOENT):
                    continue
                raise OSError(error, f"Could not measure PID {pid}")
            name = ctypes.create_string_buffer(256)
            self.lib.proc_name(pid, name, len(name))
            observed[pid] = (value, name.value.decode(errors="replace"))
            # proc_listpids returns bytes; when the buffer fills, enumerate
            # again with room for any concurrently spawned siblings.
            capacity = 32
            while True:
                children = (ctypes.c_int * capacity)()
                size = ctypes.sizeof(children)
                used = self.lib.proc_listpids(6, pid, children, size)  # PROC_PPID_ONLY
                if used < 0:
                    raise OSError(ctypes.get_errno(), f"Could not enumerate children for PID {pid}")
                if used < size:
                    remaining.extend(child for child in children[:used // ctypes.sizeof(ctypes.c_int)] if child > 0)
                    break
                capacity *= 2
        return observed


def measure(args):
    counters = MacProcessCounters()
    started_tick = counters.system.mach_absolute_time()
    start = time.monotonic()
    deadline = start + args.seconds
    per_process = {}
    root_identity = None
    peak_memory = peak_resident = samples = 0
    first_root = last_root = None
    while True:
        tree = counters.tree(args.pid)
        info = tree[args.pid][0]
        if root_identity is None:
            root_identity = info.ri_proc_start_abstime
            first_root = info
        if root_identity != info.ri_proc_start_abstime:
            raise RuntimeError("The original app exited and its PID was reused")
        last_root = info
        resident = footprint = 0
        for pid, (value, name) in tree.items():
            key = (pid, value.ri_proc_start_abstime)
            if key not in per_process:
                # A newly launched child starts its counters at zero. Existing
                # processes contribute only work observed after the baseline.
                baseline = RusageInfoV2() if value.ri_proc_start_abstime >= started_tick else value
                per_process[key] = {"initial": baseline, "name": name}
            per_process[key]["last"] = value
            resident += value.ri_resident_size
            footprint += value.ri_phys_footprint
        peak_memory = max(peak_memory, footprint)
        peak_resident = max(peak_resident, resident)
        samples += 1
        if time.monotonic() >= deadline:
            break
        time.sleep(min(args.interval, max(0, deadline - time.monotonic())))
    elapsed = time.monotonic() - start
    totals = {field: 0 for field in COUNTERS}
    rows = []
    for (pid, _), proc in per_process.items():
        delta = {field: getattr(proc["last"], field) - getattr(proc["initial"], field) for field in COUNTERS}
        for field, amount in delta.items():
            totals[field] += amount
        reaped_children = {field: getattr(proc["last"], field) - getattr(proc["initial"], field)
                           for field in CHILD_COUNTERS}
        rows.append({"pid": pid, "name": proc["name"], "observed_bytes_written": delta["ri_diskio_byteswritten"],
                     "observed_bytes_read": delta["ri_diskio_bytesread"],
                     "observed_cpu_seconds": round((delta["ri_user_time"] + delta["ri_system_time"])
                                                   * counters.seconds_per_tick, 5),
                     "waited_child_cpu_seconds": round((reaped_children["ri_child_user_time"]
                                                        + reaped_children["ri_child_system_time"])
                                                       * counters.seconds_per_tick, 5),
                     "waited_child_interrupt_wakeups": reaped_children["ri_child_interrupt_wkups"],
                     "waited_child_package_idle_wakeups": reaped_children["ri_child_pkg_idle_wkups"]})
    reaped = {field: getattr(last_root, field) - getattr(first_root, field) for field in CHILD_COUNTERS}
    # The parent's waited-child CPU and wakeups can include children missed by
    # polling. Keep them separate so the same child's work is never counted twice.
    cpu = (totals["ri_user_time"] + totals["ri_system_time"]) * counters.seconds_per_tick
    written = totals["ri_diskio_byteswritten"]
    names = {row["name"] for row in rows}
    failures = []
    if args.require_name and args.require_name not in names:
        failures.append("Required process name was never observed: " + args.require_name)
    if args.max_written_mib is not None and written >= args.max_written_mib * 1024 ** 2:
        failures.append("Exceeded disk-write total for the observed process tree")
    if args.max_write_kib_per_second is not None and written / elapsed >= args.max_write_kib_per_second * 1024:
        failures.append("Exceeded average disk-write rate for the observed process tree")
    return {"root_pid": args.pid, "samples": samples, "elapsed_seconds": round(elapsed, 3),
            "interval_seconds": args.interval, "processes": rows,
            "peak_tree_phys_footprint_bytes": peak_memory, "peak_tree_resident_bytes": peak_resident,
            "cpu_seconds": round(cpu, 5), "average_cpu_percent_of_one_core": round(100 * cpu / elapsed, 3),
            "observed_disk_bytes_read": totals["ri_diskio_bytesread"], "observed_disk_bytes_written": written,
            "observed_write_kib_per_second": round(written / elapsed / 1024, 5),
            "observed_interrupt_wakeups": totals["ri_interrupt_wkups"],
            "observed_package_idle_wakeups": totals["ri_pkg_idle_wkups"],
            "root_waited_child_cpu_seconds": round((reaped["ri_child_user_time"] + reaped["ri_child_system_time"])
                                                   * counters.seconds_per_tick, 5),
            "root_waited_child_interrupt_wakeups": reaped["ri_child_interrupt_wkups"],
            "root_waited_child_package_idle_wakeups": reaped["ri_child_pkg_idle_wkups"],
            "limitations": "Process-tree sampling retains the last reading from exited children. Disk I/O after "
                           "a child's last sample or from a child entirely between samples is unmeasured. "
                           "macOS XPC services parented by launchd are outside this tree.",
            "failures": failures, "passed_observed_limits": not failures}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pid", required=True, type=int)
    parser.add_argument("--seconds", type=float, default=3600)
    parser.add_argument("--interval", type=float, default=.5)
    parser.add_argument("--require-name", help="Require observing this kernel process name in the tree.")
    parser.add_argument("--max-written-mib", type=float)
    parser.add_argument("--max-write-kib-per-second", type=float)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if (sys.platform != "darwin" or args.pid <= 1 or not .05 <= args.interval <= 10
            or not 1 <= args.seconds <= 86_400 or any(v is not None and (not math.isfinite(v) or v < 0)
            for v in (args.max_written_mib, args.max_write_kib_per_second))):
        parser.error("Use a macOS process PID, a 1s to 24h duration and a 0.05s to 10s sampling interval.")
    report = measure(args)
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0 if report["passed_observed_limits"] else 1


if __name__ == "__main__":
    sys.exit(main())
