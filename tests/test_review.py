"""交易檢討：R multiple、情緒標籤、週統計、檢討輸入檔。"""

import json
import runpy
import sys
from datetime import date
from pathlib import Path

import pytest

from tj import db
from tj.core.review import (
    EMOTIONS,
    available_weeks,
    dump_emotions,
    initial_risk,
    parse_emotions,
    r_multiple,
    review_input,
    week_bounds,
    week_label,
    weekly_stats,
)
from tj.export import review_input_for_week, write_review_input
from tj.models import FillInput

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- R multiple
def test_initial_risk_from_stop():
    assert initial_risk(100, 95, 1000) == 5000


def test_initial_risk_override_wins():
    assert initial_risk(100, 95, 1000, override=1234) == 1234


@pytest.mark.parametrize("stop", [None, 0, 100, 105])
def test_initial_risk_missing_or_bad_stop_is_none(stop):
    assert initial_risk(100, stop, 1000) is None


def test_r_multiple():
    assert r_multiple(10_000, 5_000) == 2.0
    assert r_multiple(-2_500, 5_000) == -0.5
    assert r_multiple(100, None) is None
    assert r_multiple(None, 100) is None


# ---------------------------------------------------------------- 情緒
def test_emotions_roundtrip_ordered_and_deduped():
    s = dump_emotions(["GREED", "FOMO", "FOMO"])
    assert s == '["FOMO", "GREED"]'
    assert parse_emotions(s) == ["FOMO", "GREED"]
    assert dump_emotions([]) is None
    assert parse_emotions(None) == []


def test_unknown_emotion_rejected():
    with pytest.raises(ValueError):
        dump_emotions(["我很生氣"])


# ---------------------------------------------------------------- 週
def test_week_label_and_bounds():
    assert week_label(date(2026, 11, 30)) == "2026-W49"
    assert week_label(date(2026, 11, 29)) == "2026-W48"
    assert week_bounds("2026-W48") == (date(2026, 11, 23), date(2026, 11, 29))
    with pytest.raises(ValueError):
        week_bounds("2026-48")


def _row(day, r, fp, entry, review="有寫", status="CLOSED", exit_=()):
    return {
        "status": status,
        "closed_local_date": day,
        "closed_at": f"{day.isoformat()}T05:00:00Z" if day else None,
        "r_multiple": r,
        "followed_plan": fp,
        "emotion_entry": list(entry),
        "emotion_exit": list(exit_),
        "review": review,
        "symbol": "ZZZQ",
        "net_pnl": 123456.0,
    }


ROWS = [
    _row(date(2026, 11, 23), 2.0, "YES", ["CALM"], exit_=["CONFIDENT"]),
    _row(date(2026, 11, 24), -1.0, "NO", ["FOMO"], exit_=["FEAR"]),
    _row(date(2026, 11, 25), None, "PARTIAL", ["FOMO", "GREED"]),
    _row(date(2026, 11, 27), 0.5, "YES", [], review=""),
    _row(date(2026, 11, 30), 3.0, "YES", ["CALM"]),  # 下一週
    _row(None, None, None, [], status="OPEN"),  # 未平倉
]


def test_weekly_stats_hand_calculated():
    s = weekly_stats(ROWS, "2026-W48")
    assert s.trade_count == 4
    assert s.r_count == 3
    assert s.missing_r == 1
    assert s.r_sum == pytest.approx(1.5)
    assert s.expectancy_r == pytest.approx(0.5)
    assert (s.win_count, s.loss_count) == (2, 1)
    assert s.followed == {"YES": 2, "PARTIAL": 1, "NO": 1}
    assert s.followed_ratio == pytest.approx(0.5)
    assert s.mean_r_by_followed("YES") == pytest.approx(1.25)
    assert s.mean_r_by_followed("NO") == pytest.approx(-1.0)
    assert s.mean_r_by_followed("PARTIAL") is None
    assert s.emotions_entry["FOMO"].count == 2
    assert s.emotions_entry["FOMO"].mean_r == pytest.approx(-1.0)  # 沒有 R 的那筆不算平均
    assert s.emotions_entry["CALM"].mean_r == pytest.approx(2.0)
    assert s.emotions_entry["GREED"].mean_r is None
    assert s.emotions_exit["FEAR"].count == 1
    assert s.unreviewed == 1  # 第 4 筆：沒填情緒、沒寫檢討


def test_weekly_stats_empty_week():
    s = weekly_stats(ROWS, "2026-W40")
    assert s.trade_count == 0
    assert s.expectancy_r is None
    assert s.followed_ratio is None


def test_available_weeks():
    assert available_weeks(ROWS) == ["2026-W49", "2026-W48"]


