"""用元大對帳單的實際手續費、交易稅核對 ``tj.core.fees``。

只做統計，不改費率。差異 = 實際 − 估算（正值 = 估算偏低）。

另外做「捨入規則」與「最低手續費」的證據統計：
- 捨入：對每筆算原始值 成交金額 × 費率 × 折扣，看實際數字和「四捨五入／無條件捨去／無條件進位」
  哪個相符。只有小數部分 ≥ 0.5 的樣本能分辨四捨五入與捨去（稱為「可分辨」樣本）。
- 最低手續費：原始值低於 fee_min 的樣本，實際收了多少（分整股／零股）。
- 隱含折扣：實際手續費 ÷（成交金額 × 費率）的中位數
  （只用沒碰到最低手續費、成交金額 × 費率 ≥ 100 元的樣本）。
"""

from __future__ import annotations

import statistics
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

from tj.core.fees import TwFeeProfile, sell_tax_rate, tw_cost


@dataclass(frozen=True)
class TwFeeSample:
    side: str  # 'BUY' / 'SELL'
    quantity: Decimal
    price: Decimal
    amount: Decimal  # 對帳單成交金額
    fee: Decimal  # 對帳單手續費
    tax: Decimal  # 對帳單代繳交易稅
    trade_date: date
    asset_type: str = "STOCK"  # 'STOCK' / 'ETF'
    daytrade_qty: Decimal = Decimal(0)  # 推測為當沖的股數（tj.core.daytrade，#46C）

    @property
    def odd_lot(self) -> bool:
        return self.quantity % 1000 != 0


@dataclass
class DiffStats:
    count: int = 0
    exact: int = 0
    actual_total: Decimal = Decimal(0)
    estimate_total: Decimal = Decimal(0)
    diffs: list[Decimal] = field(default_factory=list)

    def add(self, actual: Decimal, estimate: Decimal) -> None:
        self.count += 1
        self.actual_total += actual
        self.estimate_total += estimate
        d = actual - estimate
        self.diffs.append(d)
        if d == 0:
            self.exact += 1

    @property
    def diff_total(self) -> Decimal:
        return self.actual_total - self.estimate_total

    @property
    def mean_diff(self) -> float | None:
        return statistics.fmean(float(d) for d in self.diffs) if self.diffs else None

    @property
    def min_diff(self) -> Decimal | None:
        return min(self.diffs) if self.diffs else None

    @property
    def max_diff(self) -> Decimal | None:
        return max(self.diffs) if self.diffs else None


@dataclass
class RoundingEvidence:
    """每個樣本：實際值和各捨入規則是否相符。"""

    samples: int = 0
    decisive: int = 0  # 四捨五入與捨去結果不同的樣本
    match: Counter = field(default_factory=Counter)  # 規則 → 相符筆數（全部樣本）
    decisive_match: Counter = field(default_factory=Counter)  # 規則 → 相符筆數（可分辨樣本）
    none_match: int = 0


@dataclass
class TwFeeCheck:
    fee: dict[str, DiffStats]  # 群組 → 統計（群組：全部、整股買、整股賣、零股買、零股賣）
    tax: dict[str, DiffStats]  # 只有賣出：全部賣出、股票、ETF
    fee_rounding: RoundingEvidence
    tax_rounding: RoundingEvidence
    min_fee_cases: dict[str, Counter]  # '整股'／'零股' → 實際手續費 → 筆數（原始值 < 最低手續費）
    implied_discount_median: float | None
    implied_discount_n: int
    daytrade_rate_matches: int  # 沒推測為當沖、但賣出稅符合當沖稅率（而不符一般稅率）的筆數
    daytrade_sells: int = 0  # 推測含當沖的賣出筆數（預期稅額用當沖稅率）
    daytrade_warn: int = 0  # ⚠ 推測為當沖、但實際稅額反而符合一般稅率的筆數


def _group(s: TwFeeSample) -> str:
    return ("零股" if s.odd_lot else "整股") + ("買" if s.side == "BUY" else "賣")


_RULES = {"四捨五入": ROUND_HALF_UP, "無條件捨去": ROUND_FLOOR, "無條件進位": ROUND_CEILING}


def _round_all(raw: Decimal) -> dict[str, Decimal]:
    return {k: raw.quantize(Decimal(1), rounding=m) for k, m in _RULES.items()}


