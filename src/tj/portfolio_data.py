"""資產成長儀表板的資料層：從資料庫讀成交、股利、價格、匯率 → 交給 tj.core.portfolio 計算。

只讀資料庫，不寫入。UI（app/pages/4_資產成長.py）與手機版（scripts/portfolio_report.py）共用。
"""

from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

import pandas as pd

from tj import config
from tj.core import attribution as attr
from tj.core import portfolio as pf
from tj.core import risk
from tj.core.fx import load_fx_table
from tj.prices import load_prices
from tj.timeutil import local_date

IBKR = "IBKR"
YUANTA = "元大"
EXPLICIT_DIV_ACCOUNTS = (IBKR,)  # 用對帳單現金股利（含預扣稅）的帳戶
# 日誌的 0 元股數調整可以比除權日早／晚幾天：調整記在「看到股數變了」的那份月底對帳單，
# 沒交易的月份沒有對帳單，所以會晚好幾個月；上限短於一年，才不會配到隔年的配股
TW_ADJUST_EARLY_DAYS = 30
TW_ADJUST_LATE_DAYS = 180
TW_RATIO_ERR = 5e-5  # 價格庫比例只到小數 4 位左右（例：1.0267）
PERIODS = {"1 月": "1M", "今年": "YTD", "1 年": "1Y", "3 年": "3Y", "全部": "ALL"}
TW_BENCH = ("0050", "00631L")  # 台股基準：0050、正二
US_BENCH = ("SPY", "QQQ", "SOXX")  # 美股基準：S&P 500、Nasdaq 100、費半
BENCH_LABELS = {"00631L": "00631L（正二）", "SOXX": "SOXX（費半）"}
BLEND = "混合基準（0050＋SPY）"
# 報酬拆解用的基準（不含息價格報酬）：元大＝0050、IBKR＝SPY、全帳戶＝兩者依台美比例混
ATTR_TW, ATTR_US = "0050", "SPY"
ATTR_BLEND = "0050＋SPY（依台美比例）"

TWR_VS_XIRR = (
    "TWR（時間加權）排除了你何時加碼、減碼的影響，看的是選股與持有的表現，適合跟大盤比；"
    "XIRR（資金加權）把每筆投入、取出的時間和金額都算進去，是你實際的錢的年化報酬。"
)


@dataclass
class Comparison:
    name: str  # '全帳戶'、'元大'、'IBKR'
    currency: str  # 'TWD'｜'USD'
    agg: pd.DataFrame  # 每日合計（value, buy, sell, div, value_tw, value_us）
    daily: pd.DataFrame  # 該組合的長表（已換幣別）
    benchmarks: dict[str, pd.Series]  # 名稱 → 基準日報酬（同幣別）


@dataclass
class PortfolioData:
    calendar: list[date]
    rebuild: pf.Rebuild
    fx: dict[date, float]
    # TW_BENCH（TWD）、US_BENCH（USD）、'USDTWD'；沒抓到價格的基準值是 None
    bench_returns: dict[str, pd.Series | None]
    openings: list[pf.Fill]
    no_price: list[str]
    tw_split_skipped: list[str] = field(default_factory=list)
    as_of: date | None = None
    rf: float = 0.0
    # 報酬拆解用：ATTR_TW（TWD）、ATTR_US（USD）的不含息日報酬；沒價格是 None
    bench_price: dict[str, pd.Series | None] = field(default_factory=dict)

    def comparison(self, name: str, currency: str = "TWD") -> Comparison:
        daily = self.rebuild.daily
        if name == YUANTA:
            daily = daily[daily["account"] == YUANTA]
        elif name == IBKR:
            daily = daily[daily["account"] == IBKR]
        d = pf.to_currency(daily, self.fx, currency)
        agg = pf.aggregate(d, self.calendar)
        b = self.bench_returns
        fxr = b["USDTWD"]

        def pick(syms: tuple[str, ...], to_twd: bool = False) -> dict[str, pd.Series]:
            # 沒抓到價格的基準不列（避免報酬全 0 的假線）
            return {
                BENCH_LABELS.get(s, s): pf.to_twd_returns(b[s], fxr) if to_twd else b[s]
                for s in syms
                if b.get(s) is not None
            }

        if name == YUANTA:
            benches = pick(TW_BENCH)
        elif name == IBKR:
            benches = pick(US_BENCH, to_twd=currency == "TWD")
        else:
            benches = {}
            if b.get("0050") is not None and b.get("SPY") is not None:
                spy_twd = pf.to_twd_returns(b["SPY"], fxr)
                benches[BLEND] = pf.blend_returns(agg, b["0050"], spy_twd)
            benches |= pick(TW_BENCH) | pick(US_BENCH, to_twd=True)
        return Comparison(name, currency, agg, d, benches)


