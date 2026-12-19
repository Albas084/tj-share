"""用 Streamlit AppTest 執行檢討頁（不開瀏覽器、不連網）。"""

import json
from datetime import date
from pathlib import Path

from streamlit.testing.v1 import AppTest

from tj import db
from tj.models import FillInput

PAGE = str(Path(__file__).resolve().parents[1] / "app" / "pages" / "1_交易檢討.py")


def _seed(path: Path) -> int:
    conn = db.connect(path)
    db.init_db(conn)
    tid = db.add_trade_with_fills(
        conn,
        account="測試",
        symbol="TEST",
        market="TW",
        planned_stop=95,
        fills=[
            FillInput("2026-11-23T01:30:00Z", "BUY", 1000, 100.0),
            FillInput("2026-11-24T05:00:00Z", "SELL", 1000, 110.0),
        ],
    )
    conn.close()
    return tid


def test_review_page_empty_db(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    at = AppTest.from_file(PAGE, default_timeout=30)
    at.run()
    assert not at.exception
    assert any("還沒有交易紀錄" in i.value for i in at.info)


def test_review_page_save_and_export(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    tid = _seed(tmp_path / "journal.db")
    at = AppTest.from_file(PAGE, default_timeout=30)
    at.run()
    assert not at.exception

    at.multiselect(key=f"emo_in_{tid}").set_value(["FOMO"])
    at.radio(key=f"fp_{tid}").set_value("NO")
    at.text_input(key=f"tags_{tid}").set_value("突破，財報")
    at.text_area(key=f"rev_{tid}").set_value("追高")
    at.button(key="save_review").click()
    at.run()
    assert not at.exception
    assert any("已儲存" in s.value for s in at.success)

    conn = db.connect(tmp_path / "journal.db")
    row = db.list_trades(conn)[0]
    conn.close()
    assert row["emotion_entry"] == ["FOMO"]
    assert row["followed_plan"] == "NO"
    assert row["strategy_tags"] == ["突破", "財報"]
    assert row["review"] == "追高"

    metrics = {m.label: m.value for m in at.metric}
    assert metrics["平倉筆數"] == "1"
    assert metrics["期望值（R）"] == "+2.00R"
    assert metrics["遵守計畫比例"] == "0%"
    assert metrics["未填檢討"] == "0"

    at.button(key="export_review").click()
    at.run()
    assert not at.exception
    out = tmp_path / "exports" / "review_input_2026-W48.json"
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["followed_plan"]["no"] == 1
    assert data["emotions_entry"] == {"FOMO": {"count": 1, "mean_r": 2.0}}
    assert data["trades"][0]["symbol"] == "TEST"  # Q15 修訂：完整內容
    assert data["trades"][0]["review"] == "追高"


def test_review_page_plan_fields_flags_and_no_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    tid = _seed(tmp_path / "journal.db")
    at = AppTest.from_file(PAGE, default_timeout=30)
    at.run()
    assert not at.exception
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["倉位占帳戶"] == "無法計算"
    assert metrics["單筆風險占帳戶"] == "無法計算"
    assert metrics["持有天數"] == "1 天"

    at.number_input(key=f"entry_{tid}").set_value(99.0)
    at.number_input(key=f"target_{tid}").set_value(120.0)
    at.number_input(key=f"stop_{tid}").set_value(111.0)  # 出場 110 < 停損 111 → 沒守停損
    at.number_input(key=f"hold_{tid}").set_value(0)
    at.text_input(key=f"inval_{tid}").set_value("跌破 95")
    at.multiselect(key=f"emo_in_{tid}").set_value(["HESITANT", "TIRED"])
    at.selectbox(key=f"score_{tid}").set_value(4)
    at.selectbox(key=f"rating_{tid}").set_value(2)
    at.button(key="save_review").click()
    at.run()
    assert not at.exception

    conn = db.connect(tmp_path / "journal.db")
    row = db.list_trades(conn)[0]
    conn.close()
    assert (row["planned_entry"], row["planned_target"], row["invalidation"]) == (
        99.0,
        120.0,
        "跌破 95",
    )
    assert row["emotion_entry"] == ["HESITANT", "TIRED"]
    assert (row["emotion_score"], row["rating"]) == (4, 2)
    assert row["flags"] == ["STOP_NOT_HONORED"]

    at.run()  # 重新整理後顯示標記
    assert any("沒守停損" in w.value for w in at.warning)
    assert {m.label: m.value for m in at.metric}["有自動檢查標記"] == "1"


def test_review_page_account_filter(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    _seed(tmp_path / "journal.db")
    conn = db.connect(tmp_path / "journal.db")
    db.add_trade_with_fills(
        conn,
        account="IBKR-長期",
        symbol="ZZZQ",
        market="TW",
        planned_stop=95,
        fills=[
            FillInput("2026-11-23T01:30:00Z", "BUY", 1000, 100.0),
            FillInput("2026-11-25T05:00:00Z", "SELL", 1000, 90.0),
        ],
    )
    conn.close()
    at = AppTest.from_file(PAGE, default_timeout=30)
    at.run()
    assert not at.exception
    assert len(at.selectbox(key="trade_pick").options) == 2
    assert {m.label: m.value for m in at.metric}["平倉筆數"] == "2"

    at.selectbox(key="acct_filter").set_value("IBKR-長期")
    at.run()
    assert not at.exception
    opts = at.selectbox(key="trade_pick").options
    assert len(opts) == 1 and "ZZZQ" in opts[0]
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["平倉筆數"] == "1"
    assert metrics["期望值（R）"] == "-2.00R"

    at.button(key="export_review").click()
    at.run()
    out = tmp_path / "exports" / "review_input_2026-W48_IBKR-長期.json"
    data = json.loads(out.read_text(encoding="utf-8"))
    assert [t["symbol"] for t in data["trades"]] == ["ZZZQ"]


ACCOUNT_PAGE = str(Path(__file__).resolve().parents[1] / "app" / "pages" / "2_帳戶設定.py")


def test_account_page_limits_and_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    at = AppTest.from_file(ACCOUNT_PAGE, default_timeout=30)
    at.run()
    assert not at.exception
    assert any("還沒有帳戶" in i.value for i in at.info)

    at.text_input(key="new_account_name").set_value("12345678")  # 像帳號 → 拒絕
    at.button(key="add_account").click()
    at.run()
    assert any("帳號" in e.value for e in at.error)

    at.text_input(key="new_account_name").set_value("IBKR-短期")
    at.button(key="add_account").click()
    at.run()
    assert not at.exception
    assert any("已新增" in s.value for s in at.success)

    at.number_input(key="max_risk_IBKR-短期").set_value(1.0)
    at.number_input(key="max_pos_IBKR-短期").set_value(25.0)
    at.button(key="save_limits").click()
    at.run()
    assert not at.exception

    at.date_input(key="eq_date_IBKR-短期").set_value(date(2026, 11, 1))
    at.number_input(key="eq_amt_IBKR-短期").set_value(50000.0)
    at.selectbox(key="eq_ccy_IBKR-短期").set_value("USD")
    at.button(key="save_equity").click()
    at.run()
    assert not at.exception

    conn = db.connect(tmp_path / "journal.db")
    acct = db.list_accounts(conn)[0]
    snaps = db.list_equity_snapshots(conn)
    conn.close()
    assert (acct["name"], acct["max_risk_pct"], acct["max_position_pct"]) == ("IBKR-短期", 1, 25)
    assert snaps == [
        {"account": "IBKR-短期", "as_of": "2026-11-01", "equity": 50000.0, "currency": "USD"}
    ]
