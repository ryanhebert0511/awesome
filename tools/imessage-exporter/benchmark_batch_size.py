#!/usr/bin/env python3
"""Find a good --batch-size for export_imessages.py on this machine.

Generates a synthetic Messages database (invented messages only), then times
the batched read+store loop at several batch sizes. Recommendation rule:
the smallest batch size that reaches >=95% of the best throughput -- larger
batches than that buy almost no speed but hold more rows in memory.

Usage:
    python benchmark_batch_size.py [--messages 50000]
                                   [--sizes 100,250,500,1000,2000,5000,10000]
                                   [--repeats 2] [--db PATH]
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import tempfile
import time
import tracemalloc
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import export_imessages as exporter  # noqa: E402

APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)


def make_benchmark_db(path: Path, count: int) -> None:
    """Synthetic chat.db: `count` messages spread over the last 30 days."""
    if path.exists():
        return
    now = datetime.now(timezone.utc)
    conn = sqlite3.connect(path)
    try:
        conn.executescript("""
            CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT, service TEXT);
            CREATE TABLE chat (ROWID INTEGER PRIMARY KEY, guid TEXT, display_name TEXT,
                               chat_identifier TEXT, service_name TEXT);
            CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
            CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
            CREATE TABLE message (ROWID INTEGER PRIMARY KEY, guid TEXT, text TEXT,
                                  attributedBody BLOB, date INTEGER, is_from_me INTEGER,
                                  service TEXT, handle_id INTEGER,
                                  associated_message_guid TEXT, associated_message_type INTEGER);
            CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY, guid TEXT, filename TEXT,
                                     mime_type TEXT, transfer_name TEXT, total_bytes INTEGER);
            CREATE TABLE message_attachment_join (message_id INTEGER, attachment_id INTEGER);
            INSERT INTO handle VALUES (1, '+15550101010', 'iMessage'), (2, 'me@icloud.com', 'iMessage');
            INSERT INTO chat VALUES (10, 'iMessage;-;+15550101010', NULL, '+15550101010', 'iMessage');
            INSERT INTO chat_handle_join VALUES (10, 1);
        """)
        rows, joins = [], []
        for i in range(count):
            when = now - timedelta(seconds=(i * 37) % (30 * 24 * 3600))
            apple_ns = int((when - APPLE_EPOCH).total_seconds()) * 1_000_000_000
            rows.append((1000 + i, f"bench-{i}", f"Benchmark message number {i} "
                         "with some representative text in it.", None, apple_ns,
                         i % 2, "iMessage", 1 + (i % 2), None, 0))
            joins.append((10, 1000 + i))
        conn.executemany("INSERT INTO message VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        conn.executemany("INSERT INTO chat_message_join VALUES (?,?)", joins)
        conn.commit()
    finally:
        conn.close()


def time_one_run(source: Path, batch_size: int, work_dir: Path) -> tuple[float, int, float]:
    """Time read+store (the batch-dependent part); returns (s, messages, peak MB)."""
    out_dir = work_dir / f"out-{batch_size}-{time.time_ns()}"
    src = exporter._connect_ro(source)
    try:
        chats = exporter._load_chats(src)
        attachments = exporter._load_attachments(src, None)
        store_conn, _ = exporter.open_store(
            out_dir, sorted(chats.values(), key=lambda c: c["id"]), source, "benchmark")
        tracemalloc.start()
        started = time.perf_counter()
        total = 0
        try:
            for batch in exporter.iter_message_batches(
                    src, chats, attachments, None, None, None, batch_size):
                exporter.store_batch(store_conn, batch, out_dir, False)
                total += len(batch)
        finally:
            elapsed = time.perf_counter() - started
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            store_conn.close()
        return elapsed, total, peak / 1_000_000
    finally:
        src.close()


def recommend(results: list[dict]) -> dict:
    """Smallest batch size reaching >=95% of the best throughput."""
    best = max(r["per_second"] for r in results)
    for result in sorted(results, key=lambda r: r["batch_size"]):
        if result["per_second"] >= 0.95 * best:
            return result
    return max(results, key=lambda r: r["per_second"])  # unreachable in practice


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--messages", type=int, default=50_000)
    parser.add_argument("--sizes", default="100,250,500,1000,2000,5000,10000")
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--db", help="Synthetic DB to use/create (default: temp file)")
    args = parser.parse_args(argv)
    sizes = [int(s) for s in args.sizes.split(",") if s.strip()]

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(args.db) if args.db else Path(tmp) / "bench-chat.db"
        make_benchmark_db(db_path, args.messages)
        print(f"Benchmark DB: {db_path} ({args.messages} synthetic messages, "
              f"{args.repeats} repeat(s), best time per size wins)\n")
        print(f"{'batch':>7} {'seconds':>9} {'msg/s':>10} {'batches':>8} {'peak MB':>9}")
        results = []
        for size in sizes:
            runs = [time_one_run(db_path, size, Path(tmp)) for _ in range(args.repeats)]
            elapsed, total, peak_mb = min(runs, key=lambda r: r[0])
            result = {"batch_size": size, "seconds": elapsed, "messages": total,
                      "per_second": total / elapsed, "peak_mb": peak_mb,
                      "batches": -(-total // size)}
            results.append(result)
            print(f"{size:>7} {elapsed:>9.3f} {result['per_second']:>10.0f} "
                  f"{result['batches']:>8} {peak_mb:>9.1f}")
        pick = recommend(results)
        speedup = pick["per_second"] / min(results, key=lambda r: r["batch_size"])["per_second"]
        print(f"\nRecommended --batch-size {pick['batch_size']}: "
              f"{pick['per_second']:.0f} msg/s ({speedup:.1f}x the smallest size), "
              f"~{pick['peak_mb']:.1f} MB peak -- smallest size within 95% of the "
              f"best throughput ({max(r['per_second'] for r in results):.0f} msg/s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
