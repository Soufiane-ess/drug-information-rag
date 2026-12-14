"""Explicit maintenance only; never called by ingestion or runtime reads."""

from contextlib import closing
from pathlib import Path
import sqlite3


RCP_TABLES = ('bdpm_rcp_association', 'bdpm_rcp_acquisition', 'bdpm_rcp_document_raw')


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def reset_rcp(database: Path, backup: Path, *, confirmed: bool = False) -> dict[str, int]:
    """Back up an existing database and atomically empty only the RCP tables.

    The backup path must be new. Keep all schema objects and enable FK enforcement.
    A separate reader copies the pre-reset database while BEGIN IMMEDIATE excludes
    competing writers; backing up the writer itself would block on its transaction.
    """
    if not confirmed:
        raise ValueError('RCP reset requires --confirm-reset-rcp')
    uri = database.resolve().as_uri() + '?mode=rw'
    with closing(sqlite3.connect(uri, uri=True)) as connection, connection:
        connection.execute('PRAGMA foreign_keys=ON')
        connection.execute('BEGIN IMMEDIATE')
        schema = connection.execute('SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name').fetchall()
        tables = {row[1] for row in schema if row[0] == 'table'}
        if not set(RCP_TABLES) <= tables:
            raise ValueError('All three RCP tables must already exist')
        # Refuse schema extensions that could cascade deletes into unrelated data.
        for table in tables - set(RCP_TABLES):
            for foreign_key in connection.execute(f'PRAGMA foreign_key_list({_identifier(table)})'):
                if foreign_key[2] in RCP_TABLES:
                    raise ValueError(f'Unrelated table {table} references RCP data; reset refused')
        counts = {table: int(connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
                  for table in RCP_TABLES}
        # Exclusive creation refuses existing backups, including the source itself.
        with backup.open('xb'):
            pass
        with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as reader:
            with closing(sqlite3.connect(backup)) as destination:
                reader.backup(destination)
                if destination.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise ValueError('Backup integrity check failed')
        triggers = [(row[1], row[3]) for row in schema if row[0] == 'trigger' and row[2] in RCP_TABLES]
        for name, _ in triggers:
            connection.execute(f'DROP TRIGGER {_identifier(name)}')
        for table in RCP_TABLES:
            connection.execute(f'DELETE FROM {table}')
        for _, definition in triggers:
            connection.execute(definition)
        if connection.execute('SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name').fetchall() != schema:
            raise ValueError('Schema changed during reset')
        if any(connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] for table in RCP_TABLES):
            raise ValueError('RCP tables are not empty')
        if connection.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('Foreign key check failed; reset rolled back')
        if connection.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('Integrity check failed; reset rolled back')
    return counts
