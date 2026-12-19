"""元大當沖辨識（#46C）：合成資料。"""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal

from tj import db
from tj.core.daytrade import daytrade_quantities
from tj.core.fees import TwFeeProfile
from tj.core.tw_fee_check import TwFeeSample, check_tw_fees
from tj.importers import yuanta

PROFILE = TwFeeProfile(fee_discount=0.6)
_n = 0


def ex(
    day: str, side: str, qty: float, price: float = 100.0, sym: str = "9999"
) -> yuanta.Execution:
    global _n
    _n += 1
    return yuanta.Execution(
        external_id=f"x{_n}",
        executed_at=f"{day}T05:30:00Z",
        local_time=f"{day} 13:30:00",
        symbol=sym,
        currency="TWD",
        side=side,
        quantity=qty,
        price=price,
        comm_fee=20.0,
        tax=0.0,
        proceeds=qty * price,
        basis=None,
        realized_pnl=None,
        code="O" if side == "BUY" else "C",
        line_no=_n,
        market="TW",
        name="測試",
    )


def run(execs: list[yuanta.Execution]) -> tuple[sqlite3.Connection, db.ImportOutcome]:
    conn = db.connect(":memory:")
    db.init_db(conn)
    dt = daytrade_quantities(execs)
    out = db.import_broker_records(
        conn,
        account="測試",
        source=yuanta.SOURCE,
        executions=execs,
        market="TW",
        exchange_tz=yuanta.EXCHANGE_TZ,
        daytrade=dt,
    )
    return conn, out


def pairs(conn: sqlite3.Connection) -> list[tuple[str, str | None, float, bool]]:
    """(買進日, 賣出日, 股數, 當沖標籤)，依買進日、股數排序。"""
    res = []
    for t in db.list_trades(conn):
        fills = t["fills"]
        buy = next(f for f in fills if f["side"] == "BUY")
        sell = next((f for f in fills if f["side"] == "SELL"), None)
        res.append(
            (
                buy["executed_at"][:10],
                sell["executed_at"][:10] if sell else None,
                float(buy["quantity"]),
                t["daytrade"],
            )
        )
    return sorted(res, key=lambda p: (p[0], p[1] or "", p[2]))


def test_normal_trades_unaffected():
    a, b = ex("2026-03-02", "BUY", 1000), ex("2026-03-05", "SELL", 1000)
    assert daytrade_quantities([a, b]) == {}
    conn, out = run([a, b])
    assert pairs(conn) == [("2026-03-02", "2026-03-05", 1000.0, False)]
    assert out.daytrade_trades == []


def test_same_day_buy_sell_prefers_same_day_lot():
    old = ex("2026-03-02", "BUY", 1000)
    b, s = ex("2026-03-10", "BUY", 1000), ex("2026-03-10", "SELL", 1000)
    assert daytrade_quantities([old, b, s]) == {b.external_id: 1000, s.external_id: 1000}
    conn, out = run([old, b, s])
    # 舊 FIFO 會沖銷 03-02 的批次；當沖改配同日的買
    assert pairs(conn) == [
        ("2026-03-02", None, 1000.0, False),
        ("2026-03-10", "2026-03-10", 1000.0, True),
    ]
    assert len(out.daytrade_trades) == 1


def test_partial_daytrade_buy_2000_sell_1000():
    old = ex("2026-03-02", "BUY", 1000)
    b, s = ex("2026-03-10", "BUY", 2000), ex("2026-03-10", "SELL", 1000)
    assert daytrade_quantities([old, b, s]) == {b.external_id: 1000, s.external_id: 1000}
    conn, _ = run([old, b, s])
    assert pairs(conn) == [
        ("2026-03-02", None, 1000.0, False),
        ("2026-03-10", None, 1000.0, False),
        ("2026-03-10", "2026-03-10", 1000.0, True),
    ]


def test_sell_more_than_bought_same_day():
    old = ex("2026-03-02", "BUY", 1000)
    b, s = ex("2026-03-10", "BUY", 1000), ex("2026-03-10", "SELL", 2000)
    assert daytrade_quantities([old, b, s]) == {b.external_id: 1000, s.external_id: 1000}
    conn, _ = run([old, b, s])
    assert pairs(conn) == [
        ("2026-03-02", "2026-03-10", 1000.0, False),
        ("2026-03-10", "2026-03-10", 1000.0, True),
    ]


def test_sell_first_then_buy_without_prior_holding():
    # 對帳單上賣在前；to_executions 會把同日買排前面，這裡直接用該順序
    s, b = ex("2026-03-10", "SELL", 1000), ex("2026-03-10", "BUY", 1000)
    conn, out = run([b, s])
    assert out.unmatched == []
    assert pairs(conn) == [("2026-03-10", "2026-03-10", 1000.0, True)]


def test_odd_lot_counts():
    b, s = ex("2026-03-10", "BUY", 150), ex("2026-03-10", "SELL", 100)
    assert daytrade_quantities([b, s]) == {b.external_id: 100, s.external_id: 100}
    conn, _ = run([b, s])
    assert pairs(conn) == [
        ("2026-03-10", None, 50.0, False),
        ("2026-03-10", "2026-03-10", 100.0, True),
    ]


def test_different_symbol_not_daytrade():
    b, s = ex("2026-03-10", "BUY", 1000, sym="1111"), ex("2026-03-10", "SELL", 1000, sym="2222")
    assert daytrade_quantities([b, s]) == {}


def sample(tax: int, dt_qty: int) -> TwFeeSample:
    return TwFeeSample(
        side="SELL",
        quantity=Decimal(1000),
        price=Decimal(100),
        amount=Decimal(100000),
        fee=Decimal(85),
        tax=Decimal(tax),
        trade_date=date(2026, 3, 10),
        daytrade_qty=Decimal(dt_qty),
    )


def test_fee_check_daytrade_rate():
    c = check_tw_fees([sample(150, 1000)], PROFILE)  # 0.15%
    assert c.daytrade_sells == 1 and c.daytrade_warn == 0
    assert c.tax["全部賣出"].exact == 1


def test_fee_check_warns_when_tax_matches_normal_rate():
    c = check_tw_fees([sample(300, 1000)], PROFILE)  # 推測當沖、實際 0.3%
    assert c.daytrade_warn == 1
    assert c.tax["全部賣出"].exact == 0


def test_fee_check_partial_daytrade_and_normal():
    c = check_tw_fees([sample(225, 500), sample(300, 0)], PROFILE)
    assert c.daytrade_sells == 1 and c.daytrade_warn == 0
    assert c.tax["全部賣出"].exact == 2
