"""Merge offline application databases into a new SQLite file for Turso import."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path

DATABASES = ("chats.db", "knowledge.db", "upload_jobs.db", "evaluation.db", "security_audit.db")


def identifier(name):
    return '"' + name.replace('"', '""') + '"'


def export_databases(directory, output):
    databases = [directory / name for name in DATABASES if (directory / name).is_file()]
    if not databases:
        raise ValueError("No application databases found in the source directory.")

    with output.open("xb"):
        pass
    try:
        with closing(sqlite3.connect(output, uri=True)) as target:
            tables = set()
            for database in databases:
                target.execute("ATTACH DATABASE ? AS source", (database.resolve().as_uri() + "?mode=ro",))
                schema = target.execute("""
                    SELECT type,name,sql FROM source.sqlite_schema
                    WHERE sql IS NOT NULL AND substr(name,1,7)!='sqlite_'
                    ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 WHEN 'view' THEN 2 ELSE 3 END
                    """).fetchall()
                with target:
                    for kind, name, sql in schema:
                        if kind == "table" and name in tables:
                            raise ValueError(f"Duplicate table in source databases: {name}")
                        target.execute(sql)
                        if kind == "table":
                            table = identifier(name)
                            target.execute(f"INSERT INTO main.{table} SELECT * FROM source.{table}")
                            tables.add(name)
                    if target.execute(
                        "SELECT 1 FROM source.sqlite_schema WHERE name='sqlite_sequence'"
                    ).fetchone():
                        sequences = target.execute("SELECT name,seq FROM source.sqlite_sequence").fetchall()
                        for name, sequence in sequences:
                            target.execute("DELETE FROM main.sqlite_sequence WHERE name=?", (name,))
                            target.execute("INSERT INTO main.sqlite_sequence VALUES (?,?)", (name, sequence))
                target.execute("DETACH DATABASE source")
            if target.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Source databases contain invalid foreign-key references.")
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return len(databases)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Offline application db directory")
    parser.add_argument("--output", type=Path, required=True, help="Path to a new private SQLite export")
    args = parser.parse_args()
    count = export_databases(args.source, args.output)
    print(f"Exported {count} database(s) to {args.output}")
