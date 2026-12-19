"""計畫欄位、帳戶權益快照、倉位 %／風險 %、自動檢查、帳戶篩選、匯出完整內容與遮罩。

只用假資料（代號 TEST／ZZZQ、虛構數字），不連網、不讀 data/。
"""

import json
from datetime import date

import pytest

from tj import db
from tj.core.plan import (
    EquitySnapshot,
    auto_flags,
    exact_amount,
    holding_days,
    pct_of_equity,
    pct_text,
    pick_snapshot,
)
from tj.core.review import REDACTED, scrub_text, weekly_stats, weekly_stats_by_account
from tj.export import review_input_for_week, write_review_input
from tj.models import FillInput

WEEK = "2026-W48"


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "j.db")
    db.init_db(c)
    yield c
    c.close()


def _add(conn, *, account="元大", symbol="TEST", qty=1000, buy_price=100.0, sell_price=110.0,
         stop=95.0, buy="2026-11-23T01:30:00Z", sell="2026-11-27T05:00:00Z", market="TW",
         fee=0.0, tax=0.0, fx_buy=None, fx_sell=None, **plan):  # fmt: skip
    us = market == "US"
    common = {
        "currency": "USD" if us else "TWD",
        "exchange_tz": "America/New_York" if us else "Asia/Taipei",
    }
    fills = [FillInput(buy, "BUY", qty, buy_price, fee=fee, fx_to_twd=fx_buy or 1.0, **common)]
    if sell is not None:
        fills.append(
            FillInput(
                sell, "SELL", qty, sell_price, fee=fee, tax=tax, fx_to_twd=fx_sell or 1.0, **common
            )  # fmt: skip
        )
    return db.add_trade_with_fills(
        conn, account=account, symbol=symbol, market=market, planned_stop=stop, fills=fills, **plan
    )


def _row(conn, tid):
    return next(r for r in db.list_trades(conn) if r["trade_id"] == tid)


# ---------------------------------------------------------------- 新欄位
def test_plan_fields_saved_on_create(conn):
    tid = _add(
        conn,
        planned_entry=99.5,
        planned_target=120,
        invalidation="跌破季線",
        planned_holding_days=10,
    )
    r = _row(conn, tid)
    assert r["planned_entry"] == 99.5
    assert r["planned_target"] == 120
    assert r["invalidation"] == "跌破季線"
    assert r["planned_holding_days"] == 10
    assert r["holding_days"] == 4  # 11/23 → 11/27


def test_plan_fields_updated_on_review(conn):
    tid = _add(conn)
    db.update_trade_review(
        conn,
        tid,
        planned_stop=95,
        planned_entry=101,
        planned_target=130,
        invalidation="  量縮跌破  ",
        planned_holding_days=3,
        emotion_entry=["HESITANT"],
        emotion_exit=["TIRED"],
        emotion_score=2,
        rating=4,
    )
    r = _row(conn, tid)
    assert (r["planned_entry"], r["planned_target"], r["invalidation"]) == (101, 130, "量縮跌破")
    assert r["planned_holding_days"] == 3
    assert r["emotion_entry"] == ["HESITANT"] and r["emotion_exit"] == ["TIRED"]
    assert (r["emotion_score"], r["rating"]) == (2, 4)
    assert r["flags"] == ["HOLDING_OVER_PLAN"]  # 持有 4 天 > 預計 3 天


@pytest.mark.parametrize(
    "kwargs", [{"planned_holding_days": -1}, {"planned_holding_days": 1.5}, {"planned_entry": -1}]
)
def test_plan_fields_invalid(conn, kwargs):
    tid = _add(conn)
    with pytest.raises(ValueError):
        db.update_trade_review(conn, tid, **kwargs)


# ---------------------------------------------------------------- 權益快照與 %
def test_exact_amount_no_float_noise():
    assert 1.1 * 3 != 3.3  # 浮點誤差存在
    assert exact_amount(1.1, 3) == 3.3
    assert exact_amount(100.05, 1000) == 100050.0
    assert exact_amount(None, 1) is None


