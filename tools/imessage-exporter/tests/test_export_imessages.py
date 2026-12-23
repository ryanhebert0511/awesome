"""Tests for export_imessages using a synthetic Messages database.

The fixture contains only invented messages -- never use a real chat.db here.
Run: python -m unittest discover -s tools/imessage-exporter/tests -v
"""
import csv
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import export_imessages as exporter  # noqa: E402

APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)


def apple_ns(year, month, day, hour=0):
    dt = datetime(year, month, day, hour, tzinfo=timezone.utc)
    return int((dt - APPLE_EPOCH).total_seconds()) * 1_000_000_000


def attributed_body(text: str) -> bytes:
    payload = text.encode("utf-8")
    return (b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01\x84\x84\x08"
            b"NSAttributedString\x00\x84\x84\x08NSObject\x00\x85\x92\x84\x84"
            b"\x08NSString\x01\x84\x84\x08NSObject\x00\x85\x84\x01+"
            + bytes([len(payload)]) + payload + b"\x86\x84\x02iI\x86")


def make_chat_db(path: Path) -> None:
    conn = sqlite3.connect(path)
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
        INSERT INTO message VALUES (100, 'guid-1', 'Hello from the fixture', NULL,
                                    ?, 0, 'iMessage', 1, NULL, 0);
        INSERT INTO message VALUES (101, 'guid-2', NULL, ?, ?, 1, 'iMessage', 2, NULL, 0);
        INSERT INTO message VALUES (102, 'guid-3', 'See attached', NULL,
                                    ?, 0, 'iMessage', 1, NULL, 0);
        INSERT INTO chat_message_join VALUES (10, 100), (10, 101), (10, 102);
        INSERT INTO attachment VALUES (7, 'att-1', '~/Library/Messages/Attachments/photo.jpg',
                                       'image/jpeg', 'photo.jpg', 1234);
        INSERT INTO message_attachment_join VALUES (102, 7);
    """, )
    conn.execute("UPDATE message SET date=? WHERE ROWID=100", (apple_ns(2024, 1, 2, 3),))
    conn.execute("UPDATE message SET date=?, attributedBody=? WHERE ROWID=101",
                 (apple_ns(2024, 1, 2, 4), attributed_body("Reply stored only in attributedBody")))
    conn.execute("UPDATE message SET date=? WHERE ROWID=102", (apple_ns(2024, 1, 2, 5),))
    conn.commit()
    conn.close()


class ExporterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "chat.db"
        make_chat_db(self.source)
        self.out = self.root / "export"

    def run_export(self, *extra):
        return exporter.main(["--source", str(self.source),
                              "--output-dir", str(self.out), *extra])

    def stored_texts(self):
        conn = sqlite3.connect(self.out / "imessages.sqlite3")
        try:
            return conn.execute(
                "SELECT text FROM messages ORDER BY source_rowid").fetchall()
        finally:
            conn.close()

    def test_exports_to_sqlite_and_jsonl(self):
        self.assertEqual(self.run_export(), 0)
        self.assertEqual([t[0] for t in self.stored_texts()],
                         ["Hello from the fixture",
                          "Reply stored only in attributedBody",
                          "See attached"])
        lines = (self.out / "messages.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        first = json.loads(lines[0])
        self.assertEqual(first["date_utc"], "2024-01-02T03:00:00Z")
        self.assertEqual(first["sender"], "+15550101010")
        self.assertEqual(first["participants"], ["+15550101010"])
        self.assertEqual(first["conversation_id"], 10)
        third = json.loads(lines[2])
        self.assertEqual(third["attachments"][0]["transfer_name"], "photo.jpg")

    def test_rerun_is_idempotent(self):
        self.assertEqual(self.run_export(), 0)
        self.assertEqual(self.run_export(), 0)
        conn = sqlite3.connect(self.out / "imessages.sqlite3")
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 3)
        finally:
            conn.close()

    def test_since_filter(self):
        self.assertEqual(self.run_export("--since", "2024-01-02T04:30:00"), 0)
        self.assertEqual([t[0] for t in self.stored_texts()], ["See attached"])

    def test_attributed_body_and_timestamp_helpers(self):
        self.assertEqual(exporter.decode_attributed_body(
            attributed_body("plain payload")), "plain payload")
        self.assertEqual(exporter.apple_date_to_datetime(apple_ns(2024, 1, 2)),
                         datetime(2024, 1, 2, tzinfo=timezone.utc))

    def test_resolves_iphone_backup_folder(self):
        backup = self.root / "backup"
        (backup / exporter.SMS_FILE_ID[:2]).mkdir(parents=True)
        sms = backup / exporter.SMS_FILE_ID[:2] / exporter.SMS_FILE_ID
        make_chat_db(sms)
        path, kind, root = exporter.resolve_source(str(backup))
        self.assertEqual((path, kind, root), (sms, "iphone-backup", backup))

    def test_csv_last_30_days_in_batches(self):
        conn = sqlite3.connect(self.source)
        conn.execute("INSERT INTO message VALUES (99, 'guid-old', 'Too old', NULL, ?,"
                     " 0, 'iMessage', 1, NULL, 0)", (apple_ns(2023, 12, 1),))
        conn.execute("INSERT INTO message VALUES (103, 'guid-4', ?, NULL, ?,"
                     " 0, 'iMessage', 1, NULL, 0)",
                     ("Hello, world\nsecond line", apple_ns(2024, 1, 3)))
        conn.execute("INSERT INTO chat_message_join VALUES (10, 99), (10, 103)")
        conn.commit()
        conn.close()

        # --batch-size 2 forces the read loop over several batches; --now pins
        # "last 30 days" to 2024-01-01..2024-01-31 so the Dec message drops out.
        self.assertEqual(self.run_export("--days", "30", "--now", "2024-01-31",
                                         "--batch-size", "2"), 0)
        with (self.out / "messages.csv").open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual([r["text"] for r in rows[:3]],
                         ["Hello from the fixture",
                          "Reply stored only in attributedBody", "See attached"])
        self.assertEqual(rows[3]["text"], "Hello, world\nsecond line")
        self.assertEqual(rows[0]["date_utc"], "2024-01-02T03:00:00Z")
        self.assertEqual(rows[0]["participants"], "+15550101010")
        self.assertEqual(rows[2]["attachment_names"], "photo.jpg")
        self.assertNotIn("Too old", [r["text"] for r in rows])
        # CSV and JSONL/SQLite agree on the last-30-days set.
        self.assertEqual(len((self.out / "messages.jsonl")
                               .read_text(encoding="utf-8").splitlines()), 4)

    def test_resolve_date_range_days(self):
        since, until = exporter.resolve_date_range(None, None, 30, "2024-01-31T00:00:00Z")
        self.assertEqual(since, datetime(2024, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(until, datetime(2024, 1, 31, tzinfo=timezone.utc))
        since, _ = exporter.resolve_date_range("2024-01-15", None, 30, "2024-01-31")
        self.assertEqual(since, datetime(2024, 1, 15, tzinfo=timezone.utc))

    def test_benchmark_recommendation_rule(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import benchmark_batch_size as benchmark
        results = [{"batch_size": 100, "per_second": 100.0},
                   {"batch_size": 500, "per_second": 195.0},
                   {"batch_size": 1000, "per_second": 200.0},
                   {"batch_size": 5000, "per_second": 201.0}]
        # 500 is the smallest size within 95% of the best (201 msg/s).
        self.assertEqual(benchmark.recommend(results)["batch_size"], 500)

    def test_contact_filter_jess_and_jessica_both_directions(self):
        conn = sqlite3.connect(self.source)
        conn.execute("INSERT INTO handle VALUES (3, '+15550202020', 'iMessage')")
        conn.execute("INSERT INTO chat VALUES (11, 'iMessage;-;+15550202020',"
                     " 'Jessica Hebert', '+15550202020', 'iMessage')")
        conn.execute("INSERT INTO chat_handle_join VALUES (11, 3)")
        # Received from Jess, then sent to Jessica -- both must be kept.
        conn.execute("INSERT INTO message VALUES (200, 'guid-j1', 'Hi, it is Jess',"
                     " NULL, ?, 0, 'iMessage', 3, NULL, 0)", (apple_ns(2024, 2, 1, 9),))
        conn.execute("INSERT INTO message VALUES (201, 'guid-j2', 'Hi Jessica!',"
                     " NULL, ?, 1, 'iMessage', 2, NULL, 0)", (apple_ns(2024, 2, 1, 10),))
        conn.execute("INSERT INTO chat_message_join VALUES (11, 200), (11, 201)")
        conn.commit()
        conn.close()

        self.assertEqual(self.run_export("--with", "Jess", "--with", "Jessica Hebert"), 0)
        texts = [t[0] for t in self.stored_texts()]
        self.assertEqual(texts, ["Hi, it is Jess", "Hi Jessica!"])
        with (self.out / "messages.csv").open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual([r["is_from_me"] for r in rows], ["false", "true"])
        # The other conversation's messages are not in this export.
        self.assertNotIn("Hello from the fixture", texts)

    def test_contact_phone_format_insensitive(self):
        item = {"sender": "+15550202020", "conversation_name": None,
                "conversation_guid": "iMessage;-;+15550202020",
                "participants": ["+15550202020"]}
        self.assertTrue(exporter._matches_contact(item, ["+1 (555) 020-2020"]))
        self.assertTrue(exporter._matches_contact(item, ["555-020-2020"]))
        self.assertTrue(exporter._matches_contact(item, ["0202020"]))
        self.assertFalse(exporter._matches_contact(item, ["+1 (555) 999-9999"]))

    def test_contact_filter_by_handle_and_parse_terms(self):
        self.assertEqual(exporter.parse_contact_terms(["Jess, Jessica Hebert", " x "]),
                         ["Jess", "Jessica Hebert", "x"])
        self.assertEqual(self.run_export("--contact", "+15550101010"), 0)
        self.assertEqual(len(self.stored_texts()), 3)

    def test_exhaustive_scan_stats_when_nothing_matches(self):
        conn = exporter._connect_ro(self.source)
        chats = exporter._load_chats(conn)
        attachments = exporter._load_attachments(conn, None)
        stats = {}
        found = [m for batch in exporter.iter_message_batches(
            conn, chats, attachments, None, None, None, 2,
            ["No Such Person"], stats) for m in batch]
        conn.close()
        self.assertEqual(found, [])
        # All 3 fixture messages were examined, in 2 raw batches, even
        # though none matched -- the search really is exhaustive.
        self.assertEqual(stats, {"scanned": 3, "batches": 2})

    def test_consolidate_csv_dedupes_sorts_and_labels_direction(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "consolidate_csv",
            Path(__file__).resolve().parents[1] / "consolidate_csv.py")
        consolidate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(consolidate)

        # Export 1: all fixture messages. Export 2: the same source again
        # (fully overlapping) -- consolidation must not double-count.
        other_out = self.root / "export2"
        exporter.main(["--source", str(self.source), "--output-dir", str(self.out)])
        exporter.main(["--source", str(self.source), "--output-dir", str(other_out)])
        rows, dropped = consolidate.consolidate([self.out, other_out])
        self.assertEqual(len(rows), 3)
        self.assertEqual(dropped, 3)
        self.assertEqual([r["direction"] for r in rows],
                         ["Received", "Sent", "Received"])
        self.assertEqual([r["text"] for r in rows],
                         ["Hello from the fixture",
                          "Reply stored only in attributedBody", "See attached"])
        self.assertEqual(rows[0]["counterpart"], "+15550101010")
        output = self.root / "consolidated.csv"
        self.assertEqual(consolidate.main(
            ["--input", str(self.out), "--input", str(other_out),
             "--output", str(output)]), 0)
        with output.open(encoding="utf-8", newline="") as fh:
            csv_rows = list(csv.DictReader(fh))
        self.assertEqual(len(csv_rows), 3)
        self.assertEqual(csv_rows[1]["direction"], "Sent")

    def test_missing_source_is_an_error_not_a_crash(self):
        self.assertEqual(exporter.main(
            ["--source", str(self.root / "nope.db"),
             "--output-dir", str(self.out)]), 1)


if __name__ == "__main__":
    unittest.main()
