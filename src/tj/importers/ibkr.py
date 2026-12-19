"""IBKR Activity Statement CSV 解析（只解析，不寫資料庫、不連網）。

格式：每列第 1 欄是段落名稱、第 2 欄是 Header／Data／Total／SubTotal／Notes，之後是欄位。
同一段落可以有多個 Header 列（例如不同資產類別），每遇到 Header 就換一組欄位名稱。

取用的段落：
- Trades：只取 Asset Category = Stocks 的逐筆成交。DataDiscriminator 若同一檔案有 ``Trade``
  （逐筆執行明細）就只取 ``Trade``，否則取 ``Order``；``ClosedLot`` 等其他列略過。
- Dividends、Withholding Tax：股利與預扣稅（只記錄）。
- Corporate Actions：分割等公司行動（只記錄，不改股數）。
Open Positions（股票）＋ Statement 的 Period 結束日 → 期末持股快照（持股核對用）。
其他已知段落（NAV、Cash Report…）略過；不認得的段落列在 ``unknown_sections``。

隱私：**不保存、不輸出 Account 欄位**（解析時立刻丟掉）；雜湊也不含帳號。
問題訊息只寫段落、行號與原因，像帳號的字串一律遮罩。
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from tj.core import options

SOURCE = "ibkr"
DEFAULT_TZ = "America/New_York"  # 對帳單時間的時區（自訂口徑，可用 --tz 改）

IMPORTED_SECTIONS = {
    "Trades",
    "Dividends",
    "Withholding Tax",
    "Corporate Actions",
    "Statement",
    "Open Positions",
    "Financial Instrument Information",
}
OPTION_CATEGORY = "Equity and Index Options"  # 只收股票／ETF 選擇權（期貨選擇權等仍略過）
KNOWN_IGNORED_SECTIONS = {
    "Disclaimer",
    "Account Information",
    "Net Asset Value",
    "Change in Combined NAV",
    "Mark-to-Market Performance Summary",
    "Realized & Unrealized Performance Summary",
    "Cash Report",
    "Net Stock Position Summary",
    "Deposits & Withdrawals",
    "Fees",
    "Interest",
    "Interest Accruals",
    "Commission Adjustments",
    "Change in Dividend Accruals",
    "Codes",
    "Notes/Legal Notes",
    "Stock Yield Enhancement Program Securities Lent",
    "Stock Yield Enhancement Program Securities Collateral Held at IBKRSS",
    "Stock Yield Enhancement Program Securities Lent Activity",
    "Stock Yield Enhancement Program Securities Lent Fee Earned Details",
}

_ACCOUNTISH_RE = re.compile(r"[A-Za-z]{0,2}\d{5,}")
_SYMBOL_RE = re.compile(r"^\s*([A-Za-z0-9.\-/ ]+?)\s*\(")
_SPLIT_RE = re.compile(r"Split\s+(\d+(?:\.\d+)?)\s+for\s+(\d+(?:\.\d+)?)", re.IGNORECASE)
# 換代號：'OLDQ(…) CUSIP/ISIN Change to (…) (NEWQ, NEWCO INC, …)'
#   開頭代號 = 舊代號；最後一組括號的第一個欄位 = 新代號（舊股那一列是 'OLDQ.OLD'）
_SYMBOL_CHANGE_RE = re.compile(r"CUSIP/ISIN Change|Symbol Change|Name Change", re.IGNORECASE)
_LAST_PAREN_RE = re.compile(r"\(([^()]*)\)\s*$")


def symbol_change(description: str) -> tuple[str, str] | None:
    """公司行動描述若是換代號，回傳（舊代號, 新代號）。

    不是換代號、新舊相同、或是 .OLD 那一列都回傳 None。
    """
    if not _SYMBOL_CHANGE_RE.search(description or ""):
        return None
    old = _symbol_from_description(description)
    m = _LAST_PAREN_RE.search(description.strip())
    if not old or not m:
        return None
    new = m.group(1).split(",")[0].strip().upper()
    if not new or new.endswith(".OLD") or new == old or not re.fullmatch(r"[A-Z0-9.\-/ ]+", new):
        return None
    return old, new


_IN_LIEU_RE = re.compile(r"in\s+lieu", re.IGNORECASE)


def description_name(description: str) -> str | None:
    """公司行動描述最後一組括號的第二欄＝股票名稱，例 '(TQX, TESTFUND …, US…)' → 'TESTFUND …'。"""
    m = _LAST_PAREN_RE.search((description or "").strip())
    if not m:
        return None
    parts = [p.strip() for p in m.group(1).split(",")]
    return parts[1] if len(parts) >= 3 and parts[1] else None


def last_paren_symbol(description: str) -> str | None:
    """公司行動描述最後一組括號的第一欄（代號），例 '(TQX.OLD, …)' → 'TQX.OLD'。"""
    m = _LAST_PAREN_RE.search((description or "").strip())
    first = m.group(1).split(",")[0].strip().upper() if m else ""
    return first or None


def split_info(description: str) -> tuple[str, float, float, bool] | None:
    """分割描述 → （代號, 新, 舊, 是否為 .OLD 那一列）。不是分割回傳 None。

    'TQX(US…) Split 1 for 10 (TQX, …)' → ('TQX', 1, 10, False)；
    反向分割常見兩列：舊股 '(TQX.OLD, …)' 一列（負股數）＋新股一列（正股數），代號都歸到 TQX。
    """
    m = _SPLIT_RE.search(description or "")
    sym = _symbol_from_description(description or "")
    if not m or not sym:
        return None
    new, old = float(m.group(1)), float(m.group(2))
    if new <= 0 or old <= 0 or new == old:
        return None
    last = _LAST_PAREN_RE.search(description.strip())
    first = last.group(1).split(",")[0].strip().upper() if last else ""
    is_old = first.endswith(".OLD") or sym.endswith(".OLD")
    return sym.removesuffix(".OLD"), new, old, is_old


# 除息日：'Ex Date: 2024-05-10'、'Ex-Date 20240510'、'ExDate=2024/05/10'、'除息日 2024-05-10'
_EX_DATE_RE = re.compile(
    r"(?:ex[\s\-_]?(?:dividend[\s\-_]?)?date|除息日)\s*[:=：]?\s*(\d{4})[-/]?(\d{2})[-/]?(\d{2})",
    re.IGNORECASE,
)
EX_DATE_COLUMNS = ("Ex Date", "Ex-Date", "ExDate", "Ex Dividend Date")


def normalize_date(text: str | None) -> str | None:
    """'2024-05-10'、'2024/05/10'、'20240510' → '2024-05-10'；認不得回傳 None。"""
    m = re.fullmatch(r"\s*(\d{4})[-/]?(\d{2})[-/]?(\d{2})\s*", text or "")
    if not m:
        return None
    try:
        return datetime(int(m[1]), int(m[2]), int(m[3])).strftime("%Y-%m-%d")
    except ValueError:
        return None


def ex_date_from_description(description: str) -> str | None:
    """股利描述裡的除息日（沒有寫就 None）。"""
    m = _EX_DATE_RE.search(description or "")
    return normalize_date(f"{m[1]}-{m[2]}-{m[3]}") if m else None


def symbol_from_description(description: str) -> str | None:
    """描述開頭的代號，例 'TQX(US…) …' → 'TQX'。"""
    return _symbol_from_description(description)


def is_cash_in_lieu(description: str) -> bool:
    """公司行動是否為零股折現（cash in lieu of fractional shares）。"""
    return bool(_IN_LIEU_RE.search(description or ""))


def mask(text: str) -> str:
    """把像帳號的字串（可帶 1～2 個英文字母前綴、5 碼以上數字）換成「[已遮罩]」。"""
    return _ACCOUNTISH_RE.sub("[已遮罩]", text)


@dataclass(frozen=True)
class Execution:
    """一筆股票成交（原始，未拆分）。quantity 一律為正，方向看 side。"""

    external_id: str
    executed_at: str  # UTC ISO 8601（結尾 Z）
    local_time: str  # 對帳單原始時間 'YYYY-MM-DD HH:MM:SS'（對帳單時區）
    symbol: str
    currency: str
    side: str  # 'BUY' / 'SELL'
    quantity: float
    price: float
    comm_fee: float  # 正值 = 費用（對帳單 Comm/Fee 取負號）
    proceeds: float | None
    basis: float | None
    realized_pnl: float | None
    code: str
    line_no: int  # 檔案內行號（同秒依檔案順序）
    asset_type: str = "STOCK"  # 'STOCK' / 'OPTION'
    multiplier: float = 1.0  # 選擇權每口股數（通常 100）
    underlying: str | None = None
    expiry: str | None = None  # 'YYYY-MM-DD'
    strike: float | None = None
    put_call: str | None = None  # 'C' / 'P'


@dataclass(frozen=True)
class CashEvent:
    """股利（DIVIDEND）、預扣稅（WITHHOLDING）、公司行動（CORP_ACTION）。"""

    external_id: str
    kind: str
    symbol: str | None
    event_date: str  # 'YYYY-MM-DD'
    currency: str
    amount: float
    quantity: float | None
    description: str
    line_no: int
    event_time: str | None = None  # 公司行動的當地時間 'YYYY-MM-DD HH:MM:SS'（有時間才有）
    ex_date: str | None = None  # 股利／預扣稅的除息日（對帳單欄位或描述有寫才有）

    @property
    def split_ratio(self) -> tuple[float, float] | None:
        """分割「新 for 舊」，例 4 for 1 → (4, 1)。不是分割回傳 None。"""
        if self.kind != "CORP_ACTION":
            return None
        m = _SPLIT_RE.search(self.description)
        return (float(m.group(1)), float(m.group(2))) if m else None

    @property
    def symbol_change(self) -> tuple[str, str] | None:
        """換代號（舊, 新），例 OLDQ → NEWQ。不是換代號回傳 None。"""
        return symbol_change(self.description) if self.kind == "CORP_ACTION" else None


@dataclass(frozen=True)
class Position:
    """Open Positions 的一檔股票（期末持股）。只收 Asset Category = Stocks 的 Summary 列。"""

    symbol: str
    currency: str
    quantity: float
    close_price: float | None
    value: float | None


@dataclass(frozen=True)
class OptionPosition:
    """Open Positions 的一檔選擇權（期末口數與 IBKR 標價，寫進 daily_prices 用）。"""

    symbol: str
    currency: str
    quantity: float
    close_price: float | None
    multiplier: float


@dataclass(frozen=True)
class Problem:
    section: str
    line_no: int
    reason: str


@dataclass
class ParseResult:
    executions: list[Execution] = field(default_factory=list)
    cash_events: list[CashEvent] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)
    unknown_sections: Counter = field(default_factory=Counter)  # 段落名稱 → 列數
    skipped: Counter = field(default_factory=Counter)  # 略過原因 → 列數
    period_start: date | None = None  # Statement Period 的開始日（和 Flex 比對用）
    period_end: date | None = None  # Statement Period 的結束日（期末持股的日期）
    positions: list[Position] = field(default_factory=list)  # 期末股票持股
    option_positions: list[OptionPosition] = field(default_factory=list)  # 期末選擇權
    option_warnings: list[str] = field(default_factory=list)  # 被指派／履約（未匯入）


# ------------------------------------------------------------------ 小工具
def _num(text: str | None) -> Decimal | None:
    """'1,234.5' → Decimal；空白、'--' 回傳 None；格式錯丟 ValueError。"""
    s = (text or "").strip().replace(",", "")
    if s in ("", "--", "-"):
        return None
    try:
        d = Decimal(s)
    except InvalidOperation as e:
        raise ValueError(f"不是數字：{mask(s)!r}") from e
    if not d.is_finite():
        raise ValueError(f"不是有限數字：{mask(s)!r}")
    return d


def _canon(d: Decimal) -> str:
    """數字的標準字串（100、100.0、1E+2 都變成 '100'），讓雜湊不受格式影響。"""
    s = format(d.normalize(), "f")
    return "0" if s == "-0" else s


def _hash(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]


def _parse_dt(text: str) -> datetime:
    s = (text or "").strip()
    for fmt in ("%Y-%m-%d, %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d,%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f"看不懂的時間格式：{mask(s)!r}")


def _to_utc(local: datetime, tz: str) -> str:
    return local.replace(tzinfo=ZoneInfo(tz)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _symbol_from_description(desc: str) -> str | None:
    m = _SYMBOL_RE.match(desc or "")
    return m.group(1).strip().upper() if m else None


def _is_total(value: str | None) -> bool:
    return (value or "").strip().lower().startswith("total")


# ------------------------------------------------------------------ 主流程
def parse_text(text: str, *, tz: str = DEFAULT_TZ) -> ParseResult:
    """解析整份 Activity Statement CSV 文字（可含 BOM）。"""
    text = text.lstrip("﻿")
    result = ParseResult()
    headers: dict[str, list[str]] = {}
    trade_rows: list[tuple[int, dict[str, str]]] = []  # 先收集，最後決定取 Order 或 Trade
    cash_rows: list[tuple[str, int, dict[str, str]]] = []
    position_rows: list[tuple[int, dict[str, str]]] = []
    fii_rows: list[dict[str, str]] = []

    for line_no, row in enumerate(csv.reader(io.StringIO(text)), start=1):
        if len(row) < 2 or not row[0].strip():
            continue
        section, kind = row[0].strip().lstrip("﻿"), row[1].strip()
        if section not in IMPORTED_SECTIONS:
            if section not in KNOWN_IGNORED_SECTIONS:
                result.unknown_sections[mask(section)] += 1
            continue
        if kind == "Header":
            headers[section] = [c.strip() for c in row[2:]]
            continue
        if kind in ("Total", "SubTotal", "Notes"):
            result.skipped[f"{section}：{kind} 列"] += 1
            continue
        if kind != "Data":
            result.problems.append(Problem(section, line_no, f"未知的列類型 {mask(kind)!r}"))
            continue
        cols = headers.get(section)
        if cols is None:
            result.problems.append(Problem(section, line_no, "Data 列出現在 Header 之前"))
            continue
        data = dict(zip(cols, (c.strip() for c in row[2:]), strict=False))
        data.pop("Account", None)  # 帳號一律丟掉，不往下傳
        if section == "Trades":
            trade_rows.append((line_no, data))
        elif section == "Statement":
            if data.get("Field Name") == "Period":
                result.period_start = period_start(data.get("Field Value", ""))
                result.period_end = period_end(data.get("Field Value", ""))
        elif section == "Open Positions":
            position_rows.append((line_no, data))
        elif section == "Financial Instrument Information":
            fii_rows.append(data)
        else:
            cash_rows.append((section, line_no, data))

    # 選擇權乘數：Financial Instrument Information（key = Trades 寫法的 Description）
    mults: dict[str, float] = {}
    for d in fii_rows:
        desc = (d.get("Description") or "").strip().upper()
        try:
            m = _num(d.get("Multiplier"))
        except ValueError:
            m = None
        if d.get("Asset Category") == OPTION_CATEGORY and desc and m and m > 0:
            mults[desc] = float(m)
    _parse_positions(position_rows, result, mults)
    _parse_trades(trade_rows, result, tz, mults)
    _parse_cash(cash_rows, result)
    return result


def period_end(text: str) -> date | None:
    """Statement Period → 結束日。例 'January 1, 2024 - December 31, 2024' → 2024-12-31。"""
    last = (text or "").split(" - ")[-1].strip()
    try:
        return datetime.strptime(last, "%B %d, %Y").date()
    except ValueError:
        return None


def period_start(text: str) -> date | None:
    """Statement Period → 開始日；單日對帳單（沒有 ' - '）開始＝結束。"""
    return period_end((text or "").split(" - ")[0])


def _parse_positions(
    rows: list[tuple[int, dict[str, str]]], result: ParseResult, mults: dict[str, float]
) -> None:
    """Open Positions：股票 Summary 列 → positions（持股核對）；選擇權 → option_positions
    （只拿期末標價寫 daily_prices，不進持股核對）；其他商品略過。

    選擇權有 Mult 欄而 Financial Instrument Information 沒寫乘數時，補進 mults 給成交用。
    """
    for line_no, d in rows:
        cat = d.get("Asset Category", "")
        if d.get("DataDiscriminator") != "Summary" or _is_total(cat):
            result.skipped["Open Positions：非 Summary 列"] += 1
            continue
        if cat == OPTION_CATEGORY:
            symbol = (d.get("Symbol") or "").strip().upper()
            try:
                qty, close, mult = (_num(d.get(k)) for k in ("Quantity", "Close Price", "Mult"))
            except ValueError as e:
                result.problems.append(Problem("Open Positions", line_no, str(e)))
                continue
            if qty is None or not symbol:
                result.problems.append(Problem("Open Positions", line_no, "缺代號或口數"))
                continue
            if symbol not in mults and mult and mult > 0:
                mults[symbol] = float(mult)
            result.option_positions.append(
                OptionPosition(
                    symbol=symbol,
                    currency=(d.get("Currency") or "USD").strip(),
                    quantity=float(qty),
                    close_price=float(close) if close is not None else None,
                    multiplier=mults.get(symbol, options.DEFAULT_MULTIPLIER),
                )
            )
            continue
        if cat != "Stocks":
            result.skipped[f"Open Positions：非股票（{mask(cat) or '空白'}）"] += 1
            continue
        qty = _num(d.get("Quantity"))
        symbol = (d.get("Symbol") or "").strip()
        if qty is None or not symbol:
            result.problems.append(Problem("Open Positions", line_no, "缺代號或股數"))
            continue
        close, value = _num(d.get("Close Price")), _num(d.get("Value"))
        result.positions.append(
            Position(
                symbol=symbol,
                currency=(d.get("Currency") or "USD").strip(),
                quantity=float(qty),
                close_price=float(close) if close is not None else None,
                value=float(value) if value is not None else None,
            )
        )


def _derived_multiplier(d: dict[str, str]) -> float | None:
    """|Proceeds| ÷ (口數 × 價格)，算不出來（價格 0 等）回傳 None。"""
    try:
        qty, price, proceeds = (_num(d.get(k)) for k in ("Quantity", "T. Price", "Proceeds"))
    except ValueError:
        return None
    if not qty or not price or not proceeds:
        return None
    m = round(float(abs(proceeds) / (abs(qty) * price)), 2)
    return m if m > 0 else None


def _parse_trades(
    rows: list[tuple[int, dict[str, str]]],
    result: ParseResult,
    tz: str,
    mults: dict[str, float],
) -> None:
    by_cat: dict[str, list[tuple[int, dict[str, str]]]] = {"Stocks": [], OPTION_CATEGORY: []}
    for line_no, d in rows:
        cat = d.get("Asset Category", "")
        if _is_total(cat) or _is_total(d.get("DataDiscriminator")):
            result.skipped["Trades：Total 列"] += 1
        elif cat not in by_cat:
            result.skipped[f"Trades：非股票（{mask(cat) or '空白'}）"] += 1
        else:
            by_cat[cat].append((line_no, d))

    # 沒有 FII／Open Positions 乘數時：用同代號第一筆算得出來的成交推回乘數
    derived: dict[str, float] = {}
    for _, d in by_cat[OPTION_CATEGORY]:
        sym = (d.get("Symbol") or "").strip().upper()
        if sym not in derived and (m := _derived_multiplier(d)):
            derived[sym] = m

    seq: Counter = Counter()
    picked: list[tuple[int, str, dict[str, str]]] = []
    for cat, cat_rows in by_cat.items():  # Order／Trade 層級依類別各自判斷
        has_trade_level = any(d.get("DataDiscriminator") == "Trade" for _, d in cat_rows)
        wanted = "Trade" if has_trade_level else "Order"
        for line_no, d in cat_rows:
            disc = d.get("DataDiscriminator", "")
            if disc != wanted:
                result.skipped[f"Trades：{mask(disc) or '空白'} 列"] += 1
                continue
            picked.append((line_no, cat, d))

    for line_no, cat, d in sorted(picked, key=lambda x: x[0]):
        try:
            ex = _execution(d, line_no, tz, seq)
            if cat == OPTION_CATEGORY:
                if options.is_assignment_or_exercise(ex.code):
                    result.option_warnings.append(
                        f"{ex.symbol} {ex.local_time[:10]}：被指派／履約（Code {mask(ex.code)}），"
                        "這筆選擇權未匯入，請手動處理（股票那筆照常匯入）"
                    )
                    continue
                ex = _as_option(ex, mults.get(ex.symbol) or derived.get(ex.symbol))
        except ValueError as e:
            result.problems.append(Problem("Trades", line_no, str(e)))
            continue
        result.executions.append(ex)


def _as_option(ex: Execution, multiplier: float | None) -> Execution:
    o = options.parse(ex.symbol)
    if o is None:
        raise ValueError(f"看不懂的選擇權代號：{mask(ex.symbol)!r}")
    return replace(
        ex,
        asset_type="OPTION",
        multiplier=multiplier or options.DEFAULT_MULTIPLIER,
        underlying=o.underlying,
        expiry=o.expiry.isoformat(),
        strike=o.strike,
        put_call=o.put_call,
    )


def _execution(d: dict[str, str], line_no: int, tz: str, seq: Counter) -> Execution:
    symbol = (d.get("Symbol") or "").strip().upper()
    if not symbol:
        raise ValueError("缺代號（Symbol）")
    currency = (d.get("Currency") or "").strip().upper()
    if not currency:
        raise ValueError("缺幣別（Currency）")
    local = _parse_dt(d.get("Date/Time", ""))
    qty = _num(d.get("Quantity"))
    price = _num(d.get("T. Price"))
    if qty is None or qty == 0:
        raise ValueError("數量（Quantity）為空或 0")
    if price is None or price < 0:
        raise ValueError("成交價（T. Price）為空或負數")
    comm = _num(d.get("Comm/Fee")) or Decimal(0)
    proceeds, basis, rpl = (_num(d.get(k)) for k in ("Proceeds", "Basis", "Realized P/L"))
    local_s = local.strftime("%Y-%m-%d %H:%M:%S")
    key = (local_s, symbol, _canon(qty), _canon(price))
    n = seq[key]  # 同秒序號：同一檔案內時間、代號、數量、價格都相同的第幾筆（從 0 起）
    seq[key] += 1
    return Execution(
        external_id=_hash("trade", *key, str(n)),
        executed_at=_to_utc(local, tz),
        local_time=local_s,
        symbol=symbol,
        currency=currency,
        side="BUY" if qty > 0 else "SELL",
        quantity=float(abs(qty)),
        price=float(price),
        comm_fee=float(-comm),
        proceeds=float(proceeds) if proceeds is not None else None,
        basis=float(basis) if basis is not None else None,
        realized_pnl=float(rpl) if rpl is not None else None,
        code=d.get("Code", ""),
        line_no=line_no,
    )


_CASH_KIND = {
    "Dividends": "DIVIDEND",
    "Withholding Tax": "WITHHOLDING",
    "Corporate Actions": "CORP_ACTION",
}


def _parse_cash(rows: list[tuple[str, int, dict[str, str]]], result: ParseResult) -> None:
    seq: Counter = Counter()
    for section, line_no, d in rows:
        first = d.get("Asset Category") if section == "Corporate Actions" else d.get("Currency")
        if _is_total(first):
            result.skipped[f"{section}：Total 列"] += 1
            continue
        try:
            ev = _cash_event(section, d, line_no, seq)
        except ValueError as e:
            result.problems.append(Problem(section, line_no, str(e)))
            continue
        result.cash_events.append(ev)


def _cash_event(section: str, d: dict[str, str], line_no: int, seq: Counter) -> CashEvent:
    kind = _CASH_KIND[section]
    currency = (d.get("Currency") or "").strip().upper()
    if not currency:
        raise ValueError("缺幣別（Currency）")
    ex_date = None
    if kind != "CORP_ACTION":
        # 先看除息日欄位，再解析描述（遮罩前解析：遮罩會吃掉 8 碼日期）
        col = next((d[c] for c in EX_DATE_COLUMNS if (d.get(c) or "").strip()), None)
        ex_date = normalize_date(col) or ex_date_from_description(d.get("Description", ""))
    desc = mask(d.get("Description", ""))
    if kind == "CORP_ACTION":
        when = d.get("Date/Time") or d.get("Report Date") or ""
        amount = _num(d.get("Proceeds")) or Decimal(0)
        qty = _num(d.get("Quantity"))
    else:
        when = d.get("Date", "")
        amount = _num(d.get("Amount"))
        if amount is None:
            raise ValueError("缺金額（Amount）")
        qty = None
    when_dt = _parse_dt(when)
    event_date = when_dt.strftime("%Y-%m-%d")
    # 只有 Date/Time 帶時間才記時間（只有日期時不猜時間）
    event_time = (
        when_dt.strftime("%Y-%m-%d %H:%M:%S")
        if kind == "CORP_ACTION" and ":" in (d.get("Date/Time") or "")
        else None
    )
    symbol = _symbol_from_description(desc)
    key = (kind, event_date, symbol or "", currency, _canon(amount), desc)
    n = seq[key]
    seq[key] += 1
    return CashEvent(
        external_id=_hash("cash", *key, str(n)),
        kind=kind,
        symbol=symbol,
        event_date=event_date,
        currency=currency,
        amount=float(amount),
        quantity=float(qty) if qty is not None else None,
        description=desc,
        line_no=line_no,
        event_time=event_time,
        ex_date=ex_date,
    )
