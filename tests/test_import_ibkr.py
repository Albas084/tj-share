"""IBKR Activity Statement CSV 匯入：全部用手寫合成 CSV（數字隨意、帳號 U0000000）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tj import db
from tj.core.fee_check import FeeSample, compare_fees
from tj.core.lots import fifo_allocate, split_adjust, split_amount
from tj.core.us_fees import UsFeeProfile
from tj.importers import ibkr
from tj.importers.run import format_report, run_import

ACCT = "U0000000"
TRADES_HDR = (
    "Trades,Header,DataDiscriminator,Asset Category,Currency,Account,Symbol,Date/Time,"
    "Quantity,T. Price,C. Price,Proceeds,Comm/Fee,Basis,Realized P/L,MTM P/L,Code"
)


def trade(sym, when, qty, price, fee, code="O", disc="Order", cat="Stocks", ccy="USD"):
    proceeds = -float(qty) * float(price)
    return (
        f'Trades,Data,{disc},{cat},{ccy},{ACCT},{sym},"{when}",{qty},{price},{price},'
        f"{proceeds},{-fee},{-proceeds},0,0,{code}"
    )


HEAD = [
    "Statement,Header,Field Name,Field Value",
    "Statement,Data,BrokerName,Interactive Brokers LLC",
    "Account Information,Header,Field Name,Field Value",
    f"Account Information,Data,Account,{ACCT}",
    "Account Information,Data,Name,測試人",
]
CASH = [
    "Dividends,Header,Currency,Account,Date,Description,Amount",
    f"Dividends,Data,USD,{ACCT},2024-05-16,AAA(US0000000001) Cash Dividend USD 0.25 per Share"
    " (Ordinary Dividend),25",
    "Dividends,Data,Total,,,,25",
    "Withholding Tax,Header,Currency,Account,Date,Description,Amount,Code",
    f"Withholding Tax,Data,USD,{ACCT},2024-05-16,AAA(US0000000001) Cash Dividend USD 0.25 per"
    " Share - US Tax,-7.5,",
    "Withholding Tax,Data,Total,,,,-7.5,",
    "Corporate Actions,Header,Asset Category,Currency,Account,Report Date,Date/Time,"
    "Description,Quantity,Proceeds,Value,Realized P/L,Code",
    f'Corporate Actions,Data,Stocks,USD,{ACCT},2024-06-10,"2024-06-07, 20:25:00",'
    '"BBB(US0000000002) Split 4 for 1 (BBB, BBB CORP, US0000000002)",300,0,0,0,',
    "Corporate Actions,Data,Total,,,,,,,0,0,0,",
]


def statement(*trade_lines: str, extra: list[str] | None = None, bom: bool = False) -> str:
    lines = [
        *HEAD,
        TRADES_HDR,
        *trade_lines,
        "Trades,SubTotal,,Stocks,USD,AAA,,,0,,,0,0,0,0,0,",
        "Trades,Total,,Stocks,USD,,,,,,,0,0,0,0,0,",
        *CASH,
        *(extra or []),
        "Codes,Header,Code,Meaning,Code (Cont.),Meaning (Cont.)",
        "Codes,Data,O,Opening Trade,,",
    ]
    text = "\n".join(lines) + "\n"
    return ("﻿" + text) if bom else text


def write(tmp: Path, name: str, text: str) -> Path:
    p = tmp / name
    p.write_text(text, encoding="utf-8")
    return p


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path / "data"))
    dbp = tmp_path / "data" / "journal.db"
    conn = db.connect(dbp)
    db.init_db(conn)
    conn.close()
    imports = tmp_path / "imports"
    imports.mkdir()
    return dbp, imports


BASIC = (
    trade("AAA", "2024-03-01, 10:00:00", 100, 10, 1.0),
    trade("AAA", "2024-03-05, 11:00:00", -100, 12, 1.2, code="C"),
)


# ------------------------------------------------------------------ 純計算
def test_split_amount_keeps_total():
    part, rest = split_amount(1.0, 1, 3)
    assert part + rest == pytest.approx(1.0, abs=1e-12)
    assert split_amount(2.5, 10, 10) == (2.5, 0.0)


def test_fifo_allocate():
    assert fifo_allocate([30, 50], 60) == ([30, 30], 0.0)
    assert fifo_allocate([30], 50) == ([30], 20.0)
    assert fifo_allocate([], 10) == ([], 10.0)


# ------------------------------------------------------------------ 解析
def test_parse_basic_and_privacy():
    r = ibkr.parse_text(statement(*BASIC))
    assert [e.side for e in r.executions] == ["BUY", "SELL"]
    buy = r.executions[0]
    assert (buy.symbol, buy.quantity, buy.price, buy.comm_fee) == ("AAA", 100, 10, 1.0)
    assert buy.executed_at == "2024-03-01T15:00:00Z"  # 紐約 EST → UTC
    assert not r.problems and not r.unknown_sections
    # 帳號不出現在任何解析結果裡
    assert ACCT not in repr(r)
    assert r.skipped["Trades：SubTotal 列"] == 1 and r.skipped["Trades：Total 列"] == 1
    assert r.skipped["Dividends：Total 列"] == 1
    assert r.skipped["Withholding Tax：Total 列"] == 1
    assert r.skipped["Corporate Actions：Total 列"] == 1


def test_hash_is_reproducible_and_excludes_account():
    a = ibkr.parse_text(statement(*BASIC)).executions
    b = ibkr.parse_text(statement(*BASIC).replace(ACCT, "U9999999")).executions
    assert [e.external_id for e in a] == [e.external_id for e in b]
    # 數字格式不同（100 vs 100.0、1,000 樣式）雜湊相同
    c = ibkr.parse_text(
        statement(trade("AAA", "2024-03-01, 10:00:00", "100.0", "10.00", 1.0))
    ).executions
    assert c[0].external_id == a[0].external_id


def test_same_second_identical_rows_get_distinct_ids():
    r = ibkr.parse_text(
        statement(
            trade("AAA", "2024-03-01, 10:00:00", 50, 10, 0.5),
            trade("AAA", "2024-03-01, 10:00:00", 50, 10, 0.5),
        )
    )
    ids = [e.external_id for e in r.executions]
    assert len(ids) == 2 and len(set(ids)) == 2


def test_bom_unknown_section_and_bad_rows():
    text = statement(
        trade("AAA", "2024-03-01, 10:00:00", 100, 10, 1.0),
        trade("AAA", "not-a-date", 100, 10, 1.0),
        trade("AAA", "2024-03-01, 10:00:00", 0, 10, 1.0),
        trade("EURUSD", "2024-03-01, 10:00:00", 1000, 1.1, 2.0, cat="Forex"),
        extra=["Mystery Section,Header,A,B", "Mystery Section,Data,1,2"],
        bom=True,
    )
    r = ibkr.parse_text(text)
    assert len(r.executions) == 1
    assert r.unknown_sections == {"Mystery Section": 2}
    reasons = [p.reason for p in r.problems]
    assert any("時間格式" in x for x in reasons) and any("數量" in x for x in reasons)
    assert all(p.section == "Trades" for p in r.problems)
    assert r.skipped["Trades：非股票（Forex）"] == 1
    # 第一列有 BOM 也認得 Statement（不會被當成未知段落）
    assert "﻿Statement" not in r.unknown_sections


def test_trade_level_rows_preferred_over_order_and_closedlot_skipped():
    r = ibkr.parse_text(
        statement(
            trade("AAA", "2024-03-01, 10:00:00", 100, 10, 1.0, disc="Order"),
            trade("AAA", "2024-03-01, 10:00:00", 60, 10, 0.6, disc="Trade"),
            trade("AAA", "2024-03-01, 10:00:00", 40, 10, 0.4, disc="Trade"),
            trade("AAA", "2024-02-01, 10:00:00", 100, 9, 0, disc="ClosedLot"),
        )
    )
    assert [e.quantity for e in r.executions] == [60, 40]
    assert r.skipped["Trades：Order 列"] == 1 and r.skipped["Trades：ClosedLot 列"] == 1


def test_cash_events_and_split():
    r = ibkr.parse_text(statement(*BASIC))
    kinds = {(c.kind, c.symbol, c.amount) for c in r.cash_events}
    assert ("DIVIDEND", "AAA", 25.0) in kinds and ("WITHHOLDING", "AAA", -7.5) in kinds
    ca = [c for c in r.cash_events if c.kind == "CORP_ACTION"]
    assert len(ca) == 1 and ca[0].symbol == "BBB" and ca[0].split_ratio == (4.0, 1.0)
    assert ca[0].quantity == 300 and ca[0].event_date == "2024-06-07"


def test_mask():
    assert ibkr.mask("U1234567_2024_2024.csv") == "[已遮罩]_2024_2024.csv"


# ------------------------------------------------------------------ 寫入與配對
def _trades(dbp: Path):
    conn = db.connect(dbp)
    try:
        return db.list_trades(conn)
    finally:
        conn.close()


def test_dry_run_does_not_touch_db(env):
    dbp, imports = env
    f = write(imports, f"{ACCT}_2024.csv", statement(*BASIC))
    before = dbp.read_bytes()
    rep = run_import(f, account="IBKR", db_path=dbp)
    assert not rep.committed
    assert rep.files[0].new == 2 and rep.outcome.trades_closed == 1
    assert dbp.read_bytes() == before
    conn = db.connect(dbp)
    assert db.current_version(conn) == 16
    assert conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
    conn.close()


def test_commit_round_trip_and_reimport(env):
    dbp, imports = env
    f = write(imports, f"{ACCT}_2024.csv", statement(*BASIC))
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert rep.committed and rep.backup_path is not None and rep.backup_path.is_file()
    rows = _trades(dbp)
    assert len(rows) == 1
    t = rows[0]
    assert (t["status"], t["direction"], t["account"], t["market"]) == (
        "CLOSED",
        "LONG",
        "IBKR",
        "US",
    )
    assert t["gross_pnl"] == pytest.approx(200)
    assert t["net_pnl"] == pytest.approx(197.8)
    assert t["net_pnl_twd"] is None  # 沒有匯率
    assert t["fee_manual"] is True

    rep2 = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert rep2.files[0].new == 0 and rep2.files[0].duplicate == 2
    assert rep2.files[0].cash_new == 0 and rep2.files[0].cash_duplicate == 3
    assert len(_trades(dbp)) == 1

    # 資料庫裡沒有帳號
    conn = sqlite3.connect(dbp)
    dump = "\n".join(conn.iterdump())
    conn.close()
    assert ACCT not in dump and "測試人" not in dump
    out = format_report(rep)
    assert ACCT not in out and "[已遮罩]" in out


def test_partial_close_splits_lot_and_fees(env):
    dbp, imports = env
    f = write(
        imports,
        "s.csv",
        statement(
            trade("AAA", "2024-03-01, 10:00:00", 100, 10, 1.0),
            trade("AAA", "2024-03-02, 10:00:00", 50, 11, 0.5),
            trade("AAA", "2024-03-05, 10:00:00", -120, 12, 1.2, code="C"),
        ),
    )
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    o = rep.outcome
    assert (o.trades_opened, o.trades_closed, o.lots_split) == (2, 2, 1)
    rows = sorted(_trades(dbp), key=lambda r: (r["opened_at"], r["status"]))
    assert [(r["status"], r["quantity"]) for r in rows] == [
        ("CLOSED", 100),
        ("CLOSED", 20),
        ("OPEN", 30),
    ]
    # 費用總和不變
    conn = db.connect(dbp)
    total_fee = conn.execute("SELECT SUM(fee) FROM fills").fetchone()[0]
    eids = [r[0] for r in conn.execute("SELECT external_id FROM fills ORDER BY id")]
    conn.close()
    assert total_fee == pytest.approx(1.0 + 0.5 + 1.2)
    assert len(eids) == len(set(eids))
    assert any("#2" in e for e in eids)

    # 之後的對帳單把剩下的 30 股賣掉 → 接著 FIFO 平倉
    g = write(
        imports, "t.csv", statement(trade("AAA", "2024-04-01, 10:00:00", -30, 13, 0.3, code="C"))
    )
    run_import(g, account="IBKR", db_path=dbp, commit=True)
    assert all(r["status"] == "CLOSED" for r in _trades(dbp))


def test_same_second_multiple_fills_all_imported(env):
    dbp, imports = env
    f = write(
        imports,
        "s.csv",
        statement(
            trade("AAA", "2024-03-01, 10:00:00", 50, 10, 0.5),
            trade("AAA", "2024-03-01, 10:00:00", 50, 10, 0.5),
            trade("AAA", "2024-03-01, 15:59:59", -100, 10.5, 1.0, code="C"),
        ),
    )
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert rep.files[0].new == 3
    rows = _trades(dbp)
    assert len(rows) == 2 and all(r["status"] == "CLOSED" for r in rows)


def test_overlapping_files_in_folder_counted_once(env):
    dbp, imports = env
    write(imports, "a_2024.csv", statement(*BASIC))
    write(imports, "b_2024ytd.csv", statement(*BASIC, bom=True))
    rep = run_import(imports, account="IBKR", db_path=dbp, commit=True)
    assert (rep.files[0].new, rep.files[1].new, rep.files[1].duplicate) == (2, 0, 2)
    assert len(_trades(dbp)) == 1


def test_closing_without_open_is_reported_not_shorted(env):
    dbp, imports = env
    f = write(
        imports, "s.csv", statement(trade("ZZZ", "2024-03-05, 10:00:00", -10, 5, 0.1, code="C"))
    )
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert rep.files[0].unmatched_retry == 1
    assert rep.outcome.unmatched[0].recorded is False
    assert _trades(dbp) == []
    assert "平倉找不到開倉" in format_report(rep)


def test_short_open_and_cover(env):
    dbp, imports = env
    f = write(
        imports,
        "s.csv",
        statement(
            trade("SSS", "2024-03-01, 10:00:00", -10, 20, 0.1, code="O"),
            trade("SSS", "2024-03-02, 10:00:00", 10, 18, 0.1, code="C"),
        ),
    )
    run_import(f, account="IBKR", db_path=dbp, commit=True)
    (t,) = _trades(dbp)
    assert t["direction"] == "SHORT" and t["status"] == "CLOSED"
    assert t["gross_pnl"] == pytest.approx(20)


def test_non_usd_stock_unsupported_and_manual_trades_untouched(env):
    dbp, imports = env
    conn = db.connect(dbp)
    from tj.models import FillInput

    db.add_trade_with_fills(
        conn,
        account="IBKR",
        symbol="AAA",
        market="US",
        fills=[FillInput("2024-01-02T15:00:00Z", "BUY", 100, 9, currency="USD", fx_to_twd=31)],
    )
    conn.close()
    f = write(
        imports,
        "s.csv",
        statement(*BASIC, trade("0700", "2024-03-01, 10:00:00", 100, 300, 10, ccy="HKD")),
    )
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert rep.files[0].unsupported == 1
    rows = _trades(dbp)
    manual = [r for r in rows if r["fills"][0]["fx_to_twd"] == 31]
    assert len(manual) == 1 and manual[0]["status"] == "OPEN"  # 手動交易沒被沖銷


def test_account_name_that_looks_like_number_rejected(env):
    dbp, imports = env
    f = write(imports, "s.csv", statement(*BASIC))
    with pytest.raises(ValueError):
        run_import(f, account="U1234567", db_path=dbp)


def test_fee_check_stats_and_report_file(env):
    dbp, imports = env
    f = write(imports, "s.csv", statement(*BASIC))
    out = imports.parent / "fee.md"
    rep = run_import(f, account="IBKR", db_path=dbp, fee_report=out)
    assert rep.fee_report_path == out and out.is_file()
    assert rep.fee_stats["ALL"].count == 2
    text = out.read_text(encoding="utf-8")
    assert "差異" in text and ACCT not in text


def test_compare_fees_known_values():
    prof = UsFeeProfile()
    # 100 股 × 10 美元買進：佣金 max(0.35, 0.35)=0.35、清算 0.02 → 0.37
    st = compare_fees([FeeSample("BUY", 100, 10, 1.0)], prof)
    assert st["BUY"].estimate_total == pytest.approx(0.37)
    assert st["ALL"].diffs == [pytest.approx(0.63)]
    assert st["SELL"].count == 0


# ------------------------------------------------------------------ 換代號
RENAME = [
    f'Corporate Actions,Data,Stocks,USD,{ACCT},2025-10-28,"2025-10-27, 20:25:00",'
    '"OLDX(US0000000003) CUSIP/ISIN Change to (CA0000000004) (OLDX.OLD, OLD CORP-CL A,'
    ' US0000000003)",-600,0,0,0,',
    f'Corporate Actions,Data,Stocks,USD,{ACCT},2025-10-28,"2025-10-27, 20:25:00",'
    '"OLDX(US0000000003) CUSIP/ISIN Change to (CA0000000004) (NEWX, NEW ENERGY INC,'
    ' CA0000000004)",600,0,0,0,',
]
BUY_OLD = trade("OLDX", "2025-10-01, 10:00:00", 600, 10, 1.0)
SELL_NEW = trade("NEWX", "2026-01-05, 10:51:23", -600, 15, 1.5, code="C")


def test_symbol_change_parse():
    assert ibkr.symbol_change("OLDQ(X) CUSIP/ISIN Change to (Y) (NEWQ, NEWCO INC, Y)") == (
        "OLDQ",
        "NEWQ",
    )
    assert ibkr.symbol_change("OLDQ(X) CUSIP/ISIN Change to (Y) (OLDQ.OLD, OLDCO INC, X)") is None
    assert ibkr.symbol_change("BBB(X) Split 4 for 1 (BBB, BBB CORP, X)") is None
    assert ibkr.symbol_change("") is None
    evs = ibkr.parse_text(statement(BUY_OLD, extra=RENAME)).cash_events
    assert [c.symbol_change for c in evs if c.symbol_change] == [("OLDX", "NEWX")]


def _closed_symbols(dbp: Path):
    return sorted((t["symbol"], t["status"]) for t in _trades(dbp))


def test_symbol_change_same_batch(env):
    dbp, imports = env
    f = write(imports, "s.csv", statement(BUY_OLD, SELL_NEW, extra=RENAME))
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert rep.outcome.unmatched == []
    assert rep.outcome.symbol_changes == [("2025-10-27", "OLDX", "NEWX", 1)]
    assert _closed_symbols(dbp) == [("NEWX", "CLOSED")]
    t = _trades(dbp)[0]
    assert t["gross_pnl"] == pytest.approx(3000)
    assert "換代號：2025-10-27 OLDX OLD CORP-CL A → NEWX NEW ENERGY INC" in format_report(rep)
    # 重新匯入：沒有新東西、不會再移轉
    rep2 = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert rep2.outcome.symbol_changes == [] and rep2.files[0].new == 0
    assert _closed_symbols(dbp) == [("NEWX", "CLOSED")]


def test_symbol_change_across_imports(env):
    dbp, imports = env
    f1 = write(imports, "a.csv", statement(BUY_OLD, extra=RENAME))
    rep1 = run_import(f1, account="IBKR", db_path=dbp, commit=True)
    assert rep1.outcome.symbol_changes == [("2025-10-27", "OLDX", "NEWX", 1)]
    assert _closed_symbols(dbp) == [("NEWX", "OPEN")]
    f2 = write(imports, "b.csv", statement(SELL_NEW))
    rep2 = run_import(f2, account="IBKR", db_path=dbp, commit=True)
    assert rep2.outcome.unmatched == []
    assert _closed_symbols(dbp) == [("NEWX", "CLOSED")]


def test_symbol_change_old_record_then_rename_in_later_file(env):
    # 先只匯入買進（沒有公司行動），之後的檔案才帶換代號＋賣出
    dbp, imports = env
    f1 = write(imports, "a.csv", statement(BUY_OLD))
    run_import(f1, account="IBKR", db_path=dbp, commit=True)
    f2 = write(imports, "b.csv", statement(SELL_NEW, extra=RENAME))
    rep2 = run_import(f2, account="IBKR", db_path=dbp, commit=True)
    assert rep2.outcome.unmatched == []
    assert _closed_symbols(dbp) == [("NEWX", "CLOSED")]


def test_symbol_change_ignores_manual_and_closed(env):
    dbp, imports = env
    # 舊代號已平倉：不移轉
    f = write(
        imports,
        "s.csv",
        statement(
            BUY_OLD, trade("OLDX", "2025-10-10, 10:00:00", -600, 11, 1.0, code="C"), extra=RENAME
        ),
    )
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert rep.outcome.symbol_changes == []
    assert _closed_symbols(dbp) == [("OLDX", "CLOSED")]


# ------------------------------------------------------------------ 分割／反向分割
def corp(when: str, desc: str, qty, proceeds=0, report: str = "2024-01-01") -> str:
    return (
        f'Corporate Actions,Data,Stocks,USD,{ACCT},{report},"{when}","{desc}",{qty},{proceeds},0,0,'
    )


TQX_WHEN = "2024-08-01, 20:25:00"


def tmf_split(old_qty, new_qty) -> list[str]:
    """反向分割 1 for 10 的兩列：舊股（.OLD，負股數）＋新股（正股數）。"""
    return [
        corp(
            TQX_WHEN,
            "TQX(US0000000005) Split 1 for 10 (TQX.OLD, TESTFUND 20Y BULL 3X, US0000000005)",
            -old_qty,
        ),
        corp(
            TQX_WHEN,
            "TQX(US0000000005) Split 1 for 10 (TQX, TESTFUND 20Y BULL 3X, US0000000007)",
            new_qty,
        ),
    ]


def _lots(dbp: Path, symbol: str, status: str = "OPEN"):
    """某代號 IBKR 來源、某狀態交易的開倉成交（股數, 每股成本）。"""
    conn = db.connect(dbp)
    try:
        return [
            (r[0], r[1])
            for r in conn.execute(
                "SELECT f.quantity, f.price FROM trades t"
                " JOIN fills f ON f.id = (SELECT MIN(id) FROM fills WHERE trade_id = t.id)"
                " JOIN instruments i ON i.id = t.instrument_id"
                " WHERE i.symbol = ? AND t.status = ? AND f.source = 'ibkr' ORDER BY t.id",
                (symbol, status),
            )
        ]
    finally:
        conn.close()


def test_split_adjust_keeps_total_cost():
    assert split_adjust(1000, 5, 1, 10) == (100, 50)
    assert split_adjust(100, 10, 4, 1) == (400, 2.5)
    assert split_adjust(103, 10, 1, 5) == (20.6, 50)
    q, p = split_adjust(100, 3.33, 3, 2)
    assert q == 150 and q * p == pytest.approx(333)
    with pytest.raises(ValueError):
        split_adjust(1, 1, 0, 1)


def test_split_info_parse():
    old = "TQX(US1) Split 1 for 10 (TQX.OLD, TESTFUND X, US1)"
    new = "TQX(US1) Split 1 for 10 (TQX, TESTFUND X, US2)"
    assert ibkr.split_info(old) == ("TQX", 1.0, 10.0, True)
    assert ibkr.split_info(new) == ("TQX", 1.0, 10.0, False)
    assert ibkr.split_info("OLDX(X) CUSIP/ISIN Change to (Y) (NEWX, N, Y)") is None
    assert ibkr.description_name(new) == "TESTFUND X"
    assert ibkr.is_cash_in_lieu("SQQQ(X) Cash in Lieu of Fractional Shares (SQQQ, P, X)")
    ev = [c for c in ibkr.parse_text(statement()).cash_events if c.kind == "CORP_ACTION"][0]
    assert ev.event_time == "2024-06-07 20:25:00"


def test_forward_split_then_close(env):
    # CASH 裡已有 BBB 4 for 1（2024-06-07 20:25，股數變動 +300）
    dbp, imports = env
    f = write(
        imports,
        "s.csv",
        statement(
            trade("BBB", "2024-05-01, 10:00:00", 100, 40, 1.0),
            trade("BBB", "2024-07-01, 10:00:00", -400, 12, 1.0, code="C"),
        ),
    )
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert rep.outcome.unmatched == []
    [sr] = rep.outcome.splits
    assert (sr.lots[0].qty_before, sr.lots[0].qty_after) == (100, 400)
    assert (sr.lots[0].price_before, sr.lots[0].price_after) == (40, 10)
    assert sr.notes == []
    [t] = _trades(dbp)
    assert t["status"] == "CLOSED" and t["gross_pnl"] == pytest.approx(800)
    out = format_report(rep)
    assert "分割：2024-06-07 20:25:00 BBB BBB CORP 4 for 1，調整 1 筆未平倉批次" in out
    assert "100 → 400 股，每股成本 40 → 10" in out
    assert "【分割 4 for 1】" in out and "BBB BBB CORP" in out


def test_reverse_split_two_rows_same_day_trade_before_event(env):
    dbp, imports = env
    f = write(
        imports,
        "s.csv",
        statement(
            trade("TQX", "2024-07-15, 10:00:00", 1000, 5, 1.0),
            trade("TQX", "2024-08-01, 10:00:00", 500, 5, 1.0),  # 分割公告當天、時點之前
            trade("TQX", "2024-08-05, 10:00:00", -150, 60, 1.0, code="C"),
            extra=tmf_split(1500, 150),
        ),
    )
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert rep.outcome.unmatched == []
    [sr] = rep.outcome.splits
    assert [(x.qty_before, x.qty_after) for x in sr.lots] == [(1000, 100), (500, 50)]
    assert _lots(dbp, "TQX") == []
    assert sum(t["gross_pnl"] for t in _trades(dbp)) == pytest.approx(1500)
    assert "TQX TESTFUND 20Y BULL 3X 1 for 10" in format_report(rep)
    # 重複匯入：不再調整
    rep2 = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert rep2.outcome.splits == [] and rep2.files[0].new == 0
    assert _lots(dbp, "TQX", "CLOSED") == [(100, 50), (50, 50)]


SQQQ_WHEN = "2024-09-10, 20:25:00"
SQQQ_OLD = "SQQQ(US0000000006) Split 1 for 5 (SQQQ.OLD, PROSHARES ULTRAPRO SHORT QQQ, US0000000006)"
SQQQ_NEW = "SQQQ(US0000000006) Split 1 for 5 (SQQQ, PROSHARES ULTRAPRO SHORT QQQ, US0000000008)"
SQQQ_CIL = (
    "SQQQ(US0000000008) Cash in Lieu of Fractional Shares"
    " (SQQQ, PROSHARES ULTRAPRO SHORT QQQ, US0000000008)"
)
BUY_SQQQ = trade("SQQQ", "2024-09-02, 10:00:00", 103, 10, 1.0)


def test_reverse_split_fraction_cash_in_lieu(env):
    dbp, imports = env
    extra = [
        corp(SQQQ_WHEN, SQQQ_OLD, -103),
        corp(SQQQ_WHEN, SQQQ_NEW, 20),
        corp(SQQQ_WHEN, SQQQ_CIL, 0, proceeds=30),
    ]
    f = write(imports, "s.csv", statement(BUY_SQQQ, extra=extra))
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    [sr] = rep.outcome.splits
    assert sr.lots[0].qty_after == pytest.approx(20.6)
    assert sr.cash_in_lieu_qty == pytest.approx(0.6)
    assert _lots(dbp, "SQQQ") == [(20, 50)]
    assert _lots(dbp, "SQQQ", "CLOSED") == [(pytest.approx(0.6), 50)]
    closed = [t for t in _trades(dbp) if t["status"] == "CLOSED"]
    assert closed[0]["gross_pnl"] == pytest.approx(0)  # 0.6 股 × 50 成本 = 30 cash in lieu
    out = format_report(rep)
    assert "零股 0.6 股以 cash in lieu 30 結清" in out
    assert "SQQQ PROSHARES ULTRAPRO SHORT QQQ" in out
    # 重複匯入：不會再調整、也不會再賣一次零股
    rep2 = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert rep2.outcome.splits == [] and rep2.outcome.trades_closed == 0
    assert len(_trades(dbp)) == 2 and _lots(dbp, "SQQQ") == [(20, 50)]


def test_reverse_split_fraction_kept_when_statement_lacks_it(env):
    dbp, imports = env
    f = write(imports, "s.csv", statement(BUY_SQQQ, extra=[corp(SQQQ_WHEN, SQQQ_NEW, "")]))
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    [sr] = rep.outcome.splits
    assert _lots(dbp, "SQQQ") == [(pytest.approx(20.6), 50)]
    assert any("保留小數" in n for n in sr.notes)
    assert "⚠ 分割後合計 20.6 股不是整數" in format_report(rep)


def test_reverse_split_fraction_matches_statement_rounding(env):
    # 碎股：70＋0.9457 股 1 for 5 → 14.18914，對帳單只到小數四位 14.1891：以對帳單為準、不 ⚠
    dbp, imports = env
    extra = [corp(SQQQ_WHEN, SQQQ_OLD, -70.9457), corp(SQQQ_WHEN, SQQQ_NEW, 14.1891)]
    f = write(
        imports,
        "s.csv",
        statement(
            trade("SQQQ", "2024-08-02, 10:00:00", 70, 9.98, 1.0),
            trade("SQQQ", "2024-09-03, 10:00:00", 0.9457, 7.74, 0.1),
            trade("SQQQ", "2024-10-01, 10:00:00", 0.2628, 30.85, 0.1),
            trade("SQQQ", "2024-10-02, 10:00:00", 0.1251, 38.99, 0.1),
            trade("SQQQ", "2024-10-07, 10:00:00", -14.577, 49.87, 1.0, code="C"),
            extra=extra,
        ),
    )
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    [sr] = rep.outcome.splits
    assert sr.notes == []
    assert [x.qty_after for x in sr.lots] == [pytest.approx(14), pytest.approx(0.1891)]
    assert sr.lots[1].qty_after * sr.lots[1].price_after == pytest.approx(0.9457 * 7.74)
    assert _lots(dbp, "SQQQ") == []  # 不留 0.00004 股的極小零股
    assert "⚠" not in format_report(rep).split("股利")[0]


def test_split_statement_mismatch_explains_pre_split_qty(env):
    # 未平倉批次 170 股，但對帳單分割前是 400 股（例：上線前已匯入、跨分割配錯）→ ⚠ 附差額
    dbp, imports = env
    f = write(
        imports,
        "s.csv",
        statement(trade("TQX", "2024-07-15, 10:00:00", 170, 5, 1.0), extra=tmf_split(400, 40)),
    )
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    [sr] = rep.outcome.splits
    assert sr.lots[0].qty_after == pytest.approx(17)
    [note] = sr.notes
    assert "分割後合計 17 股，對帳單分割後 -190 股對不上" in note
    assert "對帳單分割前 400 股、未平倉批次合計 170 股，差 230 股" in note
    assert "⚠ 分割後合計 17 股" in format_report(rep)


def test_partial_close_before_and_after_split(env):
    dbp, imports = env
    f1 = write(
        imports,
        "a.csv",
        statement(
            trade("TQX", "2024-07-15, 10:00:00", 1000, 5, 1.0),
            trade("TQX", "2024-07-20, 10:00:00", -400, 5.5, 1.0, code="C"),  # 分割前部分平倉
            trade("TQX", "2024-08-05, 10:00:00", -30, 60, 1.0, code="C"),  # 分割後部分平倉
            extra=tmf_split(600, 60),
        ),
    )
    rep = run_import(f1, account="IBKR", db_path=dbp, commit=True)
    assert rep.outcome.unmatched == []
    [sr] = rep.outcome.splits
    assert [(x.qty_before, x.qty_after) for x in sr.lots] == [(600, 60)]
    assert _lots(dbp, "TQX") == [(30, 50)]
    # 重複匯入：拆出來的 30 股批次已繼承分割紀錄，不會再 × 0.1
    rep2 = run_import(f1, account="IBKR", db_path=dbp, commit=True)
    assert rep2.outcome.splits == []
    assert _lots(dbp, "TQX") == [(30, 50)]
    # 之後的檔案賣掉剩下 30 股
    f2 = write(imports, "b.csv", statement(trade("TQX", "2024-08-10, 10:00:00", -30, 61, 1.0, "C")))
    rep3 = run_import(f2, account="IBKR", db_path=dbp, commit=True)
    assert rep3.outcome.unmatched == [] and rep3.outcome.splits == []
    assert _lots(dbp, "TQX") == []


def test_split_arrives_in_later_file(env):
    dbp, imports = env
    f1 = write(imports, "a.csv", statement(trade("TQX", "2024-07-15, 10:00:00", 1000, 5, 1.0)))
    run_import(f1, account="IBKR", db_path=dbp, commit=True)
    f2 = write(
        imports,
        "b.csv",
        statement(
            trade("TQX", "2024-08-05, 10:00:00", -100, 60, 1.0, code="C"),
            extra=tmf_split(1000, 100),
        ),
    )
    rep = run_import(f2, account="IBKR", db_path=dbp, commit=True)
    assert rep.outcome.unmatched == []
    assert _lots(dbp, "TQX") == [] and _lots(dbp, "TQX", "CLOSED") == [(100, 50)]


def test_split_leaves_manual_trades_untouched(env):
    dbp, imports = env
    conn = db.connect(dbp)
    from tj.models import FillInput

    db.add_trade_with_fills(
        conn,
        account="IBKR",
        symbol="BBB",
        market="US",
        fills=[FillInput("2024-01-02T15:00:00Z", "BUY", 100, 9, currency="USD", fx_to_twd=31)],
    )
    conn.close()
    f = write(imports, "s.csv", statement(trade("BBB", "2024-05-01, 10:00:00", 100, 40, 1.0)))
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert [len(sr.lots) for sr in rep.outcome.splits] == [1]
    manual = [r for r in _trades(dbp) if r["fills"][0]["fx_to_twd"] == 31]
    assert manual[0]["fills"][0]["quantity"] == 100 and manual[0]["fills"][0]["price"] == 9
    assert _lots(dbp, "BBB") == [(400, 10)]


# ------------------------------------------------------------------ 期末持股快照（持股核對）
POSITIONS = [
    'Statement,Data,Period,"January 1, 2024 - December 31, 2024"',
    "Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Mult,"
    "Cost Price,Cost Basis,Close Price,Value,Unrealized P/L,Code",
    "Open Positions,Data,Summary,Stocks,USD,AAA,50,1,10,500,12,600,100,",
    "Open Positions,Data,Summary,Stocks,USD,DRIP,10.0418,1,32,321,28.77,288.9,-32,",
    "Open Positions,Total,,Stocks,USD,,,,,821,,888.9,68,",
    "Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Mult,"
    "Cost Price,Cost Basis,Close Price,Value,Unrealized P/L,Code",
    "Open Positions,Data,Summary,Equity and Index Options,USD,AAA 16JAN26 145 P,1,100,2,200,1,100,"
    "-100,",
]


def test_period_end_parse():
    assert ibkr.period_end("January 1, 2024 - December 31, 2024").isoformat() == "2024-12-31"
    assert ibkr.period_end("November 27, 2026").isoformat() == "2026-11-27"
    assert ibkr.period_end("亂寫") is None


def test_parse_open_positions_stocks_only():
    r = ibkr.parse_text(statement(*BASIC, extra=POSITIONS))
    assert not r.problems and not r.unknown_sections
    assert r.period_end.isoformat() == "2024-12-31"
    assert [(p.symbol, p.quantity) for p in r.positions] == [("AAA", 50), ("DRIP", 10.0418)]
    # 選擇權另存期末價（寫 daily_prices 用），不進股票持股核對
    assert [(p.symbol, p.multiplier) for p in r.option_positions] == [("AAA 16JAN26 145 P", 100)]


def test_import_writes_ibkr_snapshot_and_holdings_check(env):
    from tj.holdings_check import check_month, snapshot_accounts

    dbp, imports = env
    buy = trade("AAA", "2024-03-01, 10:00:00", 50, 10, 1.0)
    f = write(imports, f"{ACCT}_2024.csv", statement(buy, extra=POSITIONS))
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    assert rep.files[0].snapshot_month == "2024-12" and rep.files[0].snapshot_rows == 2
    assert "期末持股快照：2024-12 共 2 檔股票" in format_report(rep)
    conn = db.connect(dbp)
    try:
        assert snapshot_accounts(conn) == ["IBKR"]
        res = check_month(conn, "IBKR", "2024-12")
        assert res.as_of == "2024-12-31"
        by = {r.symbol: r for r in res.rows}
        assert by["AAA"].matched  # 日誌美股 50 股 = 對帳單 50 股
        assert by["DRIP"].diff == pytest.approx(10.0418)  # 日誌沒有 → 差異
    finally:
        conn.close()


def test_closing_more_than_open_keeps_leftover_fee_and_tax(env):
    """#106：賣出股數多於可沖銷批次時，剩下的費用不能無聲消失（費用守恆）。"""
    dbp, imports = env
    f = write(
        imports,
        "s.csv",
        statement(
            trade("AAA", "2024-03-01, 10:00:00", 100, 10, 1.0),
            trade("AAA", "2024-03-05, 10:00:00", -150, 11, 15.0, code="C"),
        ),
    )
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    [u] = rep.outcome.unmatched
    assert u.recorded is True and u.quantity == 150 - 100
    conn = sqlite3.connect(dbp)
    sell_fee = conn.execute("SELECT SUM(fee) FROM fills WHERE side = 'SELL'").fetchone()[0]
    conn.close()
    assert sell_fee + u.fee == pytest.approx(15.0)  # 進日誌的 + 列出來的 = 對帳單
    assert u.fee == pytest.approx(5.0)
    assert "沒有記進日誌" in format_report(rep)
