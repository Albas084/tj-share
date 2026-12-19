"""元大「證券電子綜合月對帳單」PDF 解析（純函式：輸入字元座標，不讀檔、不寫資料庫、不連網）。

輸入是每頁的字元（或 words）清單：``Word(text, x0, x1, top)``。pdfplumber 的 ``page.chars``
可直接轉成 Word；手寫測試資料可以給整個字串（會依寬度平均拆成單字元）。

為什麼不用 ``extract_text()`` 再用空白切：對帳單相鄰欄位常黏在一起（例如單價與成交金額之間沒有
空白），所以**數字欄位一律依「欄位 x 座標」切**：

1. 依 top 把字元分行；行內依間距切成 token（只用在表頭文字、日期、代號、名稱）。
2. 從表頭的欄位名稱（股數、單價、成交金額、手續費、交易稅、客戶淨收…）算出每欄的中心 x。
3. 每個數字字元指派給「中心最近的欄位」，再依行、x 順序拼回該欄的字串。

表格結構（依 reports/yuanta-pdf-structure.md）：
- 上市、上櫃、興櫃交易明細：一筆成交跨多行——「成交日期 證券代號」、「市場類別 幣別 買賣 股數 單價
  成交金額 手續費（交易稅）客戶淨收(付)」、「交割日期 證券名稱」。
  之後是「…合計」列（略過，只拿來核對）。
- 庫存明細：「證券代號」一行、「集保庫存 參考價 市值」一行、「證券名稱」一行；最後是「合計：」列。

隱私：不保存帳號、姓名（表頭的「帳號：」列不解析）；問題訊息不含數字內容。
"""

from __future__ import annotations

import calendar
import hashlib
import re
import statistics
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

SOURCE = "yuanta"
EXCHANGE_TZ = "Asia/Taipei"
TRADE_TIME = "13:30:00"  # 對帳單只有成交日期 → 一律記成當天 13:30（台北），自訂口徑

LINE_TOL = 2.0  # 同一行的 top 容許差（pt）

DATE_RE = re.compile(r"^(\d{4})/(\d{2})/(\d{2})$")
CODE_RE = re.compile(r"^\d{4,6}[A-Z]?$")
CCY_RE = re.compile(r"^[A-Z]{3}$")
NUM_CHARS = set("0123456789,.()-")

MARKET_MAP = {"集中": "TW", "上市": "TW", "櫃買": "TWO", "上櫃": "TWO", "櫃檯": "TWO"}
SIDE_MAP = {"買": "BUY", "賣": "SELL", "現買": "BUY", "現賣": "SELL", "買進": "BUY", "賣出": "SELL"}
MARGIN_SIDES = {"資買", "資賣", "券買", "券賣"}  # 融資融券：認得但不匯入
# 定期定額（定期定股）：實際版面未見過（唯一未加密的對帳單當月沒有定期定額成交），兩種都認：
# (1) 獨立的「…定期…明細」區段（整段都是定期定額）；(2) 一般交易明細裡交易類別／買賣別
# 帶這些字（例「定期」「定額買」）。拿掉這些字後再對照 MARKET_MAP／SIDE_MAP。
DCA_MARKERS = ("定期定額", "定期定股", "定期", "定額", "定股")

TRADE_LABELS = {
    "成交日期": "date",
    "交割日期": "date",
    "交易": "market",
    "類別": "market",
    "交易類別": "market",
    "幣別": "currency",
    "買賣": "side",
    "證券代號": "security",
    "證券名稱": "security",
    "股數": "qty",
    "單價": "price",
    "成交金額": "amount",
    "代繳": "tax",
    "交易稅": "tax",
    "代繳交易稅": "tax",
    "債息": "bond_interest",
    "客戶淨收": "net",
    "(客戶淨付)": "net",
    "客戶淨收(付)": "net",
}
TRADE_REQUIRED = ("qty", "price", "amount", "fee", "net")
TRADE_NUMERIC = ("qty", "price", "amount", "fee", "tax", "bond_interest", "net")

HOLDING_LABELS = {
    "證券代號": "security",
    "證券名稱": "security",
    "集保庫存": "qty",
    "參考價": "ref_price",
    "市值": "market_value",
}
HOLDING_REQUIRED = ("qty", "ref_price", "market_value")
HOLDING_NUMERIC = ("qty", "ref_price", "market_value")

FIELD_NAMES = {
    "date": "成交／交割日期",
    "market": "交易類別",
    "currency": "幣別",
    "side": "買賣",
    "security": "證券代號／名稱",
    "qty": "股數",
    "price": "單價",
    "amount": "成交金額",
    "fee": "手續費",
    "tax": "代繳交易稅",
    "bond_interest": "債息",
    "net": "客戶淨收(付)",
    "ref_price": "參考價",
    "market_value": "市值",
    "other": "其他",
}
HOLDING_NAMES = {"qty": "集保庫存"}