def period_start(code: str, end: date) -> date | None:
    if code == "1M":
        return end - timedelta(days=30)
    if code == "YTD":
        return date(end.year, 1, 1)
    if code == "1Y":
        return end - timedelta(days=365)
    if code == "3Y":
        return end - timedelta(days=365 * 3)
    return None


def _split_ratio(split_key: str) -> tuple[date, float]:
    """'2024-06-07|TQX|1:10' → (日期, 新/舊 = 0.1)。"""
    day, _, ratio = split_key.split("|")
    new, old = ratio.split(":")
    return date.fromisoformat(day), float(new) / float(old)


def load_fills(conn: sqlite3.Connection, fx: dict[date, float]) -> list[pf.Fill]:
    adj: dict[int, list[tuple[date, float]]] = {}
    for r in conn.execute("SELECT DISTINCT fill_id, split_key FROM import_split_lots"):
        adj.setdefault(int(r["fill_id"]), []).append(_split_ratio(r["split_key"]))
    out = []
    for r in conn.execute(
        "SELECT f.id, a.name AS account, i.symbol, i.market, f.side, f.quantity, f.price,"
        " f.fee, f.tax, f.other_cost, f.executed_at, f.exchange_tz, i.multiplier FROM fills f"
        " JOIN accounts a ON a.id = f.account_id JOIN instruments i ON i.id = f.instrument_id"
    ):
        d = local_date(r["executed_at"], r["exchange_tz"])
        # 選擇權：數量 × 乘數（口 → 股），價格不變，市值＝收盤 × 數量才對得上
        qty = float(r["quantity"]) * float(r["multiplier"] or 1)
        price = float(r["price"])
        # IBKR 分割自動調整過的未平倉批次：股數／價格已改成分割後單位 → 換回成交當時的實際股數
        for sd, ratio in adj.get(int(r["id"]), []):
            if sd > d:
                qty /= ratio
                price *= ratio
        cost = float(r["fee"] or 0) + float(r["tax"] or 0) + float(r["other_cost"] or 0)
        out.append(pf.Fill(d, r["account"], r["symbol"], r["market"], r["side"], qty, price, cost))
    return out


def load_dividends(conn: sqlite3.Connection) -> list[pf.Dividend]:
    """IBKR 對帳單股利＋預扣稅（淨額）；日期取除息日，沒有就用付款日。"""
    out = []
    for r in conn.execute(
        "SELECT a.name AS account, e.symbol, e.event_date, e.ex_date, e.amount FROM"
        " import_cash_events e JOIN accounts a ON a.id = e.account_id"
        " WHERE e.kind IN ('DIVIDEND','WITHHOLDING') AND e.symbol IS NOT NULL"
    ):
        d = date.fromisoformat((r["ex_date"] or r["event_date"])[:10])
        out.append(pf.Dividend(d, r["account"], r["symbol"], "US", float(r["amount"])))
    return out


def _same_adjustment(held: float, ratio: float, side: str, quantity: float) -> bool:
    """0 元調整的方向、股數是否等於「除權日前持股 × (比例 − 1)」（不足 1 股的捨去或進位都算對）。"""
    change = held * (ratio - 1.0)
    if held <= pf.EPS or (change > 0) != (side == "BUY"):
        return False
    slack = held * TW_RATIO_ERR + pf.EPS
    return math.floor(abs(change) - slack) <= quantity <= math.ceil(abs(change) + slack)


