"""每月對帳卡（純計算，不碰資料庫、不 import streamlit）。

一張卡＝一個帳戶的一個月份：每個項目（月底持股、當月已實現、當月股利、當月費用）
比「日誌算出的數字」vs「券商對帳單的數字」，差距超過門檻標紅，並依線索自動列可能原因。
只描述過去資料，不是投資建議。
"""

from __future__ import annotations

from dataclasses import dataclass, field

PCT_TOL = 0.01  # 差距 > 1% 才可能標紅

# 絕對值小門檻：差距不超過這個數字不標紅，只標黃。避免小數點捨入、幾毛錢的差異變紅。
ABS_TOL: dict[str, float] = {"TWD": 50.0, "USD": 2.0, "股": 0.0}
DEFAULT_ABS_TOL = 2.0
EPS = 1e-9

OK, WARN, RED, NA = "ok", "warn", "red", "na"
NO_STATEMENT = "no_statement"

STATUS_ICON = {OK: "🟢", WARN: "🟡", RED: "🔴", NA: "⚪", NO_STATEMENT: "⚪"}
STATUS_TEXT = {
    OK: "相符",
    WARN: "小差異",
    RED: "差距大",
    NA: "對帳單沒有此項",
    NO_STATEMENT: "沒有對帳單",
}

ITEM_LABELS = {
    "holdings": "月底持股（股數）",
    "realized": "當月已實現",
    "dividend": "當月股利",
    "fees": "當月費用（手續費＋稅）",
}


@dataclass(frozen=True)
class Item:
    key: str  # holdings／realized／dividend／fees
    unit: str  # 幣別或「股」
    journal: float | None
    broker: float | None  # None＝對帳單沒有這一項（不算錯）
    mismatch: float | None = None  # 指定差距（持股用逐檔 |差額| 合計）；None＝|日誌−對帳單|
    note: str = ""

    @property
    def label(self) -> str:
        return ITEM_LABELS.get(self.key, self.key)

    @property
    def diff(self) -> float | None:
        """差距（絕對值）。"""
        if self.broker is None or self.journal is None:
            return None
        if self.mismatch is not None:
            return abs(self.mismatch)
        return abs(self.journal - self.broker)

    @property
    def pct(self) -> float | None:
        """差距 ÷ |對帳單|；對帳單是 0 而日誌不是 0 → None（無法算百分比）。"""
        d = self.diff
        if d is None:
            return None
        if abs(self.broker or 0.0) <= EPS:
            return 0.0 if d <= EPS else None
        return d / abs(self.broker)  # type: ignore[arg-type]

    @property
    def status(self) -> str:
        return item_status(self)


def item_status(item: Item, pct_tol: float = PCT_TOL) -> str:
    """相符／小差異／差距大／對帳單沒有此項。

    - 差距 ≤ EPS → 相符。
    - 差距 > 絕對門檻 且（差距 > 1% 或 對帳單是 0）→ 差距大（紅）。
    - 其他有差距 → 小差異（黃）。
    """
    d = item.diff
    if d is None:
        return NA
    if d <= EPS:
        return OK
    tol = ABS_TOL.get(item.unit, DEFAULT_ABS_TOL)
    p = item.pct
    if d > tol + EPS and (p is None or p > pct_tol + EPS):
        return RED
    return WARN


@dataclass(frozen=True)
class Hints:
    """推斷原因用的線索（都是「這個月」的筆數）。"""

    missing_fills: int = 0  # 對帳單有、日誌沒有的成交
    manual_fills: int = 0  # 手動輸入／手機記一筆的成交（對帳單不一定有）
    adjust_fills: int = 0  # 庫存調整（配股等）
    duplicates: int = 0  # 標成「可能重複」的交易
    options: int = 0  # 選擇權成交
    corp_actions: int = 0  # 分割／合併等公司行動
    div_no_ex: int = 0  # 股利沒有除息日（用發放日推算）
    div_unallocated: int = 0  # 股利沒分配到任何交易
    opening: int = 0  # ⚠ 可能是期初持股的代號數
    fee_diff: int = 0  # 日誌費用和對帳單逐筆不同的成交（手動改過或重算）
    split_exits: int = 0  # 跨月分批出場的交易（日誌把損益算在最後一筆出場的月份）
    currencies: tuple[str, ...] = ()  # 這個月出現的幣別


