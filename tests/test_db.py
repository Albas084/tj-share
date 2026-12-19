import sqlite3
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import pytest

from tj import db
from tj.core.fees import TwFeeProfile, tw_cost
from tj.core.pnl import summarize
from tj.core.us_fees import UsFeeProfile, us_cost
from tj.models import FillInput
from tj.timeutil import from_utc_iso, to_utc_iso


def _m1_fills(fee_buy=855, fee_sell=884, tax=1860):
    return [
        FillInput("2026-11-27T01:30:00Z", "BUY", 1000, 600, fee=fee_buy),
        FillInput("2026-11-28T05:00:00Z", "SELL", 1000, 620, fee=fee_sell, tax=tax),
    ]


def test_init_db_creates_schema_and_is_idempotent(tmp_path: Path):
    conn = db.connect(tmp_path / "j.db")
    assert db.init_db(conn) == 16
    assert db.init_db(conn) == 16
    rows = conn.execute("SELECT version FROM schema_version ORDER BY version").fetchall()
    assert [r[0] for r in rows] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"schema_version", "accounts", "instruments", "trades", "fills"} <= tables
    assert {"tags", "trade_tags", "account_equity", "holding_snapshots"} <= tables


def test_m1_acceptance_net_pnl_16401_and_persists(tmp_path: Path):
    path = tmp_path / "data" / "journal.db"
    conn = db.connect(path)
    db.init_db(conn)
    db.add_trade_with_fills(conn, account="測試", symbol="2330", market="TW", fills=_m1_fills())
    rows = db.list_trades(conn)
    assert rows[0]["net_pnl"] == 16_401
    assert rows[0]["status"] == "CLOSED"
    conn.close()

    # 關掉重開，資料還在
    assert path.exists()
    conn2 = db.connect(path)
    db.init_db(conn2)
    rows = db.list_trades(conn2)
    assert len(rows) == 1
    assert rows[0]["net_pnl"] == 16_401
    assert rows[0]["gross_pnl"] == 20_000
    assert rows[0]["total_cost"] == 3_599


def test_auto_fees_flow_matches_acceptance(tmp_path: Path):
    """用費用模組自動帶入（預設四捨五入）→ 同樣得到 16401。"""
    prof = TwFeeProfile()
    buy = tw_cost("BUY", 600, 1000, prof, date(2026, 11, 27))
    sell = tw_cost("SELL", 620, 1000, prof, date(2026, 11, 28))
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    db.add_trade_with_fills(
        conn,
        account="測試",
        symbol="2330",
        market="TW",
        fills=_m1_fills(buy.fee, sell.fee, sell.tax),
    )
    assert db.list_trades(conn)[0]["net_pnl"] == 16_401


def test_open_trade_listed_without_pnl(tmp_path: Path):
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    db.add_trade_with_fills(
        conn,
        account="測試",
        symbol="0050",
        market="TW",
        asset_type="ETF",
        fills=_m1_fills()[:1],
    )
    row = db.list_trades(conn)[0]
    assert row["status"] == "OPEN"
    assert row["net_pnl"] is None
    assert row["asset_type"] == "ETF"


def test_invalid_trade_not_written(tmp_path: Path):
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    bad = [
        FillInput("2026-11-27T01:30:00Z", "BUY", 1000, 600),
        FillInput("2026-11-28T05:00:00Z", "SELL", 500, 620),
    ]
    with pytest.raises(ValueError):
        db.add_trade_with_fills(conn, account="測試", symbol="2330", market="TW", fills=bad)
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0


def test_short_first_rejected(tmp_path: Path):
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    fills = list(reversed(_m1_fills()))
    with pytest.raises(ValueError):
        db.add_trade_with_fills(conn, account="測試", symbol="2330", market="TW", fills=fills)


def test_foreign_keys_enabled(tmp_path: Path):
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO trades (account_id, instrument_id, direction) VALUES (999, 999, 'LONG')"
        )


MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def test_migration_002_upgrades_m1_db_without_data_loss(tmp_path: Path):
    """只套用 001 建出 M1 資料庫、用 M1 的欄位寫入一筆交易，再升級到 002。"""
    m1_dir = tmp_path / "m1_migrations"
    m1_dir.mkdir()
    (m1_dir / "001_init.sql").write_text(
        (MIGRATIONS / "001_init.sql").read_text(encoding="utf-8"), encoding="utf-8"
    )
    path = tmp_path / "journal.db"
    conn = db.connect(path)
    assert db.init_db(conn, m1_dir) == 1
    with conn:
        conn.execute("INSERT INTO accounts (name) VALUES ('測試')")
        conn.execute(
            "INSERT INTO instruments (symbol, market, currency) VALUES ('TEST', 'TW', 'TWD')"
        )
        conn.execute(
            "INSERT INTO trades (account_id, instrument_id, direction, status, setup_note)"
            " VALUES (1, 1, 'LONG', 'CLOSED', 'M1 舊資料')"
        )
        conn.executemany(
            "INSERT INTO fills (trade_id, account_id, instrument_id, executed_at, exchange_tz,"
            " side, quantity, price, currency, fee, tax, fx_to_twd)"
            " VALUES (1, 1, 1, ?, 'Asia/Taipei', ?, 1000, ?, 'TWD', ?, ?, ?)",
            [
                ("2026-11-27T01:30:00Z", "BUY", 600, 855, 0, None),  # fx 留空 → 應補成 1
                ("2026-11-28T05:00:00Z", "SELL", 620, 884, 1860, 1.0),
            ],
        )
    conn.close()

    conn = db.connect(path)
    assert db.init_db(conn) == 16
    versions = [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY 1")]
    assert versions == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16]
    assert conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 2
    row = db.list_trades(conn)[0]
    assert row["net_pnl"] == 16_401
    assert row["setup_note"] == "M1 舊資料"
    assert row["dividend"] == 0
    assert row["fx_buy"] == 1
    assert row["net_pnl_twd"] == 16_401
    assert row["fee_manual"] is False
    # 升級後可以照常寫入新格式
    db.add_trade_with_fills(
        conn, account="測試", symbol="TEST", market="TW", fills=_m1_fills(), dividend=100
    )
    assert db.list_trades(conn)[0]["return_pct_with_div"] is not None


def _us_fills(fx_buy=32.0, fx_sell=30.0, manual=True):
    return [
        FillInput(
            "2026-11-02T15:00:00Z", "BUY", 10, 100, fee=1.0, exchange_tz="America/New_York",
            currency="USD", fx_to_twd=fx_buy, fee_manual=manual,
        ),
        FillInput(
            "2026-11-20T20:00:00Z", "SELL", 10, 110, fee=1.0, other_cost=0.05,
            exchange_tz="America/New_York", currency="USD", fx_to_twd=fx_sell, fee_manual=manual,
        ),
    ]  # fmt: skip


def test_us_trade_manual_fees_and_fx(tmp_path: Path):
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    db.add_trade_with_fills(
        conn, account="IBKR", symbol="test", market="US", fills=_us_fills(), dividend=5
    )
    row = db.list_trades(conn)[0]
    assert row["currency"] == "USD"
    assert row["symbol"] == "TEST"
    assert row["fee_manual"] is True
    assert row["net_pnl"] == pytest.approx(97.95)  # 手動覆寫的費用被原樣使用
    assert row["net_pnl_twd"] == pytest.approx(936.5)
    assert row["dividend_twd"] == pytest.approx(150)  # 配息用賣出日匯率 30
    assert row["net_pnl_twd_with_div"] == pytest.approx(1086.5)
    stored = conn.execute("SELECT fee_manual, fx_to_twd FROM fills ORDER BY id").fetchall()
    assert [tuple(r) for r in stored] == [(1, 32.0), (1, 30.0)]

    # 台股一筆 + 美股一筆 → 分幣別合計、台幣總計
    db.add_trade_with_fills(conn, account="元大", symbol="TEST", market="TW", fills=_m1_fills())
    s = summarize(db.list_trades(conn))
    assert s.by_currency["TWD"].net_pnl == 16_401
    assert s.by_currency["USD"].net_pnl == pytest.approx(97.95)
    assert s.twd_net == pytest.approx(17_337.5)
    assert s.twd_net_with_dividend == pytest.approx(17_487.5)


def test_us_auto_fees_flow(tmp_path: Path):
    """用 us_cost 自動試算：小單觸發最低佣金。"""
    prof = UsFeeProfile()
    b, s = us_cost("BUY", 100, 10, prof), us_cost("SELL", 110, 10, prof)
    fills = _us_fills(manual=False)
    fills = [
        replace(fills[0], fee=float(b.broker_fees), other_cost=float(b.regulatory_fees)),
        replace(fills[1], fee=float(s.broker_fees), other_cost=float(s.regulatory_fees)),
    ]
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    db.add_trade_with_fills(conn, account="IBKR", symbol="TEST", market="US", fills=fills)
    row = db.list_trades(conn)[0]
    # 佣金 0.35 + 0.35；SEC 1100 × 0.0000278 = 0.03058 → 0.04；TAF 0.00166 → 0.01
    assert row["total_cost"] == pytest.approx(0.75)
    assert row["fee_manual"] is False


