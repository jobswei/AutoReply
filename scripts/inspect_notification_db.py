#!/usr/bin/env python3
"""Inspect only the schema of the macOS Notification Center database."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence


ROOT = Path(__file__).resolve().parents[1]
NOTIFICATION_ROOT = (
    Path.home()
    / "Library"
    / "Group Containers"
    / "group.com.apple.usernoted"
)
SQLITE_HEADER = b"SQLite format 3\x00"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Discover Notification Center SQLite files and export table/column "
            "metadata only. No notification rows are read."
        )
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "data" / "notification_schema.json",
    )
    return parser.parse_args(argv)


def sqlite_files(root: Path) -> tuple[Path, ...]:
    discovered: list[Path] = []
    permission_errors: list[str] = []

    def on_error(error: OSError) -> None:
        permission_errors.append(str(error))

    for directory, _, files in os.walk(root, onerror=on_error):
        for filename in files:
            path = Path(directory) / filename
            try:
                with path.open("rb") as handle:
                    header = handle.read(len(SQLITE_HEADER))
            except (OSError, PermissionError):
                continue
            if header == SQLITE_HEADER:
                discovered.append(path)

    if not discovered and permission_errors:
        raise PermissionError(permission_errors[0])
    return tuple(sorted(discovered))


def inspect_schema(path: Path) -> dict[str, Any]:
    uri = f"file:{path}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=2.0)
    try:
        objects = connection.execute(
            """
            SELECT name, type
            FROM sqlite_master
            WHERE type IN ('table', 'view')
            ORDER BY type, name
            """
        ).fetchall()
        tables: list[dict[str, Any]] = []
        for name, object_type in objects:
            quoted_name = str(name).replace('"', '""')
            columns = connection.execute(
                f'PRAGMA table_info("{quoted_name}")'
            ).fetchall()
            tables.append(
                {
                    "name": str(name),
                    "type": str(object_type),
                    "columns": [
                        {
                            "cid": int(column[0]),
                            "name": str(column[1]),
                            "declared_type": str(column[2]),
                            "not_null": bool(column[3]),
                            "primary_key": int(column[5]),
                        }
                        for column in columns
                    ],
                }
            )
        return {"path": str(path), "objects": tables}
    finally:
        connection.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        databases = sqlite_files(NOTIFICATION_ROOT)
    except PermissionError:
        print(
            "Notification Center access was denied. Add Terminal (or iTerm) to "
            "System Settings > Privacy & Security > Full Disk Access, fully "
            "restart that terminal app, and run this command again.",
            file=sys.stderr,
        )
        return 2

    if not databases:
        print(
            f"No SQLite database was found under {NOTIFICATION_ROOT}.",
            file=sys.stderr,
        )
        return 3

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "contains_notification_rows": False,
        "databases": [inspect_schema(path) for path in databases],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Schema written to: {args.output}")
    print(f"SQLite databases found: {len(databases)}")
    print("No notification rows or message bodies were read.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