TOP_KEYS = {
    "schema",
    "week",
    "week_start",
    "week_end",
    "account_filter",
    "note",
    "privacy",
    "redactions",
    "units",
    "counts",
    "r",
    "followed_plan",
    "flags",
    "emotions_entry",
    "emotions_exit",
    "by_account",
    "labels",
    "trades",
}


def test_review_input_structure_and_stats():
    data = review_input(weekly_stats(ROWS, "2026-W48"))
    assert set(data) == TOP_KEYS
    assert data["schema"] == "tj.weekly_review_input/2"
    assert "只描述過去，不是投資建議" in data["note"]
    assert data["counts"]["closed_trades"] == 4
    assert data["r"]["expectancy"] == 0.5
    assert data["r"]["median"] == 0.5
    assert data["followed_plan"]["ratio_yes"] == 0.5
    assert data["emotions_entry"]["FOMO"] == {"count": 2, "mean_r": -1.0}
    assert set(data["labels"]["emotions"]) == set(EMOTIONS)
    assert len(data["trades"]) == 4
    # Q15 修訂：標的與金額要送
    assert data["trades"][0]["symbol"] == "ZZZQ"
    assert data["trades"][0]["net_pnl"] == 123456.0
    assert data["redactions"] == {
        "count": 0,
        "by_category": {"names": 0, "euphemisms": 0, "pii": 0},
    }
    assert data["privacy"]["redact_list"].startswith("沒有禁用詞清單")


def test_new_emotions_hesitant_tired():
    assert EMOTIONS["HESITANT"] == "猶豫"
    assert EMOTIONS["TIRED"] == "疲累"
    assert parse_emotions(dump_emotions(["TIRED", "HESITANT", "CALM"])) == [
        "CALM",
        "HESITANT",
        "TIRED",
    ]


# ---------------------------------------------------------------- 資料庫
def _add(conn, *, symbol="TEST", buy="2026-11-23T01:30:00Z", sell="2026-11-24T05:00:00Z",
         stop=95.0, sell_price=110.0, account="測試", note=None, market="TW"):  # fmt: skip
    ccy = "USD" if market == "US" else "TWD"
    fx = 30.0 if market == "US" else 1.0
    tz = "America/New_York" if market == "US" else "Asia/Taipei"
    common = {"currency": ccy, "fx_to_twd": fx, "exchange_tz": tz}
    return db.add_trade_with_fills(
        conn,
        account=account,
        symbol=symbol,
        market=market,
        planned_stop=stop,
        setup_note=note,
        fills=[
            FillInput(buy, "BUY", 1000, 100.0, **common),
            FillInput(sell, "SELL", 1000, sell_price, **common),
        ],
    )


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "j.db")
    db.init_db(c)
    yield c
    c.close()


def test_list_trades_has_r_multiple(conn):
    _add(conn)
    row = db.list_trades(conn)[0]
    assert row["initial_risk"] == 5000
    assert row["r_multiple"] == pytest.approx(2.0)  # (110−100)×1000 / 5000
    assert row["closed_local_date"] == date(2026, 11, 24)
    assert row["emotion_entry"] == [] and row["strategy_tags"] == []


def test_no_stop_means_no_r(conn):
    _add(conn, stop=None)
    assert db.list_trades(conn)[0]["r_multiple"] is None


def test_update_review_roundtrip(conn):
    tid = _add(conn, stop=None)
    db.update_trade_review(
        conn,
        tid,
        planned_stop=90,
        exit_reason="TARGET",
        emotion_entry=["FOMO"],
        emotion_exit=["CALM", "CONFIDENT"],
        emotion_score=4,
        followed_plan="PARTIAL",
        rating=3,
        review="  出場太早  ",
        strategy_tags=["突破", " 突破 ", "財報"],
    )
    row = db.list_trades(conn)[0]
    assert row["r_multiple"] == pytest.approx(1.0)  # 10000 / (10×1000)
    assert row["exit_reason"] == "TARGET"
    assert row["emotion_entry"] == ["FOMO"]
    assert row["emotion_exit"] == ["CALM", "CONFIDENT"]
    assert (row["emotion_score"], row["followed_plan"], row["rating"]) == (4, "PARTIAL", 3)
    assert row["review"] == "出場太早"
    assert row["strategy_tags"] == ["突破", "財報"]
    assert db.list_tags(conn) == ["突破", "財報"]
    updated = conn.execute("SELECT updated_at FROM trades WHERE id = ?", (tid,)).fetchone()[0]
    assert updated.endswith("Z") and "T" in updated

    # 標籤 None = 不動；[] = 清空
    db.update_trade_review(conn, tid, planned_stop=90, strategy_tags=None)
    assert db.list_trades(conn)[0]["strategy_tags"] == ["突破", "財報"]
    db.update_trade_review(conn, tid, planned_stop=90, strategy_tags=[])
    row = db.list_trades(conn)[0]
    assert row["strategy_tags"] == []
    assert row["followed_plan"] is None  # 整組覆寫：沒傳的欄位清空


