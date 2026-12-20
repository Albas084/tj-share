"""網頁版的備份、還原、刪除、折扣（只用合成資料）。"""

from __future__ import annotations

import sqlite3

import pytest
from test_import_ibkr import BASIC, statement

from tj import db, web_store
from tj.importers import run


@pytest.fixture
def root(tmp_path, monkeypatch):
    """匯入過一份假 IBKR 對帳單的資料夾（含自動備份和費用報表）。"""
    root = tmp_path / "data"
    monkeypatch.setenv("TJ_DATA_DIR", str(root))
    monkeypatch.delenv("TJ_DB_PATH", raising=False)
    source = tmp_path / "in"
    source.mkdir()
    (source / "a.csv").write_text(statement(*BASIC), "utf-8")
    for _ in range(2):  # 第二次匯入才會有自動備份
        run.run_import(source, account="IBKR", commit=True, db_path=web_store.db_file(root))
    return root


def trades(root):
    conn = db.connect(web_store.db_file(root))
    try:
        return db.list_trades(conn)
    finally:
        conn.close()


def edited(root, tmp_path, *sql: str) -> bytes:
    """把備份改過再拿來還原。"""
    path = tmp_path / "edited.db"
    path.write_bytes(web_store.backup_bytes(root))
    conn = sqlite3.connect(path)
    for s in sql:
        conn.execute(s)
    conn.commit()
    conn.close()
    return path.read_bytes()


def test_backup_restores_into_empty_folder(root, tmp_path):
    before = trades(root)
    assert before
    other = tmp_path / "other"
    assert web_store.restore_bytes(other, web_store.backup_bytes(root)) == len(before)
    assert trades(other) == before
    assert [p.name for p in other.iterdir()] == ["journal.db"]  # 不留暫存檔


def test_restore_replaces_existing_data(root, tmp_path):
    data = web_store.backup_bytes(root)
    before = trades(root)
    conn = db.connect(web_store.db_file(root))
    conn.execute("UPDATE fills SET price = price + 1")
    conn.commit()
    conn.close()
    assert trades(root) != before
    web_store.restore_bytes(root, data)
    assert trades(root) == before


def test_restore_rejects_bad_files_and_keeps_data(root, tmp_path):
    good = web_store.backup_bytes(root)
    current = web_store.db_file(root).read_bytes()
    other = tmp_path / "someone.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE x (a)")
    conn.commit()
    conn.close()
    bad = {
        "空檔": b"",
        "純文字": b"hello",
        "截斷": good[: len(good) // 2],
        "內容毀損": good[:4096] + b"\xff" * 8192 + good[12288:],
        "別的程式的資料庫": other.read_bytes(),
        "多出觸發器": edited(
            root,
            tmp_path,
            "CREATE TRIGGER evil AFTER INSERT ON trades BEGIN DELETE FROM fills; END",
        ),
        "多出檢視表": edited(root, tmp_path, "CREATE VIEW evil AS SELECT 1"),
        "多出資料表": edited(root, tmp_path, "CREATE TABLE evil (a)"),
    }
    for name, data in bad.items():
        with pytest.raises(web_store.RestoreError):
            web_store.restore_bytes(root, data)
            pytest.fail(f"{name} 沒有被擋下")
        assert web_store.db_file(root).read_bytes() == current, name


def test_restore_rejects_newer_version(root, monkeypatch):
    data = web_store.backup_bytes(root)
    real = db.current_version
    # 還原時只有「讀備份檔版本」會看到較大的數字
    monkeypatch.setattr(web_store.db, "current_version", lambda conn: real(conn) + 100)
    monkeypatch.setattr(web_store.db, "init_db", lambda conn: 1)
    with pytest.raises(web_store.RestoreError, match="較新的版本"):
        web_store.restore_bytes(root, data)


def test_restore_rejects_too_big(root, monkeypatch):
    monkeypatch.setattr(web_store, "MAX_BACKUP_BYTES", 100)
    with pytest.raises(web_store.RestoreError, match="太大"):
        web_store.restore_bytes(root, web_store.backup_bytes(root))


def test_wipe_removes_everything(root):
    web_store.save_discount(root, 0.5)
    names = {p.name for p in root.iterdir()}
    assert {"journal.db", "backups", "reports", "fees.toml"} <= names
    web_store.wipe(root)
    assert list(root.iterdir()) == []
    web_store.wipe(root / "沒有這個資料夾")  # 不出錯


def test_discount_roundtrip(tmp_path):
    assert web_store.read_discount(tmp_path) is None
    for value in (0.65, 1.0):
        web_store.save_discount(tmp_path, value)
        assert web_store.read_discount(tmp_path) == value
    for value in (0, -1, 1.01):
        with pytest.raises(ValueError):
            web_store.save_discount(tmp_path, value)
