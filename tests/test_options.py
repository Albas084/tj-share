"""選擇權（IBKR Equity and Index Options）：代號解析、匯入、乘數損益、期末價、排除規則。

全部用手寫合成 CSV（數字隨意、帳號 U0000000）。。
"""

from __future__ import annotations

from datetime import date

import pytest

from tj import db, prices
from tj.core import options
from tj.core.pnl import FillLeg, compute_pnl, unrealized_by_currency
from tj.core.portfolio import PriceBar
from tj.importers import ibkr
from tj.importers.run import format_report, run_import
from tj.portfolio_data import load_fills

ACCT = "U0000000"
OPT = "Equity and Index Options"
TRADES_HDR = (
    "Trades,Header,DataDiscriminator,Asset Category,Currency,Account,Symbol,Date/Time,"
    "Quantity,T. Price,C. Price,Proceeds,Comm/Fee,Basis,Realized P/L,MTM P/L,Code"
)
FII = [
    "Financial Instrument Information,Header,Asset Category,Symbol,Description,Conid,"
    "Security ID,Underlying,Listing Exch,Multiplier,Type,Code",
    "Financial Instrument Information,Data,Stocks,AAA,AAA CORP,1,US0000000001,AAA,NASDAQ,1,COMMON,",
    "Financial Instrument Information,Header,Asset Category,Symbol,Description,Conid,"
    "Underlying,Listing Exch,Multiplier,Expiry,Delivery Month,Type,Strike,Code",
    f"Financial Instrument Information,Data,{OPT},MRK   260618C00115000,MRK 18JUN26 115 C,2,"
    "MRK,CBOE,100,2026-06-18,2026-06,C,115,",
    f"Financial Instrument Information,Data,{OPT},NVDA  271217C00100000,NVDA 17DEC27 100 C,3,"
    "NVDA,CBOE,100,2027-12-17,2027-12,C,100,",
]
POSITIONS = [
    'Statement,Data,Period,"January 1, 2026 - December 8, 2026"',
    "Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Mult,"
    "Cost Price,Cost Basis,Close Price,Value,Unrealized P/L,Code",
    "Open Positions,Data,Summary,Stocks,USD,AAA,100,1,10,1001,12,1200,199,",
    f"Open Positions,Data,Summary,{OPT},USD,NVDA 17DEC27 100 C,1,100,47.7105,4771.05,45.673,"
    "4567.3,-203.75,",
    f"Open Positions,Total,,{OPT},USD,,,,,4771.05,,4567.3,-203.75,",
]


def trade(sym, when, qty, price, fee, code="O", disc="Order", cat="Stocks", mult=1):
    proceeds = -float(qty) * float(price) * mult
    return (
        f'Trades,Data,{disc},{cat},USD,{ACCT},{sym},"{when}",{qty},{price},{price},'
        f"{proceeds},{-fee},0,0,0,{code}"
    )


def opt(sym, when, qty, price, fee, code="O", disc="Order"):
    return trade(sym, when, qty, price, fee, code=code, disc=disc, cat=OPT, mult=100)


MRK = "MRK 18JUN26 115 C"
NVDA = "NVDA 17DEC27 100 C"
XYZ = "XYZ 20MAR26 50 P"
TRADES = [
    trade("AAA", "2026-01-05, 10:00:00", 100, 10, 1.0),
    opt(MRK, "2026-01-02, 12:13:47", 3, 4.6, 2.1, code="O;P"),
    opt(MRK, "2026-04-08, 13:15:48", -2, 6.0, 1.4, code="C"),
    opt(MRK, "2026-06-18, 16:20:00", -1, 0, 0, code="C;Ep"),  # 到期作廢
    opt(NVDA, "2026-03-02, 10:41:29", 1, 47.7, 1.05),
    # 賣出 Put 被指派：選擇權那筆不匯入（警告），對應的股票買進照常匯入
    opt(XYZ, "2026-02-02, 10:00:00", -1, 1.5, 1.0),
    opt(XYZ, "2026-03-20, 16:20:00", 1, 0, 0, code="A;C"),
    trade("XYZ", "2026-03-20, 16:20:00", 100, 50, 0, code="A;O"),
]


