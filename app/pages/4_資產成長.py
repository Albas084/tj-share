"""資產成長＋大盤比較。

UI 只呼叫 tj 模組（tj.portfolio_data 計算、tj.portfolio_view 表格與圖），不寫商業邏輯。
只讀資料庫，不下單、不連券商、不連網；只描述歷史數字，不提供投資建議。
"""

from __future__ import annotations

import streamlit as st

from tj import config, db
from tj import portfolio_data as pdx
from tj import portfolio_view as pv
from tj.core import attribution as attr
from tj.ui_nav import top_nav

st.set_page_config(page_title="資產成長", page_icon="📈", layout="wide")
top_nav("pages/4_資產成長.py")
st.title("📈 資產成長")


@st.cache_resource
def get_conn(path: str):
    conn = db.connect(path, check_same_thread=False)
    db.init_db(conn)
    return conn


@st.cache_resource(ttl=600, show_spinner="重建每日市值中…")
def load(path: str, rf: float) -> pdx.PortfolioData:
    return pdx.build(get_conn(path), rf=rf)


rf = config.risk_free_rate()
data = load(str(config.db_path()), rf)
if data.rebuild.daily.empty:
    st.info("還沒有成交或收盤價。先匯入成交，再跑 `uv run python scripts/fetch_prices.py`。")
    st.stop()

# 風險儀表（全帳戶、台幣；固定看最新一天，不跟下面的組合／期間連動）
st.subheader("風險儀表")
rr = pdx.risk_report(data, config.risk_limits())
cols = st.columns(len(rr.gauges))
for col, g in zip(cols, rr.gauges, strict=True):
    col.metric(g.name, pv.fmt_pct(g.value))
    if g.breach:
        col.markdown(f":red[**{g.alert}**：{g.note}]")
    else:
        col.caption(g.note)
with st.expander("前 5 大持股（占總市值）"):
    st.dataframe(pv.risk_top_table(rr), hide_index=True)
st.caption(
    f"全帳戶、台幣計、{rr.as_of}｜上限與熔斷門檻在 config/portfolio.toml 的 [risk] 改｜"
    "只描述現況，不是投資建議。"
)

c1, c2, c3 = st.columns([1.2, 1, 1])
label = c1.selectbox("組合", [c[0] for c in pv.COMPARISONS], key="pf_comp")
_, name, ccy = next(c for c in pv.COMPARISONS if c[0] == label)
comp = data.comparison(name, ccy)
if not comp.benchmarks:
    st.info("還沒有大盤基準的價格，沒辦法比較。先跑 `uv run python scripts/fetch_prices.py`。")
    st.stop()
bench_name = c2.selectbox("細看哪個基準（含息）", pv.benchmark_names(comp), key="pf_bench")
period = c3.radio("期間", list(pdx.PERIODS), index=4, horizontal=True, key="pf_period")
v = pv.build_view(data, label, pdx.PERIODS[period], bench_name, comp)

st.caption(
    f"資料截至 {data.as_of}｜無風險利率 {pv.fmt_pct(rf, 2)}（config/portfolio.toml）｜"
    "金額是到最新一天的累計，報酬率依所選期間。只描述歷史數字，不是投資建議。"
)
if v.empty:
    st.info("這個期間沒有資料。")
    st.stop()

# 0. 比較總覽＋結論（你 vs 全部基準，所選期間）
st.subheader("比較總覽")
for line in pv.conclusions(v, period):
    st.markdown(f"- {line}")
st.dataframe(pv.comparison_overview(v), hide_index=True)
st.caption(
    "期末市值（同現金流）：把你的每一筆買進、賣出、股利，同一天換成基準，到期末的市值。"
    "最大回撤＝期間內從前高跌最深的幅度。"
)
st.plotly_chart(pv.fig_compare(v), width="stretch")

# 1. 總覽卡
st.subheader("總覽")
cards = pv.overview_cards(v)
for row in (cards[:4], cards[4:]):
    cols = st.columns(len(row))
    for col, (k, val) in zip(cols, row, strict=True):
        col.metric(k, val)
st.caption(pdx.TWR_VS_XIRR)

# 2. 資產曲線
st.plotly_chart(pv.fig_assets(v), width="stretch")

# 3. 跟所選基準比（下拉選單那一個）
st.subheader(f"跟 {v.bench_name} 比")
st.dataframe(pv.return_compare_table(v), hide_index=True)
st.caption("基準 XIRR：把你的同一組現金流（同日投入、同日取出）投進基準算出的年化報酬。")

# 4. 風險指標
st.subheader("風險指標")
cl, cr = st.columns([1, 1.4])
cl.dataframe(pv.metrics_table(v), hide_index=True, height=422)
cr.plotly_chart(pv.fig_drawdown(v), width="stretch")

# 5. 月報酬＋年度報酬
st.subheader("月報酬與年度報酬")
st.plotly_chart(pv.fig_monthly(v), width="stretch")
st.dataframe(pv.yearly_table(v), hide_index=True)

# 6. 配置
st.subheader("配置（最新一天）")
by_mkt, top = pv.allocation_tables(v)
cl, cr = st.columns([1, 1.4])
cl.plotly_chart(pv.fig_allocation(v), width="stretch")
cr.dataframe(top, hide_index=True)
st.caption("產業分類之後補。")

# 7. 貢獻度
st.subheader("貢獻度")
st.plotly_chart(pv.fig_contribution(v), width="stretch")

# 8. 報酬拆解
st.subheader("報酬拆解")
st.markdown(attr.describe(v.attribution))
cl, cr = st.columns([1.4, 1])
cl.plotly_chart(pv.fig_attribution(v), width="stretch")
cr.dataframe(pv.attribution_table(v), hide_index=True)
st.caption(
    "股利＝收到的股利（淨額）；匯率＝美股部位因 USD/TWD 變動的損益（美元計價時為 0）；"
    "大盤＝期初一次投入淨投入金額到基準的損益；時機＝照你實際的買賣時點投入基準 − 期初一次投入；"
    "選股＝剩下的（你的持股 vs 同一組現金流買基準）。基準用不含息價格。"
    "只描述過去，不是投資建議。"
)

with st.expander("資料說明"):
    st.write(
        "每日市值 = 成交逐筆累加的持股 × 每日未還原收盤價（yfinance）× 央行匯率。"
        "股利視為取出的報酬、不假設再投入；基準用含息報酬。"
    )
    if data.no_price:
        st.write("抓不到收盤價、以最近成交價估市值：" + "、".join(data.no_price))
    if data.openings:
        st.write("推算期初持股：" + "、".join(sorted({f.symbol for f in data.openings})))