def match_tw_adjustments(
    fills: Sequence[pf.Fill], prices: Mapping[tuple[str, str], Mapping[date, pf.PriceBar]]
) -> tuple[list[pf.Fill], Callable[[pf.Key, date], bool], list[str]]:
    """台股配股／減資：日誌的 0 元股數調整和價格庫的分割是同一次時，只調一次。

    配對條件：同帳戶同代號、方向相同、股數對得上、日期在除權日前 30 天～後 180 天；
    一筆調整（同一天拆成幾批的合計）只配一次分割，有好幾筆符合時取日期最近的。
    配到的：0 元調整移到除權日（股數以日誌為準）、價格庫那次分割不再套用。
    沒配到的：兩邊都照原樣。美股不處理。

    回傳（調整後的成交, 分割是否套用的規則, 有配對到的代號）。
    """
    out = list(fills)
    by_key: dict[pf.Key, list[int]] = defaultdict(list)
    for i, f in enumerate(out):
        if f.market != "US":
            by_key[(f.account, f.symbol, f.market)].append(i)
    matched: set[tuple[pf.Key, date]] = set()

    def rule(key: pf.Key, d: date) -> bool:
        return (key, d) not in matched

    for key, idx in by_key.items():
        groups: dict[tuple[date, str], list[int]] = defaultdict(list)
        for i in idx:
            if out[i].price == 0:
                groups[(out[i].day, out[i].side)].append(i)
        if not groups:
            continue
        splits = sorted((d, b.split) for d, b in prices.get(key[1:], {}).items() if b.split != 1.0)
        # 日誌開始前就持有的股數（先當作沒有分割來推算，只用來核對股數）
        own = [out[i] for i in idx]
        opening = sum(f.quantity for f in pf.infer_openings(own, {}))
        start = min(f.day for f in own)
        for ex_day, ratio in splits:
            if ex_day <= start:
                continue
            held = _held_before(ex_day, opening, [out[i] for i in idx], splits, key, rule)
            near = [
                (abs((day - ex_day).days), day, side)
                for (day, side), g in groups.items()
                if -TW_ADJUST_EARLY_DAYS <= (day - ex_day).days <= TW_ADJUST_LATE_DAYS
                and _same_adjustment(held, ratio, side, sum(out[i].quantity for i in g))
            ]
            if not near:
                continue
            _, day, side = min(near)
            for i in groups.pop((day, side)):
                out[i] = replace(out[i], day=ex_day)
            matched.add((key, ex_day))
    return out, rule, sorted({k[1] for k, _ in matched})


def _held_before(
    ex_day: date,
    opening: float,
    fills: Sequence[pf.Fill],
    splits: Sequence[tuple[date, float]],
    key: pf.Key,
    rule: Callable[[pf.Key, date], bool],
) -> float:
    """除權日前一天收盤的股數（之前的分割照 rule 決定要不要套用）。"""
    start = min(f.day for f in fills)
    events = [(f.day, 1, f.quantity if f.side == "BUY" else -f.quantity) for f in fills]
    events += [(d, 0, r) for d, r in splits if d > start and rule(key, d)]
    qty = opening
    for day, kind, x in sorted(events):
        if day >= ex_day:
            break
        qty = qty * x if kind == 0 else qty + x
    return qty


