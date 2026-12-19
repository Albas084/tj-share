"""持股核對：每月月底「對帳單庫存」vs「日誌依成交推算的持股」。

UI 只呼叫 tj 模組，不寫商業邏輯。只讀資料庫，不下單、不連券商，也不提供投資建議。
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from tj import config, db
from tj.holdings_check import check_month, snapshot_accounts, snapshot_months
from tj.ui_nav import top_nav

st.set_page_config(page_title="持股核對", page_icon="🧮", layout="wide")
top_nav("pages/3_持股核對.py")
st.title("🧮 持股核對")
st.caption(
    "對帳單庫存（元大：月對帳單月底庫存；IBKR：每份對帳單期末的股票持股）"
    "vs 日誌依成交推算的持股。IBKR 只比股票（選擇權日誌沒匯入）。"
    "差額 = 對帳單 − 日誌；⚠ = 可能是日誌開始前就持有的期初持股。"
)


@st.cache_resource
def get_conn(path: str):
    conn = db.connect(path, check_same_thread=False)
    db.init_db(conn)
    return conn


conn = get_conn(str(config.db_path()))

accounts = snapshot_accounts(conn)
if not accounts:
    st.info("還沒有對帳單庫存快照。先匯入元大月對帳單或 IBKR 對帳單 CSV。")
    st.stop()

c1, c2, c3 = st.columns([1, 1, 1])
account = c1.selectbox("帳戶", accounts, key="hc_account")
months = snapshot_months(conn, account)
month = c2.selectbox("月份", months, key="hc_month")
only_diff = c3.checkbox("只看有差異", value=True, key="hc_only_diff")

res = check_month(conn, account, month)
n_diff = len(res.diffs)
n_warn = sum(1 for r in res.diffs if r.maybe_opening)
st.write(
    f"截至 {res.as_of}：共 {len(res.rows)} 檔，一致 {len(res.rows) - n_diff} 檔，"
    f"有差異 {n_diff} 檔（其中 ⚠ 可能是期初持股 {n_warn} 檔）"
)

rows = res.diffs if only_diff else res.rows
if not rows:
    st.success("這個月份對帳單庫存與日誌持股一致。" if only_diff else "沒有持股。")
else:
    df = pd.DataFrame(
        [
            {
                "股票": r.label,
                "對帳單股數": r.statement_qty,
                "日誌股數": r.journal_qty,
                "差額": r.diff,
                "狀態": "一致"
                if r.matched
                else ("⚠ 可能是期初持股" if r.maybe_opening else "有差異"),
            }
            for r in rows
        ]
    )
    st.dataframe(
        df,
        hide_index=True,
        use_container_width=True,
        column_config={
            c: st.column_config.NumberColumn(
                format="%,.4f"
                if any(abs(r.statement_qty - round(r.statement_qty)) > 1e-9 for r in rows)
                or any(abs(r.journal_qty - round(r.journal_qty)) > 1e-9 for r in rows)
                else "%,.0f"
            )
            for c in ("對帳單股數", "日誌股數", "差額")
        },
    )
