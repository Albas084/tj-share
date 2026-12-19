"""合成的元大月對帳單（測試用；數字、帳號全部是假的）。

同一份版面可以輸出成：
- words 清單（手寫寬度：中文 8、英數 4、標點 2～3）→ 測純函式；
- 真的 PDF（reportlab、STSong-Light 8pt、可加密碼）→ 測 pdfplumber 讀取與整個流程。

版面照 reports/yuanta-pdf-structure.md：交易一筆三行（成交日期＋代號／類別 幣別 買賣 數字／
交割日期＋名稱），單價和成交金額有時黏在一起（中間沒空白），合計列，庫存三行一檔。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from tj.importers.yuanta import Word

FONT = "STSong-Light"
PDF_MARKER = "DECRYPTED-OK"
SIZE = 8
PAGE_W, PAGE_H = 842, 595  # A4 橫式


@dataclass(frozen=True)
class Place:
    text: str
    x: float  # align='left' → 左邊界；'right' → 右邊界
    top: float
    align: str = "left"


def char_width(ch: str) -> float:
    if ord(ch) > 0x2E80:
        return 8.0
    if ch.isalnum():
        return 4.0
    if ch in "()-":
        return 3.0
    return 2.0


# 欄位右邊界（數字靠右）
R_QTY, R_PRICE, R_AMOUNT, R_FEE, R_TAX, R_BOND, R_NET = 250, 300, 326, 360, 395, 420, 450
# 表頭名稱的右邊界（名稱比數字寬，不能和數字欄完全對齊，否則名稱會互相重疊）
L_PRICE, L_AMOUNT, L_FEE = 296, 340, 372
H_QTY, H_REF, H_MV = 150, 290, 316


@dataclass(frozen=True)
class T:
    """一筆合成成交（字串照對帳單格式）。"""

    date: str
    code: str
    name: str
    market: str
    side: str
    qty: str
    price: str
    amount: str
    fee: str
    tax: str
    net: str
    settle: str = ""


@dataclass(frozen=True)
class H:
    code: str
    name: str
    qty: str
    ref: str
    mv: str


TRADES = [
    T(
        "2026/10/05",
        "2603",
        "萬海",
        "集中",
        "買",
        "1,000",
        "85.5000",
        "85,500",
        "73",
        "",
        "(85,573)",
        "2026/10/07",
    ),
    T(
        "2026/10/05",
        "00999A",
        "測試主動台股基金",
        "集中",
        "買",
        "500",
        "12.3400",
        "6,170",
        "20",
        "",
        "(6,190)",
        "2026/10/07",
    ),
    T(
        "2026/10/12",
        "2603",
        "萬海",
        "集中",
        "賣",
        "1,000",
        "90.1000",
        "90,100",
        "77",
        "270",
        "89,753",
        "2026/10/14",
    ),
    T(
        "2026/10/15",
        "2101",
        "甲測",
        "集中",
        "買",
        "1,000",
        "250.0000",
        "250,000",
        "213",
        "",
        "(250,213)",
        "2026/10/17",
    ),
    T(
        "2026/10/15",
        "2101",
        "甲測",
        "集中",
        "買",
        "1,000",
        "250.0000",
        "250,000",
        "213",
        "",
        "(250,213)",
        "2026/10/17",
    ),
    T(
        "2026/10/20",
        "6401",
        "測試乙",
        "櫃買",
        "買",
        "100",
        "400.0000",
        "40,000",
        "34",
        "",
        "(40,034)",
        "2026/10/22",
    ),
]
TOTAL_LINE = (
    "上市/櫃(TWD)合計 成交金額：721,770 手續費：630 代繳交易稅：270 債息： 利息累計稅款："
    " 客戶淨收(付)：(542,470)"
)
HOLDINGS = [
    H("00999A", "測試主動台股基金", "500", "12.5000", "6,250"),
    H("2101", "甲測", "2,000", "255.0000", "510,000"),
    H("6401", "測試乙", "100", "410.0000", "41,000"),
]
HOLDING_TOTAL = ("2,600", "557,250")
ASOF_LINE = "※截至1151031股票庫存市值：(TWD)557,250"


def trade_header(top: float) -> list[Place]:
    rows = [
        [("債息", R_BOND, "right"), ("融資/融券", 560, "left")],
        [
            ("成交日期", 30, "left"),
            ("交易", 78, "left"),
            ("代繳", R_TAX, "right"),
            ("客戶淨收", R_NET, "right"),
            ("利息", 490, "right"),
            ("手續費", 530, "right"),
        ],
        [
            ("幣別", 100, "left"),
            ("買賣", 122, "left"),
            ("證券名稱", 150, "left"),
            ("股數", R_QTY, "right"),
            ("單價", L_PRICE, "right"),
            ("成交金額", L_AMOUNT, "right"),
            ("手續費", L_FEE, "right"),
            ("利息累", 490, "right"),
            ("自備款", 570, "right"),
            ("融資金額", 620, "right"),
        ],
        [
            ("交割日期", 30, "left"),
            ("類別", 78, "left"),
            ("交易稅", R_TAX, "right"),
            ("(客戶淨付)", R_NET, "right"),
            ("利息代", 490, "right"),
        ],
        [
            ("計稅款", 490, "right"),
            ("擔保款", 570, "right"),
            ("保證金", 620, "right"),
            ("標借費", 660, "right"),
        ],
        [("扣稅款", 490, "right")],
    ]
    out = []
    for i, row in enumerate(rows):
        out += [Place(t, x, top + 9 * i, a) for t, x, a in row]
    return out


def trade_rows(trades: list[T], top: float) -> tuple[list[Place], float]:
    out: list[Place] = []
    for t in trades:
        out += [Place(t.date, 30, top), Place(t.code, 150, top)]
        b = top + 5
        out += [Place(t.market, 78, b), Place("TWD", 100, b), Place(t.side, 124, b)]
        for text, r in (
            (t.qty, R_QTY),
            (t.price, R_PRICE),
            (t.amount, R_AMOUNT),
            (t.fee, R_FEE),
            (t.tax, R_TAX),
            (t.net, R_NET),
        ):
            if text:
                out.append(Place(text, r, b, "right"))
        c = top + 10
        out += [Place(t.settle or t.date, 30, c), Place(t.name, 150, c)]
        top += 18
    return out, top


def holding_section(
    holdings: list[H], top: float, total=HOLDING_TOTAL
) -> tuple[list[Place], float]:
    out = [Place("上市、上櫃、興櫃庫存明細(集保、信用)(不含已下市櫃股票)", 30, top)]
    top += 10
    out += [
        Place("證券代號", 30, top),
        Place("抵繳品", 420, top, "right"),
        Place("市值", H_MV, top, "right"),
    ]
    top += 9
    for text, r in (
        ("集保庫存", H_QTY),
        ("融資庫存", 200),
        ("融券庫存", 250),
        ("參考價", H_REF),
        ("融資金額", 380),
        ("融券保證金", 470),
        ("融券擔保品", 530),
        ("融券市值", 600),
    ):
        out.append(Place(text, r, top, "right"))
    top += 9
    out += [
        Place("證券名稱", 30, top),
        Place("(保證品)", 420, top, "right"),
        Place("(扣除融資金;融券市值)", 600, top, "right"),
    ]
    top += 12
    for h in holdings:
        out.append(Place(h.code, 30, top))
        out += [
            Place(h.qty, H_QTY, top + 5, "right"),
            Place(h.ref, H_REF, top + 5, "right"),
            Place(h.mv, H_MV, top + 5, "right"),
        ]
        out.append(Place(h.name, 30, top + 10))
        top += 18
    if total:
        out += [
            Place("合計：", 30, top),
            Place(total[0], H_QTY, top, "right"),
            Place(total[1], H_MV, top, "right"),
        ]
        top += 10
    return out, top


def statement_pages(
    trades: list[T] = TRADES,
    holdings: list[H] = HOLDINGS,
    total_line: str | None = TOTAL_LINE,
    asof_line: str | None = ASOF_LINE,
    dca_section: list[T] | None = None,
) -> list[list[Place]]:
    """dca_section：另加一段「定期定額交易明細」（真實版面未見過，依一般交易明細推斷）。"""
    page1 = [
        Place("元大證券 證券電子綜合月對帳單", 30, 40),
        Place("帳號：1234K-56**78", 30, 55),  # 假帳號（測試不得輸出）
    ]
    p: list[Place] = [
        Place("上市、上櫃、興櫃", 30, 30),
        Place("帳號：1234K-56**78", 30, 40),
        Place("上市、上櫃、興櫃交易明細", 30, 52),
    ]
    p += trade_header(64)
    rows, top = trade_rows(trades, 64 + 9 * 6 + 6)
    p += rows
    if total_line:
        p.append(Place(total_line, 30, top))
        top += 12
    if dca_section:
        p.append(Place("定期定額交易明細", 30, top))
        p += trade_header(top + 12)
        rows, top = trade_rows(dca_section, top + 12 + 9 * 6 + 6)
        p += rows
        top += 4
    hp, top = holding_section(holdings, top)
    p += hp
    if asof_line:
        p.append(Place(asof_line, 30, top))
        top += 10
    p.append(Place("※114年10月1日起，黃金現貨係以「台錢」為交易單位。", 30, top))
    p.append(Place("分公司簡稱：竹科 下單代號：999 語音下單：1234567", 30, top + 10))
    return [page1, p]


def _width(text: str) -> float:
    return sum(char_width(c) for c in text)


def to_words(pages: list[list[Place]]) -> list[list[Word]]:
    out = []
    for places in pages:
        words = []
        for pl in places:
            x0 = pl.x if pl.align == "left" else pl.x - _width(pl.text)
            # 依空白拆成多個 word（模擬 pdfplumber 的字元間距），每個字元寬度照 char_width
            x = x0
            for ch in pl.text:
                w = char_width(ch) if not ch.isspace() else 4.0
                if not ch.isspace():
                    words.append(Word(ch, x, x + w, pl.top))
                x += w
        out.append(words)
    return out


def write_pdf(path: Path, pages: list[list[Place]], password: str | None = None) -> Path:
    from reportlab.lib.pdfencrypt import StandardEncryption
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(UnicodeCIDFont(FONT))
    enc = StandardEncryption(password, canPrint=1) if password else None
    c = canvas.Canvas(str(path), pagesize=(PAGE_W, PAGE_H), encrypt=enc)
    for places in pages:
        if password:
            # 加密後 pdfminer 讀不出 reportlab 內建 CID 字型的文字（沒有 ToUnicode），
            # 所以另外用 Helvetica 寫一個標記，確認解密成功。
            c.setFont("Helvetica", SIZE)
            c.drawString(700, PAGE_H - 20, PDF_MARKER)
        c.setFont(FONT, SIZE)
        for pl in places:
            y = PAGE_H - pl.top
            if pl.align == "left":
                c.drawString(pl.x, y, pl.text)
            else:
                c.drawRightString(pl.x, y, pl.text)
        c.showPage()
    c.save()
    return path