# 每個項目可能相關的線索（依可能性排序）→ 原因文字
_REASONS: dict[str, list[tuple[str, str]]] = {
    "holdings": [
        ("missing_fills", "缺匯入的成交（對帳單有、日誌沒有）"),
        ("opening", "期初持股：日誌開始前就持有"),
        ("corp_actions", "分割／合併（公司行動）"),
        ("adjust_fills", "配股／庫存調整"),
        ("manual_fills", "手動輸入的成交（對帳單沒有或重複）"),
        ("duplicates", "可能重複匯入的交易"),
    ],
    "realized": [
        ("missing_fills", "缺匯入的成交（對帳單有、日誌沒有）"),
        ("fee_diff", "日誌費用和對帳單逐筆不同（手動改過或依費率重算）"),
        ("split_exits", "跨月分批出場：日誌把損益算在最後一筆出場的月份"),
        ("options", "選擇權（乘數、到期／指派）"),
        ("opening", "期初持股：賣出的部位在日誌開始前買進"),
        ("corp_actions", "分割／合併後成本口徑不同"),
        ("manual_fills", "手動輸入的成交（對帳單沒有或重複）"),
        ("duplicates", "可能重複匯入的交易"),
        ("fx", "匯率口徑（同一個月有多種幣別）"),
    ],
    "dividend": [
        ("div_unallocated", "股利沒分配到交易（除息日找不到持股）"),
        ("div_no_ex", "股利沒有除息日（用發放日推算）"),
        ("opening", "期初持股：日誌開始前就持有"),
        ("fx", "匯率口徑（同一個月有多種幣別）"),
    ],
    "fees": [
        ("fee_diff", "日誌費用和對帳單逐筆不同（手動改過或依費率重算）"),
        ("missing_fills", "缺匯入的成交（對帳單有、日誌沒有）"),
        ("manual_fills", "手動輸入的成交費用是估算的"),
        ("options", "選擇權費用"),
        ("duplicates", "可能重複匯入的交易"),
    ],
}
FALLBACK_REASON = "沒找到明顯原因，需要人工對照對帳單"
ROUNDING_REASON = "差距沒到門檻，多半是小數捨入"


def _hint_count(hints: Hints, key: str) -> int:
    if key == "fx":
        return 1 if len(set(hints.currencies)) > 1 else 0
    return int(getattr(hints, key))


def infer_reasons(item: Item, hints: Hints) -> list[str]:
    """紅或黃的項目 → 可能原因（有線索的才列，附筆數）；都沒有線索 → 「需要人工對照」。"""
    if item.status not in (RED, WARN):
        return []
    out = []
    for key, text in _REASONS.get(item.key, []):
        n = _hint_count(hints, key)
        if n:
            out.append(text if key == "fx" else f"{text}（{n}）")
    if out:
        return out
    return [ROUNDING_REASON if item.status == WARN else FALLBACK_REASON]


@dataclass
class Card:
    account: str
    month: str  # YYYY-MM
    has_statement: bool
    items: list[Item] = field(default_factory=list)
    hints: Hints = field(default_factory=Hints)

    @property
    def status(self) -> str:
        """整張卡：沒有對帳單 → 沒有對帳單；有任一紅 → 紅；有黃 → 黃；全部對帳單沒有 → NA。"""
        if not self.has_statement:
            return NO_STATEMENT
        statuses = [i.status for i in self.items]
        for s in (RED, WARN, OK):
            if s in statuses:
                return s
        return NA

    def reasons(self) -> dict[str, list[str]]:
        """項目 key → 可能原因（只列紅黃項目）。沒有對帳單的月份不推斷。"""
        if not self.has_statement:
            return {}
        return {i.key: r for i in self.items if (r := infer_reasons(i, self.hints))}


def fmt_pct(p: float | None) -> str:
    return "—" if p is None else f"{p * 100:.2f}%"
