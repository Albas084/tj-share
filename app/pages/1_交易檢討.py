"""交易檢討：填每筆交易的計畫與檢討欄位，看自動檢查標記與週檢討統計，匯出檢討輸入檔。

UI 只呼叫 tj 模組，不寫商業邏輯。不下單、不連券商、不呼叫任何 LLM API，也不提供投資建議。
"""

from __future__ import annotations

import json
import tomllib

import pandas as pd
import streamlit as st

from tj import config, db, review_data
from tj.core import review_stats as rs
from tj.core.plan import FLAGS, flag_labels, pct_text
from tj.core.review import (
    EMOTIONS,
    EXIT_REASONS,
    FOLLOWED_PLAN,
    available_weeks,
    week_bounds,
    weekly_stats,
    weekly_stats_by_account,
)
from tj.export import write_review_input
from tj.ui_nav import top_nav

st.set_page_config(page_title="交易檢討", page_icon="📝", layout="wide")
top_nav("pages/1_交易檢討.py")
st.title("📝 交易檢討")
st.caption("只描述過去的紀錄，不構成投資建議。自動檢查標記只說明發生了什麼，不是建議。")

ALL = "（全部帳戶）"


@st.cache_resource
def get_conn(path: str):
    conn = db.connect(path, check_same_thread=False)
    db.init_db(conn)
    return conn


def _r_text(r: float | None) -> str:
    return "無" if r is None else f"{r:+.2f}R"


conn = get_conn(str(config.db_path()))
acct_pick = st.selectbox("帳戶", [ALL, *db.account_names(conn)], key="acct_filter")
account = None if acct_pick == ALL else acct_pick
rows = db.list_trades(conn, account=account)
if not rows:
    st.info("還沒有交易紀錄，先到首頁記一筆。" if account is None else "這個帳戶還沒有交易。")
    st.stop()

# ---------------------------------------------------------------- 單筆檢討
st.subheader("單筆檢討")
by_id = {r["trade_id"]: r for r in rows}


def _label(tid: int) -> str:
    r = by_id[tid]
    day = r["closed_local_date"].isoformat() if r["closed_local_date"] else "未平倉"
    todo = "" if r["followed_plan"] and r["review"] else "（未填檢討）"
    flag = "⚠" if r["flags"] else ""
    return (
        f"#{tid} {r['account']}｜{r['label']} {r['market']}｜{day}｜"
        f"{_r_text(r['r_multiple'])}{flag}{todo}"
    )


tid = st.selectbox("選擇交易", list(by_id), format_func=_label, key="trade_pick")
t = by_id[tid]
opt = [""]

c1, c2, c3, c4 = st.columns(4)
c1.metric(
    "倉位占帳戶",
    pct_text(t["position_pct"]),
    help="買進金額 ÷ 帳戶權益（進場日當天或之前最近一筆快照）；沒有快照 = 無法計算",
)
c2.metric("單筆風險占帳戶", pct_text(t["risk_pct"]), help="初始風險 ÷ 帳戶權益")
c3.metric("持有天數", "未平倉" if t["holding_days"] is None else f"{t['holding_days']} 天")
snap = t["equity_snapshot"]
c4.metric(
    "使用的權益快照",
    "無" if snap is None else f"{snap['as_of']}",
    help=None if snap is None else f"{snap['equity']:,} {snap['currency']}",
)
if t["flags"]:
    st.warning("自動檢查：" + "、".join(flag_labels(t["flags"])))
if snap is None:
    st.caption(
        "這個帳戶在進場日以前沒有權益快照，倉位 %／風險 % 無法計算（到「帳戶設定」頁新增）。"
    )

