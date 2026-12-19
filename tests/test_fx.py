"""央行新台幣對美元收盤匯率：解析、假日回補、缺檔、匯入查匯率、補登。

全部不連網：用合成的 HTML（仿央行列表頁結構）與合成 CSV。
"""

from __future__ import annotations

import importlib.util
import sqlite3
from datetime import date, datetime
from pathlib import Path

import pytest

from tj import db
from tj.core import fx
from tj.importers.run import format_report, run_import

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def cbc_page(rows: list[tuple[str, str]]) -> str:
    """仿央行 lp-645-1 列表頁（只留表格相關結構）。"""
    body = "".join(
        f'<tr>\n<td data-th="標題(日期)"><span>{d}</span></td>\n'
        f'<td data-th="NTD/USD"><span>{r}</span></td>\n</tr>\n'
        for d, r in rows
    )
    return (
        '<html><body><section class="lp"><p>新臺幣對美元銀行間成交之收盤匯率</p>'
        '<table class="rwd-table"><tr><th>標題(日期)</th><th>NTD/USD</th></tr>'
        f"{body}</table></section></body></html>"
    )


def write_csv(path: Path, rates: dict[str, float]) -> Path:
    fx.write_fx_csv(
        path,
        {date.fromisoformat(k): v for k, v in rates.items()},
        fetched_at=datetime(2026, 12, 2, 7, 40),
        url=fx.CBC_LIST_URL,
    )
    return path


# ------------------------------------------------------------------ 解析與 CSV
def test_parse_cbc_html_skips_bad_rows():
    html = cbc_page(
        [
            ("2024/03/05", "31.612"),
            ("2024/03/04", "31.6"),
            ("2024/03/01", "abc"),
            ("2024/2/29", "3"),
        ]
    )
    assert fx.parse_cbc_html(html) == {date(2024, 3, 5): 31.612, date(2024, 3, 4): 31.6}
    assert fx.parse_cbc_html("<html>改版了</html>") == {}


def test_csv_round_trip_header_and_errors(tmp_path):
    p = write_csv(tmp_path / "fx" / "usd_twd_cbc.csv", {"2024-03-05": 31.612, "2024-03-04": 31.6})
    text = p.read_text(encoding="utf-8")
    assert "# 網址：https://www.cbc.gov.tw/" in text
    assert "# 筆數：2（2024-03-04 ～ 2024-03-05）" in text
    assert "# 抓取時間：2026-12-02T07:40:00" in text
    t = fx.read_fx_csv(p)
    assert t.rates == {date(2024, 3, 4): 31.6, date(2024, 3, 5): 31.612}
    assert not list(p.parent.glob(".fx-*"))  # 沒有殘留暫存檔

    bad = tmp_path / "bad.csv"
    bad.write_text("date,rate\n2024-03-05,abc\n", encoding="utf-8")
    with pytest.raises(ValueError, match="第 2 列"):
        fx.read_fx_csv(bad)


def test_missing_file():
    assert fx.load_fx_table(Path("/不存在/usd_twd_cbc.csv")) is None
    with pytest.raises(FileNotFoundError):
        fx.read_fx_csv(Path("/不存在/usd_twd_cbc.csv"))


# ------------------------------------------------------------------ 查詢與假日回補
def test_lookup_exact_carried_and_limits():
    t = fx.FxTable({date(2024, 3, 1): 31.5, date(2024, 3, 4): 31.6})
    q = t.lookup("2024-03-04")
    assert (q.rate, q.carried, q.source) == (31.6, False, fx.FX_SOURCE_CBC)
    q = t.lookup(date(2024, 3, 3))  # 週日 → 沿用週五
    assert (q.rate, q.rate_date, q.carried, q.source) == (
        31.5,
        date(2024, 3, 1),
        True,
        fx.FX_SOURCE_CBC_CARRIED,
    )
    assert t.lookup("2024-02-29") is None  # 早於匯率檔
    assert t.lookup("2024-03-20") is None  # 超過最多沿用天數（匯率檔過期）
    assert fx.fx_source_label(None) == "手動輸入"
    assert fx.fx_source_label("CBC_CARRIED", "2024-03-01") == "央行收盤匯率（沿用 2024-03-01）"


