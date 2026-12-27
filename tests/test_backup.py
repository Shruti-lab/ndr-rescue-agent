"""deploy/backup_db.py: consistent copy, restrictive mode, retention."""

from __future__ import annotations

import importlib.util
import sqlite3
import time
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("backup_db", Path(__file__).parent.parent / "deploy" / "backup_db.py")
backup_db = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backup_db)


def test_backup_copies_data_with_private_mode_and_prunes_old_files(tmp_path):
    db = tmp_path / "live.db"
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE t (x TEXT)")
    con.execute("INSERT INTO t VALUES ('kept')")
    con.commit()  # connection stays open: simulates the running app

    out = tmp_path / "bk"
    made = []
    for _ in range(3):
        made.append(backup_db.backup(db, out, keep=2))
        time.sleep(1.05)  # file names carry second resolution
    files = sorted(out.glob("ndr_agent-*.db"))
    assert files == sorted(made[-2:])
    assert oct(files[-1].stat().st_mode & 0o777) == "0o600"
    assert sqlite3.connect(files[-1]).execute("SELECT x FROM t").fetchall() == [("kept",)]
    con.close()
