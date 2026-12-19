"""市場想法：沒有買賣也能記下對大盤／板塊／個股的看法，到期回頭對照走勢、寫檢討。

UI 只呼叫 tj 模組（tj.notes、tj.prices），不寫商業邏輯。只描述過去，不提供投資建議。
"""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import streamlit as st

from tj import config, db, notes
from tj.prices import latest_closes, load_prices
from tj.ui_nav import top_nav

st.set_page_config(page_title="市場想法", page_icon="💡", layout="wide")
top_nav("pages/5_市場想法.py")
st.title("💡 市場想法")
st.caption(
    "沒買東西也能記：對大盤、板塊、個股的看法。填了市場代號的，之後會自動對照最新收盤；"
    "到了回頭檢查日會提醒你寫檢討。只記錄與描述過去，不構成投資建議。"
)


@st.cache_resource
def get_conn(path: str):
    conn = db.connect(path, check_same_thread=False)
    db.init_db(conn)
    return conn


conn = get_conn(str(config.db_path()))
today = date.today()

# ---------------------------------------------------------------- 新增
with st.form("note_form", clear_on_submit=True):
    st.subheader("記一則想法")
    c1, c2, c3, c4 = st.columns(4)
    scope = c1.selectbox("類型", notes.SCOPES, index=2)
    subject = c2.text_input(
        "標的／板塊", placeholder="例：SPY、2330、半導體", help="可查價的請填代號，再選市場"
    )
    market = c3.selectbox(
        "市場（查價用）",
        [None, *notes.MARKETS],
        format_func=lambda m: "不查價" if m is None else m,
        index=0,
    )
    view = c4.selectbox("看法", notes.VIEWS)
    body = st.text_area(
        "想法",
        placeholder="看到什麼、為什麼這樣想、什麼情況代表想錯了…",
        height=120,
    )
    c1, c2, c3 = st.columns(3)
    note_date = c1.date_input("記錄日", value=today)
    price = c2.number_input(
        "當時價格（選填，0 = 用當天收盤自動帶入）", min_value=0.0, value=0.0, format="%.4f"
    )
    review_on = c3.date_input("回頭檢查日（選填）", value=today + timedelta(days=30))
    submitted = st.form_submit_button("儲存", type="primary")

if submitted:
    px = price or None
    if px is None and market:
        px = notes.close_on(load_prices(conn), subject.strip().upper(), market, note_date)
    try:
        nid = notes.add_note(
            conn,
            notes.NoteInput(
                note_date=note_date,
                scope=scope,
                subject=subject,
                view=view,
                body=body,
                market=market,
                price_at_note=px,
                review_on=review_on,
            ),
        )
    except ValueError as e:
        st.error(f"沒有儲存：{e}")
    else:
        msg = f"已儲存 #{nid}"
        if market and px is None:
            msg += "（還沒有這檔的收盤價：跑 scripts/fetch_prices.py 後就能對照）"
        st.success(msg)

# ---------------------------------------------------------------- 列表
rows = notes.with_outcome(notes.list_notes(conn), latest_closes(conn), today)
if not rows:
    st.info("還沒有想法紀錄。")
    st.stop()

due = [r for r in rows if r["due"]]
ok, judged = notes.hit_rate(rows)
m1, m2, m3 = st.columns(3)
m1.metric("想法總數", len(rows))
m2.metric("該回頭看了", len(due), help="到了回頭檢查日、還沒寫檢討的筆記")
m3.metric(
    "看法與之後走勢一致",
    f"{ok}/{judged}" if judged else "—",
    help="看多→之後漲、看空→之後跌、中性→漲跌在 ±3% 內；觀察與沒查價的不算",
)

if due:
    st.subheader("⏰ 該回頭看了")
    for r in due:
        with st.container(border=True):
            chg = f"{r['change'] * 100:+.1f}%" if r["change"] is not None else "—"
            st.markdown(
                f"**#{r['id']} {r['note_date']}｜{r['scope']}｜{r['subject']}｜{r['view']}**"
                f"　至今 {chg}（{r['verdict']}）"
            )
            st.write(r["body"])
            text = st.text_area("檢討：當時想對了什麼、錯了什麼？", key=f"due_review_{r['id']}")
            if st.button("儲存檢討", key=f"due_save_{r['id']}"):
                notes.set_review(conn, r["id"], text)
                st.rerun()

st.subheader("全部想法")
f1, f2, f3 = st.columns(3)
scope_pick = f1.multiselect("類型", notes.SCOPES, default=list(notes.SCOPES), key="note_scope")
view_pick = f2.multiselect("看法", notes.VIEWS, default=list(notes.VIEWS), key="note_view")
q = f3.text_input("搜尋（標的或內容）", key="note_q").strip().lower()
shown = [
    r
    for r in rows
    if r["scope"] in scope_pick
    and r["view"] in view_pick
    and (not q or q in r["subject"].lower() or q in r["body"].lower())
]
df = pd.DataFrame(
    [
        {
            "編號": r["id"],
            "記錄日": r["note_date"],
            "類型": r["scope"],
            "標的": r["subject"],
            "看法": r["view"],
            "當時價": r["price_at_note"],
            "最新收盤": r["now_price"],
            "至今漲跌%": r["change"] * 100 if r["change"] is not None else None,
            "看法 vs 走勢": r["verdict"],
            "想法": r["body"],
            "回頭檢查日": r["review_on"],
            "檢討": r["review"] or "",
        }
        for r in shown
    ]
)
st.dataframe(
    df,
    hide_index=True,
    column_config={
        "當時價": st.column_config.NumberColumn(format="%.2f"),
        "最新收盤": st.column_config.NumberColumn(format="%.2f"),
        "至今漲跌%": st.column_config.NumberColumn(format="%+.1f%%"),
        "想法": st.column_config.TextColumn(width="large"),
    },
)

with st.expander("寫或改檢討／刪除一則"):
    ids = [r["id"] for r in shown]
    if ids:
        pick = st.selectbox("筆記編號", ids, key="note_pick")
        cur = next(r for r in shown if r["id"] == pick)
        text = st.text_area("檢討", value=cur["review"] or "", key=f"edit_review_{pick}")
        c1, c2 = st.columns(2)
        if c1.button("儲存檢討", key="note_save_review"):
            notes.set_review(conn, pick, text)
            st.rerun()
        sure = c2.checkbox("確定要刪除", key=f"note_sure_{pick}")
        if c2.button("刪除這則", key="note_delete", disabled=not sure):
            notes.delete_note(conn, pick)
            st.rerun()
