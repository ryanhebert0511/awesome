# iMessage exporter — read iMessages and store them locally

Reads messages from an Apple Messages database (read-only) and stores them
locally:

| Output | Use |
| --- | --- |
| `imessages.sqlite3` | Searchable store. Tables: `messages`, `conversations`, `attachments`, `export_runs`. Re-running is idempotent — messages are upserted by source `ROWID`, so a re-run adds only what's new. |
| `messages.jsonl` | One JSON object per message (text, UTC date, sender, `is_from_me`, conversation, participants, attachment metadata), regenerated from the store on every run. |
| `messages.csv` | Same messages as a spreadsheet-friendly CSV (`date_utc, sender, is_from_me, service, conversation_name, participants, text, attachment_names, …`), regenerated from the store on every run. Open it in Excel/Numbers/Sheets. |

## Get the whole last 30 days (CSV)

```bash
python3 export_imessages.py --days 30 --output-dir ~/imessage-export
# -> ~/imessage-export/messages.csv (+ imessages.sqlite3 and messages.jsonl)
```

Messages are read and stored **in batches** so a large history never has to
fit in memory: the exporter loops with keyset pagination
(`WHERE ROWID > ? … LIMIT ?`, `--batch-size`, default 5000), commits each
batch (it prints `batch N: … so far` as it goes), then streams the CSV/JSONL
out of the store in batches too. Lower `--batch-size` (e.g. `200`) if the
machine is memory-constrained; raise it for speed.

**Good batch limit (benchmarked):** `benchmark_batch_size.py` sweeps batch
sizes over a synthetic 50,000-message database and picks the smallest size
reaching ≥95% of the best throughput. On the benchmark machine that was
**5000** (~12.4k msg/s vs 12.7k at 10000, ~10 MB peak traced memory; 1000
managed only ~10.1k msg/s), so 5000 is now the default. Re-run it on your
own machine to re-check: `python benchmark_batch_size.py --messages 50000`.

Pure Python 3 standard library — nothing to install, no network access.

## macOS (your own messages)

1. Grant your terminal **Full Disk Access**: System Settings → Privacy &
   Security → Full Disk Access → add Terminal/iTerm. Without it, macOS blocks
   reading `~/Library/Messages/chat.db`.
2. Run:

```bash
python3 export_imessages.py --output-dir ~/imessage-export
```

That defaults to `~/Library/Messages/chat.db`. Keep the output **outside any
git repository** — it contains your private messages.

## Get all messages with one person (sent and received)

```bash
python3 export_imessages.py --with Jess --with "Jessica Hebert" \
    --output-dir ~/imessage-export-jess
# -> ~/imessage-export-jess/messages.csv (+ .sqlite3 / .jsonl) with only that
#    conversation, in both directions, all dates (add --days 30 to limit it)
```

`--with` (alias `--contact`) is repeatable/comma-separated and matches
case-insensitively against the sender, the conversation's participants, its
name, and its chat ID — matching the conversation is what includes messages
you *sent* to them, not just ones you received. Use a **dedicated
`--output-dir`** for a filtered export (the CSV is regenerated from that
store). One caveat: Messages keys 1:1 chats by handle (phone/email), not by
address-book name, so if a name search comes back empty on a real database,
add their handle as a term too, e.g. `--with +15550101010`.

## Make one consolidated CSV from all exports

```bash
python3 consolidate_csv.py --input ~/imessage-export \
    --input ~/imessage-export-jess --output ~/consolidated-messages.csv
```

Merges any number of exporter output directories (or `imessages.sqlite3` /
`messages.csv` files) into a **single CSV**: deduplicated by message GUID
(so overlapping exports — say an all-messages run plus a one-person run —
never double-count), sorted chronologically, and annotated with
`direction` (Sent/Received) and `counterpart`. It prints the consolidated
sent/received totals and how many duplicates were dropped.

## Windows / iPhone backup

There is no `chat.db` on Windows. Make an **unencrypted** Finder/iTunes backup
of the iPhone, then point the tool at the backup folder (it finds `sms.db` via
the backup manifest / its known file ID):

```powershell
py export_imessages.py --source "$env:APPDATA\Apple Computer\MobileSync\Backup\<device-id>" --output-dir "$HOME\imessage-export"
```

You can also pass any copied `chat.db`/`sms.db` file directly to `--source`.
Encrypted backups are not supported (the database inside is encrypted).

## Options

```
--source PATH          chat.db / sms.db file, folder containing one, or iPhone backup folder
--output-dir PATH      Default: ./imessage-export
--since YYYY-MM-DD     Only messages on/after this date (UTC)
--until YYYY-MM-DD     Only messages before this date (UTC)
--days N               Whole last N days, e.g. --days 30 (an explicit
                       --since/--until overrides the matching end of the range)
--now ISO-TIMESTAMP    Reference time for --days (default: now, UTC)
--batch-size N         Messages per read/store batch loop (default: 5000)
--with NAME_OR_HANDLE  Only messages with this person, sent and received
                       (repeatable/comma-separated; alias --contact)
--limit N              Export at most N messages (handy for a trial run)
--copy-attachments     Also copy attachment files that can be resolved locally
                       into <output-dir>/attachments/ (metadata is always stored)
```

Example queries against the store:

```bash
sqlite3 ~/imessage-export/imessages.sqlite3 \
  "SELECT date_utc, sender, text FROM messages WHERE text LIKE '%invoice%' ORDER BY date_utc;"
sqlite3 ~/imessage-export/imessages.sqlite3 \
  "SELECT conversation_name, COUNT(*) FROM messages GROUP BY 1 ORDER BY 2 DESC LIMIT 20;"
```

## Notes & limitations

- The source database is opened read-only (`mode=ro`) and never modified.
- On newer macOS versions `message.text` is often empty and the body lives in
  the `attributedBody` typedstream; the exporter extracts that on a
  best-effort basis, so a rare message may come out empty. Reactions
  (tapbacks) are exported as their own rows with `associated_message_guid` /
  `associated_message_type` set.
- Attachment *files* are only copied with `--copy-attachments` and only when
  the referenced file still exists locally; otherwise the metadata (name,
  MIME type, size) is stored.
- **Privacy:** never commit `imessages.sqlite3`, `messages.jsonl`, `messages.csv`, or copied
  attachments to git — especially not to a public repository. The included
  `.gitignore` guards this folder, but an output directory outside version
  control is safest.

## Tests

Synthetic fixture only (invented messages, no real data):

```bash
python -m unittest discover -s tools/imessage-exporter/tests -v
```