def statement(*lines: str, extra: list[str] | None = None, fii: bool = True) -> str:
    rows = [
        "Statement,Header,Field Name,Field Value",
        "Statement,Data,BrokerName,Interactive Brokers LLC",
        TRADES_HDR,
        *lines,
        f"Trades,Total,,{OPT},USD,,,,,,,0,0,0,0,0,",
        *(FII if fii else []),
        *(extra or []),
    ]
    return "\n".join(rows) + "\n"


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


def _import(env, text):
    dbp, imports = env
    f = imports / f"{ACCT}_2026.csv"
    f.write_text(text, encoding="utf-8")
    rep = run_import(f, account="IBKR", db_path=dbp, commit=True)
    return rep, db.connect(dbp)


# ------------------------------------------------------------------ 代號
def test_parse_option_symbol():
    o = options.parse("NVDA 17DEC27 100 C")
    assert o == options.OptionSymbol("NVDA", date(2027, 12, 17), 100.0, "C")
    assert options.parse("WMT 15JAN27 87.5 P").strike == 87.5
    assert options.parse("AAA") is None
    assert options.parse("NVDA 31FEB27 100 C") is None  # 不存在的日期
    assert options.parse(None) is None


def test_occ_ticker():
    assert options.occ_ticker("NVDA 17DEC27 100 C") == "NVDA271217C00100000"
    assert options.occ_ticker("MNST 16JAN26 62.5 C") == "MNST260116C00062500"
    assert options.occ_ticker("AAA") is None
    assert prices.yahoo_ticker("NVDA 17DEC27 100 C", "US") == "NVDA271217C00100000"
    assert prices.yahoo_ticker("BRK.B", "US") == "BRK-B"  # 股票不變


def test_assignment_code():
    assert options.is_assignment_or_exercise("A;C")
    assert options.is_assignment_or_exercise("C;Ex")
    assert not options.is_assignment_or_exercise("C;Ep")
    assert not options.is_assignment_or_exercise("O;P")


# ------------------------------------------------------------------ 解析
def test_parse_options_trades():
    r = ibkr.parse_text(statement(*TRADES, extra=POSITIONS))
    assert not r.problems and not r.unknown_sections
    opts = [e for e in r.executions if e.asset_type == "OPTION"]
    assert [(e.symbol, e.side, e.quantity, e.price) for e in opts] == [
        (MRK, "BUY", 3, 4.6),
        (MRK, "SELL", 2, 6.0),
        (MRK, "SELL", 1, 0.0),
        (NVDA, "BUY", 1, 47.7),
        (XYZ, "SELL", 1, 1.5),
    ]
    nv = next(e for e in opts if e.symbol == NVDA)
    assert (nv.multiplier, nv.underlying, nv.expiry, nv.strike, nv.put_call) == (
        100.0,
        "NVDA",
        "2027-12-17",
        100.0,
        "C",
    )
    stocks = [e for e in r.executions if e.asset_type == "STOCK"]
    assert [(e.symbol, e.multiplier) for e in stocks] == [("AAA", 1.0), ("XYZ", 1.0)]
    # 被指派那筆不匯入、列警告；股票照常
    assert len(r.option_warnings) == 1 and XYZ in r.option_warnings[0]
    assert "被指派" in r.option_warnings[0]
    # 選擇權期末價另存；股票持股快照不含選擇權
    assert [p.symbol for p in r.positions] == ["AAA"]
    assert [(p.symbol, p.close_price, p.multiplier) for p in r.option_positions] == [
        (NVDA, 45.673, 100.0)
    ]
    assert ACCT not in repr(r)


def test_multiplier_fallback_without_fii():
    """沒有 Financial Instrument Information：用 |Proceeds| ÷ (口數 × 價格)。

    價格 0 的列沿用同代號。
    """
    r = ibkr.parse_text(statement(*TRADES[1:4], fii=False))
    assert {e.multiplier for e in r.executions} == {100.0}
    assert r.executions[0].expiry == "2026-06-18"  # 到期日等從代號解析
    assert not r.option_warnings


