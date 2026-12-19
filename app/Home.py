"""交易日誌：上半部記一筆「買進＋賣出」（台股或美股），下半部列表顯示原幣與台幣損益。

UI 只呼叫 tj 模組，不寫商業邏輯。本工具不下單、不連券商，也不提供投資建議。
啟動：uv run streamlit run app/Home.py
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pandas as pd
import streamlit as st

from tj import config, db, notes, prices, trade_ops
from tj.core.fees import tw_cost
from tj.core.plan import flag_labels, pct_text
from tj.core.pnl import summarize, unrealized_by_currency
from tj.core.us_fee_estimate import breakdown_text, ibkr_exchange_history
from tj.core.us_fees import us_estimate
from tj.models import FillInput
from tj.prices import latest_closes
from tj.timeutil import from_utc_iso, to_utc_iso
from tj.ui_nav import top_nav

st.set_page_config(page_title="交易日誌", page_icon="📒", layout="wide")
top_nav("Home.py")
st.title("📒 交易日誌")
st.caption("個人記錄工具：只記錄與計算，不下單、不連券商，不構成投資建議。")


@st.cache_resource
def get_conn(path: str):
    """依資料庫路徑快取連線（換 TJ_DB_PATH／TJ_DATA_DIR 時會開新連線）。"""
    conn = db.connect(path, check_same_thread=False)
    db.init_db(conn)
    return conn


conn = get_conn(str(config.db_path()))
_due_rows = notes.due_notes(conn, date.today(), prices.latest_closes(conn))
_due = len(_due_rows)
_note_label = f"💡 市場想法：{_due} 則到了回頭檢查日" if _due else "💡 沒買也能記：市場想法"
try:
    st.page_link("pages/5_市場想法.py", label=_note_label)
except Exception:  # 單頁測試找不到其他頁時退回純文字
    st.caption(_note_label)
if _due_rows:
    with st.expander(f"⏰ 到期的市場想法（{_due}）", expanded=True):
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "主題": n["subject"],
                        "類型": n["scope"],
                        "記錄日": n["note_date"].isoformat(),
                        "當時看法": n["view"],
                        "想法": n["body"],
                        "當時價": n["price_at_note"],
                        "現價": n["now_price"],
                        "漲跌%": None if n["change"] is None else round(n["change"] * 100, 2),
                        "該看日": n["review_on"].isoformat(),
                    }
                    for n in _due_rows
                ]
            ),
            hide_index=True,
        )
        st.caption(
            "現價＝tj 最新收盤（daily_prices），當時價或現價缺一個就不算漲跌。"
            "到「市場想法」頁寫檢討後就不再提醒。只描述過去，不是建議。"
        )
tw_profile = config.fee_profile()
us_profile = config.us_fee_profile()

# ---------------------------------------------------------------- 新增交易
st.subheader("記一筆交易（現股／ETF，做多）")

c1, c2, c3, c4 = st.columns(4)
market = c1.selectbox(
    "市場", ["TW", "TWO", "US"], key="market", help="TW = 上市、TWO = 上櫃、US = 美股（IBKR）"
)
is_us = market == "US"
ccy = db.MARKET_CURRENCY[market]
tz = config.MARKET_TZ[market]
tz_label = "紐約" if is_us else "台北"
grp = "us" if is_us else "tw"  # 切換市場時讓預設值跟著換

account = c2.text_input(
    "帳戶別名（不要填帳號）", value="IBKR" if is_us else "元大", key=f"account_{grp}"
)
symbol = c3.text_input(
    "代號", value="AAPL" if is_us else "2330", key=f"symbol_{grp}", help="台股不帶 .TW 後綴"
)
asset_type = c4.selectbox("類型", ["STOCK", "ETF"])

c1, c2, c3, c4 = st.columns(4)
quantity = c1.number_input(
    "股數", min_value=1, value=10 if is_us else 1000, step=1, key=f"qty_{grp}"
)
planned_stop = c2.number_input(
    f"計畫停損價（{ccy}，選填，0 = 未填）", min_value=0.0, value=0.0, key=f"stop_{grp}"
)
dividend = c3.number_input(
    f"配息總額（{ccy}，選填）",
    min_value=0.0,
    value=0.0,
    step=1.0,
    key=f"dividend_{grp}",
    help="持有期間收到的配息總額（原幣、稅前或稅後依你的對帳單；目前不區分預扣稅）",
)
setup_note = c4.text_input("進場理由（選填）")

c1, c2, c3, c4 = st.columns(4)
planned_entry = c1.number_input(
    f"計畫進場價（{ccy}，選填，0 = 未填）", min_value=0.0, value=0.0, key=f"entry_{grp}"
)
planned_target = c2.number_input(
    f"計畫目標價（{ccy}，選填，0 = 未填）", min_value=0.0, value=0.0, key=f"target_{grp}"
)
planned_holding_days = c3.number_input(
    "預計持有天數（選填，0 = 未填）", min_value=0, value=0, step=1, key="hold_days"
)
invalidation = c4.text_input("失效條件（選填）", key="invalidation")

st.markdown("**買進**")
b1, b2, b3, b4 = st.columns(4)
buy_date = b1.date_input("買進日期", value=date.today(), key="buy_date")
buy_time = b2.time_input(
    f"買進時間（{tz_label}）", value=time(10, 0) if is_us else time(9, 30), key=f"buy_time_{grp}"
)
buy_price = b3.number_input(
    f"買進價（{ccy}）",
    min_value=0.0,
    value=100.0 if is_us else 600.0,
    step=0.01 if is_us else 0.05,
    format="%.4f" if is_us else "%.2f",
    key=f"buy_price_{grp}",
)
fx_buy = (
    b4.number_input(
        "買進日匯率（1 USD = ? TWD）",
        min_value=0.0,
        value=0.0,
        step=0.01,
        format="%.4f",
        key="fx_buy",
        help=(
            "成交日匯率，手動輸入。IBKR 匯入的成交會自動查中央銀行新臺幣對美元收盤匯率"
            "（scripts/fetch_fx_cbc.py 抓的匯率檔）"
        ),
    )
    if is_us
    else 1.0
)

has_sell = st.checkbox("已賣出（平倉）", value=True)
is_daytrade = False
sell_date, sell_time, sell_price, fx_sell = buy_date, time(13, 0), 0.0, 1.0
if has_sell:
    st.markdown("**賣出**")
    s1, s2, s3, s4 = st.columns(4)
    sell_date = s1.date_input("賣出日期", value=date.today(), key="sell_date")
    sell_time = s2.time_input(
        f"賣出時間（{tz_label}）",
        value=time(15, 0) if is_us else time(13, 0),
        key=f"sell_time_{grp}",
    )
    sell_price = s3.number_input(
        f"賣出價（{ccy}）",
        min_value=0.0,
        value=110.0 if is_us else 620.0,
        step=0.01 if is_us else 0.05,
        format="%.4f" if is_us else "%.2f",
        key=f"sell_price_{grp}",
    )
    if is_us:
        fx_sell = s4.number_input(
            "賣出日匯率（1 USD = ? TWD）",
            min_value=0.0,
            value=0.0,
            step=0.01,
            format="%.4f",
            key="fx_sell",
        )
    else:
        is_daytrade = s4.checkbox(
            "現股當沖（賣出稅率用當沖稅率）",
            value=(sell_date == buy_date),
            key=f"daytrade_{buy_date}_{sell_date}",
        )

# ---------------------------------------------------------------- 費用試算（可手動覆寫）
# 台股：fee = 手續費、tax = 證交稅；美股：fee = 券商費用、other = 監管費（SEC＋FINRA TAF）
st.markdown("**費用與稅**")
if is_us:
    drip = st.checkbox(
        "股息再投資（零股買進：最低佣金取 0.35 與交易值 0.1% 的較低者）",
        value=False,
        key="drip",
    )
    hist = ibkr_exchange_history(conn, us_profile)  # 已匯入 IBKR 交易的交易所費用每股平均
    ue_b = us_estimate("BUY", buy_price, quantity, us_profile, drip=drip, history=hist)
    ue_s = us_estimate("SELL", sell_price, quantity, us_profile, history=hist) if has_sell else None
    ub = ue_b.cost
    us_ = ue_s.cost if ue_s else None
    auto = {
        "buy_fee": float(ub.broker_fees),
        "buy_other": float(ub.regulatory_fees),
        "sell_fee": float(us_.broker_fees) if us_ else 0.0,
        "sell_tax": 0.0,
        "sell_other": float(us_.regulatory_fees) if us_ else 0.0,
    }
    st.caption(
        "IBKR Pro Tiered 估算（config/fees.toml [us_ibkr_tiered]）："
        f"每股 ${us_profile.commission_per_share}，"
        f"每筆最低 ${us_profile.commission_min}、上限 {us_profile.commission_max_pct:.1%}，"
        f"清算每股 ${us_profile.clearing_per_share}；交易所費用用已匯入 IBKR 交易的歷史平均；"
        "賣出另收 SEC fee、FINRA TAF。只用在手動輸入，匯入的交易用對帳單實際費用。"
    )
    st.caption("買進明細：" + breakdown_text(ue_b))
    if ue_s:
        st.caption("賣出明細：" + breakdown_text(ue_s))
else:
    tb = tw_cost("BUY", buy_price, quantity, tw_profile, buy_date, asset_type=asset_type)
    ts = (
        tw_cost(
            "SELL",
            sell_price,
            quantity,
            tw_profile,
            sell_date,
            is_daytrade=is_daytrade,
            asset_type=asset_type,
        )
        if has_sell
        else None
    )
    auto = {
        "buy_fee": float(tb.fee),
        "buy_other": 0.0,
        "sell_fee": float(ts.fee) if ts else 0.0,
        "sell_tax": float(ts.tax) if ts else 0.0,
        "sell_other": 0.0,
    }
    st.caption(
        f"元大試算（config/fees.toml [tw]）：費率 {tw_profile.fee_rate:.4%} × 折扣 "
        f"{tw_profile.fee_discount}，最低 {tw_profile.fee_min:g} 元，手續費捨入 "
        f"{tw_profile.fee_rounding}、稅捨入 {tw_profile.tax_rounding}"
        "（折扣、最低手續費請改成你自己的條件）。"
    )

labels = (
    {
        "buy_fee": "買進券商費用（佣金＋清算等）",
        "buy_other": "買進監管費",
        "sell_fee": "賣出券商費用（佣金＋清算等）",
        "sell_tax": None,
        "sell_other": "賣出監管費（SEC＋FINRA TAF）",
    }
    if is_us
    else {
        "buy_fee": "買進手續費",
        "buy_other": None,
        "sell_fee": "賣出手續費",
        "sell_tax": "賣出證交稅",
        "sell_other": None,
    }
)
shown = [k for k, v in labels.items() if v and (has_sell or k.startswith("buy"))]
override = st.checkbox("手動輸入費用（以對帳單為準）", value=False, key="override")
cols = st.columns(max(len(shown), 1))
fees = dict.fromkeys(auto, 0.0)
fmt, step = ("%.2f", 0.01) if is_us else ("%.0f", 1.0)
for col, k in zip(cols, shown, strict=False):
    if override:
        fees[k] = col.number_input(
            labels[k], min_value=0.0, value=auto[k], step=step, format=fmt, key=f"ov_{grp}_{k}"
        )
    else:
        fees[k] = auto[k]
        col.metric(labels[k], f"{auto[k]:,.2f}" if is_us else f"{auto[k]:,.0f}")

if st.button("儲存交易", type="primary"):
    common = {"exchange_tz": tz, "currency": ccy, "fee_manual": override}
    fills = [
        FillInput(
            executed_at=to_utc_iso(datetime.combine(buy_date, buy_time), tz),
            side="BUY",
            quantity=quantity,
            price=buy_price,
            fee=fees["buy_fee"],
            other_cost=fees["buy_other"],
            fx_to_twd=fx_buy or None,
            **common,
        )
    ]
    if has_sell:
        fills.append(
            FillInput(
                executed_at=to_utc_iso(datetime.combine(sell_date, sell_time), tz),
                side="SELL",
                quantity=quantity,
                price=sell_price,
                fee=fees["sell_fee"],
                tax=fees["sell_tax"],
                other_cost=fees["sell_other"],
                fx_to_twd=fx_sell or None,
                **common,
            )
        )
    try:
        trade_id = db.add_trade_with_fills(
            conn,
            account=account.strip() or "預設帳戶",
            symbol=symbol,
            market=market,
            asset_type=asset_type,
            fills=fills,
            planned_stop=planned_stop or None,
            setup_note=setup_note.strip() or None,
            dividend=dividend,
            planned_entry=planned_entry or None,
            planned_target=planned_target or None,
            invalidation=invalidation,
            planned_holding_days=int(planned_holding_days) or None,
        )
        st.success(f"已儲存交易 #{trade_id}")
        if not planned_stop:
            st.warning("這筆交易沒有填計畫停損價（之後無法計算 R multiple）。")
    except ValueError as e:
        st.error(f"無法儲存：{e}")

# ---------------------------------------------------------------- 列表
st.divider()
st.subheader("交易列表")
if done_msg := st.session_state.pop("delete_done", None):
    st.success(done_msg)
ALL = "（全部帳戶）"
f1, f2, f3 = st.columns(3)
acct_pick = f1.selectbox("帳戶", [ALL, *db.account_names(conn)], key="home_acct_filter")
src_pick = f2.multiselect(
    "來源",
    list(db.SOURCE_LABELS),
    default=list(db.SOURCE_LABELS),
    format_func=db.source_label,
    key="home_src_filter",
)
sym_pick = f3.text_input("代號或名稱", key="home_sym_filter")
f1, f2, f3, f4 = st.columns(4)
PERIODS = ["開戶至今", "今年", "本月", "近 30 天", "自訂"]
period = f1.selectbox("期間", PERIODS, key="home_period")
basis = f1.radio(
    "期間依據",
    list(trade_ops.DATE_BASIS),
    format_func=trade_ops.DATE_BASIS.get,
    horizontal=True,
    key="home_date_basis",
    help=(
        "出場日：已平倉的交易依賣出日算（去年買、今年賣算今年），和 IBKR／元大的"
        "「今年已實現損益」同口徑；未平倉的不分期間一律列出（未實現＝現在的持股）。"
        "進場日：一律依第一筆買進日。"
    ),
)
today = date.today()
custom = period == "自訂"
date_from = f2.date_input(
    "起", value=today.replace(day=1), key="home_date_from", disabled=not custom
)
date_to = f3.date_input("迄", value=today, key="home_date_to", disabled=not custom)
dup_only = f4.checkbox("只看可能重複", key="home_dup_only")
dt_only = f4.checkbox("只看當沖", key="home_dt_only")
all_rows = db.list_trades(conn)
use_dates = period != "開戶至今"
if period == "今年":
    date_from, date_to = today.replace(month=1, day=1), today
elif period == "本月":
    date_from, date_to = today.replace(day=1), today
elif period == "近 30 天":
    date_from, date_to = today - timedelta(days=30), today
if not use_dates:
    firsts = [r["opened_local_date"] for r in all_rows if r.get("opened_local_date")]
    if firsts:
        f2.caption(f"最早一筆進場：{min(firsts)}")
rows = trade_ops.filter_trades(
    all_rows,
    sources=src_pick,
    account=None if acct_pick == ALL else acct_pick,
    symbol=sym_pick,
    date_from=date_from if use_dates else None,
    date_to=date_to if use_dates else None,
    possible_duplicate=True if dup_only else None,
    daytrade=True if dt_only else None,
    date_basis=basis,
)
if not all_rows:
    st.info("還沒有交易紀錄。")
elif not rows:
    st.info("沒有符合篩選條件的交易。")
else:
    # 合計（放在表格上面）：分幣別，再列台幣總計＋未平倉估計未實現
    summary = summarize(rows)
    opens = unrealized_by_currency(rows, latest_closes(conn))
    if summary.by_currency or opens:
        cards: list[tuple[str, str, str]] = []
        for c, t in sorted(summary.by_currency.items()):
            cards.append(
                (
                    f"{c} 已實現（{t.count} 筆，不含息）",
                    f"{t.net_pnl:,.0f}" if c == "TWD" else f"{t.net_pnl:,.2f}",
                    f"含息：{t.net_with_dividend:,.2f}（配息稅後 {t.dividend:,.2f}）"
                    + (f"；{t.missing_fx} 筆缺匯率，未計入台幣總計" if t.missing_fx else ""),
                )
            )
        if summary.by_currency:
            cards.append(
                (
                    "已實現台幣總計（不含息）",
                    f"{summary.twd_net:,.0f}",
                    f"含息（配息稅後）：{summary.twd_net_with_dividend:,.0f}",
                )
            )
        for c, o in sorted(opens.items()):
            miss = f"；缺收盤價未計入：{'、'.join(o.no_price)}" if o.no_price else ""
            cards.append(
                (
                    f"{c} 未實現（{o.count} 檔持有中）",
                    f"{o.unrealized:,.0f}" if c == "TWD" else f"{o.unrealized:,.2f}",
                    f"市值 {o.market_value:,.2f} − 成本（買進金額＋買進費用）{o.cost:,.2f}；"
                    f"收盤價截至 {o.as_of}（跑 scripts/fetch_prices.py 更新）{miss}",
                )
            )
        for col, (k, val, hlp) in zip(st.columns(len(cards)), cards, strict=True):
            col.metric(k, val, help=hlp)
        st.caption(
            f"期間依據：{trade_ops.DATE_BASIS[basis]}。已實現只算篩選結果裡已平倉的交易；"
            "未實現＝篩選結果裡未平倉的交易（股票、選擇權）× 最新收盤價 × 乘數，"
            "扣買進費用、不含已收股利；選擇權在對帳單結束日用 IBKR 期末標價。"
            "跟券商報表差異的常見原因：最後一次匯入後的成交還沒進來、"
            "券商未實現用即時價／標價、券商另計外匯損益。"
        )
    df = pd.DataFrame(rows)
    df["possible_duplicate"] = df["possible_duplicate"].map({True: "⚠ 可能重複", False: ""})
    df["daytrade"] = df["daytrade"].map({True: "當沖", False: ""})
    for col in ("opened_at", "closed_at"):
        df[col] = [
            # 未平倉的 closed_at 在 DataFrame 裡是 NaN（truthy），只轉字串
            from_utc_iso(v, tz).strftime("%Y-%m-%d %H:%M") if isinstance(v, str) and v else None
            for v, tz in zip(df[col], df["exchange_tz"], strict=True)
        ]
    for col in ("return_pct", "return_pct_with_div"):
        df[col] = df[col] * 100
    df = df.drop(columns=["fee_manual"])
    df["flags"] = ["、".join(flag_labels(f)) for f in df["flags"]]
    df["position_pct"] = [pct_text(v) for v in df["position_pct"]]
    df["risk_pct"] = [pct_text(v) for v in df["risk_pct"]]
    df = df.rename(
        columns={
            "trade_id": "編號",
            "account": "帳戶",
            "label": "標的",
            "source_label": "來源",
            "possible_duplicate": "重複檢查",
            "daytrade": "當沖（推測）",
            "market": "市場",
            "currency": "幣別",
            "asset_type": "類型",
            "status": "狀態",
            "opened_at": "進場（當地）",
            "closed_at": "出場（當地）",
            "quantity": "股數／口",
            "multiplier": "乘數",
            "entry_price": "買價",
            "exit_price": "賣價",
            "gross_pnl": "毛損益",
            "total_cost": "費用＋稅",
            "net_pnl": "淨損益",
            "dividend": "配息",
            "dividend_tax": "預扣稅（另列）",
            "return_pct": "報酬率%（不含息）",
            "return_pct_with_div": "報酬率%（含息）",
            "fx_buy": "買進匯率",
            "fx_sell": "賣出匯率",
            "fx_note": "匯率來源",
            "net_pnl_twd": "台幣淨損益",
            "net_pnl_twd_with_div": "台幣淨損益（含息）",
            "fee_source": "費用來源",
            "setup_note": "進場理由",
            "r_multiple": "R",
            "position_pct": "倉位%",
            "risk_pct": "風險%",
            "flags": "自動檢查",
        }
    ).drop(
        columns=[
            "direction",
            "exchange_tz",
            "cost_basis",
            "dividend_twd",
            "symbol",
            "name",
            "source",
        ]
    )
    # 檢討與計畫欄位在「交易檢討」頁編輯與顯示，列表只留 R、倉位%、風險%、自動檢查
    df = df.drop(
        columns=[
            "planned_target",
            "planned_entry",
            "invalidation",
            "planned_holding_days",
            "opened_local_date",
            "exit_local_date",
            "holding_days",
            "position_value",
            "entry_fees",
            "equity_snapshot",
            "max_risk_pct",
            "max_position_pct",
            "stop_tolerance_pct",
            "fills",
            "planned_stop",
            "initial_risk",
            "initial_risk_override",
            "closed_local_date",
            "exit_reason",
            "emotion_entry",
            "emotion_exit",
            "emotion_score",
            "followed_plan",
            "rating",
            "review",
            "strategy_tags",
        ]
    )
    money = ("毛損益", "費用＋稅", "淨損益", "配息", "台幣淨損益", "台幣淨損益（含息）")
    column_config = {c: st.column_config.NumberColumn(format="localized") for c in money}
    column_config |= {
        c: st.column_config.NumberColumn(format="%.2f%%")
        for c in ("報酬率%（不含息）", "報酬率%（含息）")
    }
    column_config["股數／口"] = st.column_config.NumberColumn(format="localized")
    column_config["乘數"] = st.column_config.NumberColumn(format="%g")
    column_config["R"] = st.column_config.NumberColumn(format="%.2f")
    select_all = st.checkbox(f"全選目前篩選結果（{len(df)} 筆）", key="home_select_all")
    df.insert(0, "選取", select_all)
    column_config["選取"] = st.column_config.CheckboxColumn(default=False)
    edited = st.data_editor(
        df,
        hide_index=True,
        column_config=column_config,
        disabled=[c for c in df.columns if c != "選取"],
        key=f"home_trade_editor_{int(select_all)}",
    )
    selected = [int(t) for t in edited.loc[edited["選取"], "編號"]]
    st.caption(
        "淨損益、配息為原幣；台幣欄位以每筆成交日匯率換算（含匯差），配息用賣出日匯率。"
        "報酬率 =（淨損益［＋配息］）÷ 持有成本（買進金額＋買進費用）。"
        "台幣換算：每筆成交用自己的匯率。IBKR 匯入的美股用成交當地日期的"
        "中央銀行新臺幣對美元銀行間收盤匯率（假日沿用前一營業日，標「沿用」）；"
        "手動新增的用輸入值。各筆來源見表格「匯率來源」欄。"
    )

    # ------------------------------------------------ 批次操作：刪除勾選／清除可能重複
    b1, b2 = st.columns(2)
    if b1.button(f"刪除勾選（{len(selected)} 筆）", disabled=not selected, key="home_delete"):
        st.session_state["pending_delete"] = selected
    if b2.button("清除勾選列的「可能重複」標記", disabled=not selected, key="home_clear_dup"):
        n = db.set_possible_duplicate(conn, selected, False)
        st.success(f"已清除 {n} 筆的可能重複標記。")
        st.rerun()
    pending = st.session_state.get("pending_delete")
    if pending:
        try:
            preview = trade_ops.deletion_preview(conn, pending)
        except ValueError as e:
            st.session_state.pop("pending_delete", None)
            st.error(str(e))
        else:
            with st.container(border=True):
                st.warning(preview.summary_text() + "刪除前會自動備份資料庫。")
                st.text("\n".join(preview.lines))
                for line in preview.shared_imports:
                    st.caption("⚠ " + line)
                c1, c2 = st.columns(2)
                if c1.button("確認刪除", type="primary", key="home_delete_confirm"):
                    try:
                        res = trade_ops.delete_trades(
                            conn,
                            pending,
                            db_path=config.db_path(),
                            backup_dir=config.data_dir() / "backups" / trade_ops.PRE_DELETE_DIR,
                        )
                    except (OSError, RuntimeError, ValueError) as e:
                        st.error(f"沒有刪除：{e}")
                    else:
                        st.session_state.pop("pending_delete", None)
                        st.session_state["delete_done"] = (
                            f"已刪除 {res.trades_deleted} 筆交易、{res.fills_deleted} 筆成交、"
                            f"{res.import_records_deleted} 筆匯入紀錄；"
                            f"刪除前備份：{res.backup_path}"
                        )
                        st.rerun()
                if c2.button("取消", key="home_delete_cancel"):
                    st.session_state.pop("pending_delete", None)
                    st.rerun()
