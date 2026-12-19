"""月底持股核對（#46A）：合成資料（代號 TEST*），不讀真實資料。"""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from tj import db
from tj.holdings_check import check_month, snapshot_months
from tj.models import FillInput

PAGE = str(Path(__file__).resolve().parents[1] / "app" / "pages" / "3_持股核對.py")
ACCT = "測試"


def _conn(path=":memory:"):
    conn = db.connect(path)
    db.init_db(conn)
    return conn


def _buy(conn, symbol, qty, when="2026-10-05T02:00:00Z", sell_qty=None, sell_when=None):
    fills = [FillInput(when, "BUY", qty, 100.0)]
    if sell_qty:
        fills.append(FillInput(sell_when or "2026-10-20T02:00:00Z", "SELL", sell_qty, 110.0))
    db.add_trade_with_fills(conn, account=ACCT, symbol=symbol, market="TW", fills=fills)


def _snap(conn, month, as_of, items):
    db.replace_holding_snapshot(
        conn,
        account=ACCT,
        source="yuanta",
        month=month,
        as_of=as_of,
        holdings=[db.HoldingInput(s, n, q, 100.0, q * 100.0) for s, n, q in items],
    )


def test_all_match():
    conn = _conn()
    _buy(conn, "TEST1", 1000)
    _buy(conn, "TEST2", 2000, sell_qty=2000)  # 已平倉的不算持股
    _buy(conn, "TEST2", 1000, when="2026-10-21T02:00:00Z")
    _snap(conn, "2026-10", "2026-10-31", [("TEST1", "測試一", 1000), ("TEST2", "測試二", 1000)])
    res = check_month(conn, ACCT, "2026-10")
    assert res.diffs == [] and len(res.rows) == 2
    assert [r.label for r in res.rows] == ["TEST1 測試一", "TEST2 測試二"]


def test_missing_one_fill():
    conn = _conn()
    _buy(conn, "TEST1", 1000)
    _buy(conn, "TEST2", 1000, when="2026-10-03T02:00:00Z")
    # 日誌少記一筆 TEST1 買 500（對帳單 1500）；11 月的成交不算進 10 月
    _buy(conn, "TEST3", 1000, when="2026-11-03T02:00:00Z")
    _snap(conn, "2026-10", "2026-10-31", [("TEST1", "測試一", 1500), ("TEST2", "測試二", 1000)])
    res = check_month(conn, ACCT, "2026-10")
    assert [(r.symbol, r.statement_qty, r.journal_qty, r.diff) for r in res.diffs] == [
        ("TEST1", 1500, 1000, 500)
    ]
    assert not res.diffs[0].maybe_opening  # 日誌有這檔、快照沒有比第一筆成交早


def test_journal_has_extra_not_on_statement():
    conn = _conn()
    _buy(conn, "TEST1", 1000)
    _buy(conn, "TEST9", 1000)
    _snap(conn, "2026-10", "2026-10-31", [("TEST1", "測試一", 1000)])
    (d,) = check_month(conn, ACCT, "2026-10").diffs
    assert (d.symbol, d.statement_qty, d.journal_qty, d.diff) == ("TEST9", 0, 1000, -1000)
    assert d.label == "TEST9"  # 沒有名稱時只顯示代號（合成資料沒建名稱）


def test_opening_holding_flagged():
    conn = _conn()
    # 9 月底對帳單就有 TEST5 3000 股，但日誌第一筆 TEST5 成交在 10 月 → 期初持股
    _snap(conn, "2026-09", "2026-09-30", [("TEST5", "測試五", 3000), ("TEST6", "測試六", 1000)])
    _buy(conn, "TEST5", 1000, when="2026-10-06T02:00:00Z")
    _snap(conn, "2026-10", "2026-10-31", [("TEST5", "測試五", 4000), ("TEST6", "測試六", 1000)])
    res = check_month(conn, ACCT, "2026-10")
    by = {r.symbol: r for r in res.diffs}
    assert by["TEST5"].diff == 3000 and by["TEST5"].maybe_opening
    assert by["TEST6"].journal_qty == 0 and by["TEST6"].maybe_opening  # 日誌完全沒有成交
    assert snapshot_months(conn, ACCT) == ["2026-10", "2026-09"]


def test_odd_lot():
    conn = _conn()
    _buy(conn, "TEST7", 37)  # 零股
    _buy(conn, "TEST8", 999)  # 999 股（整股＋零股）
    _snap(conn, "2026-10", "2026-10-31", [("TEST7", "測試七", 37), ("TEST8", "測試八", 998)])
    res = check_month(conn, ACCT, "2026-10")
    assert [(r.symbol, r.diff) for r in res.diffs] == [("TEST8", -1)]


def test_no_snapshot_raises():
    conn = _conn()
    with pytest.raises(ValueError):
        check_month(conn, ACCT, "2026-10")


def test_page_empty_db(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    at = AppTest.from_file(PAGE, default_timeout=30)
    at.run()
    assert not at.exception
    assert any("還沒有對帳單庫存快照" in i.value for i in at.info)


def test_page_only_diff_toggle(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    conn = _conn(tmp_path / "journal.db")
    _buy(conn, "TEST1", 1000)
    _buy(conn, "TEST2", 1000)
    _snap(conn, "2026-10", "2026-10-31", [("TEST1", "測試一", 1000), ("TEST2", "測試二", 1500)])
    conn.close()
    at = AppTest.from_file(PAGE, default_timeout=30)
    at.run()
    assert not at.exception
    df = at.dataframe[0].value
    assert list(df["股票"]) == ["TEST2 測試二"]
    at.checkbox(key="hc_only_diff").uncheck()
    at.run()
    assert not at.exception
    assert list(at.dataframe[0].value["股票"]) == ["TEST1 測試一", "TEST2 測試二"]