# ------------------------------------------------------------------ 抓取腳本（假回應）
def test_collect_incremental_and_since():
    mod = _load_script("fetch_fx_cbc")
    pages = {
        1: cbc_page([("2024/03/05", "31.7"), ("2024/03/04", "31.6")]),
        2: cbc_page([("2024/03/01", "31.5"), ("2024/02/29", "31.4")]),
        3: cbc_page([("2024/02/28", "31.3")]),
    }
    calls: list[int] = []

    def fake(p):
        calls.append(p)
        return pages.get(p, "<html>沒有更多資料</html>")

    new = mod.collect(date(2024, 2, 29), {}, fake, sleep=lambda s: None)
    assert sorted(new) == [date(2024, 2, 29), date(2024, 3, 1), date(2024, 3, 4), date(2024, 3, 5)]
    assert calls == [1, 2, 3]  # 第 3 頁出現 since 之前的日期才停

    calls.clear()
    existing = {date(2024, 3, 4): 31.6, date(2024, 3, 1): 31.5}
    new = mod.collect(date(2024, 2, 1), existing, fake, sleep=lambda s: None)
    assert new == {date(2024, 3, 5): 31.7, date(2024, 2, 29): 31.4, date(2024, 2, 28): 31.3}

    with pytest.raises(mod.FetchError):
        mod.collect(date(2024, 1, 1), {}, lambda p: "<html></html>", sleep=lambda s: None)


def test_fetch_failure_keeps_existing_csv(tmp_path, monkeypatch):
    mod = _load_script("fetch_fx_cbc")
    p = write_csv(tmp_path / "usd_twd_cbc.csv", {"2024-03-04": 31.6})
    before = p.read_bytes()

    def boom(page, **kw):
        raise mod.FetchError("連線失敗")

    monkeypatch.setattr(mod, "fetch_page", boom)
    assert mod.main(["--out", str(p), "--delay", "0"]) == 1
    assert p.read_bytes() == before


def test_fetch_main_merges_new_dates(tmp_path, monkeypatch):
    mod = _load_script("fetch_fx_cbc")
    p = write_csv(tmp_path / "usd_twd_cbc.csv", {"2024-03-04": 31.6})
    page = cbc_page([("2024/03/05", "31.7"), ("2024/03/04", "31.6")])
    monkeypatch.setattr(
        mod, "fetch_page", lambda page_no, **kw: page if page_no == 1 else "<html></html>"
    )
    assert mod.main(["--out", str(p), "--since", "2024-03-01", "--delay", "0"]) == 0
    assert fx.read_fx_csv(p).rates == {date(2024, 3, 4): 31.6, date(2024, 3, 5): 31.7}


# ------------------------------------------------------------------ 匯入與補登
ACCT = "U0000000"
TRADES_HDR = (
    "Trades,Header,DataDiscriminator,Asset Category,Currency,Account,Symbol,Date/Time,"
    "Quantity,T. Price,C. Price,Proceeds,Comm/Fee,Basis,Realized P/L,MTM P/L,Code"
)


def trade(sym, when, qty, price, fee, code="O"):
    proceeds = -float(qty) * float(price)
    return (
        f'Trades,Data,Order,Stocks,USD,{ACCT},{sym},"{when}",{qty},{price},{price},'
        f"{proceeds},{-fee},{-proceeds},0,0,{code}"
    )


def statement(*lines: str) -> str:
    return (
        "\n".join(
            [
                "Statement,Header,Field Name,Field Value",
                "Statement,Data,BrokerName,Interactive Brokers LLC",
                TRADES_HDR,
                *lines,
                "Codes,Header,Code,Meaning,Code (Cont.),Meaning (Cont.)",
                "Codes,Data,O,Opening Trade,,",
            ]
        )
        + "\n"
    )


# 3/1（週五）臺灣有匯率；3/4 臺灣缺值（假設休市）→ 沿用 3/1；
# 賣出在紐約 3/5 20:00（UTC 已是 3/6）→ 要用 3/5 的匯率，不是 3/6
RATES = {"2024-03-01": 31.5, "2024-03-05": 31.7, "2024-03-06": 99.0}
TRADES = (
    trade("AAA", "2024-03-01, 10:00:00", 100, 10, 1.0),
    trade("BBB", "2024-03-04, 10:00:00", 10, 50, 1.0),
    trade("AAA", "2024-03-05, 20:00:00", -100, 12, 1.0, code="C"),
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path / "data"))
    dbp = tmp_path / "data" / "journal.db"
    conn = db.connect(dbp)
    db.init_db(conn)
    conn.close()
    src = tmp_path / "imports" / "ibkr.csv"
    src.parent.mkdir()
    src.write_text(statement(*TRADES), encoding="utf-8")
    fx_csv = write_csv(tmp_path / "data" / "fx" / "usd_twd_cbc.csv", RATES)
    return dbp, src, fx_csv


def _fills(dbp: Path) -> list[sqlite3.Row]:
    conn = db.connect(dbp)
    try:
        return conn.execute(
            "SELECT f.*, i.symbol FROM fills f JOIN instruments i ON i.id = f.instrument_id"
            " ORDER BY f.executed_at"
        ).fetchall()
    finally:
        conn.close()


