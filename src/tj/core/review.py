"""交易檢討：R multiple、週檢討統計、給 AI 的檢討輸入（純計算，不碰資料庫與 UI）。

定義：
- initial_risk = |avg_entry − planned_stop| × quantity（原幣）。trades.initial_risk 有填時以它為準。
  目前只做多：停損價 ≥ 進場價時視為「停損設定異常」，initial_risk = None（R 顯示「無」）。
- R multiple = net_pnl / initial_risk（net_pnl 已扣費用與稅、不含配息；同幣別所以不用換匯）。
- 期望值（R）= Σ R / 有 R 的筆數。
- 遵守計畫比例 = YES 筆數 ÷（YES + PARTIAL + NO 筆數）；沒填的不計入分母，PARTIAL 不算遵守。
- 週 = 平倉時間換成**台北日期**後的 ISO 週（週一～週日），標籤如 ``2026-W48``。

給 AI 的檢討輸入：**完整交易內容**——標的、市場、方向、
成交時間、價格、股數、金額、費用、稅、損益、R、計畫欄位、倉位 %、風險 %、自動檢查標記、
情緒、強度、自評、遵守計畫、出場理由、進場理由與檢討文字、策略標籤、帳戶分類名。
金額照資料庫原值（原幣、不四捨五入）。不放帳號、姓名、身分證字號；自由文字欄位送出前
先套用本機禁用詞清單（姓名等；見 :mod:`tj.core.redact_terms`）與代稱，再用
:func:`scrub_text` 把像身分證字號、帳號、Email、電話的字串換成「[已移除]」。
標的代號與帳戶名稱不套用禁用詞。見 :func:`review_input`。
"""

from __future__ import annotations

import json
import re
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from tj.core.plan import FLAGS
from tj.core.redact_terms import NO_TERMS, RedactTerms, apply_terms

# 情緒選單。存資料庫用代碼（JSON 陣列），畫面顯示中文。
EMOTIONS: dict[str, str] = {
    "CALM": "平靜",
    "CONFIDENT": "自信",
    "FOMO": "FOMO",
    "FEAR": "恐懼",
    "GREED": "貪婪",
    "REVENGE": "報復",
    "BORED": "無聊",
    "HESITANT": "猶豫",
    "TIRED": "疲累",
}
EXIT_REASONS: dict[str, str] = {
    "STOP": "停損",
    "TARGET": "停利",
    "TIME": "時間到",
    "SIGNAL": "訊號消失",
    "EMOTION": "情緒",
    "OTHER": "其他",
}
FOLLOWED_PLAN: dict[str, str] = {"YES": "是", "PARTIAL": "部分", "NO": "否"}

REVIEW_INPUT_SCHEMA = "tj.weekly_review_input/2"
REDACTED = "[已移除]"
_WEEK_RE = re.compile(r"^(\d{4})-W(\d{2})$")


# ---------------------------------------------------------------- R multiple
def initial_risk(
    entry_price: float | None,
    planned_stop: float | None,
    quantity: float | None,
    override: float | None = None,
    direction: str = "LONG",
) -> float | None:
    """每筆交易的初始風險（原幣）。override（trades.initial_risk）> 0 時直接用它。"""
    if override is not None and override > 0:
        return float(override)
    if entry_price is None or planned_stop is None or quantity is None:
        return None
    if planned_stop <= 0 or quantity <= 0:
        return None
    if direction == "LONG" and planned_stop >= entry_price:
        return None  # 做多停損不應高於進場價
    if direction == "SHORT" and planned_stop <= entry_price:
        return None
    return abs(entry_price - planned_stop) * quantity


def r_multiple(net_pnl: float | None, risk: float | None) -> float | None:
    if net_pnl is None or risk is None or risk <= 0:
        return None
    return net_pnl / risk


