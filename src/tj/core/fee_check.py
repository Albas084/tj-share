"""用對帳單的實際費用核對 IBKR 費用估算（``tj.core.us_fees``）。

只做統計，不改費率。差異 = 實際 − 估算（正值 = 估算偏低）。
估算用 ``us_cost(...).total``（佣金＋清算＋交易所＋轉嫁＋SEC＋FINRA TAF），
對帳單 Comm/Fee 一般也是這些的合計——是否完全同口徑仍待使用者確認。
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable
from dataclasses import dataclass, field

from tj.core.us_fees import UsFeeProfile, us_cost


@dataclass(frozen=True)
class FeeSample:
    side: str
    quantity: float
    price: float
    actual: float  # 對帳單費用（正值）


@dataclass
class FeeStats:
    label: str
    count: int = 0
    actual_total: float = 0.0
    estimate_total: float = 0.0
    diffs: list[float] = field(default_factory=list)

    @property
    def diff_total(self) -> float:
        return self.actual_total - self.estimate_total

    @property
    def mean_diff(self) -> float | None:
        return statistics.fmean(self.diffs) if self.diffs else None

    @property
    def median_diff(self) -> float | None:
        return statistics.median(self.diffs) if self.diffs else None

    @property
    def mean_abs_diff(self) -> float | None:
        return statistics.fmean(abs(d) for d in self.diffs) if self.diffs else None

    @property
    def within_cent(self) -> int:
        """差異在 ±0.01 以內的筆數。"""
        return sum(1 for d in self.diffs if abs(d) <= 0.010000001)

    @property
    def min_diff(self) -> float | None:
        return min(self.diffs) if self.diffs else None

    @property
    def max_diff(self) -> float | None:
        return max(self.diffs) if self.diffs else None


def compare_fees(samples: Iterable[FeeSample], profile: UsFeeProfile) -> dict[str, FeeStats]:
    """回傳 {'ALL': …, 'BUY': …, 'SELL': …} 的差異統計。"""
    out = {k: FeeStats(k) for k in ("ALL", "BUY", "SELL")}
    for s in samples:
        est = float(us_cost(s.side, s.price, s.quantity, profile).total)
        diff = round(s.actual - est, 6)
        for key in ("ALL", s.side.upper()):
            st = out[key]
            st.count += 1
            st.actual_total += s.actual
            st.estimate_total += est
            st.diffs.append(diff)
    return out
