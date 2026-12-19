"""元大定期定額成交（合成資料；版面依一般交易明細推斷，數字全部是假的）。"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import yuanta_synth as S

from tj import db
from tj.core.fees import TwFeeProfile
from tj.importers import yuanta
from tj.importers.yuanta_run import PasswordSource, format_report, run_import

DCA = S.T(
    "2026/10/06",
    "2330",
    "台積電",
    "集中",
    "買",
    "18",
    "1,000.0000",
    "18,000",
    "1",
    "",
    "(18,001)",
    "2026/10/08",
)
HOLD = S.HOLDINGS + [S.H("2330", "台積電", "18", "1,000.0000", "18,000")]
ASOF = "※截至1151031股票庫存市值：(TWD)575,250"


def _parse(**kw) -> yuanta.Statement:
    return yuanta.parse_pages(S.to_words(S.statement_pages(**kw)))


def test_dca_section_rows_flagged():
    st = _parse(dca_section=[DCA])
    assert len(st.trades) == 7 and all(not t.problems for t in st.trades)
    assert [t.dca for t in st.trades] == [False] * 6 + [True]
    t = st.trades[-1]
    assert (t.symbol, t.side, t.market, t.quantity) == ("2330", "BUY", "TW", 18)
    assert t.is_odd_lot


def test_dca_hash_differs_from_plain_odd_lot():
    execs, bad = yuanta.to_executions(_parse(dca_section=[DCA], trades=[DCA], total_line=None))
    assert bad == [] and len(execs) == 2
    plain, dca = sorted(execs, key=lambda e: e.dca)
    assert not plain.dca and dca.dca
    raw = "yuanta|dca|2026-10-06|2330|BUY|18|1000|1"
    assert dca.external_id == hashlib.sha256(raw.encode()).hexdigest()[:24]
    assert plain.external_id != dca.external_id


def test_dca_inline_market_marker():
    rows = [replace(DCA, market="定期"), replace(DCA, market="定期", side="", date="2026/10/07")]
    st = _parse(trades=rows, total_line=None)
    assert [t.problems for t in st.trades] == [[], []]
    assert all(t.dca and t.side == "BUY" and t.market == "TW" for t in st.trades)
    assert "定期定額=是" in yuanta.format_masked(st)


def test_dca_marker_on_side():
    st = _parse(trades=[replace(DCA, side="定額買", market="櫃買")], total_line=None)
    t = st.trades[0]
    assert t.dca and t.side == "BUY" and t.market == "TWO" and not t.problems


def test_non_dca_unchanged():
    assert not any(t.dca for t in _parse().trades)
    assert not yuanta._is_trade_title("複委託定期定額交易明細")
    assert yuanta._is_trade_title("定期定股交易明細")


def test_dca_pdf_import_idempotent(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path / "data"))
    dbp = tmp_path / "data" / "journal.db"
    pdf = S.write_pdf(
        tmp_path / "oct.pdf", S.statement_pages(dca_section=[DCA], holdings=HOLD, asof_line=ASOF)
    )

    def run():
        return run_import(
            pdf,
            account="元大",
            passwords=PasswordSource(prompt=lambda _: ""),
            db_path=dbp,
            commit=True,
            fee_profile=TwFeeProfile(fee_discount=0.6),
        )

    rep = run()
    assert rep.files[0].new == 7
    assert rep.months[0].diffs == []  # 2330 對帳單 18 股 = 日誌 18 股
    assert rep.fee_check is not None and rep.fee_check.fee["全部"].count == 6  # 定期定額不核對
    assert "（定期定額）" in format_report(rep)
    rep2 = run()
    assert (rep2.files[0].new, rep2.files[0].duplicate) == (0, 7)
    conn = db.connect(dbp)
    assert db.journal_positions(conn, "元大", "2026-10-31")["2330"] == 18
    conn.close()