def test_option_order_level_independent_of_stock_trade_level():
    """股票有 Trade 層級明細、選擇權只有 Order：選擇權照樣匯入（層級依類別各自判斷）。"""
    r = ibkr.parse_text(
        statement(
            trade("AAA", "2026-01-05, 10:00:00", 100, 10, 1.0, disc="Order"),
            trade("AAA", "2026-01-05, 10:00:00", 100, 10, 1.0, disc="Trade"),
            opt(NVDA, "2026-03-02, 10:41:29", 1, 47.7, 1.05),
        )
    )
    assert sorted((e.symbol, e.asset_type) for e in r.executions) == [
        ("AAA", "STOCK"),
        (NVDA, "OPTION"),
    ]


def test_forex_still_skipped():
    r = ibkr.parse_text(
        statement(trade("EURUSD", "2026-03-01, 10:00:00", 1000, 1.1, 2, cat="Forex"))
    )
    assert not r.executions and r.skipped["Trades：非股票（Forex）"] == 1


# ------------------------------------------------------------------ 乘數損益
def test_compute_pnl_with_multiplier():
    p = compute_pnl(
        [
            FillLeg("BUY", 2, 4.6, fee=1.4, multiplier=100),
            FillLeg("SELL", 2, 6.0, fee=1.4, multiplier=100, fx_to_twd=1.0),
        ]
    )
    assert p.gross_pnl == pytest.approx(280.0)
    assert p.net_pnl == pytest.approx(277.2)
    assert p.cost_basis == pytest.approx(921.4)
    assert p.net_pnl_twd == pytest.approx(277.2)


def test_compute_pnl_short_option():
    """賣出開倉：只有賣出腿＝未平倉回 None；買回平倉後持有成本用賣出那筆。"""
    sell = FillLeg("SELL", 1, 1.5, fee=1.0, multiplier=100)
    assert compute_pnl([sell]) is None
    p = compute_pnl([sell, FillLeg("BUY", 1, 0.5, fee=1.0, multiplier=100)])
    assert p.gross_pnl == pytest.approx(100.0)
    assert p.net_pnl == pytest.approx(98.0)
    assert p.cost_basis == pytest.approx(151.0)
    assert p.net_pnl_twd == pytest.approx(98.0)


# ------------------------------------------------------------------ 匯入＋列表
def test_import_options_pnl_and_unrealized(env):
    rep, conn = _import(env, statement(*TRADES, extra=POSITIONS))
    try:
        rows = db.list_trades(conn)
        mrk = sorted((r for r in rows if r["symbol"] == MRK), key=lambda r: r["trade_id"])
        assert [(r["status"], r["quantity"]) for r in mrk] == [("CLOSED", 2), ("CLOSED", 1)]
        # 費用依口數分攤：買進 2.1 / 3 口 = 每口 0.7
        assert mrk[0]["net_pnl"] == pytest.approx(277.2)
        assert mrk[0]["cost_basis"] == pytest.approx(921.4)
        assert mrk[1]["net_pnl"] == pytest.approx(-460.7)  # 到期作廢：損失全部成本
        assert all(r["asset_type"] == "OPTION" and r["multiplier"] == 100 for r in mrk)
        # 被指派那筆不匯入 → 賣出開倉的空單留在未平倉
        xyz = [r for r in rows if r["symbol"] == XYZ]
        assert [(r["status"], r["direction"]) for r in xyz] == [("OPEN", "SHORT")]
        nv = next(r for r in rows if r["symbol"] == NVDA)
        assert nv["status"] == "OPEN" and nv["entry_fees"] == pytest.approx(1.05)
        assert nv["position_value"] == pytest.approx(4770.0)
        assert nv["fills"][0]["amount"] == pytest.approx(4770.0)
        # 對帳單結束日的期末價寫進 daily_prices（source = ibkr_statement）
        px = prices.latest_closes(conn)
        assert px[(NVDA, "US")] == (date(2026, 12, 8), 45.673)
        src = conn.execute(
            "SELECT source FROM daily_prices WHERE symbol = ? AND date = '2026-12-08'", (NVDA,)
        ).fetchone()["source"]
        assert src == "ibkr_statement"
        usd = unrealized_by_currency([nv], px)["USD"]
        assert usd.unrealized == pytest.approx(45.673 * 100 - 4770 - 1.05)
        inst = conn.execute(
            "SELECT asset_type, multiplier, underlying, expiry, strike, put_call FROM instruments"
            " WHERE symbol = ?",
            (NVDA,),
        ).fetchone()
        assert tuple(inst) == ("OPTION", 100, "NVDA", "2027-12-17", 100, "C")
    finally:
        conn.close()
    text = format_report(rep)
    assert "被指派" in text and XYZ in text
    # 費用核對只算股票（AAA、XYZ 各一筆）
    assert rep.fee_stats["ALL"].count == 2