def test_import_looks_up_rate_by_local_trade_date(env):
    dbp, src, fx_csv = env
    rep = run_import(src, account="IBKR", commit=True, db_path=dbp, fx_csv=fx_csv)
    got = [
        (r["symbol"], r["side"], r["fx_to_twd"], r["fx_source"], r["fx_date"]) for r in _fills(dbp)
    ]
    assert got == [
        ("AAA", "BUY", 31.5, "CBC", "2024-03-01"),
        ("BBB", "BUY", 31.5, "CBC_CARRIED", "2024-03-01"),
        ("AAA", "SELL", 31.7, "CBC", "2024-03-05"),
    ]
    assert "匯率檔 3 筆" in format_report(rep)
    conn = db.connect(dbp)
    try:
        rows = {r["symbol"]: r for r in db.list_trades(conn)}
    finally:
        conn.close()
    aaa = rows["AAA"]
    assert aaa["net_pnl_twd"] == pytest.approx((1200 - 1) * 31.7 - (1000 + 1) * 31.5)
    assert aaa["fx_note"] == "買：央行收盤匯率；賣：央行收盤匯率"
    assert rows["BBB"]["fx_note"] == "買：央行收盤匯率（沿用 2024-03-01）"


def test_import_without_fx_file_leaves_blank(env):
    dbp, src, _ = env
    rep = run_import(src, account="IBKR", commit=True, db_path=dbp, fx_csv=dbp.parent / "無.csv")
    assert all(r["fx_to_twd"] is None and r["fx_source"] is None for r in _fills(dbp))
    assert "沒有央行匯率檔" in format_report(rep)


def test_backfill_dry_run_then_commit(env):
    dbp, src, fx_csv = env
    run_import(src, account="IBKR", commit=True, db_path=dbp, fx_csv=dbp.parent / "無.csv")
    conn = db.connect(dbp)
    # 一筆手動補過的不能被覆蓋；一筆日期超出匯率檔的要列在查不到
    conn.execute("UPDATE fills SET fx_to_twd = 30.0 WHERE side = 'SELL'")
    iid = conn.execute("SELECT id FROM instruments WHERE symbol = 'BBB'").fetchone()[0]
    aid = conn.execute("SELECT id FROM accounts").fetchone()[0]
    conn.execute(
        "INSERT INTO fills (account_id, instrument_id, executed_at, exchange_tz, side, quantity,"
        " price, currency) VALUES (?, ?, '2025-01-02T15:00:00Z', 'America/New_York', 'BUY', 1, 1,"
        " 'USD')",
        (aid, iid),
    )
    conn.commit()
    table = fx.read_fx_csv(fx_csv)

    res = db.backfill_fx(conn, table)
    assert [(p.label, p.rate, p.carried) for p in res.planned] == [
        ("AAA", 31.5, False),
        ("BBB", 31.5, True),
    ]
    assert [p.local_date for p in res.missing] == ["2025-01-02"]
    assert res.updated == 0
    assert conn.execute("SELECT COUNT(*) FROM fills WHERE fx_source IS NOT NULL").fetchone()[0] == 0

    res = db.backfill_fx(conn, table, commit=True)
    assert res.updated == 2
    rows = conn.execute("SELECT side, fx_to_twd, fx_source FROM fills ORDER BY id").fetchall()
    conn.close()
    assert [tuple(r) for r in rows] == [
        ("BUY", 31.5, "CBC"),
        ("BUY", 31.5, "CBC_CARRIED"),
        ("SELL", 30.0, None),  # 手動的不覆蓋
        ("BUY", None, None),
    ]


def test_backfill_script_dry_run_and_commit_with_backup(env, capsys):
    dbp, src, fx_csv = env
    run_import(src, account="IBKR", commit=True, db_path=dbp, fx_csv=dbp.parent / "無.csv")
    mod = _load_script("backfill_fx")
    assert mod.main(["--db", str(dbp), "--fx-csv", str(fx_csv)]) == 0
    out = capsys.readouterr().out
    assert "預演（沒有寫入）" in out and "可補 3 筆（其中沿用前日 1 筆）" in out
    assert all(r["fx_to_twd"] is None for r in _fills(dbp))
    assert "寫入前備份" not in out

    assert mod.main(["--db", str(dbp), "--fx-csv", str(fx_csv), "--commit"]) == 0
    out = capsys.readouterr().out
    assert "已寫入 3 筆" in out
    backup = Path(out.split("寫入前備份：", 1)[1].splitlines()[0])
    assert backup.is_file() and backup.parent == dbp.parent / "backups"
    assert [r["fx_to_twd"] for r in _fills(dbp)] == [31.5, 31.5, 31.7]


def test_backfill_script_requires_fx_file(env, capsys):
    dbp, _, _ = env
    mod = _load_script("backfill_fx")
    assert mod.main(["--db", str(dbp), "--fx-csv", str(dbp.parent / "無.csv")]) == 1
    assert "fetch_fx_cbc.py" in capsys.readouterr().err


# ------------------------------------------------------------------ 每週自動更新（#58(g)）
