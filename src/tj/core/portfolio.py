"""資產成長＋大盤比較的純計算（不碰資料庫、不連網）。

口徑：
- 持股：成交逐筆累加（**實際股數**，不是還原後股數）；分割在生效日把前一天的股數乘上比例。
- 每日市值 = 股數 × 當天未還原收盤價（沒價格的日子沿用前一個收盤；從來沒有收盤價就用最近一筆成交價）
  × 當天匯率（台幣計價時）。
- 現金流：買進（成交金額＋費用）= 流入；賣出（成交金額 − 費用 − 稅）= 流出；股利 = 流出（算報酬）。
- 每日報酬（TWR）：r_t = (V_t + 賣出_t + 股利_t) / (V_{t-1} + 買進_t) − 1
  （買進視為開盤投入、賣出與股利視為收盤取出；分母 ≤ 0 的日子報酬 = 0）。
- XIRR：投資人觀點，買進為負、賣出與股利為正，期末市值為正。
- 基準含息：r_t = 分割比例_t × (收盤_t + 股利_t) / 收盤_{t-1} − 1。
- 基準 XIRR：把「同一組現金流」投進基準（同日投入、同日取出）的結果。
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date

import pandas as pd

EPS = 1e-6
TRADING_DAYS = 252


# ---------------------------------------------------------------- 輸入資料
@dataclass(frozen=True)
class PriceBar:
    close: float  # 未還原收盤價
    dividend: float = 0.0  # 當天除息的每股股利（未還原單位）
    split: float = 1.0  # 當天分割比例（新／舊）


@dataclass(frozen=True)
class Fill:
    day: date  # 成交當地日期
    account: str
    symbol: str
    market: str  # 'TW'｜'TWO'｜'US'
    side: str  # 'BUY'｜'SELL'
    quantity: float  # 當時的實際股數
    price: float
    cost: float = 0.0  # 手續費＋稅＋其他（原幣，正數）
    opening: bool = False  # True = 推算的期初持股（日誌開始前就持有）


@dataclass(frozen=True)
class Dividend:
    day: date
    account: str
    symbol: str
    market: str
    amount: float  # 原幣，淨額（股利＋預扣稅）


Key = tuple[str, str, str]  # (帳戶, 代號, 市場)


def market_group(market: str) -> str:
    return "美股" if market == "US" else "台股"


def unadjust(
    rows: Sequence[tuple[date, float, float, float]],
) -> list[tuple[date, PriceBar]]:
    """yfinance 的（日期, 還原後收盤, 還原後股利, 分割比例）→ 未還原 PriceBar。

    yfinance 的 Close 已除以「該日之後」的所有分割比例；乘回去就是當天實際成交價。
    分割比例 0 視為沒分割。
    """
    out: list[tuple[date, PriceBar]] = []
    factor = 1.0
    for d, close, div, split in sorted(rows, key=lambda r: r[0], reverse=True):
        s = split if split and split > 0 else 1.0
        out.append((d, PriceBar(close * factor, (div or 0.0) * factor, s)))
        factor *= s  # 這天的分割影響更早的日子
    out.reverse()
    return out


# ---------------------------------------------------------------- 期初持股推算
def infer_openings(
    fills: Sequence[Fill],
    prices: Mapping[tuple[str, str], Mapping[date, PriceBar]],
    apply_split: Callable[[Key, date], bool] = lambda k, d: True,
) -> list[Fill]:
    """淨股數曾經為負（賣出比買進多）的部位 → 在第一筆成交當天補一筆期初持股（opening=True）。

    股數換算回第一筆成交當時的單位（扣掉之間的分割）；價格 = 當天收盤，沒有就用第一筆成交價。
    """
    by_key: dict[Key, list[Fill]] = defaultdict(list)
    for f in fills:
        by_key[(f.account, f.symbol, f.market)].append(f)
    out: list[Fill] = []
    for key, fs in by_key.items():
        fs.sort(key=lambda f: (f.day, f.side != "BUY"))
        bars = prices.get((key[1], key[2]), {})
        splits = sorted((d, b.split) for d, b in bars.items() if b.split != 1.0)
        start = fs[0].day
        qty = 0.0
        cum = 1.0  # 第一筆成交以來的分割累積比例
        low = 0.0
        si = 0
        for f in fs:
            while si < len(splits) and splits[si][0] <= f.day:
                d, s = splits[si]
                if d > start and apply_split(key, d):
                    qty *= s
                    cum *= s
                si += 1
            qty += f.quantity if f.side == "BUY" else -f.quantity
            low = min(low, qty / cum)
        if low < -EPS:
            bar = bars.get(start)
            px = bar.close if bar else fs[0].price
            out.append(Fill(start, key[0], key[1], key[2], "BUY", -low, px, 0.0, opening=True))
    return out


# ---------------------------------------------------------------- 每日重建
@dataclass
class Rebuild:
    daily: pd.DataFrame  # 長表（原幣）：date, account, symbol, market, qty, price, value, buy…
    realized: dict[Key, float] = field(default_factory=dict)  # 已實現損益（原幣，平均成本法）
    cost_basis: dict[Key, float] = field(default_factory=dict)  # 剩餘成本（原幣）
    no_price: set[Key] = field(default_factory=set)  # 完全沒有收盤價、用成交價代替的部位


def rebuild_daily(
    fills: Sequence[Fill],
    prices: Mapping[tuple[str, str], Mapping[date, PriceBar]],
    calendar: Sequence[date],
    *,
    dividends: Iterable[Dividend] = (),
    explicit_div_accounts: Iterable[str] = (),
    apply_split: Callable[[Key, date], bool] = lambda k, d: True,
) -> Rebuild:
    """逐日重建每個（帳戶, 代號）的股數、市值與現金流（原幣）。

    - 成交／股利日期不在 calendar 上時，算到下一個 calendar 日。
    - explicit_div_accounts：用 dividends（對帳單現金股利）的帳戶；其他帳戶用
      價格表的除息資料 × 除息日前一天收盤持股。
    """
    cal = sorted(set(calendar))
    if not cal:
        return Rebuild(pd.DataFrame(columns=_COLS))
    explicit = set(explicit_div_accounts)

    def snap(d: date) -> date | None:
        lo, hi = 0, len(cal)
        while lo < hi:
            mid = (lo + hi) // 2
            if cal[mid] < d:
                lo = mid + 1
            else:
                hi = mid
        return cal[lo] if lo < len(cal) else None

    by_key: dict[Key, dict[date, list[Fill]]] = defaultdict(lambda: defaultdict(list))
    for f in fills:
        d = snap(f.day)
        if d is not None:
            by_key[(f.account, f.symbol, f.market)][d].append(f)
    divs: dict[Key, dict[date, float]] = defaultdict(lambda: defaultdict(float))
    for dv in dividends:
        d = snap(dv.day)
        if d is not None and dv.account in explicit:
            divs[(dv.account, dv.symbol, dv.market)][d] += dv.amount

    rows: list[tuple] = []
    res = Rebuild(pd.DataFrame())
    for key, events in by_key.items():
        acct, sym, mkt = key
        bars = prices.get((sym, mkt), {})
        if not bars:
            res.no_price.add(key)
        first = min(events)
        qty = 0.0
        cost = 0.0
        realized = 0.0
        last_px: float | None = None
        for d in cal:
            if d < first:
                continue
            bar = bars.get(d)
            div_cash = 0.0
            if bar is not None and bar.split != 1.0 and apply_split(key, d):
                qty *= bar.split
            if acct in explicit:
                div_cash += divs[key].get(d, 0.0)
            elif bar is not None and bar.dividend > 0 and qty > EPS:
                div_cash += qty * bar.dividend
            buy = sell = 0.0
            for f in sorted(events.get(d, []), key=lambda f: f.side != "BUY"):
                amt = f.quantity * f.price
                if f.side == "BUY":
                    buy += amt + f.cost
                    cost += amt + f.cost
                    qty += f.quantity
                else:
                    net = amt - f.cost
                    sell += net
                    share = min(f.quantity / qty, 1.0) if qty > EPS else 1.0
                    realized += net - cost * share
                    cost -= cost * share
                    qty -= f.quantity
                if last_px is None or not bars:
                    last_px = f.price
            if bar is not None:
                last_px = bar.close
            elif last_px is None:
                last_px = 0.0
            if abs(qty) < EPS:
                qty = 0.0
                cost = 0.0
            rows.append((d, acct, sym, mkt, qty, last_px, qty * last_px, buy, sell, div_cash))
        res.realized[key] = realized
        res.cost_basis[key] = cost
    res.daily = pd.DataFrame(rows, columns=_COLS)
    return res


_COLS = ["date", "account", "symbol", "market", "qty", "price", "value", "buy", "sell", "div"]


def to_currency(daily: pd.DataFrame, fx: Mapping[date, float], ccy: str) -> pd.DataFrame:
    """把長表的金額欄換成指定幣別：'TWD'＝美股乘當天匯率；'USD'＝只留美股原幣。"""
    df = daily.copy()
    if ccy == "USD":
        return df[df["market"] == "US"].copy()
    rate = df["date"].map(lambda d: fx.get(d, float("nan")))
    us = df["market"] == "US"
    for c in ("value", "buy", "sell", "div"):
        df.loc[us, c] = df.loc[us, c] * rate[us]
    return df


def aggregate(daily: pd.DataFrame, calendar: Sequence[date] | None = None) -> pd.DataFrame:
    """長表 → 每日合計（index = date；欄位 value, buy, sell, div, value_tw, value_us）。"""
    if daily.empty:
        return pd.DataFrame(columns=["value", "buy", "sell", "div", "value_tw", "value_us"])
    g = daily.groupby("date")[["value", "buy", "sell", "div"]].sum()
    tw = daily[daily["market"] != "US"].groupby("date")["value"].sum()
    us = daily[daily["market"] == "US"].groupby("date")["value"].sum()
    g["value_tw"] = tw.reindex(g.index).fillna(0.0)
    g["value_us"] = us.reindex(g.index).fillna(0.0)
    if calendar is not None:
        idx = [d for d in sorted(set(calendar)) if d >= g.index.min()]
        g = g.reindex(idx)
        g[["buy", "sell", "div"]] = g[["buy", "sell", "div"]].fillna(0.0)
        g[["value", "value_tw", "value_us"]] = g[["value", "value_tw", "value_us"]].ffill()
    return g.sort_index()


# ---------------------------------------------------------------- 報酬
def daily_returns(agg: pd.DataFrame) -> pd.Series:
    """TWR 每日報酬。第一天的「前一天市值」= 0。"""
    v = agg["value"].astype(float)
    prev = v.shift(1).fillna(0.0)
    num = v + agg["sell"] + agg["div"]
    den = prev + agg["buy"]
    r = (num / den - 1.0).where(den > EPS, 0.0)
    return r.fillna(0.0)


def cumulative_index(r: pd.Series, base: float = 100.0) -> pd.Series:
    return base * (1.0 + r).cumprod()


def bar_returns(bars: Mapping[date, PriceBar], calendar: Sequence[date]) -> pd.Series:
    """含息日報酬（未還原價格＋股利＋分割）；calendar 上沒有交易的日子報酬 = 0。"""
    days = sorted(bars)
    r: dict[date, float] = {}
    for prev, d in zip(days, days[1:], strict=False):
        b0, b1 = bars[prev], bars[d]
        r[d] = b1.split * (b1.close + b1.dividend) / b0.close - 1.0
    idx = sorted(set(calendar))
    return pd.Series([r.get(d, 0.0) for d in idx], index=idx, dtype=float)


def fx_returns(fx: Mapping[date, float], calendar: Sequence[date]) -> pd.Series:
    idx = sorted(set(calendar))
    s = pd.Series([fx.get(d, float("nan")) for d in idx], index=idx, dtype=float).ffill()
    return (s / s.shift(1) - 1.0).fillna(0.0)


def to_twd_returns(r_usd: pd.Series, r_fx: pd.Series) -> pd.Series:
    rf = r_fx.reindex(r_usd.index).fillna(0.0)
    return (1.0 + r_usd) * (1.0 + rf) - 1.0


def blend_returns(agg: pd.DataFrame, r_tw: pd.Series, r_us: pd.Series) -> pd.Series:
    """混合基準：每天依「前一天收盤市值＋當天買進」的台美比例混兩個基準報酬。"""
    w_base_tw = agg["value_tw"].shift(1).fillna(0.0)
    w_base_us = agg["value_us"].shift(1).fillna(0.0)
    tot = w_base_tw + w_base_us
    w_tw = (w_base_tw / tot).where(tot > EPS)
    # 第一天（或清倉後）沒有前一天市值：用當天收盤比例
    tot_now = agg["value_tw"] + agg["value_us"]
    w_now = (agg["value_tw"] / tot_now).where(tot_now > EPS)
    w_tw = w_tw.fillna(w_now).fillna(0.5)
    a = r_tw.reindex(agg.index).fillna(0.0)
    b = r_us.reindex(agg.index).fillna(0.0)
    return w_tw * a + (1.0 - w_tw) * b


def benchmark_values(agg: pd.DataFrame, r_bench: pd.Series) -> pd.Series:
    """同一組現金流投進基準：B_t = (B_{t-1} + 買進_t)(1 + r_t) − 賣出_t − 股利_t。"""
    rb = r_bench.reindex(agg.index).fillna(0.0)
    if len(rb):
        rb.iloc[0] = 0.0  # 第一天以收盤投入（和 TWR 的期初一致）
    out = []
    b = 0.0
    for d in agg.index:
        b = (b + agg.at[d, "buy"]) * (1.0 + rb[d]) - agg.at[d, "sell"] - agg.at[d, "div"]
        out.append(b)
    return pd.Series(out, index=agg.index, dtype=float)


def xirr(flows: Sequence[tuple[date, float]]) -> float | None:
    """年化資金加權報酬（日期／365）。找不到正負號變化或發散回 None。"""
    flows = [(d, a) for d, a in flows if abs(a) > EPS]
    if len(flows) < 2:
        return None
    t0 = min(d for d, _ in flows)
    ts = [((d - t0).days / 365.0, a) for d, a in flows]

    def npv(rate: float) -> float:
        return sum(a / (1.0 + rate) ** t for t, a in ts)

    lo, hi = -0.9999, 10.0
    f_lo, f_hi = npv(lo), npv(hi)
    while f_lo * f_hi > 0 and hi < 1e6:
        hi *= 10
        f_hi = npv(hi)
    if f_lo * f_hi > 0 or math.isnan(f_lo) or math.isnan(f_hi):
        return None
    for _ in range(300):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if abs(f_mid) < 1e-9 or hi - lo < 1e-12:
            return mid
        if f_lo * f_mid < 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    return (lo + hi) / 2


def xirr_flows(agg: pd.DataFrame, end_value: pd.Series | None = None) -> list[tuple[date, float]]:
    """（期初市值當流入）＋買賣股利＋期末市值。end_value 給基準模擬市值時用。"""
    if agg.empty:
        return []
    v = agg["value"] if end_value is None else end_value
    flows: list[tuple[date, float]] = []
    for d in agg.index:
        flows.append((d, -float(agg.at[d, "buy"]) + float(agg.at[d, "sell"] + agg.at[d, "div"])))
    flows.append((agg.index[-1], float(v.iloc[-1])))
    return flows


def slice_period(agg: pd.DataFrame, start: date | None) -> pd.DataFrame:
    """取 start 之後的區間；期初市值轉成區間第一天之前的一筆買進（讓 TWR／XIRR 從這裡起算）。"""
    if start is None or agg.empty or start <= agg.index[0]:
        return agg
    before = agg[agg.index < start]
    part = agg[agg.index >= start]
    if part.empty:
        return part.copy()
    # 期初那天（區間前最後一個交易日）：當天收盤市值視為一筆買進 → 當天報酬 0、XIRR 期初流出
    head = before.iloc[[-1]].copy()
    head.loc[:, ["sell", "div"]] = 0.0
    head.loc[:, "buy"] = head["value"]
    return pd.concat([head, part])


# ---------------------------------------------------------------- 風險指標
def max_drawdown(index: pd.Series) -> tuple[float, pd.Series]:
    dd = index / index.cummax() - 1.0
    return float(dd.min()) if len(dd) else 0.0, dd


def period_returns(r: pd.Series, freq: str) -> pd.Series:
    """'M' 月報酬、'Y' 年報酬（複利）。index 用期末日期的 Timestamp。"""
    if r.empty:
        return r
    s = r.copy()
    s.index = pd.to_datetime(s.index)
    rule = "ME" if freq == "M" else "YE"
    return (1.0 + s).resample(rule).prod() - 1.0


def _years(r: pd.Series) -> float:
    if len(r) < 2:
        return 0.0
    return (pd.Timestamp(r.index[-1]) - pd.Timestamp(r.index[0])).days / 365.25


def risk_metrics(rp: pd.Series, rb: pd.Series | None = None, rf: float = 0.0) -> dict:
    """年化報酬、波動、最大回撤、Sharpe、Sortino；有基準時再加 Beta、Alpha、相關、捕獲率。

    rp、rb 是同一個 calendar 的日報酬（第一筆是期初，報酬 0）。年化次數 = 實際筆數／年數。
    """
    out: dict[str, float | None] = {}
    yrs = _years(rp)
    total = float((1.0 + rp).prod() - 1.0)
    out["cum_return"] = total
    out["ann_return"] = (1.0 + total) ** (1.0 / yrs) - 1.0 if yrs > 0 and total > -1 else None
    ppy = (len(rp) - 1) / yrs if yrs > 0 else TRADING_DAYS
    body = rp.iloc[1:] if len(rp) > 1 else rp
    vol = float(body.std(ddof=1) * math.sqrt(ppy)) if len(body) > 1 else None
    out["volatility"] = vol
    mdd, _ = max_drawdown(cumulative_index(rp))
    out["max_drawdown"] = mdd
    ann = out["ann_return"]
    out["sharpe"] = (ann - rf) / vol if ann is not None and vol else None
    downside = (
        float(math.sqrt((body.clip(upper=0.0) ** 2).mean()) * math.sqrt(ppy)) if len(body) else 0
    )
    out["sortino"] = (ann - rf) / downside if ann is not None and downside else None
    if rb is not None:
        b = rb.reindex(rp.index).fillna(0.0)
        bb = b.iloc[1:] if len(b) > 1 else b
        var = float(bb.var(ddof=1)) if len(bb) > 1 else 0.0
        beta = float(body.cov(bb) / var) if var > 0 else None
        out["beta"] = beta
        out["correlation"] = float(body.corr(bb)) if var > 0 and body.std() > 0 else None
        b_total = float((1.0 + b).prod() - 1.0)
        b_ann = (1.0 + b_total) ** (1.0 / yrs) - 1.0 if yrs > 0 and b_total > -1 else None
        out["alpha"] = (
            ann - rf - beta * (b_ann - rf)
            if ann is not None and beta is not None and b_ann is not None
            else None
        )
        up, down = capture_ratios(rp, b)
        out["up_capture"] = up
        out["down_capture"] = down
    return out


def capture_ratios(rp: pd.Series, rb: pd.Series) -> tuple[float | None, float | None]:
    """上漲／下跌捕獲率（月報酬、幾何平均）：基準上漲（下跌）月份你的平均 ÷ 基準的平均。"""
    mp = period_returns(rp, "M")
    mb = period_returns(rb.reindex(rp.index).fillna(0.0), "M")

    def ratio(mask: pd.Series) -> float | None:
        if not mask.any():
            return None
        n = int(mask.sum())
        gp = float((1.0 + mp[mask]).prod() ** (1.0 / n) - 1.0)
        gb = float((1.0 + mb[mask]).prod() ** (1.0 / n) - 1.0)
        return gp / gb if abs(gb) > 1e-12 else None

    return ratio(mb > 0), ratio(mb < 0)


# ---------------------------------------------------------------- 配置、貢獻、摘要
def allocation(daily: pd.DataFrame, top: int = 10) -> tuple[dict[str, float], pd.DataFrame]:
    """最後一天：台美市值、前 N 大持股（symbol, market, value, weight）。"""
    if daily.empty:
        return {}, pd.DataFrame(columns=["symbol", "market", "value", "weight"])
    last = daily[daily["date"] == daily["date"].max()]
    last = last[last["value"].abs() > EPS]
    by_mkt = last.groupby(last["market"].map(market_group))["value"].sum().to_dict()
    pos = last.groupby(["symbol", "market"], as_index=False)["value"].sum()
    tot = pos["value"].sum()
    pos["weight"] = pos["value"] / tot if tot else 0.0
    return by_mkt, pos.sort_values("value", ascending=False).head(top).reset_index(drop=True)


def contribution(daily: pd.DataFrame, start: date | None = None) -> pd.DataFrame:
    """每檔在區間內的損益 = 期末市值 − 期初市值 + 賣出 + 股利 − 買進；share = 占總損益比例。"""
    cols = ["symbol", "market", "pnl", "share"]
    if daily.empty:
        return pd.DataFrame(columns=cols)
    df = daily
    v0 = pd.Series(dtype=float)
    if start is not None:
        before = df[df["date"] < start]
        if not before.empty:
            lastb = before[before["date"] == before["date"].max()]
            v0 = lastb.groupby(["symbol", "market"])["value"].sum()
        df = df[df["date"] >= start]
    if df.empty:
        return pd.DataFrame(columns=cols)
    end = df[df["date"] == df["date"].max()].groupby(["symbol", "market"])["value"].sum()
    flows = df.groupby(["symbol", "market"])[["buy", "sell", "div"]].sum()
    keys = flows.index
    for extra in (end.index, v0.index):
        if len(extra):
            keys = keys.union(extra)
    pnl = (
        end.reindex(keys).fillna(0.0)
        - v0.reindex(keys).fillna(0.0)
        + flows["sell"].reindex(keys).fillna(0.0)
        + flows["div"].reindex(keys).fillna(0.0)
        - flows["buy"].reindex(keys).fillna(0.0)
    )
    pnl.index = pd.MultiIndex.from_tuples(list(keys), names=["symbol", "market"])
    out = pnl.rename("pnl").reset_index()
    tot = out["pnl"].sum()
    out["share"] = out["pnl"] / tot if abs(tot) > EPS else 0.0
    return out.sort_values("pnl", ascending=False).reset_index(drop=True)


def reconcile_pct(rebuilt: float, statement: float) -> float | None:
    """差額百分比 = (重建 − 對帳單) ÷ 對帳單。"""
    if not statement:
        return None
    return (rebuilt - statement) / statement
