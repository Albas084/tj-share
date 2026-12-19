"""換代號用每筆紀錄自己的市場（#5）：元大逐筆自帶 TW／TWO，不能只看整批的 market。"""

from __future__ import annotations

import sqlite3

from tj import db
from tj.importers import yuanta

_n = 0


def ex(sym: str, market: str, day: str = "2026-01-05") -> yuanta.Execution:
    global _n
    _n += 1
    return yuanta.Execution(
        external_id=f"m{_n}",
        executed_at=f"{day}T05:30:00Z",
        local_time=f"{day} 13:30:00",
        symbol=sym,
        currency="TWD",
        side="BUY",
        quantity=1000,
        price=50.0,
        comm_fee=20.0,
        tax=0.0,
        proceeds=50000.0,
        basis=None,
        realized_pnl=None,
        code="O",
        line_no=_n,
        market=market,
        name="測試",
    )


def imp(conn: sqlite3.Connection, execs=(), changes=()) -> db.ImportOutcome:
    return db.import_broker_records(
        conn,
        account="測試",
        source=yuanta.SOURCE,
        executions=list(execs),
        market="TW",
        exchange_tz=yuanta.EXCHANGE_TZ,
        symbol_changes=list(changes),
    )


def fresh() -> sqlite3.Connection:
    conn = db.connect(":memory:")
    db.init_db(conn)
    return conn


def held(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    return sorted((t["symbol"], t["market"]) for t in db.list_trades(conn))


def test_change_with_own_market_moves_otc_lot():
    conn = fresh()
    imp(conn, [ex("1111", "TWO")])
    out = imp(conn, changes=[db.SymbolChange("2026-02-01", "1111", "2222", market="TWO")])
    assert out.symbol_changes == [("2026-02-01", "1111", "2222", 1)]
    assert held(conn) == [("2222", "TWO")]


def test_change_without_market_tries_both():
    # 整批是 TW，但舊代號只在 TWO 有未平倉：仍要找得到
    conn = fresh()
    imp(conn, [ex("1111", "TWO")])
    out = imp(conn, changes=[db.SymbolChange("2026-02-01", "1111", "2222")])
    assert out.symbol_changes == [("2026-02-01", "1111", "2222", 1)]
    assert held(conn) == [("2222", "TWO")]
    assert out.warnings == []


def test_change_ambiguous_market_leaves_lots_and_warns():
    conn = fresh()
    imp(conn, [ex("1111", "TW"), ex("1111", "TWO")])
    out = imp(conn, changes=[db.SymbolChange("2026-02-01", "1111", "2222")])
    assert out.symbol_changes == []
    assert held(conn) == [("1111", "TW"), ("1111", "TWO")]
    assert len(out.warnings) == 1 and "1111" in out.warnings[0]


def test_change_with_own_market_ignores_other_market():
    conn = fresh()
    imp(conn, [ex("1111", "TW"), ex("1111", "TWO")])
    out = imp(conn, changes=[db.SymbolChange("2026-02-01", "1111", "2222", market="TW")])
    assert out.symbol_changes == [("2026-02-01", "1111", "2222", 1)]
    assert held(conn) == [("1111", "TWO"), ("2222", "TW")]
    assert out.warnings == []
