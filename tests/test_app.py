"""用 Streamlit AppTest 實際執行 app/Home.py（不開瀏覽器、不連網）。"""

from datetime import date
from pathlib import Path

from streamlit.testing.v1 import AppTest

from tj import db

APP = str(Path(__file__).resolve().parents[1] / "app" / "Home.py")


def _metric(at, prefix):
    return [m for m in at.metric if m.label.startswith(prefix)][0]


def _start(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    # 試算用六折：從專案設定檔複製一份改折扣
    fees = (Path(__file__).parents[1] / "config" / "fees.toml").read_text("utf-8")
    fees_file = tmp_path / "fees.toml"
    fees_file.write_text(fees.replace("fee_discount = 1.0", "fee_discount = 0.6"), "utf-8")
    monkeypatch.setenv("TJ_FEES_PATH", str(fees_file))
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    assert not at.exception
    at.date_input(key="buy_date").set_value(date(2026, 11, 2))
    at.date_input(key="sell_date").set_value(date(2026, 11, 20))
    at.run()
    return at


def test_home_saves_tw_trade_with_yuanta_fees(tmp_path, monkeypatch):
    at = _start(tmp_path, monkeypatch)
    daytrade = [cb for cb in at.checkbox if cb.label.startswith("現股當沖")][0]
    assert daytrade.value is False

    # 預設 1000 股 @600 → @620，元大折扣 0.6：買 513、賣 530、稅 1860 → 20000 − 2903 = 17097
    assert _metric(at, "買進手續費").value == "513"
    assert _metric(at, "賣出手續費").value == "530"
    at.button[0].click()
    at.run()
    assert not at.exception
    assert any("已儲存交易" in s.value for s in at.success)
    assert _metric(at, "TWD 已實現").value == "17,097"
    assert _metric(at, "已實現台幣總計").value == "17,097"
    assert (tmp_path / "journal.db").exists()


def test_home_plan_fields_and_account_filter(tmp_path, monkeypatch):
    at = _start(tmp_path, monkeypatch)
    at.number_input(key="entry_tw").set_value(598.0)
    at.number_input(key="target_tw").set_value(680.0)
    at.number_input(key="hold_days").set_value(5)
    at.text_input(key="invalidation").set_value("跌破月線")
    at.button[0].click()
    at.run()
    assert not at.exception
    at.text_input(key="account_tw").set_value("富邦")
    at.button[0].click()
    at.run()
    assert not at.exception
    at.text_input(key="account_tw").set_value("9A8 1234567")  # 像帳號 → 拒絕
    at.button[0].click()
    at.run()
    assert any("帳號" in e.value for e in at.error)

    conn = db.connect(tmp_path / "journal.db")
    rows = db.list_trades(conn)
    conn.close()
    assert len(rows) == 2
    first = rows[-1]
    assert (first["planned_entry"], first["planned_target"]) == (598.0, 680.0)
    assert (first["planned_holding_days"], first["invalidation"]) == (5, "跌破月線")
    assert first["flags"] == ["HOLDING_OVER_PLAN"]  # 11/2 → 11/20 = 18 天 > 5 天

    assert at.selectbox(key="home_acct_filter").options == ["（全部帳戶）", "元大", "富邦"]
    at.selectbox(key="home_acct_filter").set_value("富邦")
    at.run()
    assert not at.exception
    assert len(at.dataframe[0].value) == 1
    assert "（1 筆" in _metric(at, "TWD 已實現").label


def test_home_us_trade_requires_fx_then_saves(tmp_path, monkeypatch):
    at = _start(tmp_path, monkeypatch)
    at.selectbox(key="market").set_value("US")
    at.run()
    assert not at.exception
    # 預設 10 股 @100：小單 → 最低佣金 0.35＋清算 0.00＋交易所 10 × 0.003（無歷史 → 設定檔估計值）
    assert _metric(at, "買進券商費用").value == "0.38"
    assert any("設定檔估計值" in c.value for c in at.caption)

    # 股息再投資：最低佣金 = min(0.35, 1000 × 0.1% = 1.00) = 0.35 → 金額不變，明細標示規則
    at.checkbox(key="drip").check()
    at.run()
    assert any("股息再投資最低佣金取低" in c.value for c in at.caption)
    assert _metric(at, "買進券商費用").value == "0.38"
    at.checkbox(key="drip").uncheck()
    at.run()

    at.button[0].click()  # 匯率未填 → 不能存
    at.run()
    assert any("匯率" in e.value for e in at.error)

    # 手動覆寫費用＋填匯率
    at.checkbox(key="override").check()
    at.run()
    at.number_input(key="fx_buy").set_value(32.0)
    at.number_input(key="fx_sell").set_value(30.0)
    at.number_input(key="ov_us_buy_fee").set_value(1.0)
    at.number_input(key="ov_us_sell_fee").set_value(1.0)
    at.number_input(key="ov_us_sell_other").set_value(0.05)
    at.run()
    at.button[0].click()
    at.run()
    assert not at.exception
    assert any("已儲存交易" in s.value for s in at.success)
    assert _metric(at, "USD 已實現").value == "97.95"
    assert _metric(at, "已實現台幣總計").value == "936"  # 936.5 顯示到元（Python 銀行家捨入）


def test_home_list_filter_dup_and_batch_delete(tmp_path, monkeypatch):
    """列表：來源／標的欄、只看可能重複、全選篩選結果 → 刪除勾選 → 確認（含自動備份）。"""
    from tj.models import FillInput

    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("TJ_DB_PATH", raising=False)
    conn = db.connect(tmp_path / "journal.db")
    db.init_db(conn)
    ids = [
        db.add_trade_with_fills(
            conn,
            account="元大",
            symbol=sym,
            market="TW",
            fills=[FillInput("2026-11-02T02:00:00Z", "BUY", 1000, 50, fx_to_twd=1.0)],
        )
        for sym in ("2330", "0050")
    ]
    with conn:
        conn.execute("UPDATE instruments SET name = '台積電' WHERE symbol = '2330'")
    db.set_possible_duplicate(conn, [ids[0]], True)
    conn.close()

    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    assert not at.exception
    at.checkbox(key="home_dup_only").check()
    at.run()
    assert "全選目前篩選結果（1 筆）" in [c.label for c in at.checkbox]
    at.checkbox(key="home_select_all").check()
    at.run()
    at.button(key="home_delete").click()
    at.run()
    assert not at.exception
    warn = " ".join(w.value for w in at.warning)
    assert "將刪除 1 筆交易（手動 1；帳戶：元大 1）" in warn
    assert any("2330 台積電" in t.value and "可能重複" in t.value for t in at.text)
    at.button(key="home_delete_confirm").click()
    at.run()
    assert not at.exception
    assert any("已刪除 1 筆交易" in s.value for s in at.success)
    assert len(list((tmp_path / "backups" / "pre-delete").glob("journal-*.db"))) == 1
    conn = db.connect(tmp_path / "journal.db")
    assert [r["label"] for r in db.list_trades(conn)] == ["0050"]
    conn.close()
