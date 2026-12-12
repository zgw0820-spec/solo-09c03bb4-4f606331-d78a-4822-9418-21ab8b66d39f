#!/usr/bin/env python3
"""Measure RSS of the FULL deep-stack flow in a fresh process.

Unlike ``mem_probe.py`` (import only, metric never locked), this runs the
same path the web workbench exercises for the deep-recursion package:

  import package -> assign to target with samples/count
  -> build diff snapshot -> stream the .pb.gz export to a file

It reports the process RSS before/after and the peak high-water-mark growth
against the 24 MiB budget, plus the exported decompressed size against the
32 MiB parser cap.  The acceptance scenario is
``fixtures/deep-stack.pb.gz`` (10000 stacks x 502 frames).

Usage:  python3 -I scripts/deep_probe.py [package.pb.gz] [export.pb.gz]
"""

from __future__ import annotations

import gzip
import json
import os
import resource
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from app import engine, pprofwrite  # noqa: E402
from app.pprofio import MAX_DECOMPRESSED  # noqa: E402

DEFAULT_PKG = REPO / "fixtures" / "deep-stack.pb.gz"
BUDGET_MIB = 24


def rss_kb() -> int:
    try:
        with open("/proc/self/status", "r", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def hwm_kb() -> int:
    try:
        with open("/proc/self/status", "r", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def count_decompressed(path: Path) -> int:
    total = 0
    with gzip.GzipFile(filename="", mode="rb", fileobj=path.open("rb")) as gz:
        while True:
            chunk = gz.read(1 << 16)
            if not chunk:
                break
            total += len(chunk)
    return total


def main() -> int:
    pkg_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PKG
    export_path = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(
        tempfile.gettempdir()) / "deep-probe-export.pb.gz"
    if not pkg_path.is_file():
        print(f"package not found: {pkg_path}", file=sys.stderr)
        return 2

    rss_before = rss_kb()
    hwm_before = hwm_kb()
    t0 = time.time()

    session = engine.STORE.create()
    pkg = engine.import_package(session, pkg_path.name, str(pkg_path),
                                pkg_path.stat().st_size)
    snap = engine.assign_package(
        session, pkg.pid, "target", {"type": "samples", "unit": "count"})
    rss_assign = rss_kb()

    with open(export_path, "wb") as fh:
        pprofwrite.write_diff_gzip(snap, fh)
    rss_after = rss_kb()
    hwm_after = hwm_kb()
    elapsed = time.time() - t0

    export_raw = count_decompressed(export_path)
    peak_delta_kb = max(hwm_after - rss_before, hwm_after - hwm_before)
    info = {
        "package": str(pkg_path),
        "export": str(export_path),
        "elapsed_s": round(elapsed, 2),
        "samples": pkg.counts["samples"],
        "export_stacks": len(snap.export_stacks),
        "rss_before_mib": round(rss_before / 1024, 2),
        "rss_after_assign_mib": round(rss_assign / 1024, 2),
        "rss_after_export_mib": round(rss_after / 1024, 2),
        "hwm_mib": round(hwm_after / 1024, 2),
        "peak_delta_mib": round(peak_delta_kb / 1024, 2),
        "rss_delta_mib": round((rss_after - rss_before) / 1024, 2),
        "budget_mib": BUDGET_MIB,
        "export_gz_bytes": export_path.stat().st_size,
        "export_raw_bytes": export_raw,
        "export_raw_mib": round(export_raw / 1048576, 2),
        "cap_mib": MAX_DECOMPRESSED / 1048576,
        "rss_pass": peak_delta_kb < BUDGET_MIB * 1024,
        "cap_pass": export_raw <= MAX_DECOMPRESSED,
    }
    info["pass"] = info["rss_pass"] and info["cap_pass"] and info["export_stacks"] == 10000
    print(json.dumps(info, ensure_ascii=False))
    return 0 if info["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
