"""IBKR 股利／預扣稅依除息日持股分配到交易。全部用合成資料。"""

from __future__ import annotations

from pathlib import Path

import pytest

from tj import db
from tj.importers import ibkr
from tj.importers.run import format_report, run_import

ACCT = "U0000000"
HDR = (
    "Trades,Header,DataDiscriminator,Asset Category,Currency,Account,Symbol,Date/Time,"
    "Quantity,T. Price,C. Price,Proceeds,Comm/Fee,Basis,Realized P/L,MTM P/L,Code"
)


def trade(sym, when, qty, price=10, code="O"):
    proceeds = -float(qty) * float(price)
    return (
        f'Trades,Data,Order,Stocks,USD,{ACCT},{sym},"{when}",{qty},{price},{price},'
        f"{proceeds},-1,{-proceeds},0,0,{code}"
    )


def div(sym, pay, amount, ex=""):
    return f"Dividends,Data,USD,{ACCT},{pay},{sym}(US0000000001) Cash Dividend {ex},{amount}"


def wht(sym, pay, amount, ex=""):
    desc = f"{sym}(US0000000001) Cash Dividend {ex} - US Tax"
    return f"Withholding Tax,Data,USD,{ACCT},{pay},{desc},{amount},"


def statement(trades=(), divs=(), whts=(), extra=()):
    lines = [
        "Statement,Header,Field Name,Field Value",
        HDR,
        *trades,
        "Dividends,Header,Currency,Account,Date,Description,Amount",
        *divs,
        "Withholding Tax,Header,Currency,Account,Date,Description,Amount,Code",
        *whts,
        *extra,
    ]
    return "\n".join(lines) + "\n"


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


def _imp(env, text, name="a.csv"):
    dbp, imports = env
    p = imports / name
    p.write_text(text, encoding="utf-8")
    return run_import(p, account="IBKR", db_path=dbp, commit=True)


def _rows(dbp: Path, symbol="AAA"):
    conn = db.connect(dbp)
    try:
        rows = [r for r in db.list_trades(conn) if r["symbol"] == symbol]
        return sorted(rows, key=lambda r: r["trade_id"])
    finally:
        conn.close()


def _q(dbp: Path, sql: str):
    conn = db.connect(dbp)
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


def test_ex_date_parse():
    assert ibkr.ex_date_from_description("AAA(X) Cash Dividend Ex Date: 2024-05-10") == "2024-05-10"
    assert ibkr.ex_date_from_description("AAA(X) Ex-Date 20240510 USD 0.2") == "2024-05-10"
    assert ibkr.ex_date_from_description("除息日：2024/05/10") == "2024-05-10"
    assert ibkr.ex_date_from_description("AAA(X) Cash Dividend USD 0.25 per Share") is None
    assert ibkr.normalize_date("2024-02-30") is None
    text = (
        "Dividends,Header,Currency,Account,Date,Ex Date,Description,Amount\n"
        f"Dividends,Data,USD,{ACCT},2024-05-16,2024-05-09,AAA(X) Cash Dividend,10\n"
    )
    ev = ibkr.parse_text(text).cash_events[0]
    assert ev.ex_date == "2024-05-09" and ev.event_date == "2024-05-16"


def test_single_lot_and_withholding_separate(env):
    rep = _imp(
        env,
        statement(
            [trade("AAA", "2024-03-01, 10:00:00", 100)],
            [div("AAA", "2024-05-16", 25, "Ex Date: 2024-05-10")],
            [wht("AAA", "2024-05-16", -7.5)],
        ),
    )
    (t,) = _rows(env[0])
    assert t["dividend"] == pytest.approx(25)  # 預扣稅不從股利扣
    assert t["dividend_tax"] == pytest.approx(7.5)
    d = rep.outcome.dividends
    assert d.events_allocated == 2 and not d.unmatched and not d.payment_date_used
    # 預扣稅沿用同日股利的除息日
    assert _q(env[0], "SELECT ex_date_source FROM import_cash_events WHERE kind='WITHHOLDING'") == (
        "DIVIDEND"
    )
    out = format_report(rep)
    assert "股利分配" in out and "預扣稅（另列）7.50" in out and ACCT not in out


def test_multiple_lots_proportional(env):
    _imp(
        env,
        statement(
            [trade("AAA", "2024-03-01, 10:00:00", 100), trade("AAA", "2024-03-02, 10:00:00", 300)],
            [div("AAA", "2024-05-16", 100, "Ex Date: 2024-05-10")],
            [wht("AAA", "2024-05-16", -30, "Ex Date: 2024-05-10")],
        ),
    )
    a, b = _rows(env[0])
    assert (a["dividend"], b["dividend"]) == (pytest.approx(25), pytest.approx(75))
    assert (a["dividend_tax"], b["dividend_tax"]) == (pytest.approx(7.5), pytest.approx(22.5))


