# SQLite storage

Run one replica. Local development defaults to `./nycti.db` in [.env.example](../.env.example).
Compose reads the same URL from `.env` with `/data` as its working directory and persistent
volume. If setting an absolute path, keep it under `/data`. Railway needs a mount at `/data`
writable by UID 10001 and `DATABASE_URL=sqlite+aiosqlite:////data/nycti.db`.

**Before upgrading:** check that the mounted file is the database you intend to
use. A missing file starts a new database. There is no automatic migration from
another database service. Do not delete an old volume until you verify the new one.

## Manual recovery copy

Nycti no longer uploads, checks or prunes backups. Existing archives stay where
they are. Losing the only volume loses that data. For a consistent copy, run this
where the volume is mounted, using a new private destination. Never copy only the
live `.db` file: committed changes may still be in the write-ahead log.

```sh
python - /data/nycti.db /data/recovery.db <<'PY'
import contextlib, os, pathlib, sqlite3, sys
source, target = map(pathlib.Path, sys.argv[1:])
with contextlib.closing(sqlite3.connect(source.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with contextlib.closing(sqlite3.connect(target)) as copy:
        db.backup(copy)
        if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or copy.execute("PRAGMA foreign_key_check").fetchone():
            raise SystemExit("Copy failed verification; do not use it.")
print("Verified:", target)
PY
```

Move the verified copy to private storage **off the volume**. Keep it out of Git.
To restore, stop writers (`NYCTI_MAINTENANCE_MODE=true` parks the bot), put the
verified copy at a fresh path and point `DATABASE_URL` there. Check permissions,
resume one replica, and verify memory, watchlists, outstanding reminders and
provider spending before retiring the original.
