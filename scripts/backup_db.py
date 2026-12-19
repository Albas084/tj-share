"""備份交易日誌資料庫：uv run python scripts/backup_db.py [--keep 30] [--dest 資料夾]

預設來源 = tj.config.db_path()（data/journal.db），目的地 = data/backups/。
每天一份（journal-YYYYMMDD.db，台北日期），只保留最近 --keep 份。
排程（例如 cron）要使用者自己設定；本腳本不會自己排程。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tj import config
from tj.backup import DEFAULT_KEEP, backup_db


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="備份交易日誌 SQLite 資料庫")
    ap.add_argument("--db", type=Path, default=None, help="來源資料庫（預設 data/journal.db）")
    ap.add_argument("--dest", type=Path, default=None, help="備份資料夾（預設 data/backups）")
    ap.add_argument("--keep", type=int, default=DEFAULT_KEEP, help="保留最近幾份（預設 30）")
    args = ap.parse_args(argv)
    src = args.db or config.db_path()
    dest = args.dest or config.data_dir() / "backups"
    try:
        res = backup_db(src, dest, keep=args.keep)
    except (FileNotFoundError, ValueError, RuntimeError) as e:
        print(f"備份失敗：{e}", file=sys.stderr)
        return 1
    print(f"已備份：{res.path}")
    for p in res.pruned:
        print(f"已移除舊備份：{p.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