def _evidence(ev: RoundingEvidence, raw: Decimal, actual: Decimal) -> None:
    cands = _round_all(raw)
    ev.samples += 1
    decisive = cands["四捨五入"] != cands["無條件捨去"]
    if decisive:
        ev.decisive += 1
    hit = False
    for k, v in cands.items():
        if v == actual:
            hit = True
            ev.match[k] += 1
            if decisive:
                ev.decisive_match[k] += 1
    if not hit:
        ev.none_match += 1


def check_tw_fees(samples: Iterable[TwFeeSample], profile: TwFeeProfile) -> TwFeeCheck:
    fee = {k: DiffStats() for k in ("全部", "整股買", "整股賣", "零股買", "零股賣")}
    tax = {k: DiffStats() for k in ("全部賣出", "股票", "ETF")}
    fee_ev, tax_ev = RoundingEvidence(), RoundingEvidence()
    min_cases: dict[str, Counter] = {"整股": Counter(), "零股": Counter()}
    ratios: list[float] = []
    daytrade = daytrade_sells = daytrade_warn = 0
    rate = Decimal(str(profile.fee_rate))
    disc = Decimal(str(profile.fee_discount))
    fee_min = Decimal(str(profile.fee_min))
    for s in samples:
        est = tw_cost(
            s.side,
            float(s.price),
            float(s.quantity),
            profile,
            s.trade_date,
            asset_type=s.asset_type,
        )
        fee["全部"].add(s.fee, Decimal(est.fee))
        fee[_group(s)].add(s.fee, Decimal(est.fee))
        raw = s.amount * rate * disc
        if raw >= fee_min:
            _evidence(fee_ev, raw, s.fee)
            if s.amount * rate >= 100:  # 金額夠大，捨入影響 < 1%
                ratios.append(float(s.fee / (s.amount * rate)))
        else:
            min_cases["零股" if s.odd_lot else "整股"][format(s.fee.normalize(), "f")] += 1
        if s.side == "SELL":
            normal = Decimal(str(sell_tax_rate(profile, s.trade_date, asset_type=s.asset_type)))
            dt_q = min(s.daytrade_qty, s.quantity)
            est_tax = Decimal(est.tax)
            raw_tax = s.amount * normal
            if dt_q > 0:
                # 當沖部分用當沖稅率、其餘一般稅率；稅額依股數比例拆成交金額後合併捨入
                dtr = Decimal(
                    str(
                        sell_tax_rate(
                            profile, s.trade_date, is_daytrade=True, asset_type=s.asset_type
                        )
                    )
                )
                dt_amt = s.amount * dt_q / s.quantity
                raw_tax = dt_amt * dtr + (s.amount - dt_amt) * normal
                # 預期稅額：當沖股數、其餘股數各用 tw_cost 算（沿用 fees.toml 的捨入）再相加
                est_tax = Decimal(
                    tw_cost(
                        "SELL",
                        float(s.price),
                        float(dt_q),
                        profile,
                        s.trade_date,
                        is_daytrade=True,
                        asset_type=s.asset_type,
                    ).tax
                )
                if dt_q < s.quantity:
                    est_tax += Decimal(
                        tw_cost(
                            "SELL",
                            float(s.price),
                            float(s.quantity - dt_q),
                            profile,
                            s.trade_date,
                            asset_type=s.asset_type,
                        ).tax
                    )
                daytrade_sells += 1
                if (
                    s.asset_type != "ETF"
                    and s.tax != est_tax
                    and s.tax in _round_all(s.amount * normal).values()
                ):
                    daytrade_warn += 1
            tax["全部賣出"].add(s.tax, est_tax)
            tax["ETF" if s.asset_type == "ETF" else "股票"].add(s.tax, est_tax)
            _evidence(tax_ev, raw_tax, s.tax)
            if dt_q == 0 and s.asset_type != "ETF" and s.tax != est.tax:
                dt = Decimal(str(profile.daytrade_tax_rate)) * s.amount
                if s.tax in _round_all(dt).values():
                    daytrade += 1
    return TwFeeCheck(
        fee=fee,
        tax=tax,
        fee_rounding=fee_ev,
        tax_rounding=tax_ev,
        min_fee_cases=min_cases,
        implied_discount_median=statistics.median(ratios) if ratios else None,
        implied_discount_n=len(ratios),
        daytrade_rate_matches=daytrade,
        daytrade_sells=daytrade_sells,
        daytrade_warn=daytrade_warn,
    )


