"""
MedArena backup and restore (admin only).

/backup   - bot sends a zip file with every table as CSV
/restore  - send the zip with caption /restore (or reply to it with /restore)

Works with any table layout, no table names are hardcoded.
"""

import io
import zipfile

import asyncpg
from telegram import Update
from telegram.ext import ContextTypes

import config

# Tables to leave out of the backup (use the exact table names).
SKIP_TABLES = []


def _is_admin(update):
    user = update.effective_user
    return user is not None and user.id in config.ADMIN_IDS


async def _connect():
    return await asyncpg.connect(config.DATABASE_URL, timeout=30)


async def _table_names(conn):
    rows = await conn.fetch(
        "SELECT tablename FROM pg_tables "
        "WHERE schemaname = 'public' ORDER BY tablename"
    )
    return [r["tablename"] for r in rows if r["tablename"] not in SKIP_TABLES]


async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    message = update.effective_message
    await message.reply_text("Creating backup...")

    conn = await _connect()
    counts = []
    try:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in await _table_names(conn):
                out = io.BytesIO()
                await conn.copy_from_table(
                    name, output=out, format="csv", header=True
                )
                zf.writestr(name + ".csv", out.getvalue())
                n = await conn.fetchval('SELECT COUNT(*) FROM "' + name + '"')
                counts.append(name + ": " + str(n))
    finally:
        await conn.close()

    buf.seek(0)
    await message.reply_document(
        document=buf,
        filename="medarena_backup.zip",
        caption="Backup done.\n" + "\n".join(counts),
    )


async def _load_table(conn, table, raw):
    first_line = raw.split(b"\n", 1)[0].decode("utf-8").strip()
    cols = [c.strip().strip('"') for c in first_line.split(",")]
    await conn.copy_to_table(
        table,
        source=io.BytesIO(raw),
        columns=cols,
        format="csv",
        header=True,
    )
    # keep auto-increment ids in sync after loading
    serial_cols = await conn.fetch(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = $1 "
        "AND (column_default LIKE 'nextval%' OR is_identity = 'YES')",
        table,
    )
    for c in serial_cols:
        col = c["column_name"]
        await conn.execute(
            "SELECT setval(pg_get_serial_sequence($1, $2), "
            "COALESCE((SELECT MAX(\"" + col + "\") FROM \"" + table + "\"), 0) + 1, false)",
            '"' + table + '"',
            col,
        )


async def restore_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    message = update.effective_message
    doc = message.document
    if doc is None and message.reply_to_message is not None:
        doc = message.reply_to_message.document
    if doc is None:
        await message.reply_text(
            "Send the backup zip with the caption /restore, "
            "or reply to the zip with /restore."
        )
        return

    await message.reply_text("Restoring... this replaces the data in the tables.")
    tg_file = await doc.get_file()
    data = bytes(await tg_file.download_as_bytearray())

    conn = await _connect()
    restored = []
    try:
        existing = await _table_names(conn)
        async with conn.transaction():
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                pending = []
                for fname in zf.namelist():
                    if not fname.endswith(".csv"):
                        continue
                    table = fname[:-4]
                    if table in existing:
                        pending.append((table, zf.read(fname)))

                if pending:
                    quoted = ", ".join('"' + t + '"' for t, _ in pending)
                    await conn.execute(
                        "TRUNCATE " + quoted + " RESTART IDENTITY CASCADE"
                    )

                # load parent tables first: retry tables that hit a foreign key
                while pending:
                    failed = []
                    for table, raw in pending:
                        try:
                            async with conn.transaction():
                                await _load_table(conn, table, raw)
                            restored.append(table)
                        except asyncpg.ForeignKeyViolationError:
                            failed.append((table, raw))
                    if len(failed) == len(pending):
                        raise RuntimeError(
                            "Could not load: " + ", ".join(t for t, _ in failed)
                        )
                    pending = failed
    except Exception as e:
        await message.reply_text("Restore failed, nothing was changed:\n" + str(e)[:500])
        return
    finally:
        await conn.close()

    await message.reply_text(
        "Restored " + str(len(restored)) + " tables: " + ", ".join(restored)
    )