# ---------------------------------------------------------------- 情緒標籤
def parse_emotions(value: str | None) -> list[str]:
    """資料庫 JSON 陣列字串 → 代碼清單。空值回傳 []；格式錯誤丟 ValueError。"""
    if value is None or value == "":
        return []
    data = json.loads(value)
    if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
        raise ValueError(f"情緒欄位格式錯誤：{value!r}")
    return data


def dump_emotions(codes: Iterable[str] | None) -> str | None:
    """代碼清單 → JSON 陣列字串（依 EMOTIONS 順序、去重）。空清單存 NULL。"""
    items = list(codes or [])
    bad = [c for c in items if c not in EMOTIONS]
    if bad:
        raise ValueError(f"未知的情緒標籤：{bad}（可用：{list(EMOTIONS)}）")
    ordered = [c for c in EMOTIONS if c in set(items)]
    return json.dumps(ordered) if ordered else None


# ---------------------------------------------------------------- 週
def week_label(day: date) -> str:
    y, w, _ = day.isocalendar()
    return f"{y}-W{w:02d}"


def week_bounds(label: str) -> tuple[date, date]:
    """``2026-W48`` → (週一, 週日)。"""
    m = _WEEK_RE.match(label)
    if not m:
        raise ValueError(f"週標籤格式應為 YYYY-Www，收到 {label!r}")
    monday = date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
    return monday, monday + timedelta(days=6)


# ---------------------------------------------------------------- 週統計
@dataclass
class EmotionStat:
    count: int = 0
    r_values: list[float] = field(default_factory=list)

    @property
    def mean_r(self) -> float | None:
        return statistics.fmean(self.r_values) if self.r_values else None


@dataclass
class WeekStats:
    week: str
    trade_count: int = 0  # 本週平倉筆數
    r_values: list[float] = field(default_factory=list)
    missing_r: int = 0  # 缺停損或停損異常、算不出 R 的筆數
    followed: dict[str, int] = field(default_factory=lambda: dict.fromkeys(FOLLOWED_PLAN, 0))
    followed_unset: int = 0
    r_by_followed: dict[str, list[float]] = field(
        default_factory=lambda: {k: [] for k in FOLLOWED_PLAN}
    )
    emotions_entry: dict[str, EmotionStat] = field(default_factory=dict)
    emotions_exit: dict[str, EmotionStat] = field(default_factory=dict)
    unreviewed: int = 0  # 遵守計畫、情緒（進場）、檢討文字任一沒填
    flags: dict[str, int] = field(default_factory=lambda: dict.fromkeys(FLAGS, 0))
    flagged_trades: int = 0  # 至少有一個自動檢查標記的筆數
    trades: list[dict[str, Any]] = field(default_factory=list)  # db.list_trades 的原始列

    @property
    def r_count(self) -> int:
        return len(self.r_values)

    @property
    def r_sum(self) -> float | None:
        return sum(self.r_values) if self.r_values else None

    @property
    def expectancy_r(self) -> float | None:
        return statistics.fmean(self.r_values) if self.r_values else None

    @property
    def win_count(self) -> int:
        return sum(1 for r in self.r_values if r > 0)

    @property
    def loss_count(self) -> int:
        return sum(1 for r in self.r_values if r < 0)

    @property
    def followed_ratio(self) -> float | None:
        denom = sum(self.followed.values())
        return self.followed["YES"] / denom if denom else None

    def mean_r_by_followed(self, key: str) -> float | None:
        vals = self.r_by_followed[key]
        return statistics.fmean(vals) if vals else None


