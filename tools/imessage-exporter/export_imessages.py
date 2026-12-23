#!/usr/bin/env python3
"""Read iMessages from a local Apple Messages database and store them locally.

Sources supported (read-only, the source database is never modified):
  * macOS:   ~/Library/Messages/chat.db
  * iPhone:  sms.db from an unencrypted Finder/iTunes backup folder

Outputs (in --output-dir):
  * imessages.sqlite3  -- searchable local store (idempotent: re-runs upsert
                            by source ROWID, so running again adds only new
                            messages)
  * messages.jsonl     -- one JSON object per message, regenerated from the
                            store on every run

Standard library only. No network access. Personal exports must never be
committed to a (public) repository -- see README.md.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)
SMS_FILE_ID = "3d0d7e5fb2ce288813306e4d4636375cf047a3d28"  # sms.db in iOS backups
# Tokens that appear in attributedBody typedstreams but are not message text.
_BLOB_NOISE = (
    "NSString", "NSObject", "NSArray", "NSDictionary", "NSData",
    "NSAttributedString", "NSMutable", "__kIM", "IMMessagePart",
    "AttributeName", "streamtyped",
)


def apple_date_to_datetime(value) -> datetime | None:
    """Convert an Apple Messages date (s / ms / us / ns since 2001-01-01 UTC)."""
    if value in (None, 0, ""):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    while abs(seconds) >= 1e11:  # ns -> us -> ms -> s until it is seconds
        seconds /= 1000.0
    try:
        return APPLE_EPOCH + timedelta(seconds=seconds)
    except OverflowError:
        return None


def _printable(text: str) -> bool:
    text = text.strip()
    if not text:
        return False
    good = sum(1 for ch in text if ch.isprintable() or ch in "\n\t")
    return good / len(text) > 0.9


def decode_attributed_body(blob) -> str | None:
    """Best-effort text extraction from an NSAttributedString typedstream.

    Newer macOS versions often leave message.text NULL and keep the body in
    message.attributedBody. In that blob the NSString payload is stored as
    '+' followed by a length and the UTF-8 bytes; try that first, then fall
    back to the longest printable run that is not typedstream metadata.
    """
    if not blob:
        return None
    if isinstance(blob, str):
        return blob
    data = bytes(blob)

    start = data.find(b"NSString")
    scan_from = start if start != -1 else 0
    for i in range(scan_from, len(data)):
        if data[i] != 0x2B:  # '+'
            continue
        pos, length = i + 1, None
        if pos < len(data) and data[pos] < 0x80:
            length, pos = data[pos], pos + 1
        elif pos + 2 < len(data) and data[pos] == 0x81:
            length, pos = int.from_bytes(data[pos + 1:pos + 3], "little"), pos + 3
        elif pos + 4 < len(data) and data[pos] == 0x82:
            length, pos = int.from_bytes(data[pos + 1:pos + 5], "little"), pos + 5
        if not length or pos + length > len(data):
            continue
        try:
            text = data[pos:pos + length].decode("utf-8")
        except UnicodeDecodeError:
            continue
        if _printable(text):
            return text

    decoded = data.decode("utf-8", errors="ignore")
    runs = [r for r in re.split(r"[\x00-\x1f\x7f-\x9f]+", decoded)
            if len(r.strip()) >= 2 and _printable(r)
            and not any(noise in r for noise in _BLOB_NOISE)]
    return max(runs, key=len).strip() if runs else None


def _backup_file(backup_dir: Path, file_id: str) -> Path | None:
    for candidate in (backup_dir / file_id, backup_dir / file_id[:2] / file_id):
        if candidate.is_file():
            return candidate
    return None


def _from_backup_manifest(backup_dir: Path, suffix: str) -> Path | None:
    manifest = backup_dir / "Manifest.db"
    if not manifest.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{quote(str(manifest))}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT fileID FROM Files WHERE relativePath LIKE ? "
                "ORDER BY relativePath LIMIT 1", (f"%{suffix}",)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return _backup_file(backup_dir, row[0]) if row else None


def resolve_source(source: str | None) -> tuple[Path, str, Path | None]:
    """Return (database path, source kind, backup dir or None)."""
    if source is None:
        default = Path.home() / "Library" / "Messages" / "chat.db"
        if default.is_file():
            return default, "macos-chat.db", None
        raise FileNotFoundError(
            f"No Messages database found at {default}. Pass --source with the "
            "path to chat.db, sms.db, or an iPhone backup folder. On macOS, "
            "grant your terminal Full Disk Access first (see README.md).")

    path = Path(source).expanduser()
    if path.is_file():
        return path, "sms.db" if path.name == "sms.db" else "chat.db", None
    if path.is_dir():
        for name in ("chat.db", "sms.db"):
            if (path / name).is_file():
                return path / name, name, None
        found = _backup_file(path, SMS_FILE_ID) or _from_backup_manifest(path, "sms.db")
        if found:
            return found, "iphone-backup", path
        raise FileNotFoundError(
            f"No chat.db/sms.db or iPhone backup sms.db found in {path}")
    raise FileNotFoundError(f"Source not found: {path}")


def _connect_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _expr(columns: set[str], table: str, column: str) -> str:
    return f"{table}.{column}" if column in columns else "NULL"


def read_messages(conn: sqlite3.Connection, backup_dir: Path | None,
                  since: datetime | None, until: datetime | None,
                  limit: int | None) -> tuple[list[dict], list[dict]]:
    msg_cols, chat_cols = _columns(conn, "message"), _columns(conn, "chat")

    chats: dict[int, dict] = {}
    if "chat" in {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}:
        participants: dict[int, list[str]] = {}
        try:
            for chat_id, handle_id in conn.execute(
                    "SELECT chj.chat_id, h.id FROM chat_handle_join chj "
                    "LEFT JOIN handle h ON h.ROWID = chj.handle_id"):
                if handle_id:
                    participants.setdefault(chat_id, []).append(handle_id)
        except sqlite3.Error:
            participants = {}
        for row in conn.execute(
                f"SELECT c.ROWID AS id, {_expr(chat_cols, 'c', 'guid')} AS guid, "
                f"{_expr(chat_cols, 'c', 'display_name')} AS display_name, "
                f"{_expr(chat_cols, 'c', 'chat_identifier')} AS chat_identifier, "
                f"{_expr(chat_cols, 'c', 'service_name')} AS service_name FROM chat c"):
            chat = dict(row)
            chat["participants"] = sorted(participants.get(chat["id"], []))
            chats[chat["id"]] = chat

    attachments: dict[int, list[dict]] = {}
    try:
        for row in conn.execute(
                "SELECT maj.message_id AS message_id, a.ROWID AS id, a.guid AS guid, "
                "a.filename AS filename, a.mime_type AS mime_type, "
                "a.transfer_name AS transfer_name, a.total_bytes AS total_bytes "
                "FROM message_attachment_join maj "
                "JOIN attachment a ON a.ROWID = maj.attachment_id"):
            item = dict(row)
            item["resolved_path"] = _resolve_attachment(item.get("filename"), backup_dir)
            attachments.setdefault(item.pop("message_id"), []).append(item)
    except sqlite3.Error:
        attachments = {}

    query = (
        f"SELECT m.ROWID AS source_rowid, {_expr(msg_cols, 'm', 'guid')} AS guid, "
        f"{_expr(msg_cols, 'm', 'text')} AS text, "
        f"{_expr(msg_cols, 'm', 'attributedBody')} AS attributed_body, "
        f"{_expr(msg_cols, 'm', 'date')} AS date_apple, "
        f"{_expr(msg_cols, 'm', 'is_from_me')} AS is_from_me, "
        f"{_expr(msg_cols, 'm', 'service')} AS service, "
        f"{_expr(msg_cols, 'm', 'associated_message_guid')} AS associated_message_guid, "
        f"{_expr(msg_cols, 'm', 'associated_message_type')} AS associated_message_type, "
        "h.id AS sender, cmj.chat_id AS conversation_id "
        "FROM message m "
        "LEFT JOIN handle h ON h.ROWID = m.handle_id "
        "LEFT JOIN chat_message_join cmj ON cmj.message_id = m.ROWID "
        "ORDER BY m.date, m.ROWID")

    messages: list[dict] = []
    for row in conn.execute(query):
        item = dict(row)
        when = apple_date_to_datetime(item["date_apple"])
        if since and (when is None or when < since):
            continue
        if until and (when is None or when >= until):
            continue
        body = item.pop("attributed_body", None)
        text = item.get("text") or decode_attributed_body(body)
        chat = chats.get(item.get("conversation_id") or -1, {})
        item.update({
            "text": text,
            "date_utc": when.isoformat().replace("+00:00", "Z") if when else None,
            "is_from_me": bool(item.get("is_from_me")),
            "conversation_guid": chat.get("guid"),
            "conversation_name": chat.get("display_name") or chat.get("chat_identifier"),
            "participants": chat.get("participants", []),
            "attachments": attachments.get(item["source_rowid"], []),
        })
        messages.append(item)
        if limit and len(messages) >= limit:
            break
    return messages, sorted(chats.values(), key=lambda c: c["id"])


def _resolve_attachment(filename: str | None, backup_dir: Path | None) -> str | None:
    if not filename:
        return None
    expanded = Path(filename).expanduser()
    if expanded.is_file():
        return str(expanded)
    if backup_dir is not None and "Attachments" in filename:
        suffix = filename.split("Attachments/", 1)[-1]
        found = _from_backup_manifest(backup_dir, suffix)
        if found:
            return str(found)
    return None


STORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS export_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ran_at TEXT NOT NULL,
  source_path TEXT NOT NULL, source_kind TEXT NOT NULL, messages_seen INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS conversations (
  id INTEGER PRIMARY KEY, guid TEXT, display_name TEXT, chat_identifier TEXT,
  service_name TEXT, participants TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS messages (
  source_rowid INTEGER PRIMARY KEY, guid TEXT, conversation_id INTEGER,
  conversation_guid TEXT, conversation_name TEXT, sender TEXT, is_from_me INTEGER,
  service TEXT, text TEXT, date_apple INTEGER, date_utc TEXT,
  associated_message_guid TEXT, associated_message_type INTEGER,
  participants TEXT NOT NULL DEFAULT '[]', attachments TEXT NOT NULL DEFAULT '[]');
CREATE INDEX IF NOT EXISTS idx_messages_date ON messages(date_utc);
CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id);
CREATE TABLE IF NOT EXISTS attachments (
  source_rowid INTEGER PRIMARY KEY, message_source_rowid INTEGER,
  guid TEXT, filename TEXT, mime_type TEXT, transfer_name TEXT,
  total_bytes INTEGER, stored_path TEXT);
"""