# ------------------------------------------------------------------ 基本結構
@dataclass(frozen=True)
class Word:
    text: str
    x0: float
    x1: float
    top: float


def explode(words: Iterable[Word]) -> list[Word]:
    """多字元的 word 依寬度平均拆成單字元（pdfplumber 的 chars 本來就是單字元）。空白字元丟掉。"""
    out: list[Word] = []
    for w in words:
        n = len(w.text)
        if n == 0:
            continue
        step = (w.x1 - w.x0) / n
        for i, ch in enumerate(w.text):
            if ch.isspace():
                continue
            out.append(Word(ch, w.x0 + i * step, w.x0 + (i + 1) * step, w.top))
    return out


@dataclass
class Line:
    top: float
    chars: list[Word]

    def tokens(self) -> list[Token]:
        return tokenize(self.chars)

    @property
    def text(self) -> str:
        return " ".join(t.text for t in self.tokens())


@dataclass(frozen=True)
class Token:
    text: str
    x0: float
    x1: float

    @property
    def center(self) -> float:
        return (self.x0 + self.x1) / 2


def group_lines(chars: Iterable[Word], tol: float = LINE_TOL) -> list[Line]:
    lines: list[Line] = []
    for ch in sorted(chars, key=lambda c: (c.top, c.x0)):
        if lines and abs(ch.top - lines[-1].top) <= tol:
            lines[-1].chars.append(ch)
        else:
            lines.append(Line(ch.top, [ch]))
    for ln in lines:
        ln.chars.sort(key=lambda c: c.x0)
    return lines


def tokenize(chars: Sequence[Word]) -> list[Token]:
    """行內依字元間距切 token（間距 > max(1.0, 0.3 × 中位字寬) 就切）。"""
    if not chars:
        return []
    widths = [c.x1 - c.x0 for c in chars if c.x1 > c.x0]
    gap = max(1.0, 0.3 * statistics.median(widths)) if widths else 1.0
    toks: list[Token] = []
    cur = [chars[0]]
    for prev, ch in zip(chars, chars[1:], strict=False):
        if ch.x0 - prev.x1 > gap:
            toks.append(Token("".join(c.text for c in cur), cur[0].x0, cur[-1].x1))
            cur = [ch]
        else:
            cur.append(ch)
    toks.append(Token("".join(c.text for c in cur), cur[0].x0, cur[-1].x1))
    return toks


# ------------------------------------------------------------------ 欄位
@dataclass(frozen=True)
class Column:
    name: str
    center: float


class LayoutError(ValueError):
    """找不到必要的表頭欄位。訊息只含欄位名稱。"""


def build_columns(
    header_lines: Sequence[Line], labels: dict[str, str], required: Sequence[str]
) -> list[Column]:
    """由表頭的欄位名稱算出各欄中心 x（同一欄上下疊的名稱取平均）。

    - 「手續費」可能出現兩次（另一個屬於融券）：取成交金額右邊最近的那個當 fee。
    - 括號開頭的註解（例如「(保證品)」）、含「/」的群組標題（例如「融資/融券」）不當欄位。
    - 其他不認得的名稱當成「other」欄（只用來擋住相鄰欄位，不取值）；
      和已知欄位中心差不到 3pt 的視為同一欄的第二行名稱，略過。
    """
    named: dict[str, list[float]] = {}
    fee_candidates: list[float] = []
    others: list[float] = []
    for ln in header_lines:
        for t in ln.tokens():
            text = t.text.replace("：", "").strip()
            if text in labels:
                named.setdefault(labels[text], []).append(t.center)
            elif text == "手續費":
                fee_candidates.append(t.center)
            elif text.startswith("(") or "/" in text or not text:
                continue
            else:
                others.append(t.center)
    centers = {k: statistics.fmean(v) for k, v in named.items()}
    if fee_candidates and "fee" in required:
        amount_x = centers.get("amount")
        right = [x for x in fee_candidates if amount_x is None or x > amount_x]
        pick = min(right) if right else min(fee_candidates)
        centers["fee"] = pick
        others += [x for x in fee_candidates if x != pick]
    missing = [FIELD_NAMES[k] for k in required if k not in centers]
    if missing:
        raise LayoutError("表頭找不到欄位：" + "、".join(missing))
    cols = [Column(k, x) for k, x in centers.items()]
    for x in sorted(others):
        if any(abs(x - c.center) < 3.0 for c in cols):
            continue
        cols.append(Column("other", x))
    return sorted(cols, key=lambda c: c.center)


_ONE_NUM_RE = re.compile(r"^\(?-?\d{1,3}(,\d{3})*(\.\d+)?\)?$|^\(?-?\d+(\.\d+)?\)?$")
_PRICE_RE = re.compile(r"^\d{1,3}(,\d{3})*\.\d{4}$")


