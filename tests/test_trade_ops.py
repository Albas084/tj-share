"""交易來源、篩選、批次刪除、匯入「可能重複」標記。全部用合成資料。"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tj import db, trade_ops
from tj.importers.run import format_report, possible_duplicate_lines, run_import
from tj.models import FillInput

NY = "America/New_York"
TPE = "Asia/Taipei"
STAMP = datetime(2026, 12, 2, 5, 40, 0)


def ex(eid, sym, utc, local, side, qty, price, *, ccy="USD", code="O", name=None, market=None):
    """合成的匯入成交（和 ibkr.Execution／yuanta.Execution 同樣的欄位）。"""
    return SimpleNamespace(
        external_id=eid,
        symbol=sym,
        executed_at=utc,
        local_time=local,
        side=side,
        quantity=float(qty),
        price=float(price),
        currency=ccy,
        comm_fee=1.0,
        proceeds=None,
        basis=None,
        realized_pnl=None,
        code=code,
        tax=0.0,
        name=name,
        market=market,
        asset_type="STOCK",
    )


def manual(conn, account, symbol, utc, qty=100, *, market="US", sell_utc=None, side_tz=NY):
    ccy = db.MARKET_CURRENCY[market]
    fx = 1.0 if ccy == "TWD" else 31.0
    fills = [FillInput(utc, "BUY", qty, 10, currency=ccy, fx_to_twd=fx, exchange_tz=side_tz)]
    if sell_utc:
        fills.append(
            FillInput(sell_utc, "SELL", qty, 11, currency=ccy, fx_to_twd=fx, exchange_tz=side_tz)
        )
    return db.add_trade_with_fills(conn, account=account, symbol=symbol, market=market, fills=fills)


def import_ibkr(conn, executions, account="IBKR"):
    return db.import_broker_records(
        conn, account=account, source="ibkr", executions=executions, market="US", exchange_tz=NY
    )


@pytest.fixture
def dbfile(tmp_path):
    p = tmp_path / "data" / "journal.db"
    conn = db.connect(p)
    db.init_db(conn)
    yield conn, p
    conn.close()


def _by_id(conn):
    return {r["trade_id"]: r for r in db.list_trades(conn)}


def _orphans(conn) -> dict[str, int]:
    q = {
        "fills": "SELECT COUNT(*) FROM fills WHERE trade_id NOT IN (SELECT id FROM trades)",
        "trade_tags": "SELECT COUNT(*) FROM trade_tags WHERE trade_id NOT IN"
        " (SELECT id FROM trades)",
        "split_lots": "SELECT COUNT(*) FROM import_split_lots WHERE fill_id NOT IN"
        " (SELECT id FROM fills)",
        "import_without_fill": "SELECT COUNT(*) FROM import_executions e WHERE NOT EXISTS"
        " (SELECT 1 FROM fills f WHERE f.source = e.source AND (f.external_id = e.external_id"
        " OR f.external_id LIKE e.external_id || '#%'))",
    }
    return {k: conn.execute(v).fetchone()[0] for k, v in q.items()}


# ------------------------------------------------------------------ 來源與名稱
def test_stock_label():
    assert db.stock_label("2330", "台積電") == "2330 台積電"
    assert db.stock_label("AAA", None) == "AAA"
    assert db.stock_label("AAA", "  ") == "AAA"
    assert db.stock_label("AAA", "AAA") == "AAA"


def test_source_backfill_for_data_created_before_008(tmp_path):
    """舊資料（008 之前建立）升級後，來源依 fills.source 判斷：手動／IBKR／元大。"""
    old_dir = tmp_path / "mig7"
    old_dir.mkdir()
    for f in sorted(Path(db.__file__).resolve().parents[2].joinpath("migrations").glob("*.sql")):
        if int(f.name[:3]) <= 7:
            shutil.copy(f, old_dir / f.name)
    conn = db.connect(tmp_path / "j.db")
    assert db.init_db(conn, old_dir) == 7
    t_manual = manual(conn, "IBKR", "AAA", "2024-03-01T15:00:00Z")
    # 舊版匯入器寫進去的資料：成交的 source = 'ibkr'／'yuanta'（模擬 008 之前的匯入結果）
    t_ibkr = manual(conn, "IBKR", "BBB", "2024-03-01T15:00:00Z")
    t_yuanta = manual(conn, "元大", "2330", "2024-03-04T02:00:00Z", 1000, market="TW", side_tz=TPE)
    with conn:
        for tid, src in ((t_ibkr, "ibkr"), (t_yuanta, "yuanta")):
            conn.execute(
                "UPDATE fills SET source = ?, external_id = ? WHERE trade_id = ?",
                (src, f"h{tid}", tid),
            )
            conn.execute(
                "INSERT INTO import_executions (source, external_id, account_id, instrument_id,"
                " executed_at, side, quantity, price, currency) SELECT source, external_id,"
                " account_id, instrument_id, executed_at, side, quantity, price, currency"
                " FROM fills WHERE trade_id = ?",
                (tid,),
            )
        conn.execute("UPDATE instruments SET name = '台積電' WHERE symbol = '2330'")
    with conn:  # 沒有成交的交易（理論上不會有）當手動
        aid = db.get_or_create_account(conn, "IBKR")
        iid = db.get_or_create_instrument(conn, "CCC", "US", "USD")
        empty = conn.execute(
            "INSERT INTO trades (account_id, instrument_id, direction) VALUES (?, ?, 'LONG')",
            (aid, iid),
        ).lastrowid
    assert db.init_db(conn) == 16
    rows = {r["label"]: r for r in db.list_trades(conn)}
    assert rows["AAA"]["source"] == "manual" and rows["AAA"]["source_label"] == "手動"
    assert rows["BBB"]["source_label"] == "IBKR 匯入"
    assert rows["2330 台積電"]["source_label"] == "元大匯入"
    assert rows["CCC"]["source_label"] == "手動"
    assert not any(r["possible_duplicate"] for r in rows.values())
    assert {r["trade_id"] for r in rows.values()} >= {t_manual, empty}
    conn.close()


def test_import_fills_missing_instrument_name(dbfile):
    conn, _ = dbfile
    manual(conn, "元大", "2330", "2024-03-04T02:00:00Z", 1000, market="TW", side_tz=TPE)
    assert db.list_trades(conn)[0]["label"] == "2330"
    db.import_broker_records(
        conn,
        account="元大",
        source="yuanta",
        market="TW",
        exchange_tz=TPE,
        executions=[
            ex(
                "y1",
                "2330",
                "2024-05-02T02:00:00Z",
                "2024-05-02T10:00:00",
                "BUY",
                1000,
                600,
                ccy="TWD",
                market="TW",
                name="台積電",
            )
        ],
    )
    assert {r["label"] for r in db.list_trades(conn)} == {"2330 台積電"}
    assert db.instrument_names(conn) == {"2330": "台積電"}


# ------------------------------------------------------------------ 篩選
def test_filter_trades(dbfile):
    conn, _ = dbfile
    a = manual(conn, "IBKR", "AAA", "2024-03-01T15:00:00Z")
    b = manual(conn, "IBKR", "BBB", "2024-03-10T15:00:00Z")
    c = manual(conn, "元大", "2330", "2024-03-05T02:00:00Z", 1000, market="TW", side_tz=TPE)
    import_ibkr(conn, [ex("h1", "DDD", "2024-03-20T15:00:00Z", "2024-03-20 10:00:00", "BUY", 5, 9)])
    with conn:
        conn.execute("UPDATE instruments SET name = '台積電' WHERE symbol = '2330'")
    db.set_possible_duplicate(conn, [b], True)
    rows = db.list_trades(conn)
    d = next(r["trade_id"] for r in rows if r["symbol"] == "DDD")

    def ids(**kw):
        return {r["trade_id"] for r in trade_ops.filter_trades(rows, **kw)}

    assert ids() == {a, b, c, d}
    assert ids(sources=["manual"]) == {a, b, c}
    assert ids(sources=["ibkr"]) == {d}
    assert ids(sources=["yuanta"]) == set()
    assert ids(sources=[]) == set()
    assert ids(account="元大") == {c}
    assert ids(symbol="aaa") == {a}
    assert ids(symbol="台積") == {c}  # 名稱也能找
    assert ids(date_from=date(2024, 3, 5), date_to=date(2024, 3, 10)) == {b, c}  # 含頭尾
    assert ids(date_from=date(2024, 3, 11)) == {d}
    assert ids(date_to=date(2024, 3, 1)) == {a}
    assert ids(possible_duplicate=True) == {b}
    assert ids(possible_duplicate=False) == {a, c, d}
    assert ids(account="IBKR", sources=["manual"], date_from=date(2024, 3, 2)) == {b}


# ------------------------------------------------------------------ 批次刪除
def test_delete_backs_up_and_removes_related_rows(dbfile, tmp_path):
    conn, path = dbfile
    m = manual(conn, "IBKR", "AAA", "2024-03-01T15:00:00Z", sell_utc="2024-03-02T15:00:00Z")
    db.update_trade_review(conn, m, strategy_tags=["突破"])
    keep = manual(conn, "IBKR", "KEEP", "2024-03-01T15:00:00Z")
    import_ibkr(
        conn,
        [
            ex("h1", "BBB", "2024-03-01T15:00:00Z", "2024-03-01 10:00:00", "BUY", 10, 9),
            ex(
                "h2", "BBB", "2024-03-05T15:00:00Z", "2024-03-05 10:00:00", "SELL", 10, 12, code="C"
            ),
        ],
    )
    imp = next(r["trade_id"] for r in db.list_trades(conn) if r["symbol"] == "BBB")
    backup_dir = tmp_path / "data" / "backups" / trade_ops.PRE_DELETE_DIR

    preview = trade_ops.deletion_preview(conn, [m, imp])
    assert preview.trade_ids == sorted([m, imp])
    assert preview.fills == 4 and preview.import_records == 2 and not preview.shared_imports
    assert preview.by_source == {"manual": 1, "ibkr": 1}
    assert "將刪除 2 筆交易" in preview.summary_text()
    assert any("AAA" in line and "手動" in line for line in preview.lines)

    res = trade_ops.delete_trades(conn, [m, imp], db_path=path, backup_dir=backup_dir, stamp=STAMP)
    assert res.backup_path == backup_dir / "journal-20261202-054000.db"
    assert (res.trades_deleted, res.fills_deleted, res.import_records_deleted) == (2, 4, 2)
    assert set(_by_id(conn)) == {keep}
    assert _orphans(conn) == dict.fromkeys(_orphans(conn), 0)
    assert conn.execute("SELECT COUNT(*) FROM trade_tags").fetchone()[0] == 0
    # 備份是刪除前的狀態
    bk = sqlite3.connect(res.backup_path)
    assert bk.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 3
    assert bk.execute("SELECT COUNT(*) FROM import_executions").fetchone()[0] == 2
    bk.close()
    # 匯入紀錄一起刪了 → 重新匯入同一份對帳單會補回
    out = import_ibkr(
        conn,
        [
            ex("h1", "BBB", "2024-03-01T15:00:00Z", "2024-03-01 10:00:00", "BUY", 10, 9),
            ex(
                "h2", "BBB", "2024-03-05T15:00:00Z", "2024-03-05 10:00:00", "SELL", 10, 12, code="C"
            ),
        ],
    )
    assert len(out.new_executions) == 2


def test_delete_keeps_import_record_shared_with_other_trade(dbfile, tmp_path):
    """一筆賣出沖銷兩個批次 → 兩筆交易共用同一個匯入成交；只刪一筆時保留匯入紀錄。"""
    conn, path = dbfile
    import_ibkr(
        conn,
        [
            ex("b1", "AAA", "2024-03-01T15:00:00Z", "2024-03-01 10:00:00", "BUY", 10, 9),
            ex("b2", "AAA", "2024-03-02T15:00:00Z", "2024-03-02 10:00:00", "BUY", 10, 9),
            ex(
                "s1", "AAA", "2024-03-05T15:00:00Z", "2024-03-05 10:00:00", "SELL", 20, 12, code="C"
            ),
        ],
    )
    t1, t2 = sorted(_by_id(conn))
    preview = trade_ops.deletion_preview(conn, [t1])
    assert preview.import_records == 1  # b1 可刪；s1 還有一半在 t2
    assert len(preview.shared_imports) == 1 and f"#{t2}" in preview.shared_imports[0]
    trade_ops.delete_trades(conn, [t1], db_path=path, backup_dir=tmp_path / "bk", stamp=STAMP)
    left = {r[0] for r in conn.execute("SELECT external_id FROM import_executions")}
    assert left == {"b2", "s1"}
    assert set(_by_id(conn)) == {t2}
    assert _orphans(conn)["fills"] == 0 and _orphans(conn)["split_lots"] == 0
    # 兩筆都刪 → 匯入紀錄全部清掉
    trade_ops.delete_trades(
        conn, [t2], db_path=path, backup_dir=tmp_path / "bk", stamp=datetime(2026, 12, 2, 6)
    )
    assert conn.execute("SELECT COUNT(*) FROM import_executions").fetchone()[0] == 0
    assert len(list((tmp_path / "bk").glob("journal-*.db"))) == 2  # 同一天兩份備份都在


def test_delete_aborts_when_backup_fails(dbfile, tmp_path):
    conn, _ = dbfile
    t = manual(conn, "IBKR", "AAA", "2024-03-01T15:00:00Z")
    with pytest.raises(FileNotFoundError):
        trade_ops.delete_trades(
            conn, [t], db_path=tmp_path / "missing.db", backup_dir=tmp_path / "bk"
        )
    assert set(_by_id(conn)) == {t}
    with pytest.raises(ValueError):
        trade_ops.delete_trades(conn, [], db_path=tmp_path / "x.db", backup_dir=tmp_path / "bk")
    with pytest.raises(ValueError, match="找不到交易"):
        trade_ops.deletion_preview(conn, [t + 999])


# ------------------------------------------------------------------ 可能重複
def test_possible_duplicate_rules(dbfile):
    conn, _ = dbfile
    dup = manual(conn, "IBKR", "AAA", "2024-03-01T14:31:00Z")  # 紐約 09:31 同日
    other_qty = manual(conn, "IBKR", "AAA", "2024-03-01T15:00:00Z", 50)
    other_day = manual(conn, "IBKR", "AAA", "2024-03-04T15:00:00Z")
    other_acct = manual(conn, "IBKR-2", "AAA", "2024-03-01T15:00:00Z")
    other_sym = manual(conn, "IBKR", "BBB", "2024-03-01T15:00:00Z")
    after_stmt = manual(conn, "IBKR", "AAA", "2024-03-20T15:00:00Z")  # 對帳單還沒涵蓋
    # UTC 已跨日、紐約當地仍是 3/1 → 算同日
    late = manual(conn, "IBKR", "CCC", "2024-03-02T01:30:00Z")
    sell_dup = manual(
        conn, "IBKR", "DDD", "2024-02-01T15:00:00Z", 30, sell_utc="2024-03-01T16:00:00Z"
    )
    out = import_ibkr(
        conn,
        [
            ex("e1", "AAA", "2024-03-01T15:00:00Z", "2024-03-01 10:00:00", "BUY", 100, 10),
            ex("e2", "CCC", "2024-03-01T22:00:00Z", "2024-03-01 17:00:00", "BUY", 100, 10),
            ex(
                "e3", "DDD", "2024-03-01T16:00:00Z", "2024-03-01 11:00:00", "SELL", 30, 11, code="C"
            ),
            ex(
                "e4",
                "BBB",
                "2024-03-01T15:00:00Z",
                "2024-03-01 10:00:00",
                "SELL",
                100,
                10,
                code="C",
            ),  # 方向不同（手動 BBB 是買進）
        ],
    )
    flagged = {d.trade_id for d in out.possible_duplicates}
    assert flagged == {dup, late, sell_dup}
    rows = _by_id(conn)
    for t in (other_qty, other_day, other_acct, other_sym, after_stmt):
        assert rows[t]["possible_duplicate"] is False
    # 匯入產生的交易本身不會被標
    assert not any(r["possible_duplicate"] for r in rows.values() if r["source"] != "manual")
    text = "\n".join(possible_duplicate_lines(out))
    assert "可能重複的手動交易：3 筆" in text and f"交易 #{dup}" in text
    # 重新匯入同一份對帳單：已標過的不重複計算；之前匯入過的成交仍會比對新輸入的手動交易
    new_manual = manual(conn, "IBKR", "AAA", "2024-03-01T20:00:00Z")
    again = import_ibkr(
        conn,
        [
            ex("e1", "AAA", "2024-03-01T15:00:00Z", "2024-03-01 10:00:00", "BUY", 100, 10),
        ],
    )
    assert again.dup_executions == ["e1"]
    assert [d.trade_id for d in again.possible_duplicates] == [new_manual]
    # 清除標記
    assert db.set_possible_duplicate(conn, [dup], False) == 1
    assert _by_id(conn)[dup]["possible_duplicate"] is False


def test_possible_duplicate_yuanta_and_unsupported_currency(dbfile):
    conn, _ = dbfile
    t = manual(conn, "元大", "2330", "2024-03-04T05:00:00Z", 1000, market="TW", side_tz=TPE)
    hk = manual(conn, "元大", "0700", "2024-03-04T05:00:00Z", 1000, market="TW", side_tz=TPE)
    out = db.import_broker_records(
        conn,
        account="元大",
        source="yuanta",
        market="TW",
        exchange_tz=TPE,
        executions=[
            ex(
                "y1",
                "2330",
                "2024-03-04T02:00:00Z",
                "2024-03-04T10:00:00",
                "BUY",
                1000,
                600,
                ccy="TWD",
                market="TW",
                name="台積電",
            ),
            ex(
                "y2",
                "0700",
                "2024-03-04T02:00:00Z",
                "2024-03-04T10:00:00",
                "BUY",
                1000,
                300,
                ccy="HKD",
                market="TW",
            ),  # 不支援的成交不拿來比對
        ],
    )
    assert [(d.trade_id, d.label) for d in out.possible_duplicates] == [(t, "2330 台積電")]
    assert _by_id(conn)[hk]["possible_duplicate"] is False


def test_ibkr_report_lists_possible_duplicates(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path / "data"))
    dbp = tmp_path / "data" / "journal.db"
    conn = db.connect(dbp)
    db.init_db(conn)
    manual(conn, "IBKR", "AAA", "2024-03-01T15:00:00Z")
    conn.close()
    hdr = (
        "Trades,Header,DataDiscriminator,Asset Category,Currency,Account,Symbol,Date/Time,"
        "Quantity,T. Price,C. Price,Proceeds,Comm/Fee,Basis,Realized P/L,MTM P/L,Code"
    )
    row = (
        'Trades,Data,Order,Stocks,USD,U0000000,AAA,"2024-03-01, 10:05:00",'
        "100,10,10,-1000,-1,1000,0,0,O"
    )
    f = tmp_path / "s.csv"
    f.write_text("\n".join([hdr, row]) + "\n", encoding="utf-8")
    rep = run_import(f, account="IBKR", db_path=dbp, commit=False)
    text = format_report(rep)
    assert "可能重複的手動交易：1 筆" in text
    assert "2024-03-01 AAA 買 100 股" in text
    # 預演不寫入：資料庫裡的手動交易沒有被標
    conn = db.connect(dbp)
    assert not db.list_trades(conn)[0]["possible_duplicate"]
    conn.close()


def test_possible_duplicate_key_includes_market(dbfile):
    conn, _ = dbfile
    other = manual(conn, "元大", "6401", "2024-03-04T05:00:00Z", 1000, market="TWO", side_tz=TPE)
    out = db.import_broker_records(
        conn,
        account="元大",
        source="yuanta",
        market="TW",
        exchange_tz=TPE,
        executions=[
            ex(
                "y1",
                "6401",
                "2024-03-04T02:00:00Z",
                "2024-03-04T10:00:00",
                "BUY",
                1000,
                600,
                ccy="TWD",
                market="TW",
            )
        ],
    )
    assert out.possible_duplicates == []
    assert _by_id(conn)[other]["possible_duplicate"] is False
