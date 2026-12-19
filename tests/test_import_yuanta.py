"""元大月對帳單 PDF 匯入（合成資料；數字、帳號、密碼全部是假的）。"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import re
import sqlite3
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
import yuanta_synth as S

from tj import db
from tj.core.fees import TwFeeProfile
from tj.core.tw_fee_check import TwFeeSample, check_tw_fees
from tj.importers import yuanta
from tj.importers.yuanta import Word
from tj.importers.yuanta_run import (
    PasswordError,
    PasswordSource,
    check_masked,
    format_report,
    mask_filename,
    read_pdf_words,
    run_import,
)

PROFILE = TwFeeProfile(fee_discount=0.6)  # 與 config/fees.toml [tw] 相同的折扣
FAKE_PW = "Fake-Pw-0000"


def parse_synth(**kw) -> yuanta.Statement:
    return yuanta.parse_pages(S.to_words(S.statement_pages(**kw)))


class FakePrompt:
    def __init__(self, answers: list[str]):
        self.answers = list(answers)
        self.calls = 0

    def __call__(self, prompt: str) -> str:
        self.calls += 1
        assert FAKE_PW not in prompt
        return self.answers.pop(0) if self.answers else ""


def no_prompt(_: str) -> str:  # 沒密碼的檔案不應該問
    raise AssertionError("不應該詢問密碼")


# ------------------------------------------------------------------ 純函式
def test_number_helpers():
    assert yuanta.parse_num("(1,234)") == Decimal(-1234)
    assert yuanta.parse_num("85.5000") == Decimal("85.5")
    assert yuanta.parse_num("") is None and yuanta.parse_num("-") is None
    with pytest.raises(ValueError):
        yuanta.parse_num("12a")
    assert yuanta.is_one_number("250,000") and not yuanta.is_one_number("250.0000250,000")
    assert yuanta.split_glued("250.0000250,000") == ("250.0000", "250,000")
    assert yuanta.split_glued("85.50006,170") == ("85.5000", "6,170")
    assert yuanta.split_glued("1,234") is None


def test_explode_splits_word_into_chars():
    chars = yuanta.explode([Word("ab c", 0, 8, 10)])
    assert [c.text for c in chars] == ["a", "b", "c"]
    assert chars[1].x0 == 2 and chars[2].x0 == 6


def test_parse_trades_from_words():
    st = parse_synth()
    assert len(st.trades) == 6
    assert [t.problems for t in st.trades] == [[]] * 6
    buy, odd, sell, dup1, dup2, otc = st.trades
    assert (buy.trade_date, buy.settle_date) == (date(2026, 10, 5), date(2026, 10, 7))
    assert (buy.symbol, buy.name, buy.market, buy.side, buy.currency) == (
        "2603",
        "萬海",
        "TW",
        "BUY",
        "TWD",
    )
    assert (buy.quantity, buy.price, buy.amount, buy.fee, buy.tax) == (1000, 85.5, 85500, 73, 0)
    assert buy.net == -85573 and buy.amount_ok and buy.net_ok
    # 零股、ETF
    assert odd.symbol == "00999A" and odd.name == "測試主動台股基金"
    assert odd.is_odd_lot and odd.quantity == 500 and odd.fee == 20
    # 賣出有交易稅、淨收為正
    assert sell.side == "SELL" and sell.tax == 270 and sell.net == 89753 and sell.net_ok
    # 單價與成交金額黏在一起（中間沒有空白）也切得對
    assert dup1.price == 250 and dup1.amount == 250000
    assert dup1.cells == dup2.cells
    # 櫃買
    assert otc.market == "TWO" and otc.market_text == "櫃買"


def test_glued_columns_really_have_no_gap():
    """確認測試資料真的有黏字：單價最後一個字元的 x1 等於成交金額第一個字元的 x0。"""
    words = S.to_words(S.statement_pages())[1]
    line = [w for w in words if w.top == pytest.approx(64 + 9 * 6 + 6 + 18 * 3 + 5)]
    text = "".join(w.text for w in sorted(line, key=lambda w: w.x0) if w.x0 >= 260)
    assert "250.0000250,000" in text


def test_total_row_skipped_and_checked():
    st = parse_synth()
    assert len(st.trade_totals) == 1
    assert st.trade_totals[0] == {
        "amount": Decimal(721770),
        "fee": Decimal(630),
        "tax": Decimal(270),
        "net": Decimal(-542470),
    }
    checks = st.totals_check()
    assert checks and all(checks.values())


def test_totals_mismatch_detected():
    bad = S.TOTAL_LINE.replace("手續費：630", "手續費：631")
    st = parse_synth(total_line=bad)
    assert st.totals_check()["交易合計 手續費"] is False


def test_parse_holdings_and_month():
    st = parse_synth()
    assert [(h.symbol, h.name, h.quantity, h.ref_price, h.market_value) for h in st.holdings] == [
        ("00999A", "測試主動台股基金", 500, Decimal("12.5"), 6250),
        ("2101", "甲測", 2000, 255, 510000),  # 參考價與市值黏在一起
        ("6401", "測試乙", 100, 410, 41000),
    ]
    assert all(h.value_ok and not h.problems for h in st.holdings)
    assert st.holding_total == {"qty": Decimal(2600), "market_value": Decimal(557250)}
    assert st.stated_market_value == 557250
    assert st.as_of == date(2026, 10, 31) and st.month == "2026-10"
    assert st.month_source == "庫存「截至」日期"


def test_month_falls_back_to_last_trade_date():
    st = parse_synth(asof_line=None)
    assert st.month == "2026-10" and st.as_of == date(2026, 10, 31)
    assert "最後成交日" in st.month_source


def test_missing_header_is_reported():
    pages = S.statement_pages()
    pages[1] = [p for p in pages[1] if p.text != "單價"]
    st = yuanta.parse_pages(S.to_words(pages))
    assert st.trades == []
    assert any("單價" in p for p in st.problems)


def test_undecodable_or_empty_pdf_is_reported():
    st = yuanta.parse_pages([[Word("(cid:12)", 0, 4, 10), Word("x", 5, 9, 10)]])
    assert any("cid" in p for p in st.problems)
    assert any("找不到" in p for p in st.problems)
    assert "⚠" in yuanta.format_masked(st)


def test_wrong_cut_is_flagged():
    # 成交金額寫錯 → 股數 × 單價 ≠ 成交金額
    t = replace(S.TRADES[0], amount="85,400", net="(85,473)")
    st = parse_synth(trades=[t], total_line=None)
    assert st.trades[0].amount_ok is False
    assert any("成交金額" in p for p in st.trades[0].problems)
    execs, bad = yuanta.to_executions(st)
    assert execs == [] and "解析有問題" in bad[0][1]


def test_unsupported_market_and_side():
    t1 = replace(S.TRADES[0], market="興櫃")
    t2 = replace(S.TRADES[0], side="資買")
    st = parse_synth(trades=[t1, t2], total_line=None)
    execs, bad = yuanta.to_executions(st)
    assert execs == []
    assert "興櫃" in bad[0][1] and "資買" in bad[1][1]


def test_executions_hash_order_and_codes():
    st = parse_synth()
    execs, bad = yuanta.to_executions(st)
    assert bad == [] and len(execs) == 6
    ids = [e.external_id for e in execs]
    assert len(set(ids)) == 6  # 同日兩筆一模一樣的成交 → 同日序號不同
    again, _ = yuanta.to_executions(parse_synth())
    assert [e.external_id for e in again] == ids  # 可重現
    e = execs[0]
    assert e.local_time == "2026-10-05 13:30:00" and e.executed_at == "2026-10-05T05:30:00Z"
    assert {x.side: x.code for x in execs} == {"BUY": "O", "SELL": "C"}
    assert next(x for x in execs if x.symbol == "00999A").asset_type == "ETF"
    # 同一天先賣後買的列序 → 匯入時買在前
    t_sell = replace(S.TRADES[2], date="2026/10/05")
    st2 = parse_synth(trades=[t_sell, S.TRADES[0]], total_line=None)
    e2, _ = yuanta.to_executions(st2)
    assert [x.side for x in e2] == ["BUY", "SELL"]


def test_hash_has_no_account():
    st = parse_synth()
    e = yuanta.to_executions(st)[0][0]
    raw = "yuanta|trade|2026-10-05|2603|BUY|1000|85.5|1"
    assert e.external_id == hashlib.sha256(raw.encode()).hexdigest()[:24]


def test_format_masked_hides_numbers():
    st = parse_synth()
    out = yuanta.format_masked(st, "檔案 1")
    values = re.findall(r"\w=([^|\n]*)", out) + re.findall(r"月份：(\S+)", out)
    assert values and not any(re.search(r"[0-8]", v) for v in values)  # 數字只剩 9
    assert "1234" not in out and "萬海" not in out
    trade_lines = [ln for ln in out.splitlines() if ln.startswith("#") and "成交日期=" in ln]
    assert len(trade_lines) == 6
    assert "單價=999.9999" in trade_lines[3] and "成交金額=999,999" in trade_lines[3]
    assert "類別=櫃買" in trade_lines[5] and "金額檢查=✓ 淨額檢查=✓" in trade_lines[0]
    assert "名稱=○○" in trade_lines[0]
    assert "交易明細欄位 #1（左→右）：" in out and "庫存明細欄位 #1" in out
    assert "交易合計 手續費：✓" in out


def test_mask_filename():
    assert mask_filename("12345678_202610.pdf") == "99999999_999999.pdf"


# ------------------------------------------------------------------ PDF 與密碼
def test_pdf_roundtrip_matches_words(tmp_path: Path):
    pdf = S.write_pdf(tmp_path / "s.pdf", S.statement_pages())
    pages = read_pdf_words(pdf, PasswordSource(prompt=no_prompt), "檔案 1")
    st = yuanta.parse_pages(pages)
    ref = parse_synth()

    def key(s: yuanta.Statement) -> list[tuple]:
        return [
            (t.symbol, t.side, t.quantity, t.price, t.amount, t.fee, t.tax, t.net) for t in s.trades
        ]

    assert [t.problems for t in st.trades] == [[]] * 6
    assert key(st) == key(ref)
    assert [(h.symbol, h.quantity, h.market_value) for h in st.holdings] == [
        (h.symbol, h.quantity, h.market_value) for h in ref.holdings
    ]
    assert all(st.totals_check().values()) and st.month == "2026-10"


def test_pdf_extract_text_glues_columns(tmp_path: Path):
    """合成 PDF 和真實對帳單一樣：extract_text() 會把單價和成交金額黏在一起。"""
    import pdfplumber

    pdf = S.write_pdf(tmp_path / "s.pdf", S.statement_pages())
    with pdfplumber.open(pdf) as doc:
        assert "250.0000250,000" in doc.pages[1].extract_text()


def decrypted(pages: list[list[Word]]) -> bool:
    """解密成功：第 1 頁讀得到 Helvetica 寫的標記。

    合成 PDF 加密後中文字讀不出來（見 yuanta_synth.write_pdf），所以用標記確認。
    """
    return S.PDF_MARKER in "".join(w.text for w in sorted(pages[0], key=lambda w: w.x0))


def test_encrypted_pdf_prompts_and_retries(tmp_path: Path):
    pdf = S.write_pdf(tmp_path / "s.pdf", S.statement_pages(), password=FAKE_PW)
    prompt = FakePrompt(["wrong", FAKE_PW])
    src = PasswordSource(prompt=prompt)
    assert decrypted(read_pdf_words(pdf, src, "檔案 1"))
    assert prompt.calls == 2
    # 同一次執行的第二個檔案：先用記住的密碼，不再詢問
    pdf2 = S.write_pdf(tmp_path / "t.pdf", S.statement_pages(), password=FAKE_PW)
    assert decrypted(read_pdf_words(pdf2, src, "檔案 2"))
    assert prompt.calls == 2


def test_encrypted_pdf_gives_up_without_leaking(tmp_path: Path):
    pdf = S.write_pdf(tmp_path / "s.pdf", S.statement_pages(), password=FAKE_PW)
    prompt = FakePrompt(["a", "b", "c", "d"])
    with pytest.raises(PasswordError) as ei:
        read_pdf_words(pdf, PasswordSource(prompt=prompt), "檔案 1")
    assert prompt.calls == 3 and FAKE_PW not in str(ei.value)


def test_password_stdin(tmp_path: Path):
    pdf = S.write_pdf(tmp_path / "s.pdf", S.statement_pages(), password=FAKE_PW)
    src = PasswordSource(stdin=io.StringIO(FAKE_PW + "\n"))
    assert decrypted(read_pdf_words(pdf, src, "x"))
    with pytest.raises(PasswordError):
        read_pdf_words(pdf, PasswordSource(stdin=io.StringIO("nope\n")), "x", use_cache=False)


def test_script_has_no_password_argument(tmp_path: Path, capsys, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path / "data"))  # 不碰真實資料庫
    script = Path(__file__).resolve().parents[1] / "scripts" / "import_yuanta.py"
    spec = importlib.util.spec_from_file_location("import_yuanta", script)
    import_yuanta = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(import_yuanta)

    with pytest.raises(SystemExit):
        import_yuanta.main([str(tmp_path), "--password", "x"])
    pdf = S.write_pdf(tmp_path / "s.pdf", S.statement_pages())
    rc = import_yuanta.main(
        [str(pdf), "--check-masked"], passwords=PasswordSource(prompt=no_prompt)
    )
    out = capsys.readouterr().out
    assert rc == 0 and "-- 交易 6 筆" in out
    assert not any(re.search(r"[0-8]", v) for v in re.findall(r"\w=([^|\n]*)", out))
    # 有密碼的檔案：用 mock 的 getpass 輸入，輸出與錯誤訊息都不含密碼
    enc = S.write_pdf(tmp_path / "e.pdf", S.statement_pages(), password=FAKE_PW)
    prompt = FakePrompt([FAKE_PW])
    rc = import_yuanta.main([str(enc), "--check-masked"], passwords=PasswordSource(prompt=prompt))
    cap = capsys.readouterr()
    assert rc == 0 and prompt.calls == 1 and FAKE_PW not in cap.out + cap.err
    rc = import_yuanta.main(
        [str(enc), "--account", "元大", "--no-cache"],
        passwords=PasswordSource(prompt=FakePrompt([])),
    )
    cap = capsys.readouterr()
    assert rc == 0 and "密碼錯誤" in cap.out and FAKE_PW not in cap.out + cap.err


def test_cache_skips_password_next_time(tmp_path: Path, monkeypatch):
    """讀成功一次就存快取；同一份 PDF 再讀不用密碼，結果一樣；快取不含密碼、只有自己能讀。"""
    cache = tmp_path / "cache"
    monkeypatch.setenv("TJ_YUANTA_CACHE", str(cache))
    pdf = S.write_pdf(tmp_path / "s.pdf", S.statement_pages(), password=FAKE_PW)
    first = read_pdf_words(pdf, PasswordSource(prompt=FakePrompt([FAKE_PW])), "檔案 1")
    files = list(cache.glob("*.json"))
    assert len(files) == 1 and (files[0].stat().st_mode & 0o077) == 0
    assert FAKE_PW not in files[0].read_text(encoding="utf-8")
    prompt = FakePrompt([])
    again = read_pdf_words(pdf, PasswordSource(prompt=prompt), "檔案 1")
    assert prompt.calls == 0 and again == first and decrypted(again)
    # 換了內容的 PDF（不同 sha256）不會誤用快取
    other = S.write_pdf(tmp_path / "o.pdf", S.statement_pages()[:1], password=FAKE_PW)
    with pytest.raises(PasswordError):
        read_pdf_words(other, PasswordSource(prompt=FakePrompt([])), "檔案 2")


def test_cache_corrupt_or_disabled(tmp_path: Path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setenv("TJ_YUANTA_CACHE", str(cache))
    pdf = S.write_pdf(tmp_path / "s.pdf", S.statement_pages())
    read_pdf_words(pdf, PasswordSource(prompt=no_prompt), "x", use_cache=False)
    assert not cache.exists()  # --no-cache 不寫
    read_pdf_words(pdf, PasswordSource(prompt=no_prompt), "x")
    (f,) = cache.glob("*.json")
    f.write_text("{壞掉", encoding="utf-8")
    assert yuanta.parse_pages(read_pdf_words(pdf, PasswordSource(prompt=no_prompt), "x")).trades


def test_getpass_is_the_default_prompt(monkeypatch, tmp_path: Path):
    calls = []
    monkeypatch.setattr("getpass.getpass", lambda prompt: calls.append(prompt) or FAKE_PW)
    pdf = S.write_pdf(tmp_path / "s.pdf", S.statement_pages(), password=FAKE_PW)
    assert decrypted(read_pdf_words(pdf, PasswordSource(), "檔案 1"))
    assert len(calls) == 1 and "不會顯示" in calls[0]


def test_check_masked_folder(tmp_path: Path):
    S.write_pdf(tmp_path / "a_20261031.pdf", S.statement_pages())
    out = check_masked(tmp_path, PasswordSource(prompt=no_prompt))
    assert "檔案 1（a_99999999.pdf）" in out


# ------------------------------------------------------------------ 寫入資料庫
@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path / "data"))
    dbp = tmp_path / "data" / "journal.db"
    pdf = S.write_pdf(tmp_path / "oct.pdf", S.statement_pages())
    return dbp, pdf, tmp_path


def _run(pdf: Path, dbp: Path, **kw):
    return run_import(
        pdf,
        account="元大",
        passwords=PasswordSource(prompt=no_prompt),
        db_path=dbp,
        fee_profile=PROFILE,
        **kw,
    )


def test_dry_run_does_not_touch_db(env):
    dbp, pdf, _ = env
    rep = _run(pdf, dbp)
    assert not dbp.exists()
    assert rep.files[0].new == 6 and rep.outcome.trades_closed == 1
    assert rep.months[0].month == "2026-10"
    text = format_report(rep)
    assert "預演" in text and "1234K" not in text


def test_commit_writes_fills_and_is_idempotent(env):
    dbp, pdf, _ = env
    rep = _run(pdf, dbp, commit=True)
    assert rep.files[0].new == 6
    conn = db.connect(dbp)
    rows = conn.execute(
        "SELECT f.side, f.quantity, f.fee, f.tax, f.fee_manual, f.fx_to_twd, f.source, i.symbol,"
        " i.market, i.asset_type, i.name FROM fills f JOIN instruments i ON i.id = f.instrument_id"
        " ORDER BY f.id"
    ).fetchall()
    assert len(rows) == 6
    assert all(
        r["source"] == "yuanta" and r["fee_manual"] == 1 and r["fx_to_twd"] == 1 for r in rows
    )
    sell = next(r for r in rows if r["side"] == "SELL")
    assert (sell["tax"], sell["fee"], sell["symbol"]) == (270, 77, "2603")
    assert {(r["symbol"], r["market"], r["asset_type"]) for r in rows} >= {
        ("6401", "TWO", "STOCK"),
        ("00999A", "TW", "ETF"),
    }
    # 2603 一買一賣 → 一筆已平倉交易，淨損益 = 90100 − 85500 − 73 − 77 − 270
    trades = [t for t in db.list_trades(conn, "元大") if t["symbol"] == "2603"]
    assert len(trades) == 1 and trades[0]["status"] == "CLOSED"
    assert trades[0]["net_pnl"] == pytest.approx(90100 - 85500 - 73 - 77 - 270)
    # 持股快照
    snap = db.list_holding_snapshot(conn, "元大", "2026-10")
    assert [(s["symbol"], s["quantity"], s["market_value"]) for s in snap] == [
        ("00999A", 500, 6250),
        ("2101", 2000, 510000),
        ("6401", 100, 41000),
    ]
    assert db.list_equity_snapshots(conn) == []  # 沒加 --equity-snapshot
    conn.close()
    # 日誌持股 = 對帳單持股（全部由這份對帳單建立）
    assert rep.months[0].diffs == [] and rep.months[0].matched == 3

    rep2 = _run(pdf, dbp, commit=True)
    assert (rep2.files[0].new, rep2.files[0].duplicate) == (0, 6)
    assert rep2.files[0].snapshot_replaced
    conn = db.connect(dbp)
    assert conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 6
    assert conn.execute("SELECT COUNT(*) FROM holding_snapshots").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM import_executions WHERE tax = 270").fetchone()[0] == 1
    conn.close()


def test_equity_snapshot_only_with_flag(env):
    dbp, pdf, _ = env
    _run(pdf, dbp, commit=True, equity_snapshot=True)
    conn = db.connect(dbp)
    assert db.list_equity_snapshots(conn, "元大") == [
        {"account": "元大", "as_of": "2026-10-31", "equity": 557250.0, "currency": "TWD"}
    ]
    conn.close()


def test_holdings_compared_with_journal(env):
    dbp, pdf, tmp = env
    # 日誌開始前就持有的股票：對帳單有、日誌沒有
    hold = S.HOLDINGS + [S.H("2308", "台達電", "1,000", "900.0000", "900,000")]
    pdf2 = S.write_pdf(
        tmp / "b.pdf",
        S.statement_pages(holdings=hold, asof_line="※截至1151031股票庫存市值：(TWD)1,457,250"),
    )
    rep = _run(pdf2, dbp)
    diffs = {d.symbol: (d.statement_qty, d.journal_qty) for d in rep.months[0].diffs}
    assert diffs == {"2308": (1000.0, None)}


def test_sell_without_prior_buy_is_reported_and_retried(env):
    dbp, _, tmp = env
    pdf = S.write_pdf(tmp / "s.pdf", S.statement_pages(trades=[S.TRADES[2]], total_line=None))
    rep = _run(pdf, dbp, commit=True)
    assert rep.files[0].unmatched_retry == 1 and rep.outcome.trades_opened == 0
    assert "賣出找不到買進" in format_report(rep)
    # 補匯入更早的買進後再匯一次 → 這次配得到
    pdf_buy = S.write_pdf(tmp / "b.pdf", S.statement_pages(trades=[S.TRADES[0]], total_line=None))
    _run(pdf_buy, dbp, commit=True)
    rep3 = _run(pdf, dbp, commit=True)
    assert rep3.files[0].new == 1 and rep3.outcome.trades_closed == 1


def test_partial_close_splits_tax_and_fee(tmp_path: Path):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    db.init_db(conn)
    buy = replace(S.TRADES[3], qty="2,000", amount="500,000", fee="427", net="(500,427)")
    sell = replace(
        S.TRADES[3],
        date="2026/10/20",
        side="賣",
        qty="500",
        price="260.0000",
        amount="130,000",
        fee="111",
        tax="390",
        net="129,499",
    )
    st = parse_synth(trades=[buy, sell], total_line=None)
    execs, bad = yuanta.to_executions(st)
    assert bad == []
    out = db.import_broker_records(
        conn,
        account="元大",
        source="yuanta",
        executions=execs,
        market="TW",
        exchange_tz="Asia/Taipei",
    )
    assert (out.trades_opened, out.trades_closed, out.lots_split) == (1, 1, 1)
    fills = conn.execute("SELECT side, quantity, fee, tax FROM fills ORDER BY id").fetchall()
    assert sum(f["fee"] for f in fills if f["side"] == "BUY") == pytest.approx(427)
    assert [(f["quantity"], f["tax"]) for f in fills if f["side"] == "SELL"] == [(500, 390)]


def test_bad_account_name_rejected(env):
    dbp, pdf, _ = env
    with pytest.raises(ValueError):
        run_import(pdf, account="12345678", passwords=PasswordSource(prompt=no_prompt), db_path=dbp)


# ------------------------------------------------------------------ 費用核對
def test_fee_check_statistics(env):
    dbp, pdf, tmp = env
    rep = _run(pdf, dbp, fee_report=tmp / "fee.md")
    c = rep.fee_check
    assert c.fee["全部"].count == 6
    # 2101 兩筆：原始 213.75，對帳單 213 → 符合無條件捨去、不符四捨五入（可分辨樣本）
    assert c.fee_rounding.decisive >= 2
    assert c.fee_rounding.decisive_match["無條件捨去"] >= 2
    assert c.fee_rounding.decisive_match.get("四捨五入", 0) == 0
    # 零股 500 股、原始 5.28 元 < 最低 20 → 實際 20
    assert c.min_fee_cases["零股"] == {"20": 1}
    assert c.tax["全部賣出"].count == 1 and c.tax["全部賣出"].exact == 1
    assert c.implied_discount_median == pytest.approx(0.6, abs=0.01)
    text = (tmp / "fee.md").read_text(encoding="utf-8")
    assert "捨入規則證據" in text and "2603" not in text  # 沒有逐筆資料


def test_fee_check_detects_daytrade_tax():
    s = TwFeeSample(
        "SELL",
        Decimal(1000),
        Decimal(100),
        Decimal(100000),
        Decimal(85),
        Decimal(150),
        date(2026, 10, 1),
    )
    c = check_tw_fees([s], PROFILE)
    assert c.daytrade_rate_matches == 1 and c.tax["股票"].exact == 0