def is_one_number(text: str) -> bool:
    """是不是「一個」格式正確的數字（千分位逗號位置要對）。"""
    return bool(_ONE_NUM_RE.match(text))


def split_glued(text: str) -> tuple[str, str] | None:
    """黏在一起的「單價＋金額」：左邊必須是小數 4 位的價格、右邊是一個數字，且只有一種切法。"""
    cands = [
        (text[:i], text[i:])
        for i in range(1, len(text))
        if _PRICE_RE.match(text[:i]) and is_one_number(text[i:]) and text[i] != ","
    ]
    return cands[0] if len(cands) == 1 else None


def _nearest(columns: Sequence[Column], x: float) -> str:
    return min(columns, key=lambda c: abs(c.center - x)).name


def assign_numeric(lines: Sequence[Line], columns: Sequence[Column]) -> dict[str, str]:
    """把數字指派到欄位，依行、x 順序拼成字串（非數字略過）。

    1. 行內依間距切 token，只看全由數字符號組成的 token。
    2. 格式正確的單一數字：整個 token 指派給中心最近的欄位（用 token 中心）。
    3. 黏字（例如單價＋成交金額）：先用數字格式切（價格固定小數 4 位）；切不出來才逐字元指派。
    """
    cells: dict[str, list[str]] = {}

    def put(col: str, text: str) -> None:
        cells.setdefault(col, []).append(text)

    for ln in lines:
        start = 0
        for tok in ln.tokens():
            chars = ln.chars[start : start + len(tok.text)]
            start += len(tok.text)
            if not _is_numeric_token(tok.text):
                continue
            if is_one_number(tok.text):
                put(_nearest(columns, tok.center), tok.text)
                continue
            parts = split_glued(tok.text)
            if parts:
                left = chars[: len(parts[0])]
                right = chars[len(parts[0]) :]
                put(_nearest(columns, (left[0].x0 + left[-1].x1) / 2), parts[0])
                put(_nearest(columns, (right[0].x0 + right[-1].x1) / 2), parts[1])
                continue
            for ch in chars:
                put(_nearest(columns, (ch.x0 + ch.x1) / 2), ch.text)
    return {k: "".join(v) for k, v in cells.items()}


def parse_num(text: str | None) -> Decimal | None:
    """'1,234.50' → Decimal；'(1,234)' → -1234；空白或 '-' → None。

    格式錯丟 ValueError（訊息不含原文）。
    """
    if text is None:
        return None
    s = text.strip()
    if s in ("", "-", "--"):
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()").replace(",", "")
    if s.startswith("-"):
        neg, s = True, s[1:]
    if not re.fullmatch(r"\d+(\.\d+)?", s):
        raise ValueError("數字格式不對")
    try:
        v = Decimal(s)
    except InvalidOperation as e:  # pragma: no cover - regex 已擋
        raise ValueError("數字格式不對") from e
    return -v if neg else v


def _dash_none(text: str | None) -> Decimal:
    v = parse_num(text)
    return Decimal(0) if v is None else v


# ------------------------------------------------------------------ 結果
@dataclass
class TradeRow:
    page: int
    trade_date: date | None = None
    settle_date: date | None = None
    symbol: str = ""
    name: str = ""
    market_text: str = ""
    currency: str = ""
    side_text: str = ""
    cells: dict[str, str] = field(default_factory=dict)  # 欄位 → 原始字串
    quantity: Decimal | None = None
    price: Decimal | None = None
    amount: Decimal | None = None
    fee: Decimal = Decimal(0)
    tax: Decimal = Decimal(0)
    bond_interest: Decimal = Decimal(0)
    net: Decimal | None = None
    problems: list[str] = field(default_factory=list)
    dca: bool = False  # 定期定額成交

    @property
    def side(self) -> str | None:
        s = SIDE_MAP.get(self.side_text)
        if s is None and self.dca and self.side_text == "":
            return "BUY"  # 定期定額只會買進；沒有買賣別欄位時視為買（自訂口徑）
        return s

    @property
    def market(self) -> str | None:
        m = MARKET_MAP.get(self.market_text)
        if m is None and self.dca:
            # 定期定額的類別欄可能只寫「定期」：含「櫃」視為上櫃，否則上市（自訂口徑）
            return "TWO" if "櫃" in self.market_text else "TW"
        return m

    @property
    def amount_ok(self) -> bool | None:
        """股數 × 單價 與成交金額相差 ≤ 1 元。"""
        if None in (self.quantity, self.price, self.amount):
            return None
        return abs(self.quantity * self.price - self.amount) <= 1  # type: ignore[operator]

    @property
    def net_ok(self) -> bool | None:
        """買：|淨付| = 成交金額＋手續費；賣：淨收 = 成交金額 − 手續費 − 交易稅（含債息）。"""
        if self.amount is None or self.net is None or self.side is None:
            return None
        if self.side == "BUY":
            expect = self.amount + self.fee + self.tax + self.bond_interest
        else:
            expect = self.amount - self.fee - self.tax + self.bond_interest
        return abs(abs(self.net) - expect) < Decimal("0.5")

    @property
    def is_odd_lot(self) -> bool:
        return self.quantity is not None and self.quantity % 1000 != 0