def test_pick_snapshot_latest_on_or_before_entry():
    snaps = [
        EquitySnapshot("2026-11-01", 1_000_000, "TWD"),
        EquitySnapshot("2026-11-20", 2_000_000, "TWD"),
        EquitySnapshot("2026-11-25", 9_000_000, "TWD"),  # 進場後，不用
    ]
    assert pick_snapshot(snaps, date(2026, 11, 23)).equity == 2_000_000
    assert pick_snapshot(snaps, date(2026, 11, 20)).equity == 2_000_000  # 當天可用
    assert pick_snapshot(snaps, date(2026, 10, 31)) is None
    assert pick_snapshot([], date(2026, 11, 23)) is None


def test_pct_of_equity_currency_rules():
    twd = EquitySnapshot("2026-11-01", 1_000_000, "TWD")
    usd = EquitySnapshot("2026-11-01", 50_000, "USD")
    assert pct_of_equity(100_000, "TWD", twd) == pytest.approx(10.0)
    assert pct_of_equity(1_000, "USD", usd) == pytest.approx(2.0)
    assert pct_of_equity(1_000, "USD", twd, fx_to_twd=32) == pytest.approx(3.2)  # 換台幣
    assert pct_of_equity(100_000, "TWD", usd) is None  # 不猜匯率
    assert pct_of_equity(1_000, "USD", twd, fx_to_twd=None) is None
    assert pct_of_equity(1_000, "TWD", None) is None
    assert pct_text(None) == "無法計算"
    assert pct_text(1.234) == "1.23%"


def test_position_and_risk_pct_from_db(conn):
    db.create_account(conn, "元大")
    db.set_equity_snapshot(conn, "元大", "2026-11-01", 1_000_000, "TWD")
    tid = _add(conn)  # 1000 股 @100，停損 95 → 倉位 100,000、風險 5,000
    r = _row(conn, tid)
    assert r["position_value"] == 100_000
    assert r["position_pct"] == pytest.approx(10.0)
    assert r["risk_pct"] == pytest.approx(0.5)
    assert r["equity_snapshot"] == {"as_of": "2026-11-01", "equity": 1_000_000, "currency": "TWD"}


def test_no_snapshot_cannot_calculate(conn):
    tid = _add(conn)
    r = _row(conn, tid)
    assert r["position_pct"] is None and r["risk_pct"] is None
    assert r["equity_snapshot"] is None
    assert pct_text(r["position_pct"]) == "無法計算"
    # 只有進場後的快照 → 一樣無法計算
    db.set_equity_snapshot(conn, "元大", "2026-11-30", 1_000_000, "TWD")
    assert _row(conn, tid)["position_pct"] is None


def test_us_trade_with_twd_snapshot_uses_buy_fx(conn):
    db.create_account(conn, "IBKR-短期")
    db.set_equity_snapshot(conn, "IBKR-短期", "2026-11-01", 3_200_000, "TWD")
    tid = _add(conn, account="IBKR-短期", market="US", qty=100, buy_price=50, stop=45,
               fx_buy=32.0, fx_sell=31.0, buy="2026-11-23T15:00:00Z",
               sell="2026-11-24T20:00:00Z")  # fmt: skip
    r = _row(conn, tid)
    assert r["position_pct"] == pytest.approx(5000 * 32 / 3_200_000 * 100)  # 5%
    assert r["risk_pct"] == pytest.approx(500 * 32 / 3_200_000 * 100)  # 0.5%


def test_snapshot_upsert_list_delete_and_validation(conn):
    db.create_account(conn, "富邦")
    db.set_equity_snapshot(conn, "富邦", "2026-11-01", 100, "twd")
    db.set_equity_snapshot(conn, "富邦", "2026-11-01", 200, "TWD")  # 同日覆寫
    assert db.list_equity_snapshots(conn, "富邦") == [
        {"account": "富邦", "as_of": "2026-11-01", "equity": 200.0, "currency": "TWD"}
    ]
    for bad in (("2026/11/01", 1, "TWD"), ("2026-11-02", 0, "TWD"), ("2026-11-02", 1, "JPY")):
        with pytest.raises(ValueError):
            db.set_equity_snapshot(conn, "富邦", *bad)
    with pytest.raises(ValueError):
        db.set_equity_snapshot(conn, "不存在", "2026-11-01", 1, "TWD")
    db.delete_equity_snapshot(conn, "富邦", "2026-11-01")
    assert db.list_equity_snapshots(conn) == []


