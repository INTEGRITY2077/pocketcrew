#!/usr/bin/env python3
"""Daily SQLite backup of the gateway DB, keep 14 days."""
import sqlite3
from datetime import datetime
from pathlib import Path

base = Path(__file__).parent
folder = base / "backups"
folder.mkdir(exist_ok=True)
dest = folder / f"gateway-{datetime.now():%Y%m%d}.db"
src = sqlite3.connect(base / "gateway.db")
out = sqlite3.connect(dest)
with out:
    src.backup(out)
out.close()
src.close()
for old in sorted(folder.glob("gateway-*.db"))[:-14]:
    old.unlink()
print(dest)