with st.form(f"review_form_{tid}"):
    st.markdown("**計畫**")
    c1, c2, c3, c4 = st.columns(4)
    entry = c1.number_input(
        f"計畫進場價（{t['currency']}，0 = 未填）",
        min_value=0.0,
        value=float(t["planned_entry"] or 0.0),
        key=f"entry_{tid}",
    )
    stop = c2.number_input(
        f"計畫停損價（{t['currency']}，0 = 未填）",
        min_value=0.0,
        value=float(t["planned_stop"] or 0.0),
        key=f"stop_{tid}",
    )
    target = c3.number_input(
        f"計畫目標價（{t['currency']}，0 = 未填）",
        min_value=0.0,
        value=float(t["planned_target"] or 0.0),
        key=f"target_{tid}",
    )
    hold = c4.number_input(
        "預計持有天數（0 = 未填）",
        min_value=0,
        value=int(t["planned_holding_days"] or 0),
        step=1,
        key=f"hold_{tid}",
    )
    c1, c2 = st.columns([3, 1])
    invalidation = c1.text_input(
        "失效條件（什麼情況代表這筆計畫不成立）",
        value=t["invalidation"] or "",
        key=f"inval_{tid}",
    )
    risk = c2.number_input(
        f"初始風險覆寫（{t['currency']}，0 = 依停損自動算）",
        min_value=0.0,
        value=float(t["initial_risk_override"] or 0.0),
        key=f"risk_{tid}",
        help="R = 淨損益 ÷ 初始風險；初始風險預設 = |買價 − 停損價| × 股數",
    )
    st.markdown("**檢討**")
    c1, c2, c3 = st.columns(3)
    exit_reason = c1.selectbox(
        "出場理由",
        opt + list(EXIT_REASONS),
        index=(opt + list(EXIT_REASONS)).index(t["exit_reason"] or ""),
        format_func=lambda k: EXIT_REASONS.get(k, "（未填）"),
        key=f"exit_{tid}",
    )
    emo_entry = c2.multiselect(
        "進場情緒",
        list(EMOTIONS),
        default=t["emotion_entry"],
        format_func=EMOTIONS.get,
        key=f"emo_in_{tid}",
    )
    emo_exit = c3.multiselect(
        "出場情緒",
        list(EMOTIONS),
        default=t["emotion_exit"],
        format_func=EMOTIONS.get,
        key=f"emo_out_{tid}",
    )
    c1, c2, c3, c4 = st.columns(4)
    score_opts = [0, 1, 2, 3, 4, 5]
    score = c1.selectbox(
        "情緒強度（1～5，0 = 未填）",
        score_opts,
        index=score_opts.index(t["emotion_score"] or 0),
        key=f"score_{tid}",
    )
    fp_opts = opt + list(FOLLOWED_PLAN)
    followed = c2.radio(
        "是否遵守計畫（自己判斷）",
        fp_opts,
        index=fp_opts.index(t["followed_plan"] or ""),
        format_func=lambda k: FOLLOWED_PLAN.get(k, "未填"),
        horizontal=True,
        key=f"fp_{tid}",
    )
    rating = c3.selectbox(
        "執行品質自評（1～5，0 = 未填；和賺賠分開）",
        score_opts,
        index=score_opts.index(t["rating"] or 0),
        key=f"rating_{tid}",
    )
    tags_text = c4.text_input(
        "策略標籤（用逗號分隔）",
        value=", ".join(t["strategy_tags"]),
        key=f"tags_{tid}",
    )
    review = st.text_area(
        "事後檢討（做對什麼、做錯什麼、下次怎麼做）", value=t["review"] or "", key=f"rev_{tid}"
    )
    submitted = st.form_submit_button("儲存檢討", type="primary", key="save_review")

if submitted:
    try:
        db.update_trade_review(
            conn,
            tid,
            planned_stop=stop or None,
            planned_target=target or None,
            planned_entry=entry or None,
            invalidation=invalidation,
            planned_holding_days=int(hold) or None,
            initial_risk_override=risk or None,
            exit_reason=exit_reason or None,
            emotion_entry=emo_entry,
            emotion_exit=emo_exit,
            emotion_score=score or None,
            followed_plan=followed or None,
            rating=rating or None,
            review=review,
            strategy_tags=tags_text.replace("，", ",").split(","),
        )
        st.success(f"已儲存交易 #{tid} 的檢討")
        rows = db.list_trades(conn, account=account)
    except ValueError as e:
        st.error(f"無法儲存：{e}")

# ---------------------------------------------------------------- 賣出檢討統計
st.divider()
st.subheader("賣出檢討統計" + ("" if account is None else f"（{account}）"))
_rs = review_data.summary(conn, rows, only_linked=account is not None)


def _rs_df(buckets):
    return pd.DataFrame(
        [
            {
                "類別": b["label"],
                "筆數": b["count"],
                "有損益": b["with_pnl"],
                "平均損益%": None if b["avg_pct"] is None else round(b["avg_pct"] * 100, 2),
            }
            for b in buckets
        ]
    )


st.caption(
    f"手機「賣後填」的紀錄共 {_rs['total']} 筆。平均損益％＝配到的已平倉交易（不含息）；"
    "還沒配到或還沒平倉的只算筆數。賣出理由先照表單選項，其他文字用關鍵字或前 10 字分組。"
    "只描述過去，不是建議。"
)
if not _rs["enough"]:
    st.info(f"{rs.TOO_FEW}（目前 {_rs['total']} 筆，滿 {rs.MIN_ROWS} 筆才算平均）")
else:
    _c1, _c2 = st.columns(2)
    _c1.markdown("**有沒有照計畫**")
    _c1.dataframe(_rs_df(_rs["followed"]), hide_index=True)
    _c2.markdown("**賣出理由**")
    _c2.dataframe(_rs_df(_rs["reasons"]), hide_index=True)
if _rs["tag_total"]:
    st.markdown("**標籤**")
    if _rs["tag_total"] < rs.MIN_ROWS:
        st.caption(rs.TOO_FEW)
    else:
        st.dataframe(_rs_df(_rs["tags"]), hide_index=True)