@pytest.mark.parametrize("fx", [None, 0.0])
def test_us_trade_requires_fx(tmp_path: Path, fx):
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    with pytest.raises(ValueError, match="匯率"):
        db.add_trade_with_fills(
            conn, account="IBKR", symbol="TEST", market="US", fills=_us_fills(fx_buy=fx)
        )
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0


def test_currency_mismatch_and_bad_market_rejected(tmp_path: Path):
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    with pytest.raises(ValueError):
        db.add_trade_with_fills(conn, account="x", symbol="TEST", market="TW", fills=_us_fills())
    with pytest.raises(ValueError):
        db.add_trade_with_fills(conn, account="x", symbol="TEST", market="HK", fills=_m1_fills())
    with pytest.raises(ValueError):
        db.add_trade_with_fills(
            conn, account="x", symbol="TEST", market="TW", fills=_m1_fills(), dividend=-1
        )


def test_timeutil_roundtrip():
    iso = to_utc_iso(datetime(2026, 11, 28, 9, 5))
    assert iso == "2026-11-28T01:05:00Z"
    assert from_utc_iso(iso).hour == 9


def test_with_div_uses_after_tax_dividend(tmp_path: Path):
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    fills = [
        FillInput("2026-11-27T01:30:00Z", "BUY", 1000, 100, fx_to_twd=1.0),
        FillInput("2026-11-28T05:00:00Z", "SELL", 1000, 100, fx_to_twd=1.0),
    ]
    tid = db.add_trade_with_fills(conn, account="測試", symbol="2330", market="TW", fills=fills)
    conn.execute("UPDATE trades SET dividend = 1000, dividend_tax = 300 WHERE id = ?", (tid,))
    r = db.list_trades(conn)[0]
    assert r["net_pnl_twd_with_div"] == r["net_pnl_twd"] + 700
    assert r["return_pct_with_div"] == pytest.approx(
        (r["net_pnl"] + 700) / r["cost_basis"], rel=1e-9
    )


def test_short_trade_entry_exit_and_risk(tmp_path: Path):
    conn = db.connect(tmp_path / "j.db")
    db.init_db(conn)
    fills = [
        FillInput("2026-11-23T15:00:00Z", "BUY", 10, 110, fx_to_twd=1.0),
        FillInput("2026-11-24T15:00:00Z", "SELL", 10, 100, fx_to_twd=1.0),
    ]
    tid = db.add_trade_with_fills(conn, account="測試", symbol="2330", market="TW", fills=fills)
    # 合成空單：先賣 110、後買回 100
    conn.execute(
        "UPDATE fills SET side = CASE side WHEN 'BUY' THEN 'SELL' ELSE 'BUY' END"
        " WHERE trade_id = ?",
        (tid,),
    )
    conn.execute("UPDATE trades SET direction = 'SHORT', planned_stop = 115 WHERE id = ?", (tid,))
    r = db.list_trades(conn)[0]
    assert r["entry_price"] == 110
    assert r["exit_price"] == 100
    assert r["initial_risk"] == 50
    assert r["closed_at"] == "2026-11-24T15:00:00Z"


def _leg(qty, price, fx):
    return {"quantity": qty, "price": price, "fx_to_twd": fx}


def test_leg_average_weights_by_quantity():
    # 分批：10@100（匯率 30）＋30@120（32）→ 40 股、均價 115、匯率 31.5
    legs = [_leg(10, 100, 30.0), _leg(30, 120, 32.0)]
    assert db.leg_quantity(legs) == 40
    assert db.leg_average(legs, "price") == pytest.approx(115)
    assert db.leg_average(legs, "fx_to_twd") == pytest.approx(31.5)


def test_leg_average_single_leg_is_exact():
    # 一開一平：原值直接回傳，不經乘除（浮點結果和舊版完全相同）
    legs = [_leg(0.0881, 123.45, 31.987)]
    assert db.leg_quantity(legs) == 0.0881
    assert db.leg_average(legs, "price") == 123.45
    assert db.leg_average(legs, "fx_to_twd") == 31.987


def test_leg_average_empty_or_missing():
    assert db.leg_quantity([]) is None
    assert db.leg_average([], "price") is None
    # 其中一筆匯率未知 → 均匯率也未知
    assert db.leg_average([_leg(10, 100, None), _leg(10, 110, 30.0)], "fx_to_twd") is None


def test_fee_source_label_imported_is_statement_not_manual():
    """對帳單匯入的費用顯示「對帳單」，不是「手動」；自己 key 的才分手動／試算。"""
    assert db.fee_source_label("ibkr", True) == "對帳單"
    assert db.fee_source_label("yuanta", True) == "對帳單"
    assert db.fee_source_label("manual", True) == "手動"
    assert db.fee_source_label("manual", False) == "試算"
