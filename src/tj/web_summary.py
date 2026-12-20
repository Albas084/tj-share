"""網頁版的一頁結果：台幣損益、費用、賺的和賠的各抱多久（純計算）。"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from tj.core.pnl import summarize

MIN_GROUP = 5  # 賺、賠各至少幾筆才下結論
RATIO = 1.5  # 中位天數差到幾倍才算明顯


@dataclass(frozen=True)
class HoldStat:
    count: int
    median_days: float | None
    avg_return: float | None  # 平均報酬率（小數，不含息）


@dataclass
class OnePage:
    closed: int = 0
    open: int = 0
    net_twd: float = 0.0  # 已扣費用、不含股利
    dividend_twd: float = 0.0  # 稅後
    fee_twd: float = 0.0  # 手續費與規費
    tax_twd: float = 0.0
    missing: list[dict[str, Any]] = field(default_factory=list)  # 查不到匯率、沒算進台幣
    winners: HoldStat = HoldStat(0, None, None)
    losers: HoldStat = HoldStat(0, None, None)
    monthly: dict[str, float] = field(default_factory=dict)  # YYYY-MM → 台幣損益（不含股利）

    @property
    def counted(self) -> int:
        return self.closed - len(self.missing)


def _hold_stat(rows: list[Mapping[str, Any]]) -> HoldStat:
    days = [r["holding_days"] for r in rows if r["holding_days"] is not None]
    rets = [r["return_pct"] for r in rows if r["return_pct"] is not None]
    return HoldStat(
        len(rows),
        statistics.median(days) if days else None,
        statistics.fmean(rets) if rets else None,
    )


def one_page(rows: Iterable[Mapping[str, Any]]) -> OnePage:
    """rows 是 db.list_trades() 的結果。費用只算「有算進台幣損益」的那些交易。"""
    rows = list(rows)
    closed = [r for r in rows if r["status"] == "CLOSED" and r["net_pnl"] is not None]
    total = summarize(closed)
    page = OnePage(
        closed=len(closed),
        open=sum(r["status"] != "CLOSED" for r in rows),
        net_twd=total.twd_net,
        dividend_twd=total.twd_dividend,
    )
    for r in closed:
        if r["net_pnl_twd"] is None:
            page.missing.append(
                {
                    "代號": r["symbol"],
                    "賣出日": r["closed_local_date"],
                    "幣別": r["currency"],
                    "原幣損益": round(r["net_pnl"], 2),
                }
            )
            continue
        for f in r["fills"]:
            fx = 1.0 if r["currency"] == "TWD" else f["fx_to_twd"]
            page.fee_twd += ((f["fee"] or 0.0) + (f["other_cost"] or 0.0)) * fx
            page.tax_twd += (f["tax"] or 0.0) * fx
        month = str(r["closed_local_date"])[:7]
        page.monthly[month] = page.monthly.get(month, 0.0) + r["net_pnl_twd"]
    page.monthly = dict(sorted(page.monthly.items(), reverse=True))
    page.winners = _hold_stat([r for r in closed if r["net_pnl"] > 0])
    page.losers = _hold_stat([r for r in closed if r["net_pnl"] < 0])
    return page


def hold_verdict(win: HoldStat, lose: HoldStat) -> str:
    """賺的和賠的抱多久，一句話。只比天數，不猜賣掉之後的走勢。"""
    if win.count < MIN_GROUP or lose.count < MIN_GROUP:
        return f"筆數還太少，先不下結論（賺的和賠的各要 {MIN_GROUP} 筆以上）。"
    w, x = win.median_days or 0, lose.median_days or 0
    if x > max(w, 1) * RATIO:
        return "賠錢的抱得比賺錢的久很多：賺的太早賣、賠的抱太久，是很常見的習慣。"
    if w > max(x, 1) * RATIO:
        return "賺錢的抱得比賠錢的久：沒有「賺的太早賣、賠的抱太久」的情形。"
    return "賺錢的和賠錢的抱的時間差不多：看不出「賺的太早賣、賠的抱太久」。"
