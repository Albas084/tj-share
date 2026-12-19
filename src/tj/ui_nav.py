"""每頁最上方的頁面切換列（Streamlit UI 小工具，不含商業邏輯；tj.core 不得 import 本檔）。

Streamlit 側邊欄在手機上預設收起，所以每頁頂端再放一排按鈕，一鍵跳到其他頁。
路徑相對於 app/Home.py（streamlit run app/Home.py）。
"""

from __future__ import annotations

import os

import streamlit as st

PAGES: tuple[tuple[str, str, str], ...] = (
    ("Home.py", "交易日誌", "📒"),
    ("pages/1_交易檢討.py", "交易檢討", "📝"),
    ("pages/5_市場想法.py", "市場想法", "💡"),
    ("pages/4_資產成長.py", "資產成長", "📈"),
    ("pages/3_持股核對.py", "持股核對", "🧮"),
    ("pages/6_對帳.py", "對帳", "🧾"),
    ("pages/2_帳戶設定.py", "帳戶設定", "🏦"),
)


# 窄畫面（手機 375px）st.metric 的數字預設單行＋省略號，會被截成「123,…」：改成可換行＋依寬度縮字
METRIC_CSS = """<style>
[data-testid="stMetricValue"],[data-testid="stMetricValue"] > div,
[data-testid="stMetricLabel"],[data-testid="stMetricLabel"] p{
white-space:normal !important;overflow:visible !important;text-overflow:clip !important;
overflow-wrap:anywhere;word-break:break-word}
[data-testid="stMetricValue"]{font-size:clamp(1.1rem,5.5vw,2.25rem) !important;line-height:1.2}
</style>"""


def wrap_metrics() -> None:
    st.markdown(METRIC_CSS, unsafe_allow_html=True)


def top_nav(current: str) -> None:
    """current＝目前這頁（PAGES 第一欄）；目前頁顯示成粗體、不可點。每頁也一併套用 METRIC_CSS。"""
    wrap_metrics()
    if os.environ.get("TJ_DEMO"):
        st.warning("示範資料：價格、匯率、損益和大盤走勢全部是假的。")
    cols = st.columns(len(PAGES))
    for col, (path, label, icon) in zip(cols, PAGES, strict=True):
        if path == current:
            col.markdown(f"**{icon} {label}**")
            continue
        try:
            col.page_link(path, label=label, icon=icon)
        except Exception:  # 單頁測試（AppTest 直接跑子頁）找不到其他頁時退回純文字
            col.markdown(f"{icon} {label}")
