"""交易列表「期間依據」（出場日／進場日）與未實現損益：對齊券商報表的口徑。"""

from __future__ import annotations

from datetime import date

import pytest

from tj import trade_ops
from tj.core.pnl import unrealized_by_currency

NY = "America/New_York"


def _row(tid, opened, closed=None, status="CLOSED", **kw):
    base = {
        "trade_id": tid,
        "source": "ibkr",
        "account": "IBKR",
        "symbol": f"S{tid}",
        "name": None,
        "possible_duplicate": False,
        "status": status,
        "opened_at": opened,
        "closed_at": closed,
        "exchange_tz": NY,
    }
    return base | kw


ROWS = [
    # 去年買、今年賣：券商算今年已實現
    _row(1, "2025-11-03T15:00:00Z", "2026-02-03T15:00:00Z"),
    # 今年買、今年賣
    _row(2, "2026-03-02T15:00:00Z", "2026-03-20T15:00:00Z"),
    # 今年買、還沒賣（未實現）
    _row(3, "2026-04-01T15:00:00Z", None, status="OPEN"),
    # 去年買、還沒賣
    _row(4, "2025-05-01T15:00:00Z", None, status="OPEN"),
    # 去年買、去年賣
    _row(5, "2025-01-02T15:00:00Z", "2025-06-02T15:00:00Z"),
    # 紐約 12/31 晚上（UTC 已是 1/1）：出場日依交易所當地日期 → 算去年
    _row(6, "2025-12-01T15:00:00Z", "2026-01-01T02:00:00Z"),
]
Y26 = {"date_from": date(2026, 1, 1), "date_to": date(2026, 12, 31)}


def _ids(**kw):
    return {r["trade_id"] for r in trade_ops.filter_trades(ROWS, **kw)}


def test_open_basis_filters_by_entry_date():
    assert _ids(**Y26) == {2, 3}
    assert _ids(**Y26, date_basis="open") == {2, 3}


def test_close_basis_filters_closed_by_exit_and_keeps_all_open():
    assert _ids(**Y26, date_basis="close") == {1, 2, 3, 4}
    assert _ids(date_from=date(2025, 1, 1), date_to=date(2025, 12, 31), date_basis="close") == {
        3,
        4,
        5,
        6,
    }
    assert _ids(date_basis="close") == {1, 2, 3, 4, 5, 6}  # 沒有日期條件就全列


def test_exit_date_uses_exchange_local_date():
    assert trade_ops.trade_exit_date(ROWS[5]) == date(2025, 12, 31)
    assert trade_ops.trade_exit_date(ROWS[2]) is None  # 未平倉


def test_bad_basis_rejected():
    with pytest.raises(ValueError):
        trade_ops.filter_trades(ROWS, date_basis="settle")


def test_unrealized_by_currency():
    rows = [
        {
            "status": "OPEN",
            "currency": "USD",
            "symbol": "A",
            "market": "US",
            "quantity": 10,
            "entry_price": 100.0,
        },
        {
            "status": "OPEN",
            "currency": "USD",
            "symbol": "B",
            "market": "US",
            "quantity": 5,
            "entry_price": 20.0,
        },
        {
            "status": "OPEN",
            "currency": "USD",
            "symbol": "NOPX",
            "market": "US",
            "quantity": 1,
            "entry_price": 1.0,
        },
        {
            "status": "OPEN",
            "currency": "TWD",
            "symbol": "2330",
            "market": "TW",
            "quantity": 1000,
            "entry_price": 600.0,
        },
        {
            "status": "CLOSED",
            "currency": "USD",
            "symbol": "A",
            "market": "US",
            "quantity": 10,
            "entry_price": 50.0,
        },
    ]
    rows[0]["entry_fees"] = 1.0
    rows[1]["entry_fees"] = 0.5
    rows += [
        {  # 選擇權：1 口 × 乘數 100
            "status": "OPEN",
            "currency": "USD",
            "symbol": "OPT",
            "market": "US",
            "quantity": 1,
            "entry_price": 2.0,
            "multiplier": 100,
            "entry_fees": 1.0,
        },
        {  # 空單：賣 10 @ 50、收盤 40 → 賺 100 − 費用 1
            "status": "OPEN",
            "currency": "USD",
            "symbol": "S",
            "market": "US",
            "quantity": 10,
            "entry_price": 50.0,
            "direction": "SHORT",
            "entry_fees": 1.0,
        },
    ]
    last = {
        ("A", "US"): (date(2026, 12, 8), 120.0),
        ("B", "US"): (date(2026, 12, 5), 18.0),
        ("OPT", "US"): (date(2026, 12, 8), 3.0),
        ("S", "US"): (date(2026, 12, 8), 40.0),
        ("2330", "TW"): (date(2026, 12, 9), 1000.0),
    }
    out = unrealized_by_currency(rows, last)
    usd, twd = out["USD"], out["TWD"]
    assert usd.count == 4 and usd.no_price == ["NOPX"]
    # 已扣買進費用：1200+90+300−400、1001+100.5+201−499
    assert usd.market_value == pytest.approx(1190.0) and usd.cost == pytest.approx(803.5)
    assert usd.unrealized == pytest.approx(386.5)
    assert usd.as_of == date(2026, 12, 5)  # 最舊的收盤日
    assert twd.unrealized == pytest.approx(400_000.0)