def store(messages: list[dict], chats: list[dict], output_dir: Path,
          source_path: Path, source_kind: str, copy_attachments: bool) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    db_path = output_dir / "imessages.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(STORE_SCHEMA)
        conn.execute(
            "INSERT INTO export_runs (ran_at, source_path, source_kind, messages_seen)"
            " VALUES (?, ?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), str(source_path), source_kind,
             len(messages)))
        conn.executemany(
            "INSERT INTO conversations VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET guid=excluded.guid, "
            "display_name=excluded.display_name, chat_identifier=excluded.chat_identifier, "
            "service_name=excluded.service_name, participants=excluded.participants",
            [(c["id"], c.get("guid"), c.get("display_name"), c.get("chat_identifier"),
              c.get("service_name"), json.dumps(c.get("participants", []))) for c in chats])
        for item in messages:
            stored_attachments = []
            for att in item["attachments"]:
                stored_path = None
                if copy_attachments and att.get("resolved_path"):
                    dest_dir = output_dir / "attachments"
                    dest_dir.mkdir(exist_ok=True)
                    dest = dest_dir / f"{att['id']}_{Path(att['resolved_path']).name}"
                    if not dest.exists():
                        shutil.copy2(att["resolved_path"], dest)
                    stored_path = str(dest.relative_to(output_dir))
                stored_attachments.append({**att, "stored_path": stored_path})
                conn.execute(
                    "INSERT INTO attachments VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(source_rowid) DO UPDATE SET stored_path=excluded.stored_path",
                    (att["id"], item["source_rowid"], att.get("guid"), att.get("filename"),
                     att.get("mime_type"), att.get("transfer_name"),
                     att.get("total_bytes"), stored_path))
            conn.execute(
                "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(source_rowid) DO UPDATE SET text=excluded.text, "
                "date_utc=excluded.date_utc, attachments=excluded.attachments",
                (item["source_rowid"], item.get("guid"), item.get("conversation_id"),
                 item.get("conversation_guid"), item.get("conversation_name"),
                 item.get("sender"), int(item["is_from_me"]), item.get("service"),
                 item.get("text"), item.get("date_apple"), item.get("date_utc"),
                 item.get("associated_message_guid"), item.get("associated_message_type"),
                 json.dumps(item.get("participants", [])),
                 json.dumps(stored_attachments)))
        conn.commit()

        jsonl_path = output_dir / "messages.jsonl"
        cursor = conn.execute("SELECT * FROM messages ORDER BY date_utc, source_rowid")
        columns = [d[0] for d in cursor.description]
        rows = cursor.fetchall()
        with jsonl_path.open("w", encoding="utf-8") as fh:
            for row in rows:
                record = dict(zip(columns, row))
                record["is_from_me"] = bool(record["is_from_me"])
                record["participants"] = json.loads(record["participants"])
                record["attachments"] = json.loads(record["attachments"])
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    finally:
        conn.close()
    return db_path


