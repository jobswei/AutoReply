#!/usr/bin/env python3
"""Read-only diagnostics for native macOS WeChat database access."""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
XWECHAT_ROOT = (
    Path.home()
    / "Library"
    / "Containers"
    / "com.tencent.xinWeChat"
    / "Data"
    / "Documents"
    / "xwechat_files"
)
WECHAT_APP = Path("/Applications/微信.app/Contents/MacOS/WeChat")


def run_command(command: list[str], timeout: float = 8.0) -> dict[str, Any]:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc), "stdout": "", "stderr": ""}
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "error": "timeout",
            "stdout": _command_text(exc.stdout),
            "stderr": _command_text(exc.stderr),
        }
    return {
        "ok": result.returncode == 0,
        "returncode": result.returncode,
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
    }


def _command_text(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    return (value or "").strip()


def discover_wechat_user_roots() -> list[Path]:
    if not XWECHAT_ROOT.exists():
        return []
    return sorted(
        path
        for path in XWECHAT_ROOT.iterdir()
        if path.is_dir() and path.name.startswith("wxid_")
    )


def file_header(path: Path, length: int = 16) -> str:
    if not path.is_file():
        return ""
    return path.read_bytes()[:length].hex()


def sqlite_status(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"exists": False, "readable_sqlite": False, "error": "missing"}
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            tables = [
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                ).fetchall()
            ]
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return {
            "exists": True,
            "size": path.stat().st_size,
            "readable_sqlite": False,
            "error": str(exc),
            "header_hex": file_header(path),
        }
    return {
        "exists": True,
        "size": path.stat().st_size,
        "readable_sqlite": True,
        "tables": tables,
        "header_hex": file_header(path),
    }


def key_info_status() -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for key_db in sorted(XWECHAT_ROOT.glob("all_users/login/*/key_info.db")):
        item = sqlite_status(key_db)
        item["path"] = str(key_db)
        if item.get("readable_sqlite"):
            try:
                connection = sqlite3.connect(f"file:{key_db}?mode=ro", uri=True)
                try:
                    rows = connection.execute(
                        """
                        SELECT COUNT(*), MIN(length(key_info_data)), MAX(length(key_info_data))
                        FROM LoginKeyInfoTable
                        """
                    ).fetchone()
                finally:
                    connection.close()
                item["key_info_rows"] = int(rows[0] or 0)
                item["key_info_data_min_len"] = int(rows[1] or 0)
                item["key_info_data_max_len"] = int(rows[2] or 0)
            except sqlite3.Error as exc:
                item["key_info_error"] = str(exc)
        results.append(item)
    return results


def message_db_status() -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for root in discover_wechat_user_roots():
        message_dir = root / "db_storage" / "message"
        for name in (
            "message_0.db",
            "message_0.kvdb",
            "message_fts.db",
            "message_resource.db",
            "biz_message_0.db",
        ):
            path = message_dir / name
            item = sqlite_status(path)
            item["path"] = str(path)
            results.append(item)
    return results


def wechat_pid() -> str | None:
    result = run_command(["/usr/bin/pgrep", "-x", "WeChat"], timeout=3)
    if not result["ok"] or not result["stdout"]:
        return None
    return result["stdout"].splitlines()[0].strip()


def lldb_attach_status(pid: str | None) -> dict[str, Any]:
    if not pid:
        return {"attempted": False, "ok": False, "error": "WeChat is not running"}
    result = run_command(
        [
            "lldb",
            "-b",
            "-o",
            f"process attach --pid {pid}",
            "-o",
            "process detach",
            "-o",
            "quit",
        ],
        timeout=15,
    )
    text = "\n".join(part for part in (result.get("stdout"), result.get("stderr")) if part)
    return {
        "attempted": True,
        "ok": bool(result["ok"]),
        "summary": text[:1200],
    }


def build_report(try_attach: bool) -> dict[str, Any]:
    pid = wechat_pid()
    report: dict[str, Any] = {
        "xwechat_root": str(XWECHAT_ROOT),
        "wechat_app": str(WECHAT_APP),
        "wechat_pid": pid,
        "sip": run_command(["csrutil", "status"], timeout=5),
        "developer_mode": run_command(["/usr/sbin/DevToolsSecurity", "-status"], timeout=5),
        "sqlcipher": run_command(["/usr/bin/env", "bash", "-lc", "command -v sqlcipher"], timeout=5),
        "key_info": key_info_status(),
        "message_databases": message_db_status(),
    }
    if WECHAT_APP.exists():
        report["codesign"] = run_command(["codesign", "-dv", str(WECHAT_APP)], timeout=5)
    if try_attach:
        report["lldb_attach"] = lldb_attach_status(pid)
    return report


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Diagnose native WeChat database readability without dumping chat content."
    )
    parser.add_argument(
        "--try-attach",
        action="store_true",
        help="attempt an LLDB attach/detach to check whether process memory access is allowed",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    print(json.dumps(build_report(args.try_attach), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
