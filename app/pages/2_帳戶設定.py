"""帳戶設定：帳戶分類名、單筆風險上限 %、單一倉位上限 %、停損容許值、帳戶權益快照。

帳戶名稱只寫券商名稱或自己取的分類名（元大、富邦、IBKR-短期、IBKR-長期），不要填帳號。
UI 只呼叫 tj 模組，不寫商業邏輯。不下單、不連券商，也不提供投資建議。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import streamlit as st

from tj import config, db
from tj.ui_nav import top_nav

st.set_page_config(page_title="帳戶設定", page_icon="🏦", layout="wide")
top_nav("pages/2_帳戶設定.py")
st.title("🏦 帳戶設定")
st.caption("帳戶名稱只寫券商名稱或分類名（例如「元大」「IBKR-短期」），不要填帳號。")


@st.cache_resource
def get_conn(path: str):
    conn = db.connect(path, check_same_thread=False)
    db.init_db(conn)
    return conn


conn = get_conn(str(config.db_path()))

with st.form("new_account"):
    new_name = st.text_input("新增帳戶（券商名稱或分類名）", key="new_account_name")
    if st.form_submit_button("新增帳戶", key="add_account"):
        try:
            db.create_account(conn, new_name)
            st.success(f"已新增帳戶「{new_name.strip()}」")
        except ValueError as e:
            st.error(f"無法新增：{e}")

accounts = db.list_accounts(conn)
if not accounts:
    st.info("還沒有帳戶。先新增一個，或到首頁記一筆交易（會自動建立帳戶）。")
    st.stop()

by_name = {a["name"]: a for a in accounts}
name = st.selectbox("帳戶", list(by_name), key="acct_pick")
a = by_name[name]

st.subheader("風險上限與自動檢查")
with st.form(f"limits_{name}"):
    c1, c2, c3 = st.columns(3)
    max_risk = c1.number_input(
        "單筆風險上限（占帳戶權益 %，0 = 不設）",
        min_value=0.0,
        max_value=100.0,
        value=float(a["max_risk_pct"] or 0.0),
        step=0.1,
        key=f"max_risk_{name}",
    )
    max_pos = c2.number_input(
        "單一倉位上限（占帳戶權益 %，0 = 不設）",
        min_value=0.0,
        max_value=100.0,
        value=float(a["max_position_pct"] or 0.0),
        step=1.0,
        key=f"max_pos_{name}",
    )
    tol = c3.number_input(
        "「沒守停損」容許值（%）",
        min_value=0.0,
        max_value=100.0,
        value=float(a["stop_tolerance_pct"] or 0.0),
        step=0.1,
        key=f"tol_{name}",
        help="出場價低於「停損價 ×（1 − 容許值%）」才標記；預設 0 = 低於停損價就標記",
    )
    if st.form_submit_button("儲存設定", type="primary", key="save_limits"):
        try:
            db.update_account_limits(
                conn,
                name,
                max_risk_pct=max_risk or None,
                max_position_pct=max_pos or None,
                stop_tolerance_pct=tol,
            )
            st.success("已儲存")
        except ValueError as e:
            st.error(f"無法儲存：{e}")

st.subheader("帳戶權益快照")
st.caption(
    "倉位 %、風險 % 用「進場日當天或之前最近一筆」快照計算；沒有快照就顯示「無法計算」。"
    "快照是台幣、交易是美元時，用買進那筆的匯率換算。"
)
with st.form(f"equity_{name}"):
    c1, c2, c3 = st.columns(3)
    as_of = c1.date_input("日期", value=date.today(), key=f"eq_date_{name}")
    equity = c2.number_input(
        "帳戶權益（現金＋持股市值）", min_value=0.0, value=0.0, step=1000.0, key=f"eq_amt_{name}"
    )
    ccy = c3.selectbox("幣別", ["TWD", "USD"], key=f"eq_ccy_{name}")
    if st.form_submit_button("儲存快照", key="save_equity"):
        try:
            db.set_equity_snapshot(conn, name, as_of.isoformat(), equity, ccy)
            st.success(f"已儲存 {as_of} 的權益快照")
        except ValueError as e:
            st.error(f"無法儲存：{e}")

snaps = db.list_equity_snapshots(conn, name)
if snaps:
    df = pd.DataFrame(snaps).rename(
        columns={"account": "帳戶", "as_of": "日期", "equity": "權益", "currency": "幣別"}
    )
    st.dataframe(
        df,
        hide_index=True,
        column_config={"權益": st.column_config.NumberColumn(format="localized")},
    )
    del_day = st.selectbox("刪除某天的快照", [s["as_of"] for s in snaps], key=f"del_{name}")
    if st.button("刪除這筆快照", key="delete_equity"):
        db.delete_equity_snapshot(conn, name, del_day)
        st.success(f"已刪除 {del_day} 的快照")
        st.rerun()
else:
    st.info("這個帳戶還沒有權益快照。")