# ---------------------------------------------------------------- 帳戶上限與名稱
def test_account_limits_roundtrip_and_validation(conn):
    db.create_account(conn, "元大")
    db.update_account_limits(
        conn, "元大", max_risk_pct=1, max_position_pct=20, stop_tolerance_pct=0.5
    )
    a = db.list_accounts(conn)[0]
    assert (a["max_risk_pct"], a["max_position_pct"], a["stop_tolerance_pct"]) == (1, 20, 0.5)
    db.update_account_limits(conn, "元大")  # 全部清空
    a = db.list_accounts(conn)[0]
    assert (a["max_risk_pct"], a["max_position_pct"], a["stop_tolerance_pct"]) == (None, None, 0)
    with pytest.raises(ValueError):
        db.update_account_limits(conn, "元大", max_risk_pct=-1)
    with pytest.raises(ValueError):
        db.update_account_limits(conn, "元大", stop_tolerance_pct=101)


@pytest.mark.parametrize("name", ["12345678", "元大 9876543", "IBKR U1234-567", ""])
def test_account_name_rejects_account_numbers(conn, name):
    with pytest.raises(ValueError):
        db.create_account(conn, name)


def test_account_name_allows_categories(conn):
    for name in ("元大", "富邦", "IBKR-短期", "IBKR-長期"):
        db.create_account(conn, name)
    assert db.account_names(conn) == sorted(["元大", "富邦", "IBKR-短期", "IBKR-長期"])


# ---------------------------------------------------------------- 自動檢查
def _flags(**kw):
    base = {"direction": "LONG", "status": "CLOSED", "exit_price": 100, "planned_stop": 95}
    return auto_flags(**(base | kw))


def test_flag_stop_not_honored_with_tolerance():
    assert _flags() == []
    assert _flags(exit_price=95) == []  # 剛好停損價不算
    assert _flags(exit_price=94.9) == ["STOP_NOT_HONORED"]
    assert _flags(exit_price=94.9, stop_tolerance_pct=1) == []  # 95 × 0.99 = 94.05
    assert _flags(exit_price=94.0, stop_tolerance_pct=1) == ["STOP_NOT_HONORED"]
    assert _flags(exit_price=90, planned_stop=None) == []
    assert _flags(exit_price=90, status="OPEN") == []


def test_flag_risk_and_position_over_limit():
    assert _flags(risk_pct=1.5, max_risk_pct=1) == ["RISK_OVER_LIMIT"]
    assert _flags(risk_pct=1.0, max_risk_pct=1) == []
    assert _flags(risk_pct=None, max_risk_pct=1) == []  # 無法計算不標
    assert _flags(risk_pct=5, max_risk_pct=None) == []  # 沒設上限不標
    assert _flags(position_pct=30, max_position_pct=20) == ["POSITION_OVER_LIMIT"]
    assert _flags(position_pct=20, max_position_pct=20) == []


def test_flag_holding_over_plan():
    assert holding_days(date(2026, 11, 23), date(2026, 11, 27)) == 4
    assert _flags(holding=4, planned_holding_days=3) == ["HOLDING_OVER_PLAN"]
    assert _flags(holding=3, planned_holding_days=3) == []
    assert _flags(holding=None, planned_holding_days=3) == []
    assert _flags(status="OPEN", exit_price=None, holding=9, planned_holding_days=3) == []


def test_all_flags_from_db_and_weekly_counts(conn):
    db.create_account(conn, "元大")
    db.set_equity_snapshot(conn, "元大", "2026-11-01", 100_000, "TWD")
    db.update_account_limits(conn, "元大", max_risk_pct=2, max_position_pct=50)
    # 倉位 100% > 50%、風險 5% > 2%、出場 90 < 停損 95、持有 4 天 > 2 天
    t1 = _add(conn, sell_price=90, planned_holding_days=2)
    # 小部位：倉位 10%、風險 0.5%，正常出場
    t2 = _add(conn, qty=100, sell_price=105, buy="2026-11-24T01:30:00Z")
    assert _row(conn, t1)["flags"] == [
        "STOP_NOT_HONORED",
        "RISK_OVER_LIMIT",
        "POSITION_OVER_LIMIT",
        "HOLDING_OVER_PLAN",
    ]
    assert _row(conn, t2)["flags"] == []
    s = weekly_stats(db.list_trades(conn), WEEK)
    assert s.flags == {
        "STOP_NOT_HONORED": 1,
        "RISK_OVER_LIMIT": 1,
        "POSITION_OVER_LIMIT": 1,
        "HOLDING_OVER_PLAN": 1,
    }
    assert s.flagged_trades == 1


