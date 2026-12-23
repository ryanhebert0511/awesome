# iMessage exporter — read iMessages and store them locally

Reads messages from an Apple Messages database (read-only) and stores them in
two local formats:

| Output | Use |
| --- | --- |
| `imessages.sqlite3` | Searchable store. Tables: `messages`, `conversations`, `attachments`, `export_runs`. Re-running is idempotent — messages are upserted by source `ROWID`, so a re-run adds only what's new. |
| `messages.jsonl` | One JSON object per message (text, UTC date, sender, `is_from_me`, conversation, participants, attachment metadata), regenerated from the store on every run. |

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
- **Privacy:** never commit `imessages.sqlite3`, `messages.jsonl`, or copied
  attachments to git — especially not to a public repository. The included
  `.gitignore` guards this folder, but an output directory outside version
  control is safest.

## Tests

Synthetic fixture only (invented messages, no real data):

```bash
python -m unittest discover -s tools/imessage-exporter/tests -v
```
