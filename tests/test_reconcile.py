"""每月對帳卡：合成資料（代號 TEST*），不讀真實資料。"""

from __future__ import annotations

from pathlib import Path

from streamlit.testing.v1 import AppTest

from tj import db
from tj.core import reconcile as rc
from tj.models import FillInput
from tj.reconcile import build_cards, card_for, reconcile_accounts

PAGE = str(Path(__file__).resolve().parents[1] / "app" / "pages" / "6_對帳.py")


# ================================================================== 純計算
def test_item_match_is_ok():
    it = rc.Item("realized", "USD", 1000.0, 1000.0)
    assert it.status == rc.OK and it.pct == 0.0


def test_item_over_one_pct_is_red():
    it = rc.Item("realized", "USD", 1000.0, 1100.0)  # 差 100、9.09%
    assert it.status == rc.RED
    assert abs(it.pct - 100 / 1100) < 1e-12


def test_item_small_abs_diff_is_warn_not_red():
    # 27,400.27 vs 27,400：差 0.27（< USD 2 門檻）→ 黃
    assert rc.Item("realized", "USD", 27400.27, 27400.0).status == rc.WARN
    # 超過絕對門檻但 ≤ 1% → 黃
    assert rc.Item("fees", "TWD", 10_060.0, 10_000.0).status == rc.WARN
    # 超過 1% 但沒超過絕對門檻 → 黃
    assert rc.Item("fees", "TWD", 130.0, 100.0).status == rc.WARN


def test_item_broker_zero_journal_nonzero_is_red():
    it = rc.Item("dividend", "USD", 50.0, 0.0)
    assert it.pct is None and it.status == rc.RED


def test_item_without_broker_is_na():
    assert rc.Item("realized", "TWD", 500.0, None).status == rc.NA


def test_holdings_mismatch_uses_per_symbol_abs():
    # 總股數一樣（互相抵銷），但逐檔差 200 股 / 1000 = 20% → 紅
    it = rc.Item("holdings", "股", 1000.0, 1000.0, mismatch=200.0)
    assert it.status == rc.RED and it.pct == 0.2


def test_card_without_statement_is_not_error():
    card = rc.Card("帳", "2026-07", False, [rc.Item("realized", "TWD", 900.0, None)])
    assert card.status == rc.NO_STATEMENT
    assert card.reasons() == {}


def test_card_status_worst_item():
    items = [rc.Item("fees", "USD", 10.0, 10.0), rc.Item("realized", "USD", 500.0, 100.0)]
    assert rc.Card("帳", "2026-10", True, items).status == rc.RED
    assert rc.Card("帳", "2026-10", True, items[:1]).status == rc.OK


def test_infer_reasons_from_hints():
    red = rc.Item("realized", "USD", 500.0, 100.0)
    hints = rc.Hints(missing_fills=2, options=1, currencies=("TWD", "USD"))
    reasons = rc.infer_reasons(red, hints)
    assert reasons[0] == "缺匯入的成交（對帳單有、日誌沒有）（2）"
    assert any(r.startswith("選擇權") for r in reasons)
    assert any(r.startswith("匯率口徑") for r in reasons)
    # 股利：沒除息日、沒分配
    div = rc.Item("dividend", "USD", 0.0, 3.0)
    dr = rc.infer_reasons(div, rc.Hints(div_no_ex=1, div_unallocated=1))
    assert dr == [
        "股利沒分配到交易（除息日找不到持股）（1）",
        "股利沒有除息日（用發放日推算）（1）",
    ]
    # 持股：分割、期初持股
    hold = rc.Item("holdings", "股", 100.0, 400.0)
    hr = rc.infer_reasons(hold, rc.Hints(corp_actions=1, opening=1))
    assert hr == ["期初持股：日誌開始前就持有（1）", "分割／合併（公司行動）（1）"]


def test_infer_reasons_fallback_and_ok_items():
    assert rc.infer_reasons(rc.Item("fees", "USD", 50.0, 10.0), rc.Hints()) == [rc.FALLBACK_REASON]
    assert rc.infer_reasons(rc.Item("fees", "USD", 10.0, 10.0), rc.Hints(options=3)) == []


# ================================================================== 資料庫整合
ACCT = "測試"


def _conn():
    conn = db.connect(":memory:")
    db.init_db(conn)
    return conn


def _trade(conn, symbol, buy_when, sell_when=None, qty=100, buy=10.0, sell=12.0, fee=1.0):
    fills = [FillInput(buy_when, "BUY", qty, buy, fee=fee)]
    if sell_when:
        fills.append(FillInput(sell_when, "SELL", qty, sell, fee=fee))
    return db.add_trade_with_fills(conn, account=ACCT, symbol=symbol, market="TW", fills=fills)


def _exec(conn, eid, symbol, when, side, qty, price, fee, realized=None):
    aid = conn.execute("SELECT id FROM accounts WHERE name = ?", (ACCT,)).fetchone()[0]
    iid = conn.execute("SELECT id FROM instruments WHERE symbol = ?", (symbol,)).fetchone()[0]
    conn.execute(
        "INSERT INTO import_executions (source, external_id, account_id, instrument_id,"
        " executed_at, side, quantity, price, currency, comm_fee, realized_pnl)"
        " VALUES ('ibkr', ?, ?, ?, ?, ?, ?, ?, 'TWD', ?, ?)",
        (eid, aid, iid, when, side, qty, price, fee, realized),
    )


