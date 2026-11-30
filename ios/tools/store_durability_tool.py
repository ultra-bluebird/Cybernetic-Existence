#!/usr/bin/env python3
"""SQLite durability harness for the on-device brain store. Python 3.12, standard library only.

What it tests: a writer process commits batches and records each acknowledged batch in a
separate file; the harness then ends the writer abruptly (SIGKILL) at random moments, reopens
the database, and checks three things: the database passes integrity_check, every
acknowledged batch is present, and no batch is partial.

What it does NOT test: power loss, a full operating-system crash, iOS Data Protection, or real
low-storage behavior. A SIGKILL leaves the operating system and its file cache intact, which
resembles an app termination by the system, not a device failure. Use the on-device probe for
the iOS-specific parts.

Subcommands:
  kill      Kill-test one or more journal and synchronous settings.
  diskfull  Make the writer hit a per-file size limit, then check integrity and recovery.
  selftest  Short run of both with built-in assertions.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import pathlib
import platform
import random
import resource
import shutil
import signal
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import zlib
from typing import Any

JOURNAL_MODES = {"wal", "delete", "truncate"}
SYNC_MODES = {"off", "normal", "full", "extra"}
DEFAULT_CONFIGS = "wal:full,wal:normal,wal:off,delete:full,delete:normal,delete:off"
RECOVERY_TXN = 10_000_000


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def payload_for(txn: int, idx: int, size: int) -> bytes:
    return random.Random(txn * 100003 + idx).randbytes(size)


def child_main(args: argparse.Namespace) -> int:
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    if args.fsize_limit > 0:
        resource.setrlimit(resource.RLIMIT_FSIZE, (args.fsize_limit, args.fsize_limit))
    ack_fd = os.open(args.ack, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        conn = sqlite3.connect(args.db, isolation_level=None, timeout=5)
        conn.execute(f"PRAGMA journal_mode={args.journal}")
        conn.execute(f"PRAGMA synchronous={args.synchronous}")
        conn.execute("CREATE TABLE IF NOT EXISTS edges(txn INTEGER NOT NULL, idx INTEGER NOT NULL, "
                     "payload BLOB NOT NULL, crc INTEGER NOT NULL, PRIMARY KEY(txn, idx)) WITHOUT ROWID")
    except sqlite3.Error as exc:
        os.write(ack_fd, f"E setup {type(exc).__name__}:{exc}\n".encode())
        return 3
    txn = 0
    while args.max_txns == 0 or txn < args.max_txns:
        try:
            conn.execute("BEGIN IMMEDIATE")
            for idx in range(args.rows):
                data = payload_for(txn, idx, args.payload)
                conn.execute("INSERT INTO edges VALUES (?,?,?,?)", (txn, idx, data, zlib.crc32(data)))
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            os.write(ack_fd, f"E {txn} {type(exc).__name__}:{exc}\n".encode())
            return 3
        os.write(ack_fd, f"{txn}\n".encode())
        txn += 1
    return 0


def spawn_writer(db: pathlib.Path, ack: pathlib.Path, journal: str, synchronous: str,
                 rows: int, payload: int, max_txns: int = 0, fsize_limit: int = 0) -> subprocess.Popen:
    argv = [sys.executable, str(pathlib.Path(__file__).resolve()), "child",
            "--db", str(db), "--ack", str(ack), "--journal", journal, "--synchronous", synchronous,
            "--rows", str(rows), "--payload", str(payload), "--max-txns", str(max_txns),
            "--fsize-limit", str(fsize_limit)]
    return subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def read_acks(ack: pathlib.Path) -> tuple[set[int], list[str]]:
    acked: set[int] = set()
    errors: list[str] = []
    if not ack.exists():
        return acked, errors
    for line in ack.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("E "):
            errors.append(line[2:])
        elif line.strip().isdigit():
            acked.add(int(line.strip()))
    return acked, errors


def verify_database(db: pathlib.Path, acked: set[int], rows: int, payload: int) -> dict[str, Any]:
    result: dict[str, Any] = {"integrity": "unknown", "missing_acked": [], "partial_txns": [],
                              "checksum_failures": 0, "unacked_present": 0, "present_txns": 0}
    if not db.exists():
        result["integrity"] = "database_missing"
        result["missing_acked"] = sorted(acked)
        return result
    try:
        conn = sqlite3.connect(db)
        check = conn.execute("PRAGMA integrity_check").fetchall()
        result["integrity"] = "ok" if check == [("ok",)] else "failed:" + str(check[:3])
        counts = dict(conn.execute("SELECT txn, COUNT(*) FROM edges GROUP BY txn").fetchall())
        result["present_txns"] = len(counts)
        result["partial_txns"] = sorted(t for t, c in counts.items() if c != rows)
        result["missing_acked"] = sorted(acked - set(counts))
        result["unacked_present"] = len(set(counts) - acked)
        failures = 0
        for txn, idx, data, crc in conn.execute("SELECT txn, idx, payload, crc FROM edges WHERE txn < ?", (RECOVERY_TXN,)):
            if zlib.crc32(data) != crc or data != payload_for(txn, idx, payload):
                failures += 1
        result["checksum_failures"] = failures
        conn.close()
    except sqlite3.Error as exc:
        result["integrity"] = f"error:{type(exc).__name__}:{exc}"
        result["missing_acked"] = sorted(acked)
    return result


def parse_configs(text: str) -> list[tuple[str, str]]:
    configs = []
    for item in text.split(","):
        journal, _, synchronous = item.strip().partition(":")
        if journal not in JOURNAL_MODES or synchronous not in SYNC_MODES:
            raise SystemExit(f"invalid config {item!r}; journal in {sorted(JOURNAL_MODES)}, synchronous in {sorted(SYNC_MODES)}")
        configs.append((journal, synchronous))
    return configs


def kill_trial(workdir: pathlib.Path, journal: str, synchronous: str, rng: random.Random,
               kill_min_ms: int, kill_max_ms: int, rows: int, payload: int) -> dict[str, Any]:
    workdir.mkdir(parents=True, exist_ok=True)
    db, ack = workdir / "store.db", workdir / "ack.log"
    proc = spawn_writer(db, ack, journal, synchronous, rows, payload)
    time.sleep(rng.uniform(kill_min_ms, kill_max_ms) / 1000)
    proc.kill()
    proc.wait()
    acked, errors = read_acks(ack)
    result = verify_database(db, acked, rows, payload)
    result.update({"acked": len(acked), "writer_errors": errors})
    return result


def summarize_kill(config: str, trials: list[dict[str, Any]]) -> dict[str, Any]:
    progressed = [t for t in trials if t["acked"] > 0]
    return {
        "config": config,
        "trials": len(trials),
        "trials_with_progress": len(progressed),
        "integrity_failures": sum(1 for t in progressed if t["integrity"] != "ok"),
        "trials_missing_acked": sum(1 for t in progressed if t["missing_acked"]),
        "missing_acked_total": sum(len(t["missing_acked"]) for t in progressed),
        "trials_with_partial_txn": sum(1 for t in progressed if t["partial_txns"]),
        "checksum_failures_total": sum(t["checksum_failures"] for t in progressed),
        "unacked_present_total": sum(t["unacked_present"] for t in progressed),
        "median_acked_txns": statistics.median(t["acked"] for t in progressed) if progressed else None,
    }


def cmd_kill(args: argparse.Namespace) -> int:
    rng = random.Random(args.seed)
    base = pathlib.Path(args.workdir) if args.workdir else pathlib.Path(tempfile.mkdtemp(prefix="store-kill-"))
    rows = []
    for journal, synchronous in parse_configs(args.configs):
        trials = [kill_trial(base / f"{journal}-{synchronous}-{n}", journal, synchronous, rng,
                             args.kill_min_ms, args.kill_max_ms, args.rows, args.payload) for n in range(args.trials)]
        rows.append(summarize_kill(f"{journal}/{synchronous}", trials))
    report = {
        "generated_at": now_iso(), "kind": "kill", "environment": environment_info(base),
        "parameters": {"trials": args.trials, "seed": args.seed, "kill_ms": [args.kill_min_ms, args.kill_max_ms],
                       "rows_per_txn": args.rows, "payload_bytes": args.payload},
        "rows": rows, "reading_guide": READING_GUIDE,
    }
    write_report(report, args.out)
    if not args.workdir:
        shutil.rmtree(base, ignore_errors=True)
    bad = any(r["integrity_failures"] or r["trials_missing_acked"] or r["trials_with_partial_txn"] or r["checksum_failures_total"] for r in rows)
    return 1 if bad else 0


def diskfull_trial(workdir: pathlib.Path, journal: str, synchronous: str, limit: int, rows: int, payload: int) -> dict[str, Any]:
    workdir.mkdir(parents=True, exist_ok=True)
    db, ack = workdir / "store.db", workdir / "ack.log"
    proc = spawn_writer(db, ack, journal, synchronous, rows, payload, max_txns=100000, fsize_limit=limit)
    try:
        proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    acked, errors = read_acks(ack)
    result = verify_database(db, acked, rows, payload)
    recovered = False
    try:
        conn = sqlite3.connect(db, isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        for idx in range(rows):
            data = payload_for(RECOVERY_TXN, idx, payload)
            conn.execute("INSERT INTO edges VALUES (?,?,?,?)", (RECOVERY_TXN, idx, data, zlib.crc32(data)))
        conn.execute("COMMIT")
        conn.close()
        recovered = True
    except sqlite3.Error:
        recovered = False
    sizes = {p.name: p.stat().st_size for p in workdir.iterdir() if p.name.startswith("store.db")}
    result.update({"acked": len(acked), "writer_errors": errors, "writer_error_seen": bool(errors),
                   "recovered_write_ok": recovered, "file_sizes": sizes, "limit_bytes": limit})
    return result


def cmd_diskfull(args: argparse.Namespace) -> int:
    base = pathlib.Path(args.workdir) if args.workdir else pathlib.Path(tempfile.mkdtemp(prefix="store-full-"))
    rows = []
    for journal, synchronous in parse_configs(args.configs):
        for limit in [int(x) for x in args.limits.split(",")]:
            trial = diskfull_trial(base / f"{journal}-{synchronous}-{limit}", journal, synchronous, limit, args.rows, args.payload)
            rows.append({
                "config": f"{journal}/{synchronous}", "limit_bytes": limit, "writer_error_seen": trial["writer_error_seen"],
                "error_samples": trial["writer_errors"][:2], "integrity": trial["integrity"], "acked": trial["acked"],
                "missing_acked": len(trial["missing_acked"]), "partial_txns": len(trial["partial_txns"]),
                "recovered_write_ok": trial["recovered_write_ok"], "file_sizes": trial["file_sizes"],
            })
    report = {
        "generated_at": now_iso(), "kind": "diskfull", "environment": environment_info(base),
        "method_note": "A per-file size limit stands in for low storage. It is not the same as a full volume.",
        "rows": rows, "reading_guide": READING_GUIDE,
    }
    write_report(report, args.out)
    if not args.workdir:
        shutil.rmtree(base, ignore_errors=True)
    bad = any(r["integrity"] != "ok" or r["missing_acked"] or r["partial_txns"] for r in rows)
    return 1 if bad else 0


def environment_info(path: pathlib.Path) -> dict[str, Any]:
    return {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
            "system": platform.system(), "machine": platform.machine(), "work_path": str(path)}


READING_GUIDE = [
    "integrity_failures counts trials where PRAGMA integrity_check did not return ok.",
    "missing_acked counts batches the writer reported as committed that are absent after the kill.",
    "partial_txns counts batches with fewer rows than written, which would mean a broken atomic commit.",
    "unacked_present is expected to be at most one per trial: a batch committed just before the kill but not yet acknowledged.",
    "Process kills do not test power loss; settings such as synchronous=off differ mainly under power loss.",
]


def write_report(report: dict[str, Any], out: str) -> None:
    text = json.dumps(report, indent=2, sort_keys=True)
    if out == "-":
        print(text)
        return
    path = pathlib.Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")
    print(f"report written: {path}")


def cmd_selftest(_: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="store-self-") as raw:
        base = pathlib.Path(raw)
        rng = random.Random(7)
        trials = [kill_trial(base / f"k{n}", "wal", "full", rng, 150, 400, 20, 256) for n in range(4)]
        summary = summarize_kill("wal/full", trials)
        assert summary["trials_with_progress"] >= 1, summary
        assert summary["integrity_failures"] == 0 and summary["trials_missing_acked"] == 0, summary
        assert summary["trials_with_partial_txn"] == 0 and summary["checksum_failures_total"] == 0, summary
        full = diskfull_trial(base / "full", "wal", "normal", 200_000, 20, 256)
        assert full["writer_error_seen"] and full["integrity"] == "ok" and not full["missing_acked"], full
        assert not full["partial_txns"], full
    print("selftest passed")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    kill = sub.add_parser("kill", help="kill-test journal and synchronous settings")
    kill.add_argument("--configs", default=DEFAULT_CONFIGS, help="comma list of journal:synchronous")
    kill.add_argument("--trials", type=int, default=20)
    kill.add_argument("--seed", type=int, default=1)
    kill.add_argument("--kill-min-ms", type=int, default=150)
    kill.add_argument("--kill-max-ms", type=int, default=500)
    kill.add_argument("--rows", type=int, default=20, help="rows per batch")
    kill.add_argument("--payload", type=int, default=256, help="bytes per row")
    kill.add_argument("--workdir", help="keep trial files here instead of a temporary folder")
    kill.add_argument("--out", default="-")
    kill.set_defaults(handler=cmd_kill)
    full = sub.add_parser("diskfull", help="per-file size limit test")
    full.add_argument("--configs", default="wal:normal,delete:normal")
    full.add_argument("--limits", default="200000,1000000", help="comma list of per-file byte limits")
    full.add_argument("--rows", type=int, default=20)
    full.add_argument("--payload", type=int, default=256)
    full.add_argument("--workdir")
    full.add_argument("--out", default="-")
    full.set_defaults(handler=cmd_diskfull)
    test = sub.add_parser("selftest")
    test.set_defaults(handler=cmd_selftest)
    child = sub.add_parser("child", help=argparse.SUPPRESS)
    child.add_argument("--db", required=True)
    child.add_argument("--ack", required=True)
    child.add_argument("--journal", choices=sorted(JOURNAL_MODES), required=True)
    child.add_argument("--synchronous", choices=sorted(SYNC_MODES), required=True)
    child.add_argument("--rows", type=int, required=True)
    child.add_argument("--payload", type=int, required=True)
    child.add_argument("--max-txns", type=int, default=0)
    child.add_argument("--fsize-limit", type=int, default=0)
    child.set_defaults(handler=child_main)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
