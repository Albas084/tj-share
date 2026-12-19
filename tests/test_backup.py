"""資料庫備份：線上備份 API、每天一份、保留最近 N 份、不碰其他檔案。"""

import runpy
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from tj import db
from tj.backup import backup_db, backup_name, list_backups
from tj.models import FillInput

ROOT = Path(__file__).resolve().parents[1]


def _make_db(path: Path) -> None:
    conn = db.connect(path)
    db.init_db(conn)
    db.add_trade_with_fills(
        conn,
        account="測試",
        symbol="2330",
        market="TW",
        fills=[
            FillInput("2026-11-27T01:30:00Z", "BUY", 1000, 600, fee=855),
            FillInput("2026-11-28T05:00:00Z", "SELL", 1000, 620, fee=884, tax=1860),
        ],
    )
    conn.close()


def test_backup_copies_data_and_passes_integrity(tmp_path: Path):
    src = tmp_path / "journal.db"
    _make_db(src)
    res = backup_db(src, tmp_path / "backups", day=date(2026, 11, 30))
    assert res.path.name == "journal-20261130.db"
    assert res.pruned == []
    conn = db.connect(res.path)
    assert db.list_trades(conn)[0]["net_pnl"] == 16_401
    conn.close()
    # 不留暫存檔
    assert [p.name for p in (tmp_path / "backups").iterdir()] == ["journal-20261130.db"]


def test_backup_same_day_replaces(tmp_path: Path):
    src = tmp_path / "journal.db"
    _make_db(src)
    bdir = tmp_path / "backups"
    backup_db(src, bdir, day=date(2026, 11, 30))
    # 來源多一筆 → 同一天再備份應換成新的
    conn = db.connect(src)
    db.add_trade_with_fills(
        conn,
        account="測試",
        symbol="2317",
        market="TW",
        fills=[FillInput("2026-11-27T01:30:00Z", "BUY", 1000, 100)],
    )
    conn.close()
    res = backup_db(src, bdir, day=date(2026, 11, 30))
    assert len(list_backups(bdir)) == 1
    conn = db.connect(res.path)
    assert len(db.list_trades(conn)) == 2
    conn.close()


def test_backup_keeps_latest_n_and_ignores_other_files(tmp_path: Path):
    src = tmp_path / "journal.db"
    _make_db(src)
    bdir = tmp_path / "backups"
    bdir.mkdir()
    other = bdir / "手動備份.db"
    other.write_bytes(b"x")
    note = bdir / "journal-notes.txt"
    note.write_text("keep me", encoding="utf-8")
    start = date(2026, 10, 1)
    for i in range(32):
        backup_db(src, bdir, day=start + timedelta(days=i), keep=30)
    names = [p.name for p in list_backups(bdir)]
    assert len(names) == 30
    assert names[0] == backup_name(start + timedelta(days=2))
    assert names[-1] == backup_name(start + timedelta(days=31))
    assert other.exists() and note.exists()


def test_backup_missing_source_does_not_create_db(tmp_path: Path):
    src = tmp_path / "nope.db"
    with pytest.raises(FileNotFoundError):
        backup_db(src, tmp_path / "backups", day=date(2026, 11, 30))
    assert not src.exists()


def test_backup_rejects_keep_zero(tmp_path: Path):
    src = tmp_path / "journal.db"
    _make_db(src)
    with pytest.raises(ValueError):
        backup_db(src, tmp_path / "b", keep=0)


def test_backup_is_readonly_on_source(tmp_path: Path):
    src = tmp_path / "journal.db"
    _make_db(src)
    before = src.read_bytes()
    backup_db(src, tmp_path / "b", day=date(2026, 11, 30))
    assert src.read_bytes() == before


def test_backup_script_uses_tj_data_dir(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("TJ_DB_PATH", raising=False)
    _make_db(tmp_path / "journal.db")
    monkeypatch.setattr(sys, "argv", ["backup_db.py", "--keep", "5"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(ROOT / "scripts" / "backup_db.py"), run_name="__main__")
    assert exc.value.code == 0
    assert "已備份" in capsys.readouterr().out
    files = list_backups(tmp_path / "backups")
    assert len(files) == 1
    with sqlite3.connect(files[0]) as c:
        assert c.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