def weekly_stats(rows: Iterable[Mapping[str, Any]], week: str) -> WeekStats:
    """某一週已平倉交易的檢討統計。

    rows 需要的鍵（db.list_trades 的輸出）：status、closed_local_date（date）、
    closed_at（排序用）、r_multiple、followed_plan、emotion_entry、emotion_exit（代碼清單）、review。
    """
    week_bounds(week)  # 驗證格式
    s = WeekStats(week)
    picked = [
        r
        for r in rows
        if r.get("status") == "CLOSED"
        and r.get("closed_local_date") is not None
        and week_label(r["closed_local_date"]) == week
    ]
    picked.sort(key=lambda r: (r.get("closed_at") or "", r.get("trade_id") or 0))
    for r in picked:
        s.trade_count += 1
        rv = r.get("r_multiple")
        if rv is None:
            s.missing_r += 1
        else:
            s.r_values.append(rv)
        fp = r.get("followed_plan")
        if fp in FOLLOWED_PLAN:
            s.followed[fp] += 1
            if rv is not None:
                s.r_by_followed[fp].append(rv)
        else:
            s.followed_unset += 1
        entry = list(r.get("emotion_entry") or [])
        exit_ = list(r.get("emotion_exit") or [])
        for codes, bucket in ((entry, s.emotions_entry), (exit_, s.emotions_exit)):
            for c in codes:
                st = bucket.setdefault(c, EmotionStat())
                st.count += 1
                if rv is not None:
                    st.r_values.append(rv)
        if fp not in FOLLOWED_PLAN or not entry or not (r.get("review") or "").strip():
            s.unreviewed += 1
        codes = [c for c in (r.get("flags") or []) if c in FLAGS]
        for c in codes:
            s.flags[c] += 1
        if codes:
            s.flagged_trades += 1
        s.trades.append(dict(r))
    return s


def weekly_stats_by_account(rows: Iterable[Mapping[str, Any]], week: str) -> dict[str, WeekStats]:
    """依帳戶分開的週統計（只列本週有平倉的帳戶，依名稱排序）。"""
    rows = list(rows)
    names = sorted({r.get("account") for r in rows if r.get("account")})
    out = {}
    for name in names:
        s = weekly_stats([r for r in rows if r.get("account") == name], week)
        if s.trade_count:
            out[name] = s
    return out


def available_weeks(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    """有平倉交易的週（新到舊）。"""
    weeks = {
        week_label(r["closed_local_date"])
        for r in rows
        if r.get("status") == "CLOSED" and r.get("closed_local_date") is not None
    }
    return sorted(weeks, reverse=True)


# ---------------------------------------------------------------- 識別資料遮罩
# 順序重要：先 Email（裡面可能有數字），再身分證字號、電話，最後連續 7 碼以上數字（帳號）。
_PII_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),  # Email
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z]\d{9}(?!\d)"),  # 台灣身分證字號／居留證：1 英文字母＋9 碼
    re.compile(r"\+\d{1,3}[\s-]?\d{1,4}(?:[\s-]?\d{2,4}){2,4}"),  # 國際電話 +886 912 345 678
    re.compile(r"(?<!\d)09\d{2}[\s-]?\d{3}[\s-]?\d{3}(?!\d)"),  # 台灣手機 0912-345-678
    re.compile(r"(?<!\d)\(?0\d{1,2}\)?[\s-]\d{3,4}[\s-]?\d{4}(?!\d)"),  # 市話 02-2345-6789
    re.compile(r"\d{7,}"),  # 連續 7 碼以上數字（帳號）
)


def scrub_text(text: str | None) -> tuple[str | None, int]:
    """把像身分證字號、帳號、Email、電話的字串換成「[已移除]」，回傳 (新文字, 移除幾處)。"""
    if not text:
        return text, 0
    total = 0
    for pat in _PII_PATTERNS:
        text, n = pat.subn(REDACTED, text)
        total += n
    return text, total


# 移除計數的類別（key → 說明）
REDACTION_CATEGORIES: dict[str, str] = {
    "names": "禁用詞（姓名等，本機清單）",
    "euphemisms": "代稱（本機清單）",
    "pii": "身分證字號／帳號樣數字／Email／電話（內建規則）",
}


def scrub_free_text(text: str | None, terms: RedactTerms, counts: dict[str, int]) -> str | None:
    """自由文字欄位：禁用詞 → 代稱 → 現有正規表示式；counts 依類別累加。"""
    if not text:
        return text
    text = apply_terms(text, terms.names, "names", counts)
    text = apply_terms(text, terms.euphemisms, "euphemisms", counts)
    out, n = scrub_text(text)
    counts["pii"] = counts.get("pii", 0) + n
    return out


