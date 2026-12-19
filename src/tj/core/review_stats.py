"""賣出後檢討統計的純計算（trade_plans kind='EXIT' ＋ 已平倉損益 ＋ tags）。不碰資料庫。

統計單位＝一張 EXIT 計畫（賣後紀錄）。損益％＝它配到的已平倉交易 Σnet_pnl ÷ Σcost_basis
（同 tj.core.pnl.return_pct）；還沒配到、
或配到的交易還沒平倉的，只算筆數、不算平均。

賣出理由分組：
1. 手機表單存的代碼（STOP、TARGET…）→ 照 tj.core.review.EXIT_REASONS 的中文。
2. 不是代碼的文字：依 REASON_RULES 關鍵字，第一個命中的類別。
3. 都沒命中：原文前 10 字。空白＝「（沒填）」。

只描述過去，不是買賣建議。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from tj.core.review import EXIT_REASONS

MIN_ROWS = 5  # 少於這個數字只顯示「筆數太少，先累積」
TOO_FEW = "筆數太少，先累積"
FOLLOWED_LABELS: dict[str | None, str] = {
    "YES": "有照計畫",
    "PARTIAL": "部分照計畫",
    "NO": "沒照計畫",
    None: "沒填",
}
NO_REASON = "（沒填）"
REASON_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("停損", ("停損", "止損", "跌破", "破線", "認錯")),
    ("停利", ("停利", "目標", "到價", "獲利了結", "賺")),
    ("時間到", ("時間", "太久", "不動")),
    ("訊號消失", ("訊號", "型態", "趨勢")),
    ("情緒", ("怕", "緊張", "情緒", "手癢", "衝動")),
    ("消息／財報", ("消息", "財報", "法說", "新聞")),
    ("換股／資金", ("換股", "換倉", "資金", "用錢")),
)


@dataclass(frozen=True)
class ExitRow:
    followed: str | None
    reason: str | None
    pct: float | None  # 小數，-0.05＝-5%；None＝還沒有平倉損益


def reason_group(reason: str | None) -> str:
    text = (reason or "").strip()
    if not text:
        return NO_REASON
    if text in EXIT_REASONS:
        return EXIT_REASONS[text]
    for label, words in REASON_RULES:
        if any(w in text for w in words):
            return label
    return text[:10]


def _avg(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def _bucket(label: str, pcts: list[float | None]) -> dict[str, Any]:
    known = [p for p in pcts if p is not None]
    return {"label": label, "count": len(pcts), "with_pnl": len(known), "avg_pct": _avg(known)}


def followed_stats(rows: Iterable[ExitRow]) -> list[dict[str, Any]]:
    """有照／部分／沒照（＋沒填，有才列）：筆數、有損益的筆數、平均損益％。"""
    groups: dict[str | None, list[float | None]] = {k: [] for k in FOLLOWED_LABELS}
    for r in rows:
        key = r.followed if r.followed in FOLLOWED_LABELS else None
        groups[key].append(r.pct)
    return [_bucket(FOLLOWED_LABELS[k], v) for k, v in groups.items() if k is not None or v]


def reason_stats(rows: Iterable[ExitRow]) -> list[dict[str, Any]]:
    """賣出理由分組，筆數多到少（同筆數照名稱）。"""
    groups: dict[str, list[float | None]] = {}
    for r in rows:
        groups.setdefault(reason_group(r.reason), []).append(r.pct)
    out = [_bucket(k, v) for k, v in groups.items()]
    return sorted(out, key=lambda b: (-b["count"], b["label"]))


def tag_stats(rows: Iterable[tuple[str, str, float | None]]) -> list[dict[str, Any]]:
    """(標籤名, kind, 該交易損益％) → 每個標籤：筆數、平均損益％。"""
    groups: dict[str, list[float | None]] = {}
    for name, kind, pct in rows:
        groups.setdefault(f"{name}（{kind}）", []).append(pct)
    out = [_bucket(k, v) for k, v in groups.items()]
    return sorted(out, key=lambda b: (-b["count"], b["label"]))


def summarize(
    exits: Iterable[ExitRow], tags: Iterable[tuple[str, str, float | None]] = ()
) -> dict[str, Any]:
    exits = list(exits)
    tags = list(tags)
    return {
        "total": len(exits),
        "enough": len(exits) >= MIN_ROWS,
        "followed": followed_stats(exits),
        "reasons": reason_stats(exits),
        "tag_total": len(tags),
        "tags": tag_stats(tags),
    }


def pct_text(p: float | None) -> str:
    return "—" if p is None else f"{p * 100:+.2f}%"


def _table(buckets: Iterable[Mapping[str, Any]]) -> list[str]:
    return [
        f"  {b['label']}：{b['count']} 筆（有損益 {b['with_pnl']}），平均 {pct_text(b['avg_pct'])}"
        for b in buckets
    ]


def render(s: Mapping[str, Any]) -> str:
    lines = [f"賣後紀錄（EXIT）：{s['total']} 筆"]
    if not s["enough"]:
        lines.append(f"{TOO_FEW}（滿 {MIN_ROWS} 筆才算平均）")
    else:
        lines.append("有沒有照計畫：")
        lines += _table(s["followed"])
        lines.append("賣出理由：")
        lines += _table(s["reasons"])
    if s["tag_total"]:
        lines.append(f"標籤（{s['tag_total']} 個交易×標籤）：")
        if s["tag_total"] < MIN_ROWS:
            lines.append(f"  {TOO_FEW}")
        else:
            lines += _table(s["tags"])
    lines.append("平均損益％＝已平倉、不含息；只描述過去，不是買賣建議。")
    return "\n".join(lines)
