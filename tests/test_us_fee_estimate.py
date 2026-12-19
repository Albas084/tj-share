"""手動輸入美股交易的費用估算：資料庫歷史平均＋拆解文字（合成資料）。"""

from dataclasses import replace
from decimal import Decimal

from tj import db
from tj.core.us_fee_estimate import breakdown_text, ibkr_exchange_history, ibkr_fee_samples
from tj.core.us_fees import UsFeeProfile, us_cost, us_estimate
from tj.models import FillInput

P = UsFeeProfile()
NY = "America/New_York"


def _actual(side, price, qty, eps=0.002):
    return float(us_cost(side, price, qty, replace(P, exchange_per_share=eps)).total)


def _fill(side, qty, price, fee, eid, source="ibkr", day="2026-01-05"):
    return FillInput(
        executed_at=f"{day}T15:00:00Z",
        side=side,
        quantity=qty,
        price=price,
        fee=fee,
        exchange_tz=NY,
        currency="USD",
        fx_to_twd=32.0,
        source=source,
        external_id=eid,
        fee_manual=source != "manual",
    )


def _conn(tmp_path):
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    return conn


def test_no_history_falls_back(tmp_path):
    conn = _conn(tmp_path)
    h = ibkr_exchange_history(conn, P)
    assert h.per_share is None and h.samples == 0
    est = us_estimate("BUY", 20.0, 1000, P, history=h)
    assert est.exchange_source == "fallback"
    assert est.cost.exchange == Decimal("3.00")
    assert "設定檔估計值" in breakdown_text(est)


def test_history_from_imported_ibkr_fills(tmp_path):
    conn = _conn(tmp_path)
    buy_fee = _actual("BUY", 50.0, 1000)
    sell_fee = _actual("SELL", 55.0, 400)
    # 一筆 1000 股成交被拆成兩筆 fills（雜湊、雜湊#2，分屬兩筆交易）：要加總還原
    db.add_trade_with_fills(
        conn,
        account="IBKR",
        symbol="TEST",
        market="US",
        fills=[_fill("BUY", 600, 50.0, round(buy_fee * 0.6, 6), "h1")],
    )
    db.add_trade_with_fills(
        conn,
        account="IBKR",
        symbol="TEST",
        market="US",
        fills=[
            _fill("BUY", 400, 50.0, round(buy_fee * 0.4, 6), "h1#2"),
            _fill("SELL", 400, 55.0, sell_fee, "h2", day="2026-01-06"),
        ],
    )
    # 手動輸入的不算
    db.add_trade_with_fills(
        conn,
        account="IBKR",
        symbol="TEST",
        market="US",
        fills=[_fill("BUY", 100, 10.0, 99.0, None, source="manual")],
    )
    assert len(ibkr_fee_samples(conn)) == 2
    h = ibkr_exchange_history(conn, P)
    assert h.samples == 2
    assert h.per_share == Decimal("0.002000")
    est = us_estimate("BUY", 20.0, 500, P, history=h)
    assert est.exchange_source == "history"
    assert est.cost.exchange == Decimal("1.00")
    text = breakdown_text(est)
    assert "歷史平均（2 筆" in text and "佣金 $1.75（規則）" in text


def test_breakdown_drip_and_sell():
    est = us_estimate("BUY", 100.0, 0.5, P, drip=True)
    assert "佣金 $0.05（規則：股息再投資最低佣金取低）" in breakdown_text(est)
    sell = us_estimate("SELL", 50.0, 1000, P)
    assert "監管費" in breakdown_text(sell)