def _scrub_id(text: str | None, counts: dict[str, int]) -> str | None:
    """代號、帳戶名稱等識別欄位：只套用正規表示式，不套用禁用詞（避免股票名稱被當成姓名換掉）。"""
    out, n = scrub_text(text)
    counts["pii"] = counts.get("pii", 0) + n
    return out


# ---------------------------------------------------------------- 給 AI 的檢討輸入（Q15 修訂）
def _round(x: float | None, nd: int = 2) -> float | None:
    return None if x is None else round(x, nd)


def _local_text(utc_iso: str | None, tz: str | None) -> str | None:
    if not utc_iso:
        return None
    from tj.timeutil import from_utc_iso  # 延遲 import：純計算測試不需要時區資料

    return from_utc_iso(utc_iso, tz or "Asia/Taipei").strftime("%Y-%m-%d %H:%M")


# 會送出、需要遮罩的文字欄位。
# 識別欄位（帳戶分類名、標的代號）只套用正規表示式；自由文字欄位（計畫失效條件、進場理由、
# 檢討文字、策略標籤）另外先套用本機禁用詞清單。標的代號／證券名稱刻意不套用禁用詞：
# 禁用詞剛好和股票名稱相同時會把標的換掉（2026-12 元大對帳單遮罩時發生過）。
_ID_FIELDS = ("account", "symbol")
_FREE_TEXT_FIELDS = ("invalidation", "setup_note", "review")
_TEXT_FIELDS = (*_ID_FIELDS, *_FREE_TEXT_FIELDS)


def trade_detail(
    row: Mapping[str, Any],
    terms: RedactTerms = NO_TERMS,
    counts: dict[str, int] | None = None,
) -> tuple[dict[str, Any], int]:
    """db.list_trades 的一列 → 檢討輸入檔的一筆交易（已遮罩），回傳 (內容, 遮罩處數)。

    金額照原值（原幣、不四捨五入）。不含交易編號以外的內部 id、帳號、姓名。
    counts 有給時依類別（REDACTION_CATEGORIES）累加。
    """
    c: dict[str, int] = {}
    text: dict[str, Any] = {}
    for k in _ID_FIELDS:
        text[k] = _scrub_id(row.get(k), c)
    for k in _FREE_TEXT_FIELDS:
        text[k] = scrub_free_text(row.get(k), terms, c)
    tags = [scrub_free_text(tag, terms, c) for tag in row.get("strategy_tags") or []]
    redacted = sum(c.values())
    if counts is not None:
        for k, v in c.items():
            counts[k] = counts.get(k, 0) + v
    tz = row.get("exchange_tz")
    fills = [
        {
            "side": f.get("side"),
            "executed_at_utc": f.get("executed_at"),
            "executed_at_local": _local_text(f.get("executed_at"), f.get("exchange_tz")),
            "exchange_tz": f.get("exchange_tz"),
            "price": f.get("price"),
            "quantity": f.get("quantity"),
            "amount": f.get("amount"),
            "currency": f.get("currency"),
            "fee": f.get("fee"),
            "tax": f.get("tax"),
            "other_cost": f.get("other_cost"),
            "fx_to_twd": f.get("fx_to_twd"),
            "fee_source": "manual" if f.get("fee_manual") else "estimated",
        }
        for f in row.get("fills") or []
    ]
    flags = [c for c in (row.get("flags") or []) if c in FLAGS]
    snap = row.get("equity_snapshot")
    fp = row.get("followed_plan") if row.get("followed_plan") in FOLLOWED_PLAN else None
    detail = {
        "account": text["account"],
        "symbol": text["symbol"],
        "market": row.get("market"),
        "asset_type": row.get("asset_type"),
        "currency": row.get("currency"),
        "direction": row.get("direction"),
        "status": row.get("status"),
        "opened_at_local": _local_text(row.get("opened_at"), tz),
        "closed_at_local": _local_text(row.get("closed_at"), tz),
        "exchange_tz": tz,
        "holding_days": row.get("holding_days"),
        "fills": fills,
        "quantity": row.get("quantity"),
        "entry_price": row.get("entry_price"),
        "exit_price": row.get("exit_price"),
        "gross_pnl": row.get("gross_pnl"),
        "total_cost": row.get("total_cost"),
        "net_pnl": row.get("net_pnl"),
        "cost_basis": row.get("cost_basis"),
        "dividend": row.get("dividend"),
        "dividend_tax": row.get("dividend_tax"),
        "return_pct": row.get("return_pct"),
        "net_pnl_twd": row.get("net_pnl_twd"),
        "fx_note": row.get("fx_note") or None,  # 台幣換算用的匯率來源（#43C）
        "r": row.get("r_multiple"),
        "initial_risk": row.get("initial_risk"),
        "plan": {
            "planned_entry": row.get("planned_entry"),
            "planned_stop": row.get("planned_stop"),
            "planned_target": row.get("planned_target"),
            "invalidation": text["invalidation"],
            "planned_holding_days": row.get("planned_holding_days"),
        },
        "position_value": row.get("position_value"),
        "position_pct": row.get("position_pct"),
        "risk_pct": row.get("risk_pct"),
        "equity_snapshot": dict(snap) if snap else None,
        "account_limits": {
            "max_risk_pct": row.get("max_risk_pct"),
            "max_position_pct": row.get("max_position_pct"),
            "stop_tolerance_pct": row.get("stop_tolerance_pct"),
        },
        "flags": flags,
        "flag_labels": [FLAGS[c] for c in flags],
        "emotion_entry": list(row.get("emotion_entry") or []),
        "emotion_exit": list(row.get("emotion_exit") or []),
        "emotion_score": row.get("emotion_score"),
        "rating": row.get("rating"),
        "followed_plan": fp,
        "exit_reason": row.get("exit_reason"),
        "setup_note": text["setup_note"],
        "review": text["review"],
        "strategy_tags": tags,
    }
    return detail, redacted


