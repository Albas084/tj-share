"""網頁版的資料檔：折扣設定、備份、還原、刪除（純檔案操作，不依賴瀏覽器）。"""

from __future__ import annotations

import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

from tj import config, db

SQLITE_HEADER = b"SQLite format 3\x00"
MAX_BACKUP_BYTES = 200_000_000
_DISCOUNT_RE = re.compile(r"^fee_discount\s*=\s*[0-9.]+", re.M)


class RestoreError(ValueError):
    """還原檔不能用（訊息可以直接給使用者看）。"""


def db_file(root: Path) -> Path:
    return root / "journal.db"


# ------------------------------------------------------------------ 折扣
def read_discount(root: Path) -> float | None:
    """使用者填過的手續費折扣；還沒填過是 None。"""
    path = root / "fees.toml"
    return config.load_profile(path).fee_discount if path.is_file() else None


def save_discount(root: Path, discount: float) -> None:
    """複製一份預設費率、只改折扣，存到 root/fees.toml。"""
    if not 0 < discount <= 1:
        raise ValueError("折扣要大於 0、最多 1（不打折）")
    text = (config.PROJECT_ROOT / "config" / "fees.toml").read_text("utf-8")
    text, n = _DISCOUNT_RE.subn(f"fee_discount = {discount:g}", text)
    if n != 1:
        raise RuntimeError("費率設定檔裡找不到 fee_discount")
    root.mkdir(parents=True, exist_ok=True)
    (root / "fees.toml").write_text(text, "utf-8")


# ------------------------------------------------------------------ 備份與還原
def backup_bytes(root: Path) -> bytes:
    """目前資料庫的完整複本（SQLite 線上備份；可以直接給電腦版當 journal.db 用）。"""
    src = sqlite3.connect(f"file:{db_file(root)}?mode=ro", uri=True)
    try:
        return src.serialize()
    finally:
        src.close()


def _schema(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    rows = conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite~_%' ESCAPE '~'"
    )
    return {(r[0], r[1]): " ".join((r[2] or "").split()) for r in rows}


def restore_bytes(root: Path, data: bytes) -> int:
    """檢查備份檔，沒問題才換掉現在的資料庫；回傳交易筆數。有問題丟 RestoreError，原資料不動。

    備份檔可能來自別人：除了完整性，也要求資料表、觸發器和檢視表和本程式自己建的完全相同，
    不接受多出來的東西。舊版備份先升級再比。
    """
    if len(data) > MAX_BACKUP_BYTES:
        raise RestoreError("檔案太大，不像是交易日誌的備份")
    if not data.startswith(SQLITE_HEADER):
        raise RestoreError("這不是交易日誌的備份檔")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "restore.db"
        path.write_bytes(data)
        fresh = db.connect(Path(tmp) / "fresh.db")
        try:
            latest = db.init_db(fresh)
            expected = _schema(fresh)
        finally:
            fresh.close()
        conn = None
        try:
            conn = db.connect(path)
            conn.execute("PRAGMA trusted_schema = OFF")
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RestoreError("備份檔已損壞，沒有還原")
            version = db.current_version(conn)
            if version < 1:
                raise RestoreError("這不是交易日誌的備份檔")
            if version > latest:
                raise RestoreError("這份備份來自較新的版本，請先重新載入網頁再試")
            # 升級前就要擋：多出來的觸發器會在升級時執行
            extra = {k for k in _schema(conn) if k[0] in ("trigger", "view")} - set(expected)
            if extra:
                raise RestoreError("備份檔的內容和這個程式不符，沒有還原")
            db.init_db(conn)
            if _schema(conn) != expected:
                raise RestoreError("備份檔的內容和這個程式不符，沒有還原")
            if conn.execute("PRAGMA foreign_key_check").fetchone():
                raise RestoreError("備份檔的資料不完整，沒有還原")
            count = len(db.list_trades(conn))
        except RestoreError:
            raise
        except (sqlite3.Error, ValueError, TypeError, KeyError) as e:
            raise RestoreError("備份檔讀不出來，沒有還原") from e
        finally:
            if conn is not None:
                conn.close()
        root.mkdir(parents=True, exist_ok=True)
        new = root / ".restore.tmp"
        new.write_bytes(path.read_bytes())
        new.replace(db_file(root))
    return count


def wipe(root: Path) -> None:
    """刪除 root 底下的全部東西：資料庫、備份、費用報表、折扣設定（資料夾本身留著）。"""
    if not root.is_dir():
        return
    for p in root.iterdir():
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
