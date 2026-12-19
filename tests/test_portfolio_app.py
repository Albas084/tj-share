"""資產成長頁（AppTest）、呈現層（tj.portfolio_view）、手機版 HTML：合成資料，不連網。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from tj import config, db
from tj import portfolio_data as pdx
from tj import portfolio_view as pv
from tj.core import portfolio as pf
from tj.core.fx import write_fx_csv

ROOT = Path(__file__).resolve().parents[1]
PAGE = str(ROOT / "app" / "pages" / "4_資產成長.py")
START = date(2025, 1, 2)


def _days(n: int) -> list[date]:
    out, d = [], START
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def make_db(tmp_path: Path) -> Path:
    """元大 1 檔台股＋IBKR 1 檔美股，基準 0050／SPY／QQQ，約 300 個交易日。"""
    path = tmp_path / "journal.db"
    conn = db.connect(path)
    db.init_db(conn)
    days = _days(300)
    with conn:
        conn.execute(
            "INSERT INTO accounts (name, base_ccy) VALUES ('元大', 'TWD'), ('IBKR', 'USD')"
        )
        conn.execute(
            "INSERT INTO instruments (symbol, market, currency) VALUES"
            " ('2330','TW','TWD'), ('AAA','US','USD'), ('0050','TW','TWD'),"
            " ('SPY','US','USD'), ('QQQ','US','USD')"
        )
        ids = {r["symbol"]: r["id"] for r in conn.execute("SELECT id, symbol FROM instruments")}
        acc = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM accounts")}
        fills = [
            ("元大", "2330", days[0], "BUY", 1000, 100.0, "TWD", "Asia/Taipei"),
            ("元大", "2330", days[150], "SELL", 400, 110.0, "TWD", "Asia/Taipei"),
            ("IBKR", "AAA", days[5], "BUY", 50, 20.0, "USD", "America/New_York"),
            ("IBKR", "AAA", days[200], "BUY", 20, 24.0, "USD", "America/New_York"),
        ]
        for i, (a, s, d, side, q, p, ccy, tz) in enumerate(fills):
            conn.execute(
                "INSERT INTO fills (account_id, instrument_id, executed_at, exchange_tz, side,"
                " quantity, price, currency, fee, source, external_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'test', ?)",
                (acc[a], ids[s], f"{d.isoformat()}T03:00:00Z", tz, side, q, p, ccy, str(i)),
            )
        for i, d in enumerate(days):
            wave = (i % 40) - 20
            for sym, mkt, ccy, base, drift in (
                ("2330", "TW", "TWD", 100.0, 0.06),
                ("AAA", "US", "USD", 20.0, 0.02),
                ("0050", "TW", "TWD", 150.0, 0.05),
                ("SPY", "US", "USD", 500.0, 0.6),
                ("QQQ", "US", "USD", 400.0, 0.7),
            ):
                close = base + drift * i + base * 0.002 * wave
                conn.execute(
                    "INSERT INTO daily_prices (symbol, market, date, close, currency)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (sym, mkt, d.isoformat(), close, ccy),
                )
    conn.close()
    write_fx_csv(
        tmp_path / "fx" / "usd_twd_cbc.csv",
        {d: 31.0 + (i % 10) * 0.05 for i, d in enumerate(days)},
        fetched_at=datetime(2026, 1, 1),
        url="test",
    )
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    make_db(tmp_path)
    monkeypatch.setenv("TJ_DATA_DIR", str(tmp_path))
    cfg = tmp_path / "portfolio.toml"
    cfg.write_text("risk_free_rate = 0.015\n", encoding="utf-8")
    monkeypatch.setenv("TJ_PORTFOLIO_CONFIG", str(cfg))
    return tmp_path


def test_risk_free_rate_from_config(env, monkeypatch):
    assert config.risk_free_rate() == 0.015
    monkeypatch.setenv("TJ_PORTFOLIO_CONFIG", str(env / "missing.toml"))
    assert config.risk_free_rate() == 0.0


def test_page_renders_all_sections_and_switches(env):
    at = AppTest.from_file(PAGE, default_timeout=60)
    at.run()
    assert not at.exception
    labels = [m.label for m in at.metric]
    assert "目前市值" in labels and "TWR（所選期間）" in labels and "今年報酬（TWR）" in labels
    heads = [h.value for h in at.subheader]
    assert heads[:3] == ["風險儀表", "比較總覽", "總覽"]  # 風險儀表在最上，再來比較總覽
    gauge_labels = {"單一標的最大占比", "單一市場最大占比", "目前回撤", "最大回撤（歷史）"}
    assert gauge_labels <= set(labels)
    assert any("排第" in m.value for m in at.markdown)  # 自動結論
    for h in ("總覽", "風險指標", "月報酬與年度報酬", "配置（最新一天）", "貢獻度"):
        assert h in heads
    assert any("無風險利率 1.50%" in c.value for c in at.caption)
    assert len(at.get("plotly_chart")) == 7
    assert "報酬拆解" in heads
    at.selectbox(key="pf_comp").set_value("IBKR（美元）")
    at.run()
    assert not at.exception
    assert at.selectbox(key="pf_bench").options == ["SPY", "QQQ"]
    at.selectbox(key="pf_bench").set_value("QQQ")
    at.radio(key="pf_period").set_value("1 月")
    at.run()
    assert not at.exception
    assert any(m.label == "目前市值" and m.value.startswith("US$") for m in at.metric)


def test_view_tables(env):
    conn = db.connect(config.db_path())
    data = pdx.build(conn, rf=0.0)
    v = pv.build_view(data, "元大（台幣）", "ALL")
    assert v.bench_name == "0050" and not v.empty
    mt = pv.metrics_table(v)
    assert list(mt.columns) == ["指標", "你", "0050"] and len(mt) == len(pv.METRIC_ROWS)
    yt = pv.yearly_table(v)
    assert list(yt["年度"]) == ["2025", "2026"]
    m = pv.monthly_returns(v)
    assert list(m.columns) == list(range(1, 13))
    ct = pv.contribution_table(v)
    assert list(ct["symbol"]) == ["2330"]
    # 期間表：五個期間都有一列
    assert list(pv.period_table(data, "元大（台幣）")["期間"]) == list(pdx.PERIODS)
    assert pv.fmt_pct(None) == "—" and pv.fmt_money(1234.4, "USD") == "US$1,234"


def _stats(twr, mdd, end, sharpe=1.0):
    return pdx.Stats(
        twr, None, {"max_drawdown": mdd, "sharpe": sharpe}, pd.Series(), pd.Series(), end
    )


def test_conclusions_rank_gap_drawdown_money():
    v = SimpleNamespace(
        stats={"you": _stats(0.20, -0.10, 1200.0)},
        all_bench={
            "0050": _stats(0.10, -0.15, 1100.0),
            "QQQ": _stats(0.35, -0.08, 1350.0),
        },
        start=None,
        currency="TWD",
    )
    lines = pv.conclusions(v, "全部")
    assert "排第 2" in lines[0] and "共 3 個" in lines[0] and "QQQ 35.0%" in lines[0]
    assert lines[1] == "領先：0050（10.0 個百分點）。"
    assert lines[2] == "落後：QQQ（15.0 個百分點）。"
    assert "最大回撤 -10.0%" in lines[3] and "有 1 個跌得比你深（0050）" in lines[3]
    assert "QQQ 現在會多 NT$150" in lines[4] and "0050 現在會少 NT$100" in lines[4]
    assert "不是投資建議" in lines[-1]
    df = pv.comparison_overview(v)
    assert list(df[""]) == ["你", "0050", "QQQ"]
    assert list(df["比你多／少"]) == ["—", "−NT$100", "+NT$150"]
    # 沒有基準
    v.all_bench = {}
    assert pv.conclusions(v)[0].endswith("沒有可比較的基準價格。")


def test_overview_skips_benchmarks_without_prices(env):
    """測試資料沒有 00631L、SOXX 的價格 → 總覽、圖都不列（不畫全 0 的假線）。"""
    conn = db.connect(config.db_path())
    data = pdx.build(conn, rf=0.0)
    assert data.bench_returns["00631L"] is None and data.bench_returns["SOXX"] is None
    v = pv.build_view(data, "全帳戶（台幣）", "1Y")
    names = [pdx.BLEND, "0050", "SPY", "QQQ"]
    assert list(v.all_bench) == names
    df = pv.comparison_overview(v)
    assert list(df[""]) == ["你", *names]
    lines = pv.conclusions(v, "1 年")
    assert lines[0].startswith("1 年（") and "共 5 個" in lines[0]
    fig = pv.fig_compare(v)
    assert [t.name for t in fig.data] == [*names, "你（TWR）"]
    assert [t.line.color for t in fig.data[:-1]] == [pv.bench_color(n) for n in names]
    assert len({t.line.color for t in fig.data}) == len(fig.data)  # 每條線顏色都不同
    ib = pv.build_view(data, "IBKR（美元）", "ALL")
    assert list(ib.all_bench) == ["SPY", "QQQ"]


def test_bench_colors_fixed_per_entity():
    labels = ["0050", "00631L（正二）", "SPY", "QQQ", "SOXX（費半）", pdx.BLEND]
    colors = [pv.bench_color(n) for n in labels]
    assert len(set(colors)) == len(labels) and pv.C_YOU not in colors
    assert pv.bench_color("00631L（正二）") == "#6a4ce2"  # 不會被 "0050" 以外的前綴誤配


def test_allocation_colors_and_labels(env):
    """回歸：market_group 回傳「台股／美股」，配置圖曾拿 'TW' 比對 → 兩邊同色、都標美股。"""
    assert set(map(pf.market_group, ("TW", "TWO", "US"))) == set(pv.MARKET_COLORS)
    daily = pd.DataFrame(
        {
            "date": [date(2026, 1, 2)] * 3,
            "account": ["元大", "元大", "IBKR"],
            "symbol": ["2330", "6401", "AAA"],
            "market": ["TW", "TWO", "US"],
            "value": [600.0, 100.0, 300.0],
        }
    )
    pie = pv.fig_allocation(SimpleNamespace(comp=SimpleNamespace(daily=daily))).data[0]
    assert list(pie.values) == [700.0, 300.0]  # 上市＋上櫃都算台股
    conn = db.connect(config.db_path())
    data = pdx.build(conn, rf=0.0)
    assert list(pie.labels) == ["台股", "美股"]
    assert list(pie.marker.colors) == [pv.MARKET_COLORS["台股"], pv.MARKET_COLORS["美股"]]
    assert pie.marker.colors[0] != pie.marker.colors[1]
    assert "%{percent" in pie.texttemplate  # 顯示比例
    # 只有台股的組合：只有一塊
    yv = pv.build_view(data, "元大（台幣）", "ALL")
    assert list(pv.fig_allocation(yv).data[0].labels) == ["台股"]


def _note(i, *, due=False, verdict="符合", change=0.05, review=None):
    return {
        "id": i,
        "note_date": date(2026, 1, i),
        "scope": "個股",
        "subject": f"T{i}",
        "view": "看多",
        "body": f"<理由{i}>",
        "review_on": date(2026, 2, 1) if due else None,
        "review": review,
        "change": change,
        "verdict": verdict,
        "due": due,
    }


def test_render_html_overview_notes_risk_sections(env):
    data = pdx.build(db.connect(config.db_path()), rf=0.015)
    rows = [
        _note(1),
        _note(2, due=True, verdict="不符", change=-0.1),
        _note(3, verdict="—", change=None),
        *[_note(i) for i in range(4, 16)],
    ]
    rep = pdx.risk_report(data, {"single": 0.01})  # 上限壓低 → 一定超限
    text = pv.render_html(data, "t", notes_rows=rows, risk_rep=rep, n_notes=5)
    # 順序：風險卡 → 市場想法（到期在最上面）→ 各組合比較總覽
    i_risk, i_notes = text.index("風險儀表（全帳戶）"), text.index("💡 市場想法")
    i_due, i_recent = text.index("⏰ 該回頭看了"), text.index("最近 5 則")
    i_ov = text.index("全帳戶（台幣）：比較總覽（全部期間）")
    assert i_risk < i_notes < i_due < i_recent < i_ov
    assert text.index("#2 ") < i_recent  # 到期的那則在最近清單之前
    assert "超過上限" in text and 'class="card bad"' in text
    assert "13/14（93%）" in text  # 14 則可判斷、13 則符合；「—」不算
    assert "&lt;理由1&gt;" in text and "<理由1>" not in text  # 內容有跳脫
    assert "#6 " in text and "#7 " not in text  # 非到期只列前 5 則（輸入已是新到舊）
    assert "各期間 TWR（你 vs 全部基準）" in text
    assert "T00:00:00" not in text  # 日期只留 YYYY-MM-DD（瘦身）


def test_render_html_without_notes_or_risk(env):
    data = pdx.build(db.connect(config.db_path()), rf=0.015)
    bare = pv.render_html(data, "t")  # 沒傳＝沒查／沒有風險模組
    assert "市場想法" not in bare and "風險儀表" not in bare
    assert "全帳戶（台幣）：比較總覽（全部期間）" in bare
    empty = pv.render_html(data, "t", notes_rows=[], risk_rep=None, plotly_js=True)
    assert "還沒有想法紀錄" in empty and "風險儀表" not in empty
    assert "cdn.plot.ly/plotly" not in empty
    assert pv.notes_html(None) == "" and pv.risk_html(None) == ""


def test_mobile_cards_wrap_on_narrow_screens():
    # 手機 375px：合計卡數字不能被截成「123,…」→ 允許換行＋依寬度縮字，格線欄可縮到 0
    assert "minmax(0,1fr)" in pv.CSS and "overflow-wrap:anywhere" in pv.CSS
    assert "clamp(" in pv.CSS and "text-overflow:ellipsis" not in pv.CSS
    from tj import ui_nav

    assert "stMetricValue" in ui_nav.METRIC_CSS and "white-space:normal" in ui_nav.METRIC_CSS
    assert "clamp(" in ui_nav.METRIC_CSS


def test_attribution_every_comparison_sums_to_total(env):
    data = pdx.build(db.connect(config.db_path()), rf=0.0)
    assert data.bench_price["0050"] is not None and data.bench_price["SPY"] is not None
    for label, name, ccy in pv.COMPARISONS:
        for code in ("ALL", "1Y", "1M"):
            v = pv.build_view(data, label, code)
            a = v.attribution
            assert a is not None, (label, code)
            assert abs(a.residual) < 1e-6 * max(1.0, abs(a.total))
            if ccy == "USD" or name == pdx.YUANTA:
                assert a.fx == 0.0
            agg = pf.slice_period(v.comp.agg, v.start)
            total = agg["value"].iloc[-1] - agg["buy"].sum() + agg["sell"].sum() + agg["div"].sum()
            assert a.total == pytest.approx(total)
    v = pv.build_view(data, "全帳戶（台幣）")
    assert v.attribution_bench == pdx.ATTR_BLEND
    t = pv.attribution_table(v)
    assert list(t["項目"])[:5] == ["股利", "匯率", "大盤", "時機", "選股"]
    assert len(pv.fig_attribution(v).data) == 1