def _setup():
    conn = _conn()
    _trade(conn, "TEST1", "2026-09-10T15:00:00Z", "2026-10-15T15:00:00Z")
    # 對帳單：9 月買、10 月賣，已實現 200 − 2 = 198；日誌一樣
    _exec(conn, "e1", "TEST1", "2026-09-10T15:00:00Z", "BUY", 100, 10.0, 1.0)
    _exec(conn, "e2", "TEST1", "2026-10-15T15:00:00Z", "SELL", 100, 12.0, 1.0, 198.0)
    return conn


def test_db_cards_match():
    conn = _setup()
    assert reconcile_accounts(conn) == [ACCT]
    cards = build_cards(conn, ACCT)
    assert [c.month for c in cards] == ["2026-10", "2026-09"]  # 新到舊
    oct_ = cards[0]
    by = {i.key: i for i in oct_.items}
    assert by["realized"].status == rc.OK
    assert by["fees"].status == rc.OK
    assert by["holdings"].status == rc.NA  # IBKR 這個月沒有期末持股
    assert oct_.status == rc.OK


def test_db_missing_fill_is_red_with_reason():
    conn = _setup()
    # 對帳單另有一筆 10 月平倉（日誌沒有）
    _trade(conn, "TEST2", "2026-08-03T15:00:00Z")  # 只為了建立代號
    _exec(conn, "e3", "TEST2", "2026-10-20T15:00:00Z", "SELL", 100, 30.0, 1.0, 500.0)
    card = card_for(conn, ACCT, "2026-10")
    by = {i.key: i for i in card.items}
    assert by["realized"].status == rc.RED
    assert card.status == rc.RED
    assert card.reasons()["realized"][0].startswith("缺匯入的成交")


def test_db_month_outside_statement_shows_no_statement():
    conn = _setup()
    _trade(conn, "TEST3", "2026-05-04T15:00:00Z")  # 日誌有、IBKR 匯入沒涵蓋到 5 月
    card = card_for(conn, ACCT, "2026-05")
    assert card.status == rc.NO_STATEMENT and card.reasons() == {}


def test_db_holdings_snapshot_and_dividend():
    conn = _setup()
    _trade(conn, "TEST4", "2026-10-01T15:00:00Z", qty=10)
    db.replace_holding_snapshot(
        conn,
        account=ACCT,
        source="ibkr",
        month="2026-10",
        as_of="2026-10-31",
        holdings=[db.HoldingInput("TEST4", None, 10, 1.0, 10.0)],
    )
    aid = conn.execute("SELECT id FROM accounts WHERE name = ?", (ACCT,)).fetchone()[0]
    conn.execute(
        "INSERT INTO import_cash_events (source, external_id, account_id, kind, symbol,"
        " event_date, currency, amount) VALUES ('ibkr', 'd1', ?, 'DIVIDEND', 'TEST4',"
        " '2026-10-25', 'TWD', 500.0)",
        (aid,),
    )
    card = card_for(conn, ACCT, "2026-10")
    by = {i.key: i for i in card.items}
    assert by["holdings"].status == rc.OK
    assert by["dividend"].status == rc.RED  # 沒分配到交易
    assert card.reasons()["dividend"][0].startswith("股利沒分配到交易")


def test_page_renders_cards(tmp_path, monkeypatch):
    dbp = tmp_path / "journal.db"
    conn = db.connect(str(dbp))
    db.init_db(conn)
    _trade(conn, "TEST1", "2026-09-10T15:00:00Z", "2026-10-15T15:00:00Z")
    _exec(conn, "e2", "TEST1", "2026-10-15T15:00:00Z", "SELL", 100, 12.0, 1.0, 50.0)
    conn.commit()
    conn.close()
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    at = AppTest.from_file(PAGE, default_timeout=30)
    at.run()
    assert not at.exception
    text = " ".join(m.value for m in at.markdown)
    assert "🔴" in text and "2026-10" in text


def test_infer_reasons_rounding_and_fee_diff():
    warn = rc.Item("realized", "USD", 27400.27, 27400.0)
    assert rc.infer_reasons(warn, rc.Hints()) == [rc.ROUNDING_REASON]
    fee = rc.Item("fees", "TWD", 300.0, 200.0)
    assert rc.infer_reasons(fee, rc.Hints(fee_diff=1))[0].startswith("日誌費用和對帳單逐筆不同")


def test_db_fee_diff_hint():
    conn = _setup()
    conn.execute("UPDATE import_executions SET comm_fee = 80 WHERE external_id = 'e2'")
    conn.execute("UPDATE fills SET external_id = 'e2', source = 'ibkr' WHERE side = 'SELL'")
    card = card_for(conn, ACCT, "2026-10")
    assert card.hints.fee_diff == 1
    assert card.reasons()["fees"][0].startswith("日誌費用和對帳單逐筆不同")
