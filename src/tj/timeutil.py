"""時間工具：一律存 UTC ISO 8601（``YYYY-MM-DDTHH:MM:SSZ``），跨系統關聯用 ``local_date``。

慣例（整合藍圖 §3.2）：
- 存檔一律 UTC，字尾 ``Z``。
- 跨系統關聯用 ``local_date``：Asia/Taipei 的 ``YYYY-MM-DD``。
- 交易另存 ``exchange_tz``（見 ``MARKET_TZ``）。

只用標準函式庫。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

TAIPEI = "Asia/Taipei"
NEW_YORK = "America/New_York"

# 市場代碼 → 交易所時區（symbol 不帶後綴 + market，整合藍圖 §3.2）
MARKET_TZ: dict[str, str] = {"TW": TAIPEI, "TWO": TAIPEI, "US": NEW_YORK}

_ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"


def market_tz(market: str) -> str:
    """市場代碼（TW／TWO／US）對應的交易所時區；未知市場丟 ValueError。"""
    try:
        return MARKET_TZ[market.upper()]
    except KeyError:
        raise ValueError(f"未知市場 {market!r}，可用：{sorted(MARKET_TZ)}") from None


def _as_aware(dt: datetime, tz: str) -> datetime:
    return dt.replace(tzinfo=ZoneInfo(tz)) if dt.tzinfo is None else dt


def to_utc_iso(local_dt: datetime, tz: str = TAIPEI) -> str:
    """把當地時間（naive 視為 ``tz``；aware 直接換算）轉成 ``'YYYY-MM-DDTHH:MM:SSZ'``。"""
    return _as_aware(local_dt, tz).astimezone(UTC).strftime(_ISO_FMT)


def from_utc_iso(value: str, tz: str = TAIPEI) -> datetime:
    """把 UTC ISO 字串轉成 ``tz`` 的 aware datetime。

    可帶 ``Z`` 或 ``+00:00``；沒有時區資訊時視為 UTC。
    """
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(ZoneInfo(tz))


def utc_now_iso() -> str:
    """現在時間的 UTC ISO 字串。"""
    return datetime.now(UTC).strftime(_ISO_FMT)


def local_date(value: datetime | str, tz: str = TAIPEI) -> date:
    """某個時間點在 ``tz``（預設台北）是哪一天。

    - ``str``：視為 UTC ISO 字串（同 ``from_utc_iso``）。
    - aware ``datetime``：換算到 ``tz``。
    - naive ``datetime``：**視為 UTC**（存檔慣例），不是當地時間。
    """
    if isinstance(value, str):
        return from_utc_iso(value, tz).date()
    dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return dt.astimezone(ZoneInfo(tz)).date()


def local_date_str(value: datetime | str, tz: str = TAIPEI) -> str:
    """``local_date`` 的 ``'YYYY-MM-DD'`` 字串版。"""
    return local_date(value, tz).isoformat()
