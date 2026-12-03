"""Inventory metadata of a SQLite source, without exposing message content."""
from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def inventory(path: Path) -> dict[str, Any]:
    path = path.resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        tables = {}
        for name, ddl in db.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*' ORDER BY name"):
            tables[name] = {
                'ddl': ddl,
                'columns': db.execute(f'PRAGMA table_xinfo({quote(name)})').fetchall(),
                'foreign_keys': db.execute(f'PRAGMA foreign_key_list({quote(name)})').fetchall(),
                'indexes': [
                    {'metadata': row, 'columns': db.execute(f'PRAGMA index_xinfo({quote(row[1])})').fetchall()}
                    for row in db.execute(f'PRAGMA index_list({quote(name)})')
                ],
            }
        objects = db.execute("SELECT type, name, tbl_name, sql FROM sqlite_master WHERE type IN ('index','trigger','view') AND sql IS NOT NULL AND name NOT GLOB 'sqlite_*' ORDER BY type,name").fetchall()
        has_sequences = db.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone()
        sequences = dict(db.execute('SELECT name,seq FROM sqlite_sequence')) if has_sequences else {}
        return {'sqlite_version': sqlite3.sqlite_version, 'tables': tables, 'objects': objects, 'sequences': sequences, 'page_size': db.execute('PRAGMA page_size').fetchone()[0], 'page_count': db.execute('PRAGMA page_count').fetchone()[0], 'freelist_count': db.execute('PRAGMA freelist_count').fetchone()[0]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    args = parser.parse_args()
    print(json.dumps(inventory(args.source), indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
