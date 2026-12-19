"""對帳：每個月、每個帳戶一張對帳卡（日誌 vs 券商對帳單）。

UI 只呼叫 tj 模組，不寫商業邏輯。只讀資料庫，不下單、不連券商，也不提供投資建議。
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from tj import config, db
from tj.core import reconcile as rc
from tj.reconcile import build_cards, reconcile_accounts
from tj.ui_nav import top_nav

st.set_page_config(page_title="對帳", page_icon="🧾", layout="wide")
top_nav("pages/6_對帳.py")
st.title("🧾 對帳")
st.caption(
    "每月對帳卡：日誌算出的月底持股、當月已實現、股利、費用 vs 券商對帳單。"
    "差距 > 1% 且超過小門檻（TWD 50／USD 2）標 🔴，有差距但沒到門檻標 🟡；"
    "⚪＝沒有對帳單或對帳單沒有這一項（不算錯）。"
)


@st.cache_resource
def get_conn(path: str):
    conn = db.connect(path, check_same_thread=False)
    db.init_db(conn)
    return conn


conn = get_conn(str(config.db_path()))
accounts = reconcile_accounts(conn)
if not accounts:
    st.info("還沒有成交或對帳單資料。")
    st.stop()

c1, c2 = st.columns([1, 1])
account = c1.selectbox("帳戶", accounts, key="rc_account")
only_bad = c2.checkbox("只看有差距的月份", value=False, key="rc_only_bad")
cards = build_cards(conn, account)
if only_bad:
    cards = [c for c in cards if c.status in (rc.RED, rc.WARN)]
if not cards:
    st.success("沒有差距的月份。")
    st.stop()

n_red = sum(1 for c in cards if c.status == rc.RED)
n_stmt = sum(1 for c in cards if c.has_statement)
st.write(f"共 {len(cards)} 個月，有對帳單 {n_stmt} 個月，🔴 差距大 {n_red} 個月")


def _cell(item: rc.Item) -> str:
    if item.status == rc.NA:
        return "⚪"
    return f"{rc.STATUS_ICON[item.status]} {rc.fmt_pct(item.pct)}"


summary = pd.DataFrame(
    [
        {
            "月份": c.month,
            "狀態": f"{rc.STATUS_ICON[c.status]} {rc.STATUS_TEXT[c.status]}",
            **{i.label: _cell(i) for i in c.items},
            "可能原因": "；".join(r for rs in c.reasons().values() for r in rs),
        }
        for c in cards
    ]
)
st.dataframe(summary, hide_index=True, use_container_width=True)

month = st.selectbox("看哪個月的明細", [c.month for c in cards], key="rc_month")
card = next(c for c in cards if c.month == month)
st.markdown(
    f"### {rc.STATUS_ICON[card.status]} {account} {card.month}：{rc.STATUS_TEXT[card.status]}"
)
detail = pd.DataFrame(
    [
        {
            "項目": i.label,
            "單位": i.unit,
            "日誌": i.journal,
            "對帳單": i.broker,
            "差距": i.diff,
            "差距%": rc.fmt_pct(i.pct),
            "狀態": f"{rc.STATUS_ICON[i.status]} {rc.STATUS_TEXT[i.status]}",
            "說明": i.note,
        }
        for i in card.items
    ]
)
st.dataframe(
    detail,
    hide_index=True,
    use_container_width=True,
    column_config={
        c: st.column_config.NumberColumn(format="%,.2f") for c in ("日誌", "對帳單", "差距")
    },
)
reasons = card.reasons()
if reasons:
    labels = {i.key: i.label for i in card.items}
    st.markdown("**可能原因**")
    for key, rs in reasons.items():
        st.markdown(f"- {labels[key]}：" + "；".join(rs))