def build(conn: sqlite3.Connection, *, rf: float = 0.0) -> PortfolioData:
    fx_table = load_fx_table(config.fx_csv_path())
    prices = load_prices(conn)
    raw_fx = dict(fx_table.rates) if fx_table else {}
    fills = load_fills(conn, raw_fx)
    cal_set: set[date] = set()
    for k in (("0050", "TW"), ("SPY", "US")):
        cal_set |= set(prices.get(k, {}))
    cal_set |= {f.day for f in fills}
    calendar = sorted(cal_set)
    # 匯率：每個 calendar 日取當天或之前最近的央行收盤（最多沿用 MAX_CARRY_DAYS）
    fx: dict[date, float] = {}
    if fx_table:
        for d in calendar:
            q = fx_table.lookup(d)
            if q is not None:
                fx[d] = q.rate
    last = None
    for d in calendar:  # 匯率檔之外的日子沿用最近值
        if d in fx:
            last = fx[d]
        elif last is not None:
            fx[d] = last
    first_fx = next((fx[d] for d in calendar if d in fx), None)
    for d in calendar:
        if d not in fx and first_fx is not None:
            fx[d] = first_fx
    fills, rule, skipped = match_tw_adjustments(fills, prices)
    openings = pf.infer_openings(fills, prices, rule)
    reb = pf.rebuild_daily(
        fills + openings,
        prices,
        calendar,
        dividends=load_dividends(conn),
        explicit_div_accounts=EXPLICIT_DIV_ACCOUNTS,
        apply_split=rule,
    )
    bench: dict[str, pd.Series | None] = {
        s: pf.bar_returns(prices[(s, m)], calendar) if prices.get((s, m)) else None
        for s, m in [(s, "TW") for s in TW_BENCH] + [(s, "US") for s in US_BENCH]
    }
    bench["USDTWD"] = pf.fx_returns(fx, calendar)
    bench_price = {
        s: attr.price_returns(prices[(s, m)], calendar) if prices.get((s, m)) else None
        for s, m in ((ATTR_TW, "TW"), (ATTR_US, "US"))
    }
    as_of = None
    sp = prices.get(("SPY", "US"), {})
    tw = prices.get(("0050", "TW"), {})
    if sp or tw:
        as_of = max(list(sp) + list(tw))
    return PortfolioData(
        calendar=calendar,
        rebuild=reb,
        fx=fx,
        bench_returns=bench,
        openings=openings,
        no_price=sorted(f"{k[1]}" for k in reb.no_price),
        tw_split_skipped=skipped,
        as_of=as_of,
        rf=rf,
        bench_price=bench_price,
    )


# ---------------------------------------------------------------- 統計彙整
@dataclass
class Stats:
    twr: float | None
    xirr: float | None
    metrics: dict
    index: pd.Series  # 累計報酬指數（起點 100）
    drawdown: pd.Series
    end_value: float | None = None  # 期末市值（基準＝同一組現金流投進基準的期末市值）


def stats_for(agg: pd.DataFrame, bench: pd.Series | None, rf: float, start: date | None) -> dict:
    """回傳 {'you': Stats, '<基準名>': Stats}（同一區間）。"""
    part = pf.slice_period(agg, start)
    if part.empty:
        return {}
    rp = pf.daily_returns(part)
    idx = pf.cumulative_index(rp)
    _, dd = pf.max_drawdown(idx)
    you = Stats(
        twr=float(idx.iloc[-1] / 100 - 1),
        xirr=pf.xirr(pf.xirr_flows(part)),
        metrics=pf.risk_metrics(rp, bench, rf),
        index=idx,
        drawdown=dd,
        end_value=float(part["value"].iloc[-1]),
    )
    out = {"you": you}
    if bench is not None:
        rb = bench.reindex(part.index).fillna(0.0)
        rb.iloc[0] = 0.0
        bidx = pf.cumulative_index(rb)
        _, bdd = pf.max_drawdown(bidx)
        bvals = pf.benchmark_values(part, rb)
        out["bench"] = Stats(
            twr=float(bidx.iloc[-1] / 100 - 1),
            xirr=pf.xirr(pf.xirr_flows(part, bvals)),
            metrics=pf.risk_metrics(rb, None, rf),
            index=bidx,
            drawdown=bdd,
            end_value=float(bvals.iloc[-1]) if len(bvals) else None,
        )
    return out


def summary(data: PortfolioData, comp: Comparison) -> dict:
    """總覽卡：目前市值、投入本金（累計買進 − 賣出）、已實現／未實現／股利（平均成本法）。"""
    agg = comp.agg
    if agg.empty:
        return {}
    v = float(agg["value"].iloc[-1])
    net_in = float(agg["buy"].sum() - agg["sell"].sum())
    div = float(agg["div"].sum())
    keys = {
        (a, s, m) for a, s, m in comp.daily[["account", "symbol", "market"]].itertuples(index=False)
    }
    last_fx = data.fx.get(agg.index[-1], 1.0) if comp.currency == "TWD" else 1.0
    # 已實現損益以「原幣累計」計，美股換台幣用最新匯率（近似；精確值看 TWR／XIRR）
    realized = 0.0
    cost = 0.0
    for k in keys:
        mult = last_fx if k[2] == "US" else 1.0
        realized += data.rebuild.realized.get(k, 0.0) * mult
        cost += data.rebuild.cost_basis.get(k, 0.0) * mult
    return {
        "value": v,
        "net_invested": net_in,
        "realized": realized,
        "unrealized": v - cost,
        "dividends": div,
    }


