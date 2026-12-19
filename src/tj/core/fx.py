"""新台幣對美元匯率表（中央銀行公布的銀行間收盤匯率）。

- 來源：中央銀行全球資訊網「新臺幣對美元銀行間成交之收盤匯率」列表頁
  （頁面註明資料來源為台北外匯經紀股份有限公司）。抓取由 ``scripts/fetch_fx_cbc.py`` 負責，
  本模組**不連網**，只解析 HTML、讀寫 CSV、查詢。
- CSV（``data/fx/usd_twd_cbc.csv``，不 commit）：``#`` 開頭為註解（來源網址、抓取時間、筆數），
  之後是 ``date,rate``，日期 ``YYYY-MM-DD``，匯率為「1 美元 = 幾新台幣」。
- 查詢：依成交當地日期查；當天沒有（假日、休市）就用前一個有值的營業日並標記「沿用前日」，
  但最多往前找 ``MAX_CARRY_DAYS`` 個日曆天（避免匯率檔過期太久還被沿用）；找不到回 None。
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

CBC_LIST_URL = "https://www.cbc.gov.tw/tw/lp-645-1.html"
CBC_PAGE_URL = "https://www.cbc.gov.tw/tw/lp-645-1-{page}-{size}.html"
SOURCE_NOTE = "中央銀行 新臺幣對美元銀行間成交之收盤匯率（資料來源：台北外匯經紀股份有限公司）"

# fills.fx_source 的值
FX_SOURCE_CBC = "CBC"  # 成交當日的央行收盤匯率
FX_SOURCE_CBC_CARRIED = "CBC_CARRIED"  # 當日無資料，沿用前一個營業日
FX_SOURCE_LABELS = {
    FX_SOURCE_CBC: "央行收盤匯率",
    FX_SOURCE_CBC_CARRIED: "央行收盤匯率（沿用前日）",
}
MAX_CARRY_DAYS = 10  # 春節最長連假約 9 天

_ROW_RE = re.compile(
    r'data-th="標題\(日期\)"[^>]*>\s*(?:<span>)?\s*(\d{4})/(\d{1,2})/(\d{1,2})\s*(?:</span>)?\s*</td>'
    r'\s*<td[^>]*data-th="NTD/USD"[^>]*>\s*(?:<span>)?\s*([0-9]+(?:\.[0-9]+)?)\s*(?:</span>)?',
)


def fx_source_label(source: str | None, rate_date: str | None = None) -> str:
    """UI／報表用的匯率來源說明。None → 手動輸入（或舊資料）。"""
    if not source:
        return "手動輸入"
    label = FX_SOURCE_LABELS.get(source, source)
    if source == FX_SOURCE_CBC_CARRIED and rate_date:
        label = f"央行收盤匯率（沿用 {rate_date}）"
    return label


def parse_cbc_html(html: str) -> dict[date, float]:
    """解析央行列表頁，回傳 {日期: 匯率}。格式不符的列略過；整頁都沒有資料回空 dict。"""
    out: dict[date, float] = {}
    for y, m, d, rate in _ROW_RE.findall(html):
        value = float(rate)
        if not 10 < value < 100:  # 防呆：明顯不是新台幣/美元的數字
            continue
        out[date(int(y), int(m), int(d))] = value
    return out


@dataclass(frozen=True)
class FxQuote:
    rate: float
    rate_date: date  # 實際採用的匯率日期
    carried: bool  # True = 當天沒有，沿用前一個營業日

    @property
    def source(self) -> str:
        return FX_SOURCE_CBC_CARRIED if self.carried else FX_SOURCE_CBC


@dataclass
class FxTable:
    rates: dict[date, float]
    max_carry_days: int = MAX_CARRY_DAYS

    def lookup(self, day: date | str) -> FxQuote | None:
        if isinstance(day, str):
            day = date.fromisoformat(day[:10])
        for back in range(self.max_carry_days + 1):
            d = day - timedelta(days=back)
            rate = self.rates.get(d)
            if rate is not None:
                return FxQuote(rate, d, back > 0)
        return None

    def __len__(self) -> int:
        return len(self.rates)


def read_fx_csv(path: Path) -> FxTable:
    """讀匯率 CSV。檔案不存在丟 FileNotFoundError；格式錯的列丟 ValueError（不默默略過）。"""
    rates: dict[date, float] = {}
    for n, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#") or line.lower().startswith("date,"):
            continue
        parts = line.split(",")
        try:
            day = date.fromisoformat(parts[0].strip())
            rate = float(parts[1])
        except (IndexError, ValueError) as e:
            raise ValueError(f"匯率檔第 {n} 列格式錯誤") from e
        if rate <= 0:
            raise ValueError(f"匯率檔第 {n} 列匯率必須 > 0")
        rates[day] = rate
    return FxTable(rates)


def load_fx_table(path: Path) -> FxTable | None:
    """匯率檔不存在回 None（呼叫端照舊把匯率留空）。"""
    path = Path(path)
    return read_fx_csv(path) if path.is_file() else None


def write_fx_csv(path: Path, rates: dict[date, float], *, fetched_at: datetime, url: str) -> None:
    """原子寫入：先寫同資料夾暫存檔再改名，寫到一半失敗不會破壞既有檔案。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    days = sorted(rates)
    lines = [
        f"# 來源：{SOURCE_NOTE}",
        f"# 網址：{url}",
        f"# 抓取時間：{fetched_at.isoformat(timespec='seconds')}",
        f"# 筆數：{len(days)}"
        + (f"（{days[0].isoformat()} ～ {days[-1].isoformat()}）" if days else ""),
        "# 匯率：1 美元 = 幾新台幣",
        "date,rate",
    ]
    lines += [f"{d.isoformat()},{rates[d]:g}" for d in days]
    fd, tmp = tempfile.mkstemp(prefix=".fx-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