# ---------------------------------------------------------------- 週檢討
st.divider()
st.subheader("週檢討" + ("" if account is None else f"（{account}）"))
weeks = available_weeks(rows)
if not weeks:
    st.info("還沒有已平倉的交易。")
    st.stop()
week = st.selectbox("週（依平倉的台北日期）", weeks, key="week_pick")
start, end = week_bounds(week)
s = weekly_stats(rows, week)
st.caption(f"{start} ～ {end}")

c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("平倉筆數", s.trade_count, help=f"有 R：{s.r_count}；缺停損／停損異常：{s.missing_r}")
c2.metric(
    "期望值（R）",
    "無" if s.expectancy_r is None else f"{s.expectancy_r:+.2f}R",
    help=f"合計 {_r_text(s.r_sum)}；R>0：{s.win_count} 筆、R<0：{s.loss_count} 筆",
)
c3.metric(
    "遵守計畫比例",
    "無" if s.followed_ratio is None else f"{s.followed_ratio:.0%}",
    help=(
        f"是 {s.followed['YES']}、部分 {s.followed['PARTIAL']}、否 {s.followed['NO']}、"
        f"未填 {s.followed_unset}（自己勾的；未填不計入分母，部分不算遵守）"
    ),
)
c4.metric("未填檢討", s.unreviewed, help="是否遵守計畫、進場情緒、檢討文字任一沒填")
c5.metric("有自動檢查標記", s.flagged_trades, help="至少一個標記的筆數")

st.markdown("**自動檢查標記（只描述過去）**")
st.dataframe(
    pd.DataFrame([{"標記": FLAGS[k], "筆數": s.flags[k]} for k in FLAGS]),
    hide_index=True,
)
flagged = [r for r in s.trades if r.get("flags")]
if flagged:
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "帳戶": r["account"],
                    "標的": r["label"],
                    "平倉日": r["closed_local_date"],
                    "R": r["r_multiple"],
                    "倉位 %": pct_text(r["position_pct"]),
                    "風險 %": pct_text(r["risk_pct"]),
                    "持有／預計天數": f"{r['holding_days']}／{r['planned_holding_days'] or '—'}",
                    "標記": "、".join(flag_labels(r["flags"])),
                }
                for r in flagged
            ]
        ),
        hide_index=True,
    )

if account is None:
    by_acct = weekly_stats_by_account(rows, week)
    if len(by_acct) > 1:
        st.markdown("**依帳戶分開**")
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "帳戶": name,
                        "平倉筆數": a.trade_count,
                        "期望值（R）": a.expectancy_r,
                        "合計 R": a.r_sum,
                        "遵守計畫比例": a.followed_ratio,
                        **{FLAGS[k]: a.flags[k] for k in FLAGS},
                    }
                    for name, a in by_acct.items()
                ]
            ),
            hide_index=True,
        )

st.markdown("**依是否遵守計畫的平均 R**")
st.dataframe(
    pd.DataFrame(
        [
            {
                "是否遵守": FOLLOWED_PLAN[k],
                "筆數": s.followed[k],
                "平均 R": s.mean_r_by_followed(k),
            }
            for k in FOLLOWED_PLAN
        ]
    ),
    hide_index=True,
)

emo_rows = [
    {"時機": when, "情緒": EMOTIONS[c], "筆數": bucket[c].count, "平均 R": bucket[c].mean_r}
    for when, bucket in (("進場", s.emotions_entry), ("出場", s.emotions_exit))
    for c in EMOTIONS
    if c in bucket
]
st.markdown("**情緒標籤**")
if emo_rows:
    st.dataframe(pd.DataFrame(emo_rows), hide_index=True)
else:
    st.caption("本週沒有填情緒。")

st.markdown("**檢討輸入檔**")
st.caption(
    "完整交易內容（標的、價格、股數、金額、費用、稅、損益、計畫、情緒、理由與檢討文字），"
    "金額為原幣、與資料庫一致；不含帳號、姓名、身分證字號。理由、檢討等自由文字先套用本機禁用詞清單"
    "（~/.config/tj/redact.toml，姓名等；標的代號不套用），再把像身分證字號、帳號、Email、"
    "電話的字串換成「[已移除]」。"
    "寫到 data/exports/，本工具不會把它送到任何地方。"
)
if st.button("匯出本週檢討輸入檔", key="export_review"):
    try:
        path = write_review_input(conn, week, account=account)
    except (ValueError, tomllib.TOMLDecodeError) as e:
        st.error(f"匯出失敗（禁用詞清單格式錯誤？）：{e}")
    else:
        st.success(f"已匯出：{path}")
        exported = json.loads(path.read_text("utf-8"))
        st.caption(f"禁用詞清單：{exported['privacy']['redact_list']}")
