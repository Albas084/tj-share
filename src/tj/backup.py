"""資料庫每日備份 M5「備份檔每天一份，保留最近 30 份」）。

做法 MVP #10）：用 SQLite 線上備份 API ``Connection.backup()``，
不在寫入中直接複製檔案。流程：

1. 備份到同資料夾的暫存檔 ``.journal-YYYYMMDD.db.tmp``；
2. 對暫存檔跑 ``PRAGMA integrity_check``，不是 ``ok`` 就刪暫存檔並丟錯（不覆蓋舊備份）；
3. 原子改名成 ``journal-YYYYMMDD.db``（同一天再跑一次會換成較新的那份）；
4. 只刪除「檔名完全符合 ``journal-YYYYMMDD.db``」且超過保留份數的舊備份，
   其他檔案一律不碰。

日期用台北日期。
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BACKUP_RE = re.compile(r"^journal-(\d{8})\.db$")
# 帶時間的備份（例：刪除交易前），放在獨立資料夾，同一天多次也不會互相覆蓋
STAMPED_RE = re.compile(r"^journal-(\d{8})-(\d{6})\.db$")
DEFAULT_KEEP = 30


@dataclass(frozen=True)
class BackupResult:
    path: Path
    pruned: list[Path]


def backup_name(day: date) -> str:
    return f"journal-{day:%Y%m%d}.db"


def today_taipei() -> date:
    return datetime.now(ZoneInfo("Asia/Taipei")).date()


def stamped_name(stamp: datetime) -> str:
    return f"journal-{stamp:%Y%m%d-%H%M%S}.db"


def list_backups(backup_dir: Path, *, stamped: bool = False) -> list[Path]:
    """回傳符合命名規則的備份檔（舊到新）。stamped=True 時列帶時間的備份。"""
    if not backup_dir.is_dir():
        return []
    pattern = STAMPED_RE if stamped else BACKUP_RE
    found = [p for p in backup_dir.iterdir() if p.is_file() and pattern.match(p.name)]
    return sorted(found, key=lambda p: p.name)


def backup_db(
    db_path: str | Path,
    backup_dir: str | Path,
    *,
    day: date | None = None,
    keep: int = DEFAULT_KEEP,
    stamp: datetime | None = None,
) -> BackupResult:
    """備份 db_path 到 backup_dir，回傳備份檔路徑與被清掉的舊備份。

    keep：保留最近幾份（含這次），必須 ≥ 1。來源資料庫不存在時丟 FileNotFoundError
    （不會因為備份而建立一個空資料庫）。
    stamp：有給時檔名帶時間 ``journal-YYYYMMDD-HHMMSS.db``，保留份數只算帶時間的備份
    （每日備份不受影響；建議放在獨立資料夾）。
    """
    src_path = Path(db_path)
    if keep < 1:
        raise ValueError("keep 必須 ≥ 1")
    if not src_path.is_file():
        raise FileNotFoundError(f"找不到資料庫：{src_path}")
    out_dir = Path(backup_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    day = day or today_taipei()
    final = out_dir / (stamped_name(stamp) if stamp is not None else backup_name(day))
    tmp = out_dir / f".{final.name}.tmp"
    tmp.unlink(missing_ok=True)

    # 唯讀開啟來源，避免意外寫入或建立檔案
    src = sqlite3.connect(f"file:{src_path.resolve()}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
            result = dst.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            dst.close()
    finally:
        src.close()
    if result != "ok":
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"備份檔完整性檢查失敗：{result}")
    tmp.replace(final)

    backups = list_backups(out_dir, stamped=stamp is not None)
    pruned = backups[:-keep] if len(backups) > keep else []
    for p in pruned:
        p.unlink()
    return BackupResult(final, pruned)
