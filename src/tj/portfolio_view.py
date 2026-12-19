"""資產成長儀表板的呈現層：把 tj.portfolio_data 的結果整理成表格與 Plotly 圖。

Streamlit 頁（app/pages/4_資產成長.py）與手機版 HTML（scripts/portfolio_report.py）共用，
所以這裡不 import streamlit。只描述歷史數字，不做預測、不給投資建議。
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import date
from functools import cached_property

import numpy as np
import pandas as pd
import plotly.graph_objects as go

from tj import portfolio_data as pdx
from tj.core import portfolio as pf

# (畫面標籤, 組合名稱, 幣別)
COMPARISONS: tuple[tuple[str, str, str], ...] = (
    ("全帳戶（台幣）", "全帳戶", "TWD"),
    ("元大（台幣）", pdx.YUANTA, "TWD"),
    ("IBKR（美元）", pdx.IBKR, "USD"),
    ("IBKR（台幣）", pdx.IBKR, "TWD"),
)

# 參考調色盤（dataviz 預設）。顏色依「實體」固定：同一個基準在每張圖都是同一色。
C_YOU, C_BENCH = "#257de0", "#f47230"
C_INVEST = "#666666"
# 基準：以名稱開頭比對（"00631L（正二）"、"混合基準（0050＋SPY）" 也對得到）
BENCH_COLORS: tuple[tuple[str, str], ...] = (
    ("00631L", "#6a4ce2"),
    ("0050", "#f47230"),
    ("SPY", "#00b894"),
    ("QQQ", "#f2a600"),
    ("SOXX", "#ee7fac"),
    ("混合", "#008a17"),
)
# 市場：key 與 tj.core.portfolio.market_group 的回傳值一致（「台股」／「美股」）
MARKET_COLORS = {"台股": "#257de0", "美股": "#f47230"}
C_TW, C_US = MARKET_COLORS["台股"], MARKET_COLORS["美股"]


def bench_color(name: str) -> str:
    for prefix, color in BENCH_COLORS:
        if name.startswith(prefix):
            return color
    return C_BENCH


# 熱力圖／貢獻度：正＝藍、負＝橘、0＝灰（避開紅綠，色盲也分得出）
DIVERGING = [[0.0, "#c2410c"], [0.5, "#efefef"], [1.0, "#1757ac"]]
C_POS, C_NEG = "#257de0", "#f47230"

METRIC_ROWS: tuple[tuple[str, str, str], ...] = (
    ("cum_return", "累計報酬", "pct"),
    ("ann_return", "年化報酬", "pct"),
    ("volatility", "年化波動", "pct"),
    ("max_drawdown", "最大回撤", "pct"),
    ("sharpe", "Sharpe", "num"),
    ("sortino", "Sortino", "num"),
    ("beta", "Beta", "num"),
    ("alpha", "Alpha（年化）", "pct"),
    ("correlation", "相關係數", "num"),
    ("up_capture", "上漲捕獲率", "pct"),
    ("down_capture", "下跌捕獲率", "pct"),
)


def fmt_pct(x: float | None, digits: int = 1) -> str:
    return "—" if x is None or pd.isna(x) else f"{x * 100:,.{digits}f}%"


def fmt_num(x: float | None, digits: int = 2) -> str:
    return "—" if x is None or pd.isna(x) else f"{x:,.{digits}f}"


def fmt_money(x: float | None, currency: str) -> str:
    if x is None or pd.isna(x):
        return "—"
    return f"{'US$' if currency == 'USD' else 'NT$'}{x:,.0f}"


def benchmark_names(comp: pdx.Comparison) -> list[str]:
    return list(comp.benchmarks)


@dataclass
class View:
    """一個組合 × 一個期間 × 一個基準 的全部畫面資料。"""

    label: str
    comp: pdx.Comparison
    period_code: str
    start: date | None
    bench_name: str
    rf: float
    stats: dict
    summary: dict
    ytd: float | None
    attribution: object = None  # tj.core.attribution.Attribution | None
    attribution_bench: str = ""

    @property
    def currency(self) -> str:
        return self.comp.currency

    @property
    def empty(self) -> bool:
        return not self.stats

    @cached_property
    def all_bench(self) -> dict[str, pdx.Stats]:
        """所選期間內每個基準的 Stats（同一組現金流）；沒價格的基準在 comparison 已排除。"""
        out: dict[str, pdx.Stats] = {}
        if self.comp.agg.empty:
            return out
        for name, series in self.comp.benchmarks.items():
            if name == self.bench_name and "bench" in self.stats:
                out[name] = self.stats["bench"]
                continue
            s = pdx.stats_for(self.comp.agg, series, self.rf, self.start)
            if "bench" in s:
                out[name] = s["bench"]
        return out


def build_view(
    data: pdx.PortfolioData,
    label: str,
    period_code: str = "ALL",
    bench_name: str | None = None,
    comp: pdx.Comparison | None = None,
) -> View:
    if comp is None:
        _, name, ccy = next(c for c in COMPARISONS if c[0] == label)
        comp = data.comparison(name, ccy)
    bench_name = bench_name if bench_name in comp.benchmarks else next(iter(comp.benchmarks))
    bench = comp.benchmarks[bench_name]
    end = comp.agg.index[-1] if not comp.agg.empty else (data.as_of or date.today())
    start = pdx.period_start(period_code, end)
    stats = pdx.stats_for(comp.agg, bench, data.rf, start) if not comp.agg.empty else {}
    ytd_stats = (
        pdx.stats_for(comp.agg, None, data.rf, pdx.period_start("YTD", end))
        if not comp.agg.empty
        else {}
    )
    attrib, attrib_bench = (
        pdx.attribution_for(data, comp, start) if not comp.agg.empty else (None, "")
    )
    return View(
        label=label,
        comp=comp,
        period_code=period_code,
        start=start,
        bench_name=bench_name,
        rf=data.rf,
        stats=stats,
        summary=pdx.summary(data, comp),
        ytd=ytd_stats["you"].twr if ytd_stats else None,
        attribution=attrib,
        attribution_bench=attrib_bench,
    )


# ---------------------------------------------------------------- 比較總覽＋結論
@dataclass
class CompRow:
    name: str  # "你" 或基準名稱
    twr: float | None
    xirr: float | None
    max_drawdown: float | None  # 負數
    sharpe: float | None
    end_value: float | None  # 你＝期末市值；基準＝同一組現金流投進基準的期末市值


def _row(name: str, s: pdx.Stats) -> CompRow:
    m = s.metrics
    return CompRow(name, s.twr, s.xirr, m.get("max_drawdown"), m.get("sharpe"), s.end_value)


def comparison_rows(v: View) -> list[CompRow]:
    """第一列是你，其後每個有價格的基準一列（所選期間、同一組現金流）。"""
    you = v.stats.get("you")
    if you is None:
        return []
    return [_row("你", you)] + [_row(n, s) for n, s in v.all_bench.items()]


def _signed_money(x: float, currency: str) -> str:
    return ("+" if x >= 0 else "−") + fmt_money(abs(x), currency)


def _pp(x: float) -> str:
    return f"{abs(x) * 100:,.1f} 個百分點"


def comparison_overview(v: View) -> pd.DataFrame:
    """比較總覽表：TWR、XIRR、最大回撤、Sharpe、同現金流期末市值、和你的差。"""
    rows = comparison_rows(v)
    if not rows:
        return pd.DataFrame()
    you_end = rows[0].end_value
    out = []
    for r in rows:
        diff = None
        if r.name != "你" and r.end_value is not None and you_end is not None:
            diff = r.end_value - you_end
        out.append(
            {
                "": r.name,
                "TWR": fmt_pct(r.twr),
                "XIRR（年化）": fmt_pct(r.xirr),
                "最大回撤": fmt_pct(r.max_drawdown),
                "Sharpe": fmt_num(r.sharpe),
                "期末市值（同現金流）": fmt_money(r.end_value, v.currency),
                "比你多／少": "—" if diff is None else _signed_money(diff, v.currency),
            }
        )
    return pd.DataFrame(out)


def conclusions(v: View, period_name: str = "") -> list[str]:
    """依數據自動寫的結論（只描述過去，不做預測、不給建議）。"""
    rows = comparison_rows(v)
    if not rows or rows[0].twr is None:
        return []
    you = rows[0]
    benches = [r for r in rows[1:] if r.twr is not None]
    when = f"{period_name}（{v.start or '第一筆'} 起）" if period_name else "所選期間"
    if not benches:
        return [f"{when}你的 TWR {fmt_pct(you.twr)}；沒有可比較的基準價格。"]
    ranked = sorted([you, *benches], key=lambda r: r.twr, reverse=True)
    rank = ranked.index(you) + 1
    out = [
        f"{when}你的 TWR {fmt_pct(you.twr)}，在你和 {len(benches)} 個基準共 "
        f"{len(ranked)} 個裡排第 {rank}（最高：{ranked[0].name} {fmt_pct(ranked[0].twr)}）。"
    ]
    ahead = [b for b in benches if you.twr >= b.twr]
    behind = [b for b in benches if you.twr < b.twr]
    if ahead:
        out.append(
            "領先：" + "、".join(f"{b.name}（{_pp(you.twr - b.twr)}）" for b in ahead) + "。"
        )
    if behind:
        out.append(
            "落後：" + "、".join(f"{b.name}（{_pp(b.twr - you.twr)}）" for b in behind) + "。"
        )
    if you.max_drawdown is not None:
        dd = [b for b in benches if b.max_drawdown is not None]
        deeper = [b.name for b in dd if b.max_drawdown < you.max_drawdown]
        msg = f"你的最大回撤 {fmt_pct(you.max_drawdown)}"
        if dd:
            msg += f"；{len(dd)} 個基準中有 {len(deeper)} 個跌得比你深"
            if deeper:
                msg += f"（{'、'.join(deeper)}）"
        out.append(msg + "。")
    money = [b for b in benches if b.end_value is not None and you.end_value is not None]
    if money:
        parts = []
        for b in sorted(money, key=lambda r: r.end_value, reverse=True):
            d = b.end_value - you.end_value
            parts.append(
                f"{b.name} 現在會{'多' if d >= 0 else '少'} {fmt_money(abs(d), v.currency)}"
            )
        out.append("同樣的錢、同一天投入：" + "；".join(parts) + "。")
    out.append("以上只描述過去的數字，不代表未來，也不是投資建議。")
    return out


# ---------------------------------------------------------------- 表格
def overview_cards(v: View) -> list[tuple[str, str]]:
    """總覽卡（標籤, 顯示值）。金額是到最新一天的累計；報酬率依所選期間。"""
    s, c = v.summary, v.currency
    you = v.stats.get("you")
    return [
        ("目前市值", fmt_money(s.get("value"), c)),
        ("投入本金（買進−賣出）", fmt_money(s.get("net_invested"), c)),
        ("已實現損益", fmt_money(s.get("realized"), c)),
        ("未實現損益", fmt_money(s.get("unrealized"), c)),
        ("股利", fmt_money(s.get("dividends"), c)),
        ("TWR（所選期間）", fmt_pct(you.twr if you else None)),
        ("XIRR（所選期間，年化）", fmt_pct(you.xirr if you else None)),
        ("今年報酬（TWR）", fmt_pct(v.ytd)),
    ]


def return_compare_table(v: View) -> pd.DataFrame:
    you, b = v.stats.get("you"), v.stats.get("bench")
    rows = [
        {"": "你", "TWR": fmt_pct(you.twr), "XIRR（年化）": fmt_pct(you.xirr)},
    ]
    if b is not None:
        rows.append(
            {
                "": f"{v.bench_name}（同現金流）",
                "TWR": fmt_pct(b.twr),
                "XIRR（年化）": fmt_pct(b.xirr),
            }
        )
    return pd.DataFrame(rows)


def metrics_table(v: View) -> pd.DataFrame:
    you, b = v.stats.get("you"), v.stats.get("bench")
    rows = []
    for key, name, kind in METRIC_ROWS:
        f = fmt_pct if kind == "pct" else fmt_num
        yv = you.metrics.get(key) if you else None
        bv = b.metrics.get(key) if b else None
        if key in ("beta", "correlation", "up_capture", "down_capture"):
            bv = 1.0  # 基準對自己
        if key == "alpha":
            bv = 0.0
        rows.append({"指標": name, "你": f(yv), v.bench_name: f(bv)})
    return pd.DataFrame(rows)


def _returns_from_index(idx: pd.Series) -> pd.Series:
    r = idx / idx.shift(1) - 1.0
    return r.fillna(0.0)


def monthly_returns(v: View) -> pd.DataFrame:
    """月報酬（你）：列＝年、欄＝1～12 月。"""
    you = v.stats.get("you")
    if you is None:
        return pd.DataFrame()
    m = pf.period_returns(_returns_from_index(you.index), "M")
    if m.empty:
        return pd.DataFrame()
    df = pd.DataFrame({"year": m.index.year, "month": m.index.month, "r": m.values})
    return df.pivot(index="year", columns="month", values="r").reindex(columns=range(1, 13))


def yearly_table(v: View) -> pd.DataFrame:
    you, b = v.stats.get("you"), v.stats.get("bench")
    if you is None:
        return pd.DataFrame()
    y = pf.period_returns(_returns_from_index(you.index), "Y")
    by = pf.period_returns(_returns_from_index(b.index), "Y") if b is not None else None
    rows = []
    for ts, r in y.items():
        br = float(by.get(ts)) if by is not None and ts in by.index else None
        rows.append(
            {
                "年度": str(ts.year),
                "你": fmt_pct(r),
                v.bench_name: fmt_pct(br),
                "差距": fmt_pct(r - br if br is not None else None),
            }
        )
    return pd.DataFrame(rows)


def allocation_tables(v: View) -> tuple[dict[str, float], pd.DataFrame]:
    by_mkt, top = pf.allocation(v.comp.daily)
    if not top.empty:
        top = top.assign(
            市值=[fmt_money(x, v.currency) for x in top["value"]],
            比重=[fmt_pct(x) for x in top["weight"]],
        ).rename(columns={"symbol": "代號", "market": "市場"})[["代號", "市場", "市值", "比重"]]
    return by_mkt, top


def risk_top_table(rep) -> pd.DataFrame:
    """風險儀表的前 5 大持股（只列比例，不列金額）。"""
    return pd.DataFrame(
        [(s, m, fmt_pct(w)) for s, m, w in rep.top], columns=["代號", "市場", "占總市值"]
    )


def contribution_table(v: View, n: int = 10) -> pd.DataFrame:
    df = pf.contribution(v.comp.daily, v.start)
    if df.empty:
        return df
    df = df[df["pnl"].abs() > 1e-6]
    pick = pd.concat([df.head(n), df.tail(n)]).drop_duplicates(subset=["symbol", "market"])
    return pick.sort_values("pnl", ascending=False).reset_index(drop=True)


# ---------------------------------------------------------------- 圖
def _layout(fig: go.Figure, title: str, *, pct_axis: bool = False, height: int = 360) -> go.Figure:
    fig.update_layout(
        title=title,
        height=height,
        margin={"l": 48, "r": 16, "t": 48, "b": 32},
        hovermode="x unified",
        legend={"orientation": "h", "y": -0.15},
        plot_bgcolor="white",
        font={"color": "#191919"},
    )
    fig.update_xaxes(showgrid=False, linecolor="#cccccc")
    fig.update_yaxes(gridcolor="#eeeeee", zeroline=False)
    if pct_axis:
        fig.update_yaxes(tickformat=".0%")
    return fig


def _sliced_agg(v: View) -> pd.DataFrame:
    return pf.slice_period(v.comp.agg, v.start)


def fig_assets(v: View) -> go.Figure:
    """市值（堆疊：台股／美股）vs 累計投入（買進−賣出，從所選期間起點的市值起算）。"""
    part = _sliced_agg(v)
    fig = go.Figure()
    if part.empty:
        return _layout(fig, "資產曲線")
    x = [pd.Timestamp(d) for d in part.index]
    tmpl = "%{y:,.0f}"
    if v.currency == "TWD":
        fig.add_scatter(
            x=x,
            y=part["value_tw"],
            name="台股市值",
            stackgroup="v",
            line={"width": 1, "color": C_TW},
            hovertemplate=tmpl,
        )
    fig.add_scatter(
        x=x,
        y=part["value_us"],
        name="美股市值",
        stackgroup="v",
        line={"width": 1, "color": C_US},
        hovertemplate=tmpl,
    )
    base = float(part["value"].iloc[0]) - float(part["buy"].iloc[0]) + float(part["sell"].iloc[0])
    invested = base + (part["buy"] - part["sell"]).cumsum()
    fig.add_scatter(
        x=x,
        y=invested,
        name="累計投入",
        line={"width": 2, "color": C_INVEST, "dash": "dot"},
        hovertemplate=tmpl,
    )
    return _layout(fig, f"資產曲線（{'台幣' if v.currency == 'TWD' else '美元'}）")


def fig_compare(v: View) -> go.Figure:
    """你＋全部有價格的基準，各一條線（顏色依實體固定；你最粗、畫在最上層）。"""
    fig = go.Figure()
    for name, s in v.all_bench.items():
        fig.add_scatter(
            x=[pd.Timestamp(d) for d in s.index.index],
            y=s.index,
            name=name,
            line={"width": 1.5, "color": bench_color(name)},
            hovertemplate="%{y:.1f}",
        )
    you = v.stats.get("you")
    if you is not None:
        fig.add_scatter(
            x=[pd.Timestamp(d) for d in you.index.index],
            y=you.index,
            name="你（TWR）",
            line={"width": 3, "color": C_YOU},
            hovertemplate="%{y:.1f}",
        )
    return _layout(fig, "跟大盤比：累計報酬（起點 = 100）", height=420)


def fig_drawdown(v: View) -> go.Figure:
    fig = go.Figure()
    bc = bench_color(v.bench_name)
    for key, name, color in (("you", "你", C_YOU), ("bench", v.bench_name, bc)):
        s = v.stats.get(key)
        if s is not None:
            fig.add_scatter(
                x=[pd.Timestamp(d) for d in s.drawdown.index],
                y=s.drawdown,
                name=name,
                line={"width": 2, "color": color},
                hovertemplate="%{y:.1%}",
            )
    return _layout(fig, "回撤（距前高）", pct_axis=True, height=280)


def fig_monthly(v: View) -> go.Figure:
    m = monthly_returns(v)
    fig = go.Figure()
    if m.empty:
        return _layout(fig, "月報酬（你）")
    lim = float(m.abs().max().max() or 0.01)
    text = m.map(lambda x: "" if pd.isna(x) else f"{x * 100:.1f}")
    fig.add_heatmap(
        z=m.values,
        x=[f"{c}月" for c in m.columns],
        y=[str(i) for i in m.index],
        text=text.values,
        texttemplate="%{text}",
        colorscale=DIVERGING,
        zmid=0,
        zmin=-lim,
        zmax=lim,
        showscale=False,
        xgap=2,
        ygap=2,
        hovertemplate="%{y} %{x}：%{z:.1%}<extra></extra>",
    )
    fig.update_yaxes(autorange="reversed", type="category")
    return _layout(fig, "月報酬（你，%）", height=max(200, 60 + 36 * len(m)))


def fig_allocation(v: View) -> go.Figure:
    """甜甜圈：台股／美股市值與比例。by_mkt 的 key 是 market_group 的「台股」／「美股」。"""
    by_mkt, _ = pf.allocation(v.comp.daily)
    fig = go.Figure()
    names = [n for n in MARKET_COLORS if by_mkt.get(n, 0) > 0]
    names += [n for n in by_mkt if n not in MARKET_COLORS and by_mkt[n] > 0]
    if names:
        fig.add_pie(
            labels=names,
            values=[by_mkt[n] for n in names],
            hole=0.55,
            sort=False,
            direction="clockwise",
            marker={"colors": [MARKET_COLORS.get(n, C_INVEST) for n in names]},
            texttemplate="%{label}<br>%{percent:.1%}",
            hovertemplate="%{label}：%{value:,.0f}（%{percent:.1%}）<extra></extra>",
        )
    fig = _layout(fig, "配置：台美市值比例", height=300)
    fig.update_layout(hovermode="closest")
    return fig


def fig_contribution(v: View) -> go.Figure:
    df = contribution_table(v)
    fig = go.Figure()
    if df.empty:
        return _layout(fig, "貢獻度")
    df = df.iloc[::-1]
    fig.add_bar(
        x=df["pnl"],
        y=df["symbol"],
        orientation="h",
        marker={"color": [C_POS if p >= 0 else C_NEG for p in df["pnl"]], "cornerradius": 4},
        hovertemplate="%{y}：%{x:,.0f}<extra></extra>",
    )
    fig.update_yaxes(type="category")
    return _layout(
        fig, "貢獻度：賺最多／虧最多（所選期間損益）", height=max(260, 24 * len(df) + 80)
    )


def attribution_table(v: View) -> pd.DataFrame:
    """報酬拆解：各塊金額與占總損益比例（最後一列總損益、殘差）。"""
    a = v.attribution
    if a is None:
        return pd.DataFrame(columns=["項目", "金額", "占總損益"])
    shares = a.shares()
    rows = [(k, fmt_money(x, v.currency), fmt_pct(shares[k])) for k, x in a.parts.items()]
    rows.append(
        ("總損益", fmt_money(a.total, v.currency), "100.0%" if shares["股利"] is not None else "—")
    )
    rows.append(("殘差（檢查用，應接近 0）", fmt_money(a.residual, v.currency), ""))
    return pd.DataFrame(rows, columns=["項目", "金額", "占總損益"])


def fig_attribution(v: View) -> go.Figure:
    """瀑布圖：股利 → 匯率 → 大盤 → 時機 → 選股 → 總損益。"""
    fig = go.Figure()
    a = v.attribution
    if a is None:
        return _layout(fig, "報酬拆解")
    names = [*a.parts, "總損益"]
    vals = [*a.parts.values(), a.total]
    fig.add_trace(
        go.Waterfall(
            x=names,
            y=vals,
            measure=["relative"] * len(a.parts) + ["total"],
            increasing={"marker": {"color": C_POS}},
            decreasing={"marker": {"color": C_NEG}},
            totals={"marker": {"color": C_INVEST}},
            connector={"line": {"color": "#cccccc"}},
            hovertemplate="%{x}：%{y:,.0f}<extra></extra>",
        )
    )
    fig.update_layout(showlegend=False)
    return _layout(fig, f"報酬拆解（所選期間；基準 {v.attribution_bench}，不含息）")


# ---------------------------------------------------------------- 手機版 HTML
def period_table(
    data: pdx.PortfolioData,
    label: str,
    bench_name: str | None = None,
    comp: pdx.Comparison | None = None,
) -> pd.DataFrame:
    rows = []
    for pname, code in pdx.PERIODS.items():
        v = build_view(data, label, code, bench_name, comp)
        you, b = v.stats.get("you"), v.stats.get("bench")
        rows.append(
            {
                "期間": pname,
                "你 TWR": fmt_pct(you.twr if you else None),
                f"{v.bench_name} TWR": fmt_pct(b.twr if b else None),
                "你 XIRR": fmt_pct(you.xirr if you else None),
            }
        )
    return pd.DataFrame(rows)


CSS = """
body{font-family:-apple-system,"Noto Sans TC","PingFang TC",sans-serif;margin:0;padding:12px;
color:#191919;background:#fff;max-width:760px;margin:auto}
h1{font-size:1.3rem}h2{font-size:1.1rem;margin-top:28px;border-bottom:1px solid #ddd}
.cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
.card{border:1px solid #e5e5e5;border-radius:8px;padding:8px;min-width:0}
.card .k{font-size:.75rem;color:#666}
.card .v{font-size:clamp(.85rem,4.2vw,1.05rem);font-weight:600;white-space:normal;
overflow-wrap:anywhere;word-break:break-word;line-height:1.25}
.card.bad{border-color:#d03b3b}.bad .v,.bad .n{color:#d03b3b}.card .n{font-size:.7rem;color:#666}
.tw{overflow-x:auto;-webkit-overflow-scrolling:touch}
table{border-collapse:collapse;width:100%;font-size:.85rem;margin:8px 0}
th,td{border-bottom:1px solid #eee;padding:4px 6px;text-align:right}
th:first-child,td:first-child{text-align:left}
.note{font-size:.75rem;color:#666}
details{margin:6px 0}summary{cursor:pointer;font-weight:600}
.idea{border-left:3px solid #e5e5e5;padding:2px 8px;margin:8px 0}.idea.due{border-color:#f2a600}
.idea .h{font-weight:600;font-size:.9rem}.idea .b{font-size:.85rem;white-space:pre-wrap}
"""

NOTES_N = 10  # 手機版「市場想法」列最近幾則


def _table_html(df: pd.DataFrame) -> str:
    if df is None or df.empty:
        return '<p class="note">沒有資料</p>'
    return '<div class="tw">' + df.to_html(index=False, border=0, escape=True) + "</div>"


def _cards_html(cards: list[tuple[str, str]]) -> str:
    return (
        '<div class="cards">'
        + "".join(
            f'<div class="card"><div class="k">{html.escape(k)}</div>'
            f'<div class="v">{html.escape(val)}</div></div>'
            for k, val in cards
        )
        + "</div>"
    )


def period_overview(
    data: pdx.PortfolioData, label: str, comp: pdx.Comparison | None = None
) -> pd.DataFrame:
    """各期間 TWR：你＋每個有價格的基準（同一組現金流），一期一列。"""
    rows = []
    for pname, code in pdx.PERIODS.items():
        v = build_view(data, label, code, None, comp)
        if v.empty:
            continue
        row = {"期間": pname}
        for r in comparison_rows(v):
            row[r.name] = fmt_pct(r.twr)
        rows.append(row)
    return pd.DataFrame(rows).fillna("—") if rows else pd.DataFrame()


def risk_html(rep) -> str:
    """精簡風險卡（全帳戶、台幣、只列比例）；rep 為 None 時回空字串。"""
    if rep is None or not getattr(rep, "gauges", None):
        return ""
    cards = "".join(
        f'<div class="card{" bad" if g.breach else ""}"><div class="k">{html.escape(g.name)}</div>'
        f'<div class="v">{html.escape(fmt_pct(g.value))}</div>'
        f'<div class="n">{html.escape(g.alert) + "：" if g.breach else ""}'
        f"{html.escape(g.note)}</div></div>"
        for g in rep.gauges
    )
    top = "、".join(f"{s} {fmt_pct(w)}" for s, _, w in rep.top)
    out = [
        "<h2>風險儀表（全帳戶）</h2>",
        f'<div class="cards">{cards}</div>',
        f'<p class="note">前 {len(rep.top)} 大持股：{html.escape(top) or "—"}｜{rep.as_of}｜'
        "上限在 config/portfolio.toml 的 [risk]；只描述現況，不是投資建議。</p>",
    ]
    return "\n".join(out)


def _idea_html(r: dict) -> str:
    chg = r.get("change")
    chg_s = f"{chg * 100:+.1f}%" if chg is not None else "—"
    head = f"#{r['id']} {r['note_date']}｜{r['scope']}｜{r['subject']}｜{r['view']}"
    tail = f"　至今 {chg_s}（{r.get('verdict', '—')}）"
    if r.get("due"):
        tail += f"　⏰ 回頭檢查日 {r.get('review_on')}"
    review = r.get("review")
    return (
        f'<div class="idea{" due" if r.get("due") else ""}">'
        f'<div class="h">{html.escape(head + tail)}</div>'
        f'<div class="b">{html.escape(str(r.get("body") or ""))}</div>'
        + (f'<div class="note">檢討：{html.escape(str(review))}</div>' if review else "")
        + "</div>"
    )


def notes_html(rows: list[dict] | None, n: int = NOTES_N) -> str:
    """市場想法段：到期待回顧的在最上面，再列最近 n 則＋命中率。rows 為 None（沒查）時回空字串。"""
    if rows is None:
        return ""
    from tj import notes as tn

    out = ["<h2>💡 市場想法</h2>"]
    if not rows:
        out.append('<p class="note">還沒有想法紀錄。</p>')
        return "\n".join(out)
    due = [r for r in rows if r.get("due")]
    ok, judged = tn.hit_rate(rows)
    out.append(
        _cards_html(
            [
                ("想法總數", str(len(rows))),
                ("該回頭看了", str(len(due))),
                ("看法與之後走勢一致", f"{ok}/{judged}（{ok / judged:.0%}）" if judged else "—"),
            ]
        )
    )
    if due:
        out.append("<h3>⏰ 該回頭看了</h3>")
        out.extend(_idea_html(r) for r in due)
    recent = [r for r in rows if not r.get("due")][:n]
    if recent:
        out.append(f"<details><summary>最近 {len(recent)} 則</summary>")
        out.extend(_idea_html(r) for r in recent)
        out.append("</details>")
    out.append(
        '<p class="note">一致＝看多→之後漲、看空→之後跌、中性→漲跌在 ±3% 內；觀察與沒查價的不算。'
        "寫檢討請到 Streamlit「市場想法」頁。只描述過去，不是投資建議。</p>"
    )
    return "\n".join(out)


def _slim(fig: go.Figure) -> go.Figure:
    """縮小嵌入資料：浮點改 float32、日期只留 YYYY-MM-DD（顯示格式由 hovertemplate 決定）。"""
    for tr in fig.data:
        for attr in ("x", "y"):
            val = getattr(tr, attr, None)
            if val is None:
                continue
            arr = np.asarray(val)
            if arr.size == 0:
                continue
            if arr.dtype.kind == "f":
                tr[attr] = arr.astype(np.float32)
            elif arr.dtype.kind == "M":
                tr[attr] = np.datetime_as_string(arr, unit="D")
            elif arr.dtype == object and all(isinstance(d, date) for d in arr):
                tr[attr] = [d.strftime("%Y-%m-%d") for d in arr]
    return fig


def render_html(
    data: pdx.PortfolioData,
    generated: str,
    *,
    notes_rows: list[dict] | None = None,
    risk_rep=None,
    n_notes: int = NOTES_N,
    plotly_js: str | bool = "cdn",
) -> str:
    """單檔 HTML：風險卡＋市場想法，再每個組合一段（比較總覽＋結論在最前面）。

    plotly_js："cdn"（預設，檔案小、手機要有網路才畫得出圖）或 True（內嵌，約多 4.6 MB、可離線）。
    notes_rows：notes.with_outcome 的結果；None＝不放市場想法段。risk_rep：RiskReport 或 None。
    """
    parts: list[str] = []
    first = True

    def fig_html(fig: go.Figure) -> str:
        nonlocal first
        out = _slim(fig).to_html(
            full_html=False,
            include_plotlyjs=plotly_js if first else False,
            config={"displayModeBar": False},
        )
        first = False
        return out

    for block in (risk_html(risk_rep), notes_html(notes_rows, n_notes)):
        if block:
            parts.append(block)
    for label, name, ccy in COMPARISONS:
        comp = data.comparison(name, ccy)
        ov = build_view(data, label, "ALL", None, comp)
        if not ov.empty:
            body = [f"<h2>{html.escape(label)}：比較總覽（全部期間）</h2>"]
            body.append(
                "<ul>" + "".join(f"<li>{html.escape(t)}</li>" for t in conclusions(ov)) + "</ul>"
            )
            body.append(_table_html(comparison_overview(ov)))
            body.append("<details><summary>各期間 TWR（你 vs 全部基準）</summary>")
            body.append(_table_html(period_overview(data, label, comp)))
            body.append("</details>")
            body.append(fig_html(fig_compare(ov)))
            body.append(fig_html(fig_assets(ov)))
            parts.append("\n".join(body))
        for bench in benchmark_names(comp):
            v = build_view(data, label, "ALL", bench, comp)
            if v.empty:
                continue
            title = f"{label} vs {bench}"
            body = [f"<h2>{html.escape(title)}</h2>"]
            body.append(_cards_html(overview_cards(v)))
            body.append(_table_html(period_table(data, label, bench, comp)))
            body.append("<details><summary>風險指標（全期間）</summary>")
            body.append(_table_html(metrics_table(v)))
            body.append(fig_html(fig_drawdown(v)))
            body.append("</details>")
            body.append("<details><summary>月報酬／年度報酬</summary>")
            body.append(fig_html(fig_monthly(v)))
            body.append(_table_html(yearly_table(v)))
            body.append("</details>")
            if bench == benchmark_names(comp)[0]:
                _, top = allocation_tables(v)
                body.append("<details><summary>配置與貢獻度</summary>")
                body.append(fig_html(fig_allocation(v)))
                body.append(_table_html(top))
                body.append(fig_html(fig_contribution(v)))
                body.append("</details>")
            parts.append("\n".join(body))
    notes = [
        f"資料截至 {data.as_of}；產生時間 {html.escape(generated)}。",
        f"無風險利率 {fmt_pct(data.rf, 2)}（config/portfolio.toml）。",
        html.escape(pdx.TWR_VS_XIRR),
        "基準皆含息；基準 XIRR = 把你的同一組現金流投進基準。金額為重建估計值（平均成本法、"
        "美股換台幣用最新匯率近似）。",
        "只描述歷史數字，不是投資建議。",
    ]
    if plotly_js == "cdn":
        notes.append("圖表程式從網路載入（cdn.plot.ly）；離線時只看得到文字和表格。")
    if data.no_price:
        notes.append("抓不到收盤價、以最近成交價估市值：" + html.escape("、".join(data.no_price)))
    return (
        '<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>資產成長</title><style>{CSS}</style></head><body>"
        "<h1>📈 資產成長</h1>"
        + "".join(f'<p class="note">{n}</p>' for n in notes)
        + "\n".join(parts)
        + "</body></html>"
    )
