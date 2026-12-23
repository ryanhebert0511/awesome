#!/usr/bin/env python3
"""Consolidate iMessage exports into a single CSV.

Inputs may be repeated and may each be:
  * an exporter output directory (its imessages.sqlite3 is used), or
  * a messages.csv file produced by export_imessages.py.

All messages are merged into one CSV that is:
  * deduplicated -- by message GUID when present, otherwise by
    (date, sender, text) -- so overlapping exports (e.g. an all-messages
    run plus a one-person run) don't double-count shared messages;
  * sorted chronologically by UTC date (undated messages last);
  * annotated with `direction` (Sent/Received) and `counterpart`
    (who the message was to/from).

Standard library only. Like the exports themselves, the consolidated CSV
contains private messages -- keep it outside git.

Usage:
    python consolidate_csv.py --input ~/imessage-export \
        --input ~/imessage-export-jess --output ~/consolidated-messages.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from pathlib import Path

FIELDS = ["date_utc", "direction", "counterpart", "sender", "is_from_me",
          "service", "conversation_id", "conversation_name", "participants",
          "text", "attachment_names", "guid", "source_rowid"]


def _from_sqlite(db_path: Path) -> list[dict]:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = []
        for row in conn.execute("SELECT * FROM messages"):
            item = dict(row)
            item["participants_list"] = json.loads(item.pop("participants") or "[]")
            attachments = json.loads(item.pop("attachments") or "[]")
            item["attachment_names"] = ";".join(
                a.get("transfer_name") or a.get("filename") or "" for a in attachments)
            rows.append(item)
        return rows
    finally:
        conn.close()


def _from_csv(csv_path: Path) -> list[dict]:
    with csv_path.open(encoding="utf-8", newline="") as fh:
        rows = []
        for row in csv.DictReader(fh):
            item = dict(row)
            item["participants_list"] = [
                p for p in (item.get("participants") or "").split(";") if p]
            rows.append(item)
        return rows


def load_input(path: Path) -> list[dict]:
    if path.is_dir():
        db = path / "imessages.sqlite3"
        if db.is_file():
            return _from_sqlite(db)
        csv_file = path / "messages.csv"
        if csv_file.is_file():
            return _from_csv(csv_file)
        raise FileNotFoundError(f"No imessages.sqlite3 or messages.csv in {path}")
    if path.suffix == ".db" or path.name.endswith(".sqlite3"):
        return _from_sqlite(path)
    if path.suffix == ".csv":
        return _from_csv(path)
    raise FileNotFoundError(f"Unsupported input: {path}")


def dedupe_key(item: dict) -> tuple:
    if item.get("guid"):
        return ("guid", item["guid"])
    return ("fallback", item.get("date_utc"), item.get("sender"),
            item.get("text"), item.get("conversation_id"))


def consolidate(inputs: list[Path]) -> tuple[list[dict], int]:
    """Return (consolidated rows, number of duplicates dropped)."""
    merged: dict[tuple, dict] = {}
    seen = 0
    for path in inputs:
        for item in load_input(path):
            seen += 1
            merged.setdefault(dedupe_key(item), item)
    rows = []
    for item in merged.values():
        is_from_me = str(item.get("is_from_me")).lower() in ("1", "true")
        participants = item.get("participants_list")
        if participants is None:
            participants = [p for p in str(item.get("participants") or "").split(";") if p]
        rows.append({
            "date_utc": item.get("date_utc") or "",
            "direction": "Sent" if is_from_me else "Received",
            "counterpart": (item.get("conversation_name")
                            or ";".join(participants)
                            or ("" if is_from_me else item.get("sender") or "")),
            "sender": item.get("sender") or "",
            "is_from_me": str(is_from_me).lower(),
            "service": item.get("service") or "",
            "conversation_id": item.get("conversation_id") or "",
            "conversation_name": item.get("conversation_name") or "",
            "participants": ";".join(participants),
            "text": item.get("text") or "",
            "attachment_names": item.get("attachment_names") or "",
            "guid": item.get("guid") or "",
            "source_rowid": item.get("source_rowid") or "",
        })
    rows.sort(key=lambda r: (r["date_utc"] == "", r["date_utc"],
                             str(r["source_rowid"])))
    return rows, seen - len(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", action="append", required=True, metavar="PATH",
                        help="Exporter output dir, imessages.sqlite3, or messages.csv "
                             "(repeatable)")
    parser.add_argument("--output", required=True, help="Consolidated CSV to write")
    args = parser.parse_args(argv)

    try:
        rows, dropped = consolidate([Path(p).expanduser() for p in args.input])
    except (FileNotFoundError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    output = Path(args.output).expanduser()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    sent = sum(1 for r in rows if r["direction"] == "Sent")
    print(f"Consolidated {len(rows)} message(s) ({sent} sent, "
          f"{len(rows) - sent} received; {dropped} duplicate(s) dropped) "
          f"from {len(args.input)} input(s)")
    print(f"  CSV: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