def test_followed_plan_self_report_unchanged_by_flags(conn):
    tid = _add(conn, sell_price=90)  # 自動標「沒守停損」
    db.update_trade_review(conn, tid, planned_stop=95, followed_plan="YES")
    r = _row(conn, tid)
    assert r["followed_plan"] == "YES"
    assert r["flags"] == ["STOP_NOT_HONORED"]


# ---------------------------------------------------------------- 帳戶篩選
def test_list_trades_account_filter_and_by_account_stats(conn):
    _add(conn, account="元大", sell_price=110)
    _add(conn, account="元大", sell_price=105)
    _add(conn, account="IBKR-長期", sell_price=90)
    assert {r["account"] for r in db.list_trades(conn, account="元大")} == {"元大"}
    assert len(db.list_trades(conn, account="元大")) == 2
    assert db.list_trades(conn, account="沒有這個") == []
    by = weekly_stats_by_account(db.list_trades(conn), WEEK)
    assert list(by) == ["IBKR-長期", "元大"]
    assert by["元大"].trade_count == 2
    assert by["元大"].r_sum == pytest.approx(3.0)  # 2R + 1R
    assert by["IBKR-長期"].r_sum == pytest.approx(-2.0)


def test_export_account_filter(conn, tmp_path):
    _add(conn, account="元大", symbol="TEST")
    _add(conn, account="IBKR-短期", symbol="ZZZQ")
    path = write_review_input(conn, WEEK, tmp_path, account="IBKR-短期")
    assert path.name == "review_input_2026-W48_IBKR-短期.json"
    data = json.loads(path.read_text("utf-8"))
    assert data["account_filter"] == "IBKR-短期"
    assert [t["symbol"] for t in data["trades"]] == ["ZZZQ"]
    assert data["by_account"] == {}


# ---------------------------------------------------------------- 匯出完整內容、金額一致
def test_export_complete_and_amounts_match_db(conn):
    db.create_account(conn, "元大")
    db.set_equity_snapshot(conn, "元大", "2026-11-01", 2_000_000, "TWD")
    db.update_account_limits(conn, "元大", max_risk_pct=1)
    tid = _add(conn, qty=1234, buy_price=100.05, sell_price=103.15, fee=175.87, tax=381.6,
               planned_entry=100, planned_target=120, invalidation="跌破 95",
               planned_holding_days=5, setup_note="突破")  # fmt: skip
    db.update_trade_review(
        conn,
        tid,
        planned_stop=95,
        planned_entry=100,
        planned_target=120,
        invalidation="跌破 95",
        planned_holding_days=5,
        exit_reason="TARGET",
        emotion_entry=["HESITANT"],
        emotion_exit=["CALM"],
        emotion_score=3,
        followed_plan="PARTIAL",
        rating=4,
        review="分批出場比較好",
        strategy_tags=["突破"],
    )
    row = _row(conn, tid)
    data = review_input_for_week(conn, WEEK)
    t = data["trades"][0]
    expected_keys = {
        "account", "symbol", "market", "asset_type", "currency", "direction", "status",
        "opened_at_local", "closed_at_local", "exchange_tz", "holding_days", "fills", "quantity",
        "entry_price", "exit_price", "gross_pnl", "total_cost", "net_pnl", "cost_basis",
        "dividend", "dividend_tax", "return_pct", "net_pnl_twd", "fx_note", "r",
        "initial_risk", "plan", "position_value",
        "position_pct", "risk_pct", "equity_snapshot", "account_limits", "flags", "flag_labels",
        "emotion_entry", "emotion_exit", "emotion_score", "rating", "followed_plan",
        "exit_reason", "setup_note", "review", "strategy_tags",
    }  # fmt: skip
    assert set(t) == expected_keys
    assert (t["account"], t["symbol"], t["market"]) == ("元大", "TEST", "TW")
    assert t["direction"] == "LONG"
    assert t["opened_at_local"] == "2026-11-23 09:30"
    assert t["closed_at_local"] == "2026-11-27 13:00"
    assert t["plan"] == {
        "planned_entry": 100,
        "planned_stop": 95,
        "planned_target": 120,
        "invalidation": "跌破 95",
        "planned_holding_days": 5,
    }
    assert (t["emotion_entry"], t["emotion_score"], t["rating"]) == (["HESITANT"], 3, 4)
    assert (t["followed_plan"], t["exit_reason"]) == ("PARTIAL", "TARGET")
    assert (t["setup_note"], t["review"]) == ("突破", "分批出場比較好")
    assert t["strategy_tags"] == ["突破"]
    # 金額與資料庫／list_trades 完全一致（不四捨五入）
    db_fills = conn.execute(
        "SELECT side, price, quantity, fee, tax, other_cost, fx_to_twd FROM fills"
        " WHERE trade_id = ? ORDER BY executed_at", (tid,)
    ).fetchall()  # fmt: skip
    for f, d in zip(t["fills"], db_fills, strict=True):
        assert (f["side"], f["price"], f["quantity"]) == (d["side"], d["price"], d["quantity"])
        assert (f["fee"], f["tax"], f["other_cost"]) == (d["fee"], d["tax"], d["other_cost"])
        assert f["fx_to_twd"] == d["fx_to_twd"]
    assert t["fills"][0]["amount"] == 123461.7  # 100.05 × 1234，十進位精確
    assert t["fills"][1]["amount"] == 127287.1  # 103.15 × 1234
    assert t["fills"][1]["tax"] == 381.6 and t["fills"][0]["fee"] == 175.87
    for k in ("gross_pnl", "total_cost", "net_pnl", "cost_basis", "initial_risk",
              "position_pct", "risk_pct", "net_pnl_twd"):  # fmt: skip
        assert t[k] == row[k], k
    assert t["r"] == row["r_multiple"]
    assert t["risk_pct"] == pytest.approx(5.05 * 1234 / 2_000_000 * 100)
    assert t["flags"] == []  # 0.31% < 1%
    # 寫成 JSON 再讀回來，數字不變
    assert json.loads(json.dumps(data))["trades"][0]["net_pnl"] == row["net_pnl"]