def _summary(stats: WeekStats) -> dict[str, Any]:
    return {
        "closed_trades": stats.trade_count,
        "r_sum": _round(stats.r_sum, 4),
        "expectancy_r": _round(stats.expectancy_r, 4),
        "followed_ratio_yes": _round(stats.followed_ratio, 4),
        "flags": dict(stats.flags),
    }


def _emotion_block(bucket: Mapping[str, EmotionStat]) -> dict[str, dict[str, Any]]:
    return {
        c: {"count": bucket[c].count, "mean_r": _round(bucket[c].mean_r)}
        for c in EMOTIONS
        if c in bucket
    }


def review_input(
    stats: WeekStats,
    *,
    account_filter: str | None = None,
    by_account: Mapping[str, WeekStats] | None = None,
    terms: RedactTerms = NO_TERMS,
) -> dict[str, Any]:
    """週檢討輸入檔內容：週統計＋每筆交易的完整內容。

    金額照資料庫原值（原幣、不四捨五入）。不放帳號、姓名、身分證字號；自由文字欄位依序套用
    本機禁用詞（terms.names）→ 代稱（terms.euphemisms）→ :func:`scrub_text`，代號與帳戶名稱
    只套用 :func:`scrub_text`。遮罩處數記在 ``redactions.count``（合計）與
    ``redactions.by_category``。
    account_filter：只看某帳戶時填帳戶分類名；by_account：依帳戶分開的週統計（選填）；
    terms：本機禁用詞清單（:func:`tj.core.redact_terms.load_terms`；預設空清單）。
    """
    start, end = week_bounds(stats.week)
    trades = []
    counts: dict[str, int] = dict.fromkeys(REDACTION_CATEGORIES, 0)
    for row in stats.trades:
        detail, _ = trade_detail(row, terms, counts)
        trades.append(detail)
    acct_name = _scrub_id(account_filter, counts)
    by_acct: dict[str, Any] = {}
    for name, s in (by_account or {}).items():
        clean = _scrub_id(name, counts)
        by_acct[clean or ""] = _summary(s)
    if terms.loaded:
        list_note = f"已套用（{len(terms.names)} 個禁用詞、{len(terms.euphemisms)} 個代稱）"
    else:
        list_note = "沒有禁用詞清單（只套用內建正規表示式；沒列進清單的姓名抓不到）"
    return {
        "schema": REVIEW_INPUT_SCHEMA,
        "week": stats.week,
        "week_start": start.isoformat(),
        "week_end": end.isoformat(),
        "account_filter": acct_name,
        "note": (
            "交易日誌的週檢討資料：每筆交易的完整內容（標的、價格、股數、金額、費用、稅、損益、"
            "計畫、情緒、理由與檢討文字），金額為原幣、與資料庫一致、未四捨五入。"
            "自動檢查標記（flags）只描述過去發生的事。只描述過去，不是投資建議。"
            "不含帳號、姓名、身分證字號；帳戶只用券商名稱或分類名。"
        ),
        "privacy": {
            "excluded": ["帳號", "姓名", "身分證字號"],
            "scrubbed_fields": [*_TEXT_FIELDS, "strategy_tags"],
            "term_fields": [*_FREE_TEXT_FIELDS, "strategy_tags"],
            "redact_list": list_note,
            "scrub_rule": "自由文字欄位（term_fields）先套用本機禁用詞清單（姓名等）與代稱，"
            "再把像身分證字號（1 英文字母＋9 碼數字）、連續 7 碼以上數字、Email、電話"
            f"的字串換成「{REDACTED}」；標的代號與帳戶名稱只套用後者",
        },
        "redactions": {"count": sum(counts.values()), "by_category": counts},
        "units": {
            "money": "交易原幣（currency 欄），TWD 交易 fx_to_twd = 1",
            "pct": "百分比數字，例如 1.5 = 1.5%",
            "time": "executed_at_utc 為 UTC；*_local 為交易所當地時間（exchange_tz）",
        },
        "counts": {
            "closed_trades": stats.trade_count,
            "with_r": stats.r_count,
            "missing_r": stats.missing_r,
            "unreviewed": stats.unreviewed,
            "r_positive": stats.win_count,
            "r_negative": stats.loss_count,
        },
        "r": {
            "sum": _round(stats.r_sum),
            "expectancy": _round(stats.expectancy_r),
            "median": _round(statistics.median(stats.r_values)) if stats.r_values else None,
            "best": _round(max(stats.r_values)) if stats.r_values else None,
            "worst": _round(min(stats.r_values)) if stats.r_values else None,
        },
        "followed_plan": {
            "yes": stats.followed["YES"],
            "partial": stats.followed["PARTIAL"],
            "no": stats.followed["NO"],
            "unset": stats.followed_unset,
            "ratio_yes": _round(stats.followed_ratio, 4),
            "mean_r": {k.lower(): _round(stats.mean_r_by_followed(k)) for k in FOLLOWED_PLAN},
        },
        "flags": {
            "counts": dict(stats.flags),
            "flagged_trades": stats.flagged_trades,
        },
        "emotions_entry": _emotion_block(stats.emotions_entry),
        "emotions_exit": _emotion_block(stats.emotions_exit),
        "by_account": by_acct,
        "labels": {
            "emotions": dict(EMOTIONS),
            "flags": dict(FLAGS),
            "exit_reasons": dict(EXIT_REASONS),
            "followed_plan": dict(FOLLOWED_PLAN),
        },
        "trades": trades,
    }


def validate_choice(value: str | None, choices: Sequence[str] | Mapping[str, str], name: str):
    """None 或在選項內；否則丟 ValueError。"""
    if value is not None and value not in choices:
        raise ValueError(f"{name} 必須是 {list(choices)} 之一，收到 {value!r}")
    return value