@dataclass
class ReconRow:
    account: str
    kind: str  # '權益' | '持股快照'
    month: str
    pct: float | None


def reconcile(conn: sqlite3.Connection, data: PortfolioData) -> list[ReconRow]:
    """重建的月底市值 vs 元大 account_equity／holding_snapshots、IBKR 期末快照。"""
    daily = data.rebuild.daily
    out: list[ReconRow] = []

    def rebuilt(account: str, as_of: date, markets: tuple[str, ...]) -> float | None:
        d = daily[(daily["account"] == account) & (daily["market"].isin(markets))]
        d = d[d["date"] <= as_of]
        if d.empty:
            return None
        last = d["date"].max()
        return float(d[d["date"] == last]["value"].sum())

    for r in conn.execute(
        "SELECT a.name, e.as_of, e.equity FROM account_equity e"
        " JOIN accounts a ON a.id = e.account_id WHERE a.name = ? ORDER BY e.as_of",
        (YUANTA,),
    ):
        d = date.fromisoformat(r["as_of"])
        v = rebuilt(r["name"], d, ("TW", "TWO"))
        out.append(
            ReconRow(r["name"], "權益", r["as_of"][:7], pf.reconcile_pct(v or 0.0, r["equity"]))
        )
    for r in conn.execute(
        "SELECT a.name, h.month, h.as_of, h.currency, SUM(h.market_value) AS mv,"
        " SUM(h.market_value IS NULL) AS miss FROM holding_snapshots h"
        " JOIN accounts a ON a.id = h.account_id GROUP BY a.name, h.month ORDER BY a.name, h.month"
    ):
        d = date.fromisoformat(r["as_of"])
        markets = ("US",) if r["currency"] == "USD" else ("TW", "TWO")
        v = rebuilt(r["name"], d, markets)
        pct = pf.reconcile_pct(v or 0.0, r["mv"]) if r["mv"] and not r["miss"] else None
        out.append(ReconRow(r["name"], "持股快照", r["month"], pct))
    return out


# ---------------------------------------------------------------- 報酬拆解
def attribution_for(
    data: PortfolioData, comp: Comparison, start: date | None
) -> tuple[attr.Attribution | None, str]:
    """所選組合 × 期間的報酬拆解；回傳（結果, 基準說明）。口徑見 tj.core.attribution。"""
    part = pf.slice_period(comp.agg, start)
    if part.empty:
        return None, ""
    tw, us = data.bench_price.get(ATTR_TW), data.bench_price.get(ATTR_US)
    if comp.name == YUANTA:
        rb, label = tw, ATTR_TW
    elif comp.name == IBKR:
        rb, label = us, ATTR_US
    elif tw is not None and us is not None:
        rb, label = pf.blend_returns(comp.agg, tw, us), ATTR_BLEND
    else:
        rb, label = (tw, ATTR_TW) if tw is not None else (us, ATTR_US)
    if rb is None:
        label = "沒有基準價格（大盤、時機算 0）"
    r_fx = data.bench_returns.get("USDTWD") if comp.currency == "TWD" else None
    return attr.attribute(part, rb, r_fx), label


# ---------------------------------------------------------------- 風險儀表
def risk_report(data: PortfolioData, limits: dict[str, float] | None = None) -> risk.RiskReport:
    """全帳戶（台幣）的風險儀表；回撤用全帳戶台幣每日合計，不另外重算市值。"""
    agg = data.comparison("全帳戶", "TWD").agg
    lim = risk.Limits(**limits) if limits else risk.Limits()
    return risk.risk_report(data.rebuild.daily, data.fx, agg, lim)