def test_export_contains_no_internal_account_columns(conn):
    db.create_account(conn, "元大")
    conn.execute("UPDATE accounts SET broker = '券商私密欄', note = '備註私密欄'")
    conn.commit()
    _add(conn)
    text = json.dumps(review_input_for_week(conn, WEEK), ensure_ascii=False)
    assert "券商私密欄" not in text and "備註私密欄" not in text


# ---------------------------------------------------------------- 識別資料遮罩
@pytest.mark.parametrize(
    ("raw", "n"),
    [
        ("我的身分證 A123456789 不要給", 1),
        ("帳號 98765432101 已確認", 1),
        ("寄到 someone@example.com 謝謝", 1),
        ("電話 0912-345-678", 1),
        ("電話 0912345678", 1),
        ("市話 02-2345-6789", 1),
        ("國際 +886 912 345 678", 1),
        ("A123456789、test@example.org、1234567", 3),
    ],
)
def test_scrub_text_patterns(raw, n):
    out, count = scrub_text(raw)
    assert count == n
    assert REDACTED in out
    for secret in ("A123456789", "98765432101", "someone@example.com", "345-678", "2345-6789"):
        assert secret not in out


@pytest.mark.parametrize(
    "safe",
    ["2330 突破 600 元", "停損 95.5、目標 120", "2026-11-23 09:30 進場", "AAPL 10 股", "+2.5R"],
)
def test_scrub_text_leaves_normal_text(safe):
    assert scrub_text(safe) == (safe, 0)


def test_export_redacts_identifiers_and_counts(conn, tmp_path):
    tid = _add(conn, setup_note="營業員說帳號 12345678901 有額度", invalidation="打 0912-345-678")
    db.update_trade_review(
        conn,
        tid,
        planned_stop=95,
        invalidation="打 0912-345-678",
        review="身分證 B223456789，信箱 me@example.com",
        strategy_tags=["突破", "A123456789"],
    )
    path = write_review_input(conn, WEEK, tmp_path)
    text = path.read_text("utf-8")
    for secret in ("12345678901", "0912-345-678", "B223456789", "me@example.com", "A123456789"):
        assert secret not in text, secret
    data = json.loads(text)
    assert data["redactions"]["count"] == 5
    t = data["trades"][0]
    assert t["setup_note"] == f"營業員說帳號 {REDACTED} 有額度"
    assert t["strategy_tags"] == [REDACTED, "突破"]  # 標籤依名稱排序
    # 資料庫原文不動
    assert "12345678901" in _row(conn, tid)["setup_note"]