def test_initial_risk_override(conn):
    tid = _add(conn)
    db.update_trade_review(conn, tid, planned_stop=95, initial_risk_override=2500)
    assert db.list_trades(conn)[0]["r_multiple"] == pytest.approx(4.0)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"emotion_entry": ["生氣"]},
        {"followed_plan": "MAYBE"},
        {"exit_reason": "LUCK"},
        {"emotion_score": 6},
        {"rating": 0},
        {"planned_stop": -1},
    ],
)
def test_update_review_rejects_invalid_and_keeps_data(conn, kwargs):
    tid = _add(conn)
    db.update_trade_review(conn, tid, planned_stop=95, followed_plan="YES")
    with pytest.raises(ValueError):
        db.update_trade_review(conn, tid, **kwargs)
    assert db.list_trades(conn)[0]["followed_plan"] == "YES"


def test_update_review_unknown_trade(conn):
    with pytest.raises(ValueError):
        db.update_trade_review(conn, 999)


def test_sell_before_buy_rejected_in_db(conn):
    with pytest.raises(ValueError, match="早於"):
        _add(conn, buy="2026-11-24T05:00:00Z", sell="2026-11-23T01:30:00Z")
    assert db.list_trades(conn) == []


def test_us_close_uses_taipei_date_for_week(conn):
    # 紐約週五 16:00 收盤 = 台北週六 → 仍是同一個 ISO 週（W48）
    _add(conn, market="US", symbol="ZZZQ", buy="2026-11-23T15:00:00Z", sell="2026-11-27T21:00:00Z")
    row = db.list_trades(conn)[0]
    assert row["closed_local_date"] == date(2026, 11, 28)
    assert weekly_stats(db.list_trades(conn), "2026-W48").trade_count == 1


def test_export_file_full_content_and_stats(conn, tmp_path):
    tid = _add(conn, symbol="ZZZQ", account="富邦", note="突破前高", sell_price=123.45)
    db.update_trade_review(
        conn,
        tid,
        planned_stop=95,
        emotion_entry=["FOMO"],
        followed_plan="NO",
        review="出場太晚",
        strategy_tags=["突破"],
    )
    _add(conn, stop=None, buy="2026-11-25T01:30:00Z", sell="2026-11-26T05:00:00Z")
    path = write_review_input(conn, "2026-W48", tmp_path / "exports")
    assert path.name == "review_input_2026-W48.json"
    text = path.read_text(encoding="utf-8")
    for expected in ("ZZZQ", "TEST", "富邦", "測試", "突破前高", "出場太晚", "突破", "123.45"):
        assert expected in text, expected
    data = json.loads(text)
    assert data == review_input_for_week(conn, "2026-W48")
    assert data["counts"]["closed_trades"] == 2
    assert data["counts"]["missing_r"] == 1
    assert data["r"]["expectancy"] == pytest.approx(4.69)  # 23450 / 5000
    assert data["followed_plan"]["no"] == 1
    assert set(data["by_account"]) == {"富邦", "測試"}
    assert [p.name for p in path.parent.iterdir()] == [path.name]  # 沒留暫存檔


def test_export_script(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("TJ_DB_PATH", raising=False)
    c = db.connect(tmp_path / "journal.db")
    db.init_db(c)
    _add(c)
    c.close()
    monkeypatch.setattr(sys, "argv", ["x", "--week", "2026-W48"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(ROOT / "scripts" / "export_review_input.py"), run_name="__main__")
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "已匯出" in out
    assert "沒有禁用詞清單" in out
    data = json.loads((tmp_path / "exports" / "review_input_2026-W48.json").read_text("utf-8"))
    assert data["counts"]["closed_trades"] == 1


def test_export_script_bad_redact_list(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("TJ_DB_PATH", raising=False)
    bad = tmp_path / "redact.toml"
    bad.write_text(
        '[[names]]\ntext = "假名甲"\n[[names]]\ntext = "假名甲"\nreplace = "X"\n', "utf-8"
    )
    monkeypatch.setenv("TJ_REDACT_CONFIG", str(bad))
    db.init_db(db.connect(tmp_path / "journal.db"))
    monkeypatch.setattr(sys, "argv", ["x", "--week", "2026-W48"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(ROOT / "scripts" / "export_review_input.py"), run_name="__main__")
    assert exc.value.code == 1
    assert "禁用詞清單格式錯誤" in capsys.readouterr().err
    assert not (tmp_path / "exports").exists()


def test_export_script_bad_week(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("TJ_DB_PATH", raising=False)
    db.init_db(db.connect(tmp_path / "journal.db"))
    monkeypatch.setattr(sys, "argv", ["x", "--week", "nope"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(ROOT / "scripts" / "export_review_input.py"), run_name="__main__")
    assert exc.value.code == 1