def _f(x: Decimal | float | None, nd: int = 0) -> str:
    return "—" if x is None else f"{float(x):,.{nd}f}"


def report_markdown(c: TwFeeCheck, profile: TwFeeProfile, generated: str) -> str:
    lines = [
        "# 元大費用核對（對帳單手續費／代繳交易稅 vs tj.core.fees 估算）",
        "",
        f"產生時間：{generated}（台北）。只在本機，供 使用；不含帳號、沒有逐筆資料。",
        f"估算用 config/fees.toml [tw]：費率 {profile.fee_rate}、折扣 {profile.fee_discount}、"
        f"最低 {profile.fee_min:g} 元、手續費捨入 {profile.fee_rounding}、"
        f"稅捨入 {profile.tax_rounding}。",
        "差異 = 實際 − 估算（元）。",
        "",
        "## 手續費",
        "",
        "| 群組 | 筆數 | 完全相符 | 實際合計 | 估算合計 | 差異合計 | 平均差異 | 最小 | 最大 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for k, s in c.fee.items():
        lines.append(
            f"| {k} | {s.count} | {s.exact} | {_f(s.actual_total)} | {_f(s.estimate_total)} |"
            f" {_f(s.diff_total)} | {_f(s.mean_diff, 3)} | {_f(s.min_diff)} | {_f(s.max_diff)} |"
        )
    lines += ["", "## 代繳交易稅（只有賣出）", ""]
    lines += [
        "| 群組 | 筆數 | 完全相符 | 實際合計 | 估算合計 | 差異合計 | 平均差異 | 最小 | 最大 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for k, s in c.tax.items():
        lines.append(
            f"| {k} | {s.count} | {s.exact} | {_f(s.actual_total)} | {_f(s.estimate_total)} |"
            f" {_f(s.diff_total)} | {_f(s.mean_diff, 3)} | {_f(s.min_diff)} | {_f(s.max_diff)} |"
        )
    lines.append(
        f"\n推測含當沖（同日同代號有買有賣）的賣出 {c.daytrade_sells} 筆，"
        "預期稅額的當沖部分用當沖稅率。"
    )
    if c.daytrade_warn:
        lines.append(
            f"\n⚠ 推測為當沖、但實際稅額反而符合一般稅率的有 {c.daytrade_warn} 筆"
            "（推測錯，或沒有申請當沖）。"
        )
    if c.daytrade_rate_matches:
        lines.append(
            f"\n⚠ 沒推測為當沖、但股票賣出稅符合當沖稅率的有 {c.daytrade_rate_matches} 筆。"
        )
    lines += ["", "## 捨入規則證據", ""]
    for title, ev in (
        ("手續費（原始值 ≥ 最低手續費）", c.fee_rounding),
        ("交易稅", c.tax_rounding),
    ):
        lines.append(
            f"- {title}：樣本 {ev.samples}，可分辨（小數 ≥ 0.5）{ev.decisive}；"
            + "、".join(f"{k} 相符 {ev.match.get(k, 0)}" for k in _RULES)
            + f"；都不符 {ev.none_match}"
        )
        if ev.decisive:
            lines.append(
                "  - 可分辨樣本中："
                + "、".join(f"{k} {ev.decisive_match.get(k, 0)}" for k in _RULES)
            )
    lines += ["", "## 最低手續費（原始值 < 最低手續費的樣本）", ""]
    for k, cnt in c.min_fee_cases.items():
        if cnt:
            dist = "、".join(
                f"{v} 元 × {n}" for v, n in sorted(cnt.items(), key=lambda p: float(p[0]))
            )
            lines.append(f"- {k}：{dist}")
        else:
            lines.append(f"- {k}：沒有樣本")
    lines += [
        "",
        "## 隱含折扣",
        "",
        f"實際手續費 ÷（成交金額 × 費率）的中位數：{_f(c.implied_discount_median, 4)}"
        f"（{c.implied_discount_n} 筆；只用 成交金額 × 費率 ≥ 100 元的樣本）。",
        "",
        "判讀：「可分辨」樣本若全部符合同一規則，就可以把 fees.toml 的捨入改成該規則；",
        "最低手續費看整股／零股實際收多少。是否修改由使用者決定。",
        "",
    ]
    return "\n".join(lines)