def test_closed_on_ex_date_keeps_dividend_bought_on_ex_date_does_not(env):
    _imp(
        env,
        statement(
            [
                trade("AAA", "2024-03-01, 10:00:00", 100),  # 除息日前一天賣 → 沒有
                trade("AAA", "2024-05-09, 10:00:00", -100, code="C"),
                trade("AAA", "2024-03-02, 10:00:00", 100),  # 除息日當天賣 → 有
                trade("AAA", "2024-05-10, 10:00:00", -100, code="C"),
                trade("AAA", "2024-05-10, 11:00:00", 50),  # 除息日當天買 → 沒有
            ],
            [div("AAA", "2024-05-16", 40, "Ex Date: 2024-05-10")],
        ),
    )
    by_open = {r["opened_at"][:10]: r["dividend"] for r in _rows(env[0])}
    assert by_open == {"2024-03-01": 0, "2024-03-02": pytest.approx(40), "2024-05-10": 0}


def test_no_holding_listed_not_lost_then_reimport_idempotent(env):
    text = statement(
        [trade("AAA", "2024-03-01, 10:00:00", 100)],
        [div("AAA", "2024-05-16", 25, "Ex Date: 2024-05-10"), div("ZZZ", "2024-05-16", 9)],
        [wht("AAA", "2024-05-16", -7.5)],
    )
    rep = _imp(env, text)
    d = rep.outcome.dividends
    assert [u.symbol for u in d.unmatched] == ["ZZZ"]
    assert [u.symbol for u in d.payment_date_used] == ["ZZZ"]
    out = format_report(rep)
    assert "⚠ 找不到除息日 2024-05-16 的持股" in out and "⚠ 沒有除息日，用付款日" in out
    assert _q(env[0], "SELECT COUNT(*) FROM import_cash_events WHERE allocated_at IS NULL") == 1

    rep2 = _imp(env, text, name="b.csv")
    (t,) = _rows(env[0])
    assert t["dividend"] == pytest.approx(25) and t["dividend_tax"] == pytest.approx(7.5)
    assert rep2.outcome.dividends.events_allocated == 0
    assert [u.symbol for u in rep2.outcome.dividends.unmatched] == ["ZZZ"]  # 仍列出
    assert _q(env[0], "SELECT COUNT(*) FROM import_dividend_allocations") == 2


def test_allocate_dividends_on_existing_events_is_idempotent(env):
    _imp(env, statement([trade("AAA", "2024-03-01, 10:00:00", 100)]))
    conn = db.connect(env[0])
    # 模擬舊版匯入：只有 import_cash_events，沒有分配
    aid = conn.execute("SELECT id FROM accounts").fetchone()[0]
    conn.execute(
        "INSERT INTO import_cash_events (source, external_id, account_id, kind, symbol,"
        " event_date, currency, amount, description) VALUES ('ibkr', 'x1', ?, 'DIVIDEND',"
        " 'AAA', '2024-05-16', 'USD', 12, 'AAA(X) Cash Dividend')",
        (aid,),
    )
    conn.commit()
    first = db.allocate_dividends(conn)
    second = db.allocate_dividends(conn)
    conn.close()
    assert first.events_allocated == 1 and [i.symbol for i in first.payment_date_used] == ["AAA"]
    assert second.events_allocated == 0
    assert _rows(env[0])[0]["dividend"] == pytest.approx(12)


def test_split_uses_pre_split_shares_before_split_date(env):
    split = [
        "Corporate Actions,Header,Asset Category,Currency,Account,Report Date,Date/Time,"
        "Description,Quantity,Proceeds,Value,Realized P/L,Code",
        f'Corporate Actions,Data,Stocks,USD,{ACCT},2024-06-10,"2024-06-07, 20:25:00",'
        '"AAA(US0000000001) Split 4 for 1 (AAA, AAA CORP, US0000000001)",300,0,0,0,',
    ]
    _imp(
        env,
        statement(
            [
                trade("AAA", "2024-03-01, 10:00:00", 100),
                trade("AAA", "2024-03-02, 10:00:00", 100),
                trade("AAA", "2024-04-01, 10:00:00", -100, code="C"),  # 平掉第一批（分割前）
            ],
            [
                div("AAA", "2024-03-20", 20, "Ex Date: 2024-03-15"),  # 分割前：兩批各 100 股
                div("AAA", "2024-07-05", 40, "Ex Date: 2024-07-01"),  # 分割後：只剩第二批
            ],
            extra=split,
        ),
    )
    a, b = _rows(env[0])
    assert b["quantity"] == pytest.approx(400)  # 分割已調整
    assert a["dividend"] == pytest.approx(10)
    assert b["dividend"] == pytest.approx(50)


def test_partial_close_after_allocation_splits_dividend(env):
    _imp(
        env,
        statement(
            [trade("AAA", "2024-03-01, 10:00:00", 100)],
            [div("AAA", "2024-05-16", 30, "Ex Date: 2024-05-10")],
            [wht("AAA", "2024-05-16", -9)],
        ),
    )
    _imp(env, statement([trade("AAA", "2024-06-01, 10:00:00", -40, code="C")]), name="b.csv")
    a, b = _rows(env[0])
    assert (a["status"], b["status"]) == ("CLOSED", "OPEN")
    assert (a["dividend"], b["dividend"]) == (pytest.approx(12), pytest.approx(18))
    assert (a["dividend_tax"], b["dividend_tax"]) == (pytest.approx(3.6), pytest.approx(5.4))
    assert _q(env[0], "SELECT SUM(amount) FROM import_dividend_allocations") == pytest.approx(21)