def _parse_date(value: str | None, end: bool = False) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", help="chat.db / sms.db path, a folder containing "
                                         "one, or an iPhone backup folder "
                                         "(default: ~/Library/Messages/chat.db)")
    parser.add_argument("--output-dir", default="imessage-export",
                        help="Where imessages.sqlite3 + messages.jsonl go "
                             "(default: ./imessage-export). Keep this outside git.")
    parser.add_argument("--since", help="Only messages on/after this date (YYYY-MM-DD)")
    parser.add_argument("--until", help="Only messages before this date (YYYY-MM-DD)")
    parser.add_argument("--limit", type=int, help="Export at most N messages (testing)")
    parser.add_argument("--copy-attachments", action="store_true",
                        help="Also copy resolvable attachment files into the output")
    args = parser.parse_args(argv)

    try:
        source_path, source_kind, backup_dir = resolve_source(args.source)
        conn = _connect_ro(source_path)
        try:
            messages, chats = read_messages(
                conn, backup_dir, _parse_date(args.since), _parse_date(args.until),
                args.limit)
        finally:
            conn.close()
    except (FileNotFoundError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    output_dir = Path(args.output_dir).expanduser()
    db_path = store(messages, chats, output_dir, source_path, source_kind,
                    args.copy_attachments)
    print(f"Stored {len(messages)} message(s) from {source_path} ({source_kind})")
    print(f"  SQLite: {db_path}")
    print(f"  JSONL:  {output_dir / 'messages.jsonl'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
