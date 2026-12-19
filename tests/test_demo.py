"""示範資料：可重現、和真資料分開、每一頁都打得開。"""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from tj import db
from tj.core.pnl import summarize

ROOT = Path(__file__).resolve().parents[1]
PAGES = [ROOT / "app" / "Home.py", *sorted((ROOT / "app" / "pages").glob("*.py"))]


@pytest.fixture(scope="module")
def demo():
    spec = importlib.util.spec_from_file_location("demo", ROOT / "scripts" / "demo.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rows(folder: Path) -> list[dict]:
    conn = db.connect(folder / "journal.db")
    try:
        return db.list_trades(conn)
    finally:
        conn.close()


def test_demo_is_reproducible_and_complete(demo, tmp_path):
    for name in ("a", "b"):
        assert demo.main(["--no-serve"], folder=tmp_path / name) == 0
    a, b = _rows(tmp_path / "a"), _rows(tmp_path / "b")
    assert len(a) == len(demo.TRADES)
    assert [r["net_pnl_twd"] for r in a] == [r["net_pnl_twd"] for r in b]
    total = summarize(a)
    assert set(total.by_currency) == {"TWD", "USD"}
    assert all(t.missing_fx == 0 for t in total.by_currency.values())
    closed = [r["net_pnl"] for r in a if r["status"] == "CLOSED"]
    assert min(closed) < 0 < max(closed)  # 有賺有賠，示範畫面才看得出差別


def test_demo_does_not_overwrite_existing(demo, tmp_path):
    demo.main(["--no-serve"], folder=tmp_path)
    with pytest.raises(FileExistsError):
        demo.build(tmp_path)


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.stem)
def test_every_page_opens_with_demo_data(demo, tmp_path, monkeypatch, page):
    demo.main(["--no-serve"], folder=tmp_path)
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TJ_FX_CSV", str(tmp_path / "fx" / "usd_twd_cbc.csv"))
    monkeypatch.setenv("TJ_DEMO", "1")
    at = AppTest.from_file(str(page), default_timeout=60).run()
    assert not at.exception
    assert any("示範資料" in w.value for w in at.warning)


def test_portfolio_page_without_benchmark_prices(demo, tmp_path, monkeypatch):
    """只有持股價格、沒有大盤價格（抓一半失敗）→ 提示去抓，不能當掉。"""
    demo.main(["--no-serve"], folder=tmp_path)
    conn = db.connect(tmp_path / "journal.db")
    with conn:
        for symbol, *_ in demo.BENCHMARKS:
            conn.execute("DELETE FROM daily_prices WHERE symbol = ?", (symbol,))
    conn.close()
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TJ_FX_CSV", str(tmp_path / "fx" / "usd_twd_cbc.csv"))
    page = next(p for p in PAGES if p.stem.startswith("4_"))
    at = AppTest.from_file(str(page), default_timeout=60).run()
    assert not at.exception
    assert any("大盤基準" in i.value for i in at.info)


def test_streamlit_stays_local_and_sends_no_stats():
    cfg = tomllib.loads((ROOT / ".streamlit" / "config.toml").read_text("utf-8"))
    assert cfg["server"]["address"] == "localhost"
    assert cfg["browser"]["gatherUsageStats"] is False