def test_assigned_option_open_leg_still_imported(env):
    """被指派的只有 A 那一筆不匯入；之前賣出開倉的那筆照常（留在未平倉，等使用者手動處理）。"""
    _, conn = _import(env, statement(*TRADES, extra=POSITIONS))
    try:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM fills f JOIN instruments i ON i.id = f.instrument_id"
            " WHERE i.symbol = ?",
            (XYZ,),
        ).fetchone()[0]
        assert cnt == 1
        stock = conn.execute(
            "SELECT COUNT(*) FROM fills f JOIN instruments i ON i.id = f.instrument_id"
            " WHERE i.symbol = 'XYZ'"
        ).fetchone()[0]
        assert stock == 1
    finally:
        conn.close()


def test_yfinance_does_not_overwrite_statement_price(env):
    _, conn = _import(env, statement(*TRADES, extra=POSITIONS))
    try:
        prices.upsert_prices(
            conn,
            NVDA,
            "US",
            "USD",
            [(date(2026, 12, 8), PriceBar(46.0, 0, 1)), (date(2026, 12, 9), PriceBar(47.0, 0, 1))],
        )
        got = dict(
            conn.execute(
                "SELECT date, close FROM daily_prices WHERE symbol = ? ORDER BY date", (NVDA,)
            ).fetchall()
        )
        assert got == {"2026-12-08": 45.673, "2026-12-09": 47.0}
        # 股票照舊可以覆寫
        prices.upsert_prices(conn, "AAA", "US", "USD", [(date(2026, 12, 8), PriceBar(1, 0, 1))])
        prices.upsert_prices(conn, "AAA", "US", "USD", [(date(2026, 12, 8), PriceBar(2, 0, 1))])
        assert prices.latest_closes(conn)[("AAA", "US")][1] == 2
    finally:
        conn.close()


def test_fetch_skips_expired_options_and_uses_occ(env):
    _, conn = _import(env, statement(*TRADES, extra=POSITIONS))
    try:
        targets = {t.symbol for t in prices.fetch_targets(conn, today=date(2026, 12, 10))}
        assert NVDA in targets and "AAA" in targets
        assert MRK not in targets and XYZ not in targets  # 已到期不抓
        asked: list[str] = []

        def fake(ticker, start, end):
            asked.append(ticker)
            return []

        prices.fetch_all(conn, today=date(2026, 12, 10), download=fake, sleep=lambda s: None)
        assert "NVDA271217C00100000" in asked
        assert not any(" " in t for t in asked)
    finally:
        conn.close()


def test_portfolio_fills_multiply_quantity(env):
    _, conn = _import(env, statement(*TRADES, extra=POSITIONS))
    try:
        fills = [f for f in load_fills(conn, {}) if f.symbol == NVDA]
        assert len(fills) == 1 and fills[0].quantity == 100 and fills[0].price == 47.7
    finally:
        conn.close()


def test_holdings_check_excludes_options(env):
    _, conn = _import(env, statement(*TRADES, extra=POSITIONS))
    try:
        pos = db.journal_positions(conn, "IBKR", "2026-12-31", markets=("US",))
        assert pos == {"AAA": 100, "XYZ": 100}
    finally:
        conn.close()
