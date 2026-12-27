"""Use local SQLite on servers and shared libSQL in the Vercel function."""

import sqlite3

from app.config import settings


class DatabaseRow(tuple):
    def __new__(cls, values, columns):
        row = super().__new__(cls, values)
        row.columns = columns
        return row

    def keys(self):
        return self.columns

    def __getitem__(self, key):
        if isinstance(key, str):
            key = self.columns.index(key)
        return super().__getitem__(key)


class DatabaseCursor:
    def __init__(self, cursor, named_rows):
        self.cursor = cursor
        self.lastrowid = cursor.lastrowid
        self.rowcount = cursor.rowcount
        self.columns = tuple(col[0] for col in cursor.description or ()) if named_rows else ()

    def fetchone(self):
        row = self.cursor.fetchone()
        return DatabaseRow(row, self.columns) if row is not None and self.columns else row

    def fetchall(self):
        rows = self.cursor.fetchall()
        return [DatabaseRow(row, self.columns) for row in rows] if self.columns else rows

    def __iter__(self):
        while (row := self.fetchone()) is not None:
            yield row


class LibSQLConnection:
    def __init__(self, connection, driver_error):
        self.connection = connection
        self.driver_error = driver_error
        self.row_factory = None

    def __enter__(self):
        self.connection.__enter__()
        return self

    def __exit__(self, *exc):
        return self.connection.__exit__(*exc)

    def close(self):
        self.connection.close()

    def _run(self, method, sql, parameters):
        try:
            return DatabaseCursor(method(sql, parameters), self.row_factory is not None)
        except (ValueError, self.driver_error) as exc:
            error = str(exc)
            if "constraint failed" in error.lower():
                raise sqlite3.IntegrityError(error) from exc
            raise sqlite3.OperationalError(error) from exc

    def execute(self, sql, parameters=()):
        return self._run(self.connection.execute, sql, parameters)

    def executemany(self, sql, parameters):
        return self._run(self.connection.executemany, sql, list(parameters))

    def executescript(self, script):
        statement = ""
        for line in script.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                self.execute(statement)
                statement = ""
        if statement.strip():
            raise ValueError("Incomplete SQL schema statement")


def connect(path, **options):
    if not settings.APP_SERVERLESS:
        return sqlite3.connect(path, **options)

    import libsql

    if not settings.TURSO_DATABASE_URL.startswith(("libsql://", "https://")) or not settings.TURSO_AUTH_TOKEN:
        raise RuntimeError("Configure TURSO_DATABASE_URL and TURSO_AUTH_TOKEN for shared storage.")
    connection = libsql.connect(
        settings.TURSO_DATABASE_URL, auth_token=settings.TURSO_AUTH_TOKEN,
        timeout=options.get("timeout", 5), isolation_level="DEFERRED",
    )
    return LibSQLConnection(connection, libsql.Error)