@dataclass
class HoldingRow:
    page: int
    symbol: str = ""
    name: str = ""
    cells: dict[str, str] = field(default_factory=dict)
    quantity: Decimal | None = None
    ref_price: Decimal | None = None
    market_value: Decimal | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def value_ok(self) -> bool | None:
        """集保庫存 × 參考價 與市值相差 ≤ 1 元（有融資、抵繳品時不一定相等）。"""
        if None in (self.quantity, self.ref_price, self.market_value):
            return None
        return abs(self.quantity * self.ref_price - self.market_value) <= 1  # type: ignore[operator]


@dataclass
class Statement:
    trades: list[TradeRow] = field(default_factory=list)
    holdings: list[HoldingRow] = field(default_factory=list)
    trade_totals: list[dict[str, Decimal]] = field(default_factory=list)  # 每個「合計」列
    holding_total: dict[str, Decimal] = field(default_factory=dict)
    stated_market_value: Decimal | None = None  # 「股票庫存市值：(TWD)…」
    as_of: date | None = None  # 月底日期
    month_source: str = ""
    trade_columns: list[list[str]] = field(default_factory=list)  # 每頁偵測到的欄位順序
    holding_columns: list[list[str]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def month(self) -> str | None:
        return self.as_of.strftime("%Y-%m") if self.as_of else None

    @property
    def holdings_market_value(self) -> Decimal:
        return sum((h.market_value or Decimal(0) for h in self.holdings), Decimal(0))

    def totals_check(self) -> dict[str, bool | None]:
        """交易合計列 vs 逐筆加總；庫存合計 vs 逐筆加總。沒有合計列時為 None。"""
        out: dict[str, bool | None] = {}
        if self.trade_totals:
            tot: Counter = Counter()
            for t in self.trade_totals:
                for k, v in t.items():
                    tot[k] += v
            trades = [t for t in self.trades if t.amount is not None]
            sums = {
                "amount": sum((t.amount for t in trades), Decimal(0)),  # type: ignore[misc]
                "fee": sum((t.fee for t in trades), Decimal(0)),
                "tax": sum((t.tax for t in trades), Decimal(0)),
                "net": sum((t.net or Decimal(0) for t in trades), Decimal(0)),
            }
            for k, v in sums.items():
                if k in tot:
                    out[f"交易合計 {FIELD_NAMES[k]}"] = abs(tot[k] - v) < Decimal("0.5")
        if self.holding_total:
            for k, v in (
                ("qty", sum((h.quantity or Decimal(0) for h in self.holdings), Decimal(0))),
                ("market_value", self.holdings_market_value),
            ):
                if k in self.holding_total:
                    out[f"庫存合計 {HOLDING_NAMES.get(k, FIELD_NAMES[k])}"] = (
                        abs(self.holding_total[k] - v) < 1
                    )
        if self.stated_market_value is not None and self.holdings:
            out["股票庫存市值"] = abs(self.stated_market_value - self.holdings_market_value) < 1
        return out


# ------------------------------------------------------------------ 解析
def _date(text: str) -> date | None:
    m = DATE_RE.match(text)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _is_trade_start(toks: Sequence[Token]) -> bool:
    return len(toks) >= 2 and _date(toks[0].text) is not None and bool(CODE_RE.match(toks[1].text))


def _is_settle_line(toks: Sequence[Token]) -> bool:
    return len(toks) >= 1 and _date(toks[0].text) is not None and not _is_trade_start(toks)


def _is_trade_title(text: str) -> bool:
    """「上市、上櫃、興櫃交易明細」或定期定額明細（不吃複委託、期貨等其他交易明細）。"""
    t = text.replace(" ", "")
    if "合計" in t or "庫存" in t:
        return False
    if _is_dca_title(t):
        return True
    return "交易明細" in t and any(k in t for k in ("上市", "上櫃", "興櫃"))


def _is_dca_title(text: str) -> bool:
    """「定期定額（定股）…明細」區段標題（不含複委託）。"""
    t = text.replace(" ", "")
    return (
        "明細" in t
        and any(k in t for k in ("定期", "定額", "定股"))
        and "複委託" not in t
        and "海外" not in t
        and "合計" not in t
        and "庫存" not in t
    )


def _strip_dca(text: str) -> tuple[str, bool]:
    for m in DCA_MARKERS:
        if m in text:
            return text.replace(m, ""), True
    return text, False


def _is_holding_title(text: str) -> bool:
    t = text.replace(" ", "")
    return "庫存明細" in t and any(k in t for k in ("上市", "上櫃", "興櫃", "集保"))


def _is_numeric_token(text: str) -> bool:
    return bool(text) and all(c in NUM_CHARS for c in text) and any(c.isdigit() for c in text)


_TOTAL_RE = {
    "amount": re.compile(r"成交金額：\s*([\d,().\-]*)"),
    "fee": re.compile(r"手續費：\s*([\d,().\-]*)"),
    "tax": re.compile(r"代繳交易稅：\s*([\d,().\-]*)"),
    "net": re.compile(r"客戶淨收\(付\)：\s*([\d,().\-]*)"),
}
_STATED_MV_RE = re.compile(r"股票庫存市值：\s*\(?[A-Z]{3}\)?\s*([\d,]+)")
_ASOF_RE = re.compile(r"截至\s*(\d{3,4})[/.\-年]?(\d{2})[/.\-月]?(\d{2})")
_TITLE_MONTH_RE = re.compile(r"(\d{3,4})\s*年\s*(\d{1,2})\s*月")


def _parse_trade_total(text: str) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for k, rx in _TOTAL_RE.items():
        m = rx.search(text)
        if m:
            try:
                out[k] = _dash_none(m.group(1))
            except ValueError:
                pass
    return out


def _numeric_cells(row_cells: dict[str, str], wanted: Sequence[str]) -> dict[str, str]:
    return {k: v for k, v in row_cells.items() if k in wanted}


def _parse_trade_block(
    block: Sequence[Line], columns: Sequence[Column], page: int, dca: bool = False
) -> TradeRow:
    row = TradeRow(page=page, dca=dca)
    qty_x = next(c.center for c in columns if c.name == "qty")
    left_limit = qty_x - 1.0  # 股數欄中心左邊才算文字欄
    first = block[0].tokens()
    row.trade_date = _date(first[0].text)
    row.symbol = first[1].text
    settle = [ln for ln in block[1:] if _is_settle_line(ln.tokens())]
    if settle:
        stoks = settle[-1].tokens()
        row.settle_date = _date(stoks[0].text)
        row.name = "".join(t.text for t in stoks[1:] if t.x0 < left_limit and not _date(t.text))
    else:
        row.problems.append("缺交割日期／證券名稱那一行")
    for ln in block:
        if settle and ln is settle[-1]:
            continue
        toks = ln.tokens()[2:] if ln is block[0] else ln.tokens()
        for t in toks:
            if t.x1 >= left_limit or _is_numeric_token(t.text):
                continue
            text, is_dca = _strip_dca(t.text)
            if is_dca:
                row.dca = True
                if not text:
                    continue
            # 注意「櫃買」也是「買」結尾：先認市場類別，再認買賣別
            if CCY_RE.match(text):
                row.currency = text
            elif text in MARKET_MAP and not row.market_text:
                row.market_text = text
            elif text in SIDE_MAP or text in MARGIN_SIDES:
                row.side_text = text
            elif not row.market_text:
                row.market_text = text
            elif not row.side_text and text.endswith(("買", "賣")):
                row.side_text = text
    row.cells = _numeric_cells(assign_numeric(block, columns), TRADE_NUMERIC)
    try:
        row.quantity = parse_num(row.cells.get("qty"))
        row.price = parse_num(row.cells.get("price"))
        row.amount = parse_num(row.cells.get("amount"))
        row.fee = _dash_none(row.cells.get("fee"))
        row.tax = _dash_none(row.cells.get("tax"))
        row.bond_interest = _dash_none(row.cells.get("bond_interest"))
        row.net = parse_num(row.cells.get("net"))
    except ValueError:
        row.problems.append("數字欄位格式不對（欄位可能切錯）")
    for attr, key in (
        ("quantity", "qty"),
        ("price", "price"),
        ("amount", "amount"),
        ("net", "net"),
    ):
        if getattr(row, attr) is None and not row.problems:
            row.problems.append(f"缺少{FIELD_NAMES[key]}")
    if not row.currency:
        row.problems.append("缺少幣別")
    if row.side is None and row.side_text not in MARGIN_SIDES:
        row.problems.append("無法辨識買賣別")
    if row.amount_ok is False:
        row.problems.append("股數 × 單價 ≠ 成交金額（欄位可能切錯）")
    if row.net_ok is False:
        row.problems.append("客戶淨收(付) 與 成交金額±費用 不符")
    return row


def _parse_holding_block(block: Sequence[Line], columns: Sequence[Column], page: int) -> HoldingRow:
    row = HoldingRow(page=page, symbol=block[0].tokens()[0].text)
    numeric_lines = [ln for ln in block[1:] if all(_is_numeric_token(t.text) for t in ln.tokens())]
    name_lines = [ln for ln in block[1:] if ln not in numeric_lines]
    if name_lines:
        row.name = "".join(t.text for t in name_lines[0].tokens())
    else:
        row.problems.append("缺少證券名稱那一行")
    row.cells = _numeric_cells(assign_numeric(numeric_lines, columns), HOLDING_NUMERIC)
    try:
        row.quantity = parse_num(row.cells.get("qty"))
        row.ref_price = parse_num(row.cells.get("ref_price"))
        row.market_value = parse_num(row.cells.get("market_value"))
    except ValueError:
        row.problems.append("數字欄位格式不對（欄位可能切錯）")
    for attr, key in (
        ("quantity", "qty"),
        ("ref_price", "ref_price"),
        ("market_value", "market_value"),
    ):
        if getattr(row, attr) is None and not row.problems:
            row.problems.append(f"缺少{FIELD_NAMES[key]}")
    if row.value_ok is False:
        row.problems.append("集保庫存 × 參考價 ≠ 市值（欄位可能切錯，或有融資／抵繳品）")
    return row


def _parse_trade_section(lines: Sequence[Line], page: int, st: Statement, dca: bool = False) -> int:
    """從標題下一行開始解析交易明細，回傳結束時的行索引（合計列之後）。

    dca：定期定額區段（整段每一筆都標成定期定額）。
    """
    i = 0
    header: list[Line] = []
    while i < len(lines):
        toks = lines[i].tokens()
        text = lines[i].text
        if (
            _is_trade_start(toks)
            or "合計" in text
            or _is_holding_title(text)
            or _is_trade_title(text)
        ):
            break
        header.append(lines[i])
        i += 1
    try:
        cols = build_columns(header, TRADE_LABELS, TRADE_REQUIRED)
    except LayoutError as e:
        st.problems.append(f"第 {page} 頁交易明細：{e}")
        return i
    st.trade_columns.append([FIELD_NAMES[c.name] for c in cols])
    block: list[Line] = []
    seen_total = False

    def flush() -> None:
        if block:
            st.trades.append(_parse_trade_block(block, cols, page, dca))
            block.clear()

    while i < len(lines):
        ln = lines[i]
        toks = ln.tokens()
        text = ln.text
        if _is_trade_title(text.replace(" ", "")):
            break  # 下一個交易明細區段（例如定期定額）
        if "合計" in text:
            # 可能有多個幣別的合計列，連續的都吃掉
            flush()
            st.trade_totals.append(_parse_trade_total(text.replace(" ", "")))
            seen_total = True
            i += 1
            continue
        if _is_holding_title(text):
            break
        if _is_trade_start(toks):
            flush()
            block.append(ln)
        elif block:
            block.append(ln)
            if _is_settle_line(toks):
                flush()
        elif seen_total:
            break  # 合計列之後的其他內容
        i += 1
    flush()
    return i


def _parse_holding_section(lines: Sequence[Line], page: int, st: Statement) -> int:
    i = 0
    header: list[Line] = []

    def is_code_line(ln: Line) -> bool:
        toks = ln.tokens()
        return len(toks) == 1 and bool(CODE_RE.match(toks[0].text))

    while i < len(lines) and not is_code_line(lines[i]) and not lines[i].text.startswith("合計"):
        header.append(lines[i])
        i += 1
    try:
        cols = build_columns(header, HOLDING_LABELS, HOLDING_REQUIRED)
    except LayoutError as e:
        st.problems.append(f"第 {page} 頁庫存明細：{e}")
        return i
    st.holding_columns.append([HOLDING_NAMES.get(c.name, FIELD_NAMES[c.name]) for c in cols])
    block: list[Line] = []

    def flush() -> None:
        if block:
            st.holdings.append(_parse_holding_block(block, cols, page))
            block.clear()

    while i < len(lines):
        ln = lines[i]
        if ln.text.replace(" ", "").startswith("合計"):
            flush()
            cells = assign_numeric([ln], cols)
            for k in ("qty", "market_value"):
                try:
                    v = parse_num(cells.get(k))
                except ValueError:
                    v = None
                if v is not None:
                    st.holding_total[k] = v
            return i + 1
        if is_code_line(ln):
            flush()
            block.append(ln)
        elif block:
            block.append(ln)
            toks = ln.tokens()
            if not all(_is_numeric_token(t.text) for t in toks) and len(block) >= 3:
                flush()
        else:
            break
        i += 1
    flush()
    return i


def _roc(year: int) -> int:
    return year + 1911 if year < 1911 else year


def _detect_as_of(page_lines: Sequence[Sequence[Line]], st: Statement) -> None:
    for lines in page_lines:
        for ln in lines:
            text = ln.text.replace(" ", "")
            m = _ASOF_RE.search(text)
            if m:
                try:
                    st.as_of = date(_roc(int(m.group(1))), int(m.group(2)), int(m.group(3)))
                    st.month_source = "庫存「截至」日期"
                    return
                except ValueError:
                    pass
    for lines in page_lines:
        for ln in lines:
            text = ln.text.replace(" ", "")
            if "對帳單" not in text:
                continue
            m = _TITLE_MONTH_RE.search(text)
            if m and 1 <= int(m.group(2)) <= 12:
                y, mo = _roc(int(m.group(1))), int(m.group(2))
                st.as_of = date(y, mo, calendar.monthrange(y, mo)[1])
                st.month_source = "對帳單標題年月（取月底）"
                return
    dates = [t.trade_date for t in st.trades if t.trade_date]
    if dates:
        d = max(dates)
        st.as_of = date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
        st.month_source = "最後成交日的月份（取月底）"


def parse_pages(pages: Sequence[Iterable[Word]]) -> Statement:
    """解析整份對帳單（每頁一個 words 清單）。"""
    st = Statement()
    pages = [list(p) for p in pages]
    cid = sum(1 for p in pages for w in p if w.text.startswith("(cid:"))
    if cid:
        st.problems.append(f"有 {cid} 個字元無法解碼成文字（cid），這份 PDF 可能抽不出文字")
    page_lines = [
        group_lines(explode(w for w in p if not w.text.startswith("(cid:"))) for p in pages
    ]
    for pno, lines in enumerate(page_lines, start=1):
        i = 0
        while i < len(lines):
            text = lines[i].text.replace(" ", "")
            if _is_trade_title(text):
                i += 1 + _parse_trade_section(lines[i + 1 :], pno, st, dca=_is_dca_title(text))
                continue
            if _is_holding_title(text):
                i += 1 + _parse_holding_section(lines[i + 1 :], pno, st)
                continue
            m = _STATED_MV_RE.search(text)
            if m:
                st.stated_market_value = parse_num(m.group(1))
            i += 1
    _detect_as_of(page_lines, st)
    if not st.trade_columns and not st.holding_columns:
        st.problems.append("找不到「上市、上櫃、興櫃交易明細」或「庫存明細」表格")
    return st


# ------------------------------------------------------------------ 轉成匯入用的成交
@dataclass(frozen=True)
class Execution:
    """一筆台股成交，欄位與 ``tj.importers.ibkr.Execution`` 相容（db.import_broker_records 用）。"""

    external_id: str
    executed_at: str  # UTC ISO 8601
    local_time: str  # 'YYYY-MM-DD 13:30:00'（台北）
    symbol: str
    currency: str
    side: str
    quantity: float
    price: float
    comm_fee: float  # 對帳單手續費
    tax: float  # 對帳單代繳交易稅
    proceeds: float | None  # 成交金額
    basis: float | None
    realized_pnl: float | None
    code: str  # 'O' = 可開倉（買）；'C' = 只能平倉（賣：現股帳戶不會反向放空）
    line_no: int
    market: str  # 'TW' / 'TWO'
    name: str = ""
    asset_type: str = "STOCK"
    dca: bool = False  # 定期定額成交


def _norm(d: Decimal) -> str:
    return format(d.normalize(), "f")


def trade_hash(
    trade_date: date,
    symbol: str,
    side: str,
    qty: Decimal,
    price: Decimal,
    seq: int,
    kind: str = "trade",
) -> str:
    """external_id：成交日期＋代號＋買賣＋股數＋單價＋同日序號的雜湊（不含帳號）。

    kind：一般成交 'trade'；定期定額 'dca'（同日同價同股數的一般零股成交不會撞雜湊）。
    """
    raw = (
        f"{SOURCE}|{kind}|{trade_date.isoformat()}|{symbol}|{side}|"
        f"{_norm(qty)}|{_norm(price)}|{seq}"
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def asset_type_of(symbol: str) -> str:
    """代號 00 開頭視為 ETF（自訂口徑；影響賣出證交稅率的核對）。"""
    return "ETF" if symbol.startswith("00") else "STOCK"


def unsupported_reason(t: TradeRow) -> str | None:
    if t.problems:
        return "解析有問題：" + "；".join(t.problems)
    if t.market is None:
        return f"交易類別「{t.market_text or '（空白）'}」尚未支援"
    if t.side is None:
        return f"買賣別「{t.side_text}」尚未支援（融資融券不匯入）"
    if t.currency != "TWD":
        return f"幣別 {t.currency} 尚未支援"
    return None


def to_executions(st: Statement) -> tuple[list[Execution], list[tuple[TradeRow, str]]]:
    """可匯入的成交（同一天：買在前、賣在後）＋不能匯入的（列，原因）。

    同日序號 = 同一份對帳單內「成交日期、代號、買賣、股數、單價」全相同的第幾筆。
    """
    tz = ZoneInfo(EXCHANGE_TZ)
    seq: Counter = Counter()
    ok: list[tuple[int, Execution]] = []
    bad: list[tuple[TradeRow, str]] = []
    for idx, t in enumerate(st.trades):
        reason = unsupported_reason(t)
        if reason:
            bad.append((t, reason))
            continue
        assert t.trade_date and t.quantity is not None and t.price is not None and t.side
        key = (t.trade_date, t.symbol, t.side, _norm(t.quantity), _norm(t.price), t.dca)
        seq[key] += 1
        local = f"{t.trade_date.isoformat()} {TRADE_TIME}"
        utc = (
            datetime.fromisoformat(local)
            .replace(tzinfo=tz)
            .astimezone(UTC)
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        ok.append(
            (
                idx,
                Execution(
                    external_id=trade_hash(
                        t.trade_date,
                        t.symbol,
                        t.side,
                        t.quantity,
                        t.price,
                        seq[key],
                        kind="dca" if t.dca else "trade",
                    ),
                    executed_at=utc,
                    local_time=local,
                    symbol=t.symbol,
                    currency=t.currency,
                    side=t.side,
                    quantity=float(t.quantity),
                    price=float(t.price),
                    comm_fee=float(t.fee),
                    tax=float(t.tax),
                    proceeds=float(t.amount) if t.amount is not None else None,
                    basis=None,
                    realized_pnl=None,
                    code="O" if t.side == "BUY" else "C",
                    line_no=idx + 1,
                    market=t.market or "TW",
                    name=t.name,
                    asset_type=asset_type_of(t.symbol),
                    dca=t.dca,
                ),
            )
        )
    ok.sort(key=lambda p: (p[1].local_time[:10], p[1].side != "BUY", p[0]))
    return [e for _, e in ok], bad


# ------------------------------------------------------------------ 遮罩輸出（--check-masked）
_CJK_RE = re.compile(r"[㐀-鿿豈-﫿]")


def mask_digits(text: str) -> str:
    return re.sub(r"\d", "9", text or "")


def mask_name(text: str) -> str:
    """證券名稱：中文字換成「○」、數字換成 9，保留其他字元（看得出有沒有混進別欄的東西）。"""
    return mask_digits(_CJK_RE.sub("○", text or ""))


def _mark(ok: bool | None) -> str:
    return {True: "✓", False: "✗", None: "—"}[ok]


def format_masked(st: Statement, label: str = "") -> str:
    """把解析結果以遮罩形式印出：數字一律 9，保留欄位名稱與結構；每筆一行。"""
    out = [f"== 遮罩檢查 {label}".rstrip()]
    out.append(f"月份：{mask_digits(st.month or '（未偵測到）')}（來源：{st.month_source or '—'}）")
    for i, cols in enumerate(st.trade_columns, start=1):
        out.append(f"交易明細欄位 #{i}（左→右）：" + "、".join(cols))
    for i, cols in enumerate(st.holding_columns, start=1):
        out.append(f"庫存明細欄位 #{i}（左→右）：" + "、".join(cols))
    out.append(f"-- 交易 {len(st.trades)} 筆")
    for n, t in enumerate(st.trades, start=1):
        parts = [
            f"#{n} 頁{t.page}",
            f"成交日期={mask_digits(t.trade_date.isoformat()) if t.trade_date else '?'}",
            f"交割日期={mask_digits(t.settle_date.isoformat()) if t.settle_date else '?'}",
            f"代號={mask_digits(t.symbol)}",
            f"名稱={mask_name(t.name)}",
            f"類別={t.market_text or '?'}",
            f"幣別={t.currency or '?'}",
            f"買賣={t.side_text or '?'}",
        ]
        for k in TRADE_NUMERIC:
            v = t.cells.get(k)
            parts.append(f"{FIELD_NAMES[k]}={mask_digits(v) if v else '—'}")
        parts.append(f"零股={'是' if t.is_odd_lot else '否'}")
        parts.append(f"定期定額={'是' if t.dca else '否'}")
        parts.append(f"金額檢查={_mark(t.amount_ok)} 淨額檢查={_mark(t.net_ok)}")
        if t.problems:
            parts.append("問題：" + "；".join(t.problems))
        out.append(" | ".join(parts))
    out.append(f"-- 庫存 {len(st.holdings)} 檔")
    for n, h in enumerate(st.holdings, start=1):
        parts = [f"#{n} 頁{h.page}", f"代號={mask_digits(h.symbol)}", f"名稱={mask_name(h.name)}"]
        for k in HOLDING_NUMERIC:
            v = h.cells.get(k)
            parts.append(f"{HOLDING_NAMES.get(k, FIELD_NAMES[k])}={mask_digits(v) if v else '—'}")
        parts.append(f"市值檢查={_mark(h.value_ok)}")
        if h.problems:
            parts.append("問題：" + "；".join(h.problems))
        out.append(" | ".join(parts))
    checks = st.totals_check()
    out.append("-- 合計核對")
    if not checks:
        out.append("（沒有合計列可核對）")
    for k, v in checks.items():
        out.append(f"{k}：{_mark(v)}")
    for p in st.problems:
        out.append(f"⚠ {p}")
    return "\n".join(out)
