"""抓中央銀行「新臺幣對美元銀行間成交之收盤匯率」存成 data/fx/usd_twd_cbc.csv。

用法：
    uv run python scripts/fetch_fx_cbc.py              # 補抓缺的日期（預設 2023-01-01 起）
    uv run python scripts/fetch_fx_cbc.py --since 2023-01-01 --out data/fx/usd_twd_cbc.csv

- 只連 www.cbc.gov.tw（使用者同意的唯一連網項目）。列表頁由新到舊，每頁 60 筆；
  一頁一頁往回抓，遇到早於 --since 的日期、或整頁都已在 CSV 裡就停（只抓缺的）。
- 每頁之間間隔 --delay 秒（預設 3）；4xx 不重試，5xx／逾時最多重試 2 次。
- 任何網路或解析錯誤：不改既有 CSV，結束碼 1。成功才原子寫入（暫存檔改名）。
"""

from __future__ import annotations

import argparse
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tj import config
from tj.core.fx import CBC_LIST_URL, CBC_PAGE_URL, load_fx_table, parse_cbc_html, write_fx_csv

PAGE_SIZE = 60  # 網站提供的選項：20／40／60
MAX_PAGES = 60
USER_AGENT = "tj-share-fx/1.0 (personal, polite; 1 request / few seconds)"


class FetchError(RuntimeError):
    pass


def fetch_page(page: int, *, timeout: float = 30, retries: int = 2, delay: float = 3) -> str:
    url = CBC_PAGE_URL.format(page=page, size=PAGE_SIZE)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200 or resp.geturl().rstrip("/") != url:
                    raise FetchError(f"第 {page} 頁回應異常（HTTP {resp.status}）")
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:  # 4xx 不重試（CLAUDE.md 開發規範 5）
                raise FetchError(f"第 {page} 頁 HTTP {e.code}") from e
            err: Exception = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            err = e
        if attempt < retries:
            time.sleep(delay * (attempt + 2))
    raise FetchError(f"第 {page} 頁連線失敗：{type(err).__name__}")


def collect(
    since: date,
    existing: dict[date, float],
    fetch=fetch_page,
    *,
    delay: float = 3,
    sleep=time.sleep,
) -> dict[date, float]:
    """回傳新抓到（CSV 沒有的）日期 → 匯率。fetch(page) 回傳該頁 HTML。"""
    new: dict[date, float] = {}
    for page in range(1, MAX_PAGES + 1):
        if page > 1:
            sleep(delay)
        rows = parse_cbc_html(fetch(page))
        if not rows:
            if page == 1:
                raise FetchError("第 1 頁沒有解析到任何匯率（網頁格式可能改了）")
            break
        in_range = {d: r for d, r in rows.items() if d >= since}
        for d, r in in_range.items():
            if d not in existing:
                new[d] = r
        if len(in_range) < len(rows):  # 已經翻到 since 之前
            break
        if all(d in existing for d in rows):  # 整頁都有了：更早的也抓過
            break
    else:
        raise FetchError(f"超過 {MAX_PAGES} 頁仍未到 {since}，停止")
    return new


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="抓中央銀行新台幣對美元收盤匯率（只補缺的日期）")
    ap.add_argument("--since", type=date.fromisoformat, default=date(2023, 1, 1))
    ap.add_argument("--out", type=Path, default=None, help="預設 data/fx/usd_twd_cbc.csv")
    ap.add_argument("--delay", type=float, default=3.0, help="每頁間隔秒數（預設 3）")
    args = ap.parse_args(argv)
    out = args.out or config.fx_csv_path()
    try:
        table = load_fx_table(out)
    except ValueError as e:
        print(f"既有匯率檔格式錯誤，不覆蓋：{e}", file=sys.stderr)
        return 1
    existing = dict(table.rates) if table else {}
    try:
        new = collect(
            args.since, existing, lambda p: fetch_page(p, delay=args.delay), delay=args.delay
        )
    except FetchError as e:
        print(f"抓取失敗，既有檔案未變更：{e}", file=sys.stderr)
        return 1
    merged = {d: r for d, r in existing.items() if d >= args.since} | new
    if not new and table is not None:
        print(f"沒有新的日期；{out} 維持 {len(existing)} 筆")
        return 0
    write_fx_csv(out, merged, fetched_at=datetime.now(ZoneInfo("Asia/Taipei")), url=CBC_LIST_URL)
    days = sorted(merged)
    print(f"新增 {len(new)} 筆，共 {len(days)} 筆（{days[0]} ～ {days[-1]}）→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
