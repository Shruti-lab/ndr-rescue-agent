"""Consistent online backup of the SQLite DB (safe while the app is running, WAL-aware).

Usage: python deploy/backup_db.py <db_path> <backup_dir> [keep=7]
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path


def backup(db_path: Path, out_dir: Path, keep: int = 7) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"ndr_agent-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.db"
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    dest.chmod(0o600)
    for old in sorted(out_dir.glob("ndr_agent-*.db"))[:-keep]:
        old.unlink()
    return dest


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit("usage: backup_db.py <db_path> <backup_dir> [keep]")
    print(backup(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) > 3 else 7))
