"""本機禁用詞清單：匯出檢討輸入檔前，先把姓名等字詞換掉。

清單放在 ``~/.config/tj/redact.toml``（可用環境變數 ``TJ_REDACT_CONFIG`` 覆寫）：

- ``[[names]]``（人名、公司、學校…）與 ``[[euphemisms]]``（露骨字詞），每筆寫 ``text``
  （單一詞）或 ``words``（多個同義詞共用同一個 ``replace``），兩者擇一；
  ``replace`` 沒寫時 names 用「[已移除]」、euphemisms 用「[代稱]」。
- 字面比對、英文不分大小寫、長的詞先換、一次掃過（替換結果不會再被比對）。
- 同一個詞（英文不分大小寫）對到不同代稱 → ValueError，不靜默取第一筆。

本模組只解析與替換，不讀資料庫；檔案不存在時回傳 ``loaded=False`` 的空清單。
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import MutableMapping
from dataclasses import dataclass
from pathlib import Path

ENV_CONFIG = "TJ_REDACT_CONFIG"
DEFAULT_CONFIG_PATH = Path("~/.config/tj/redact.toml")
DEFAULT_NAME_REPLACE = "[已移除]"
DEFAULT_EUPHEMISM_REPLACE = "[代稱]"


def default_config_path() -> Path:
    env = os.environ.get(ENV_CONFIG)
    return Path(env).expanduser() if env else DEFAULT_CONFIG_PATH.expanduser()


@dataclass(frozen=True)
class Term:
    text: str
    replace: str


@dataclass(frozen=True)
class RedactTerms:
    names: tuple[Term, ...] = ()
    euphemisms: tuple[Term, ...] = ()
    loaded: bool = False  # False＝沒有禁用詞清單（只套用內建正規表示式）

    @property
    def empty(self) -> bool:
        return not self.names and not self.euphemisms


NO_TERMS = RedactTerms()


def _check_conflicts(terms: tuple[Term, ...]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for t in terms:
        key = t.text.casefold()
        if key in lookup and lookup[key] != t.replace:
            raise ValueError(
                f"redact.toml 的「{t.text}」出現在兩筆、代稱不同"
                f"（「{lookup[key]}」與「{t.replace}」）；同一個詞（英文不分大小寫）只能對應一個代稱"
            )
        lookup.setdefault(key, t.replace)
    return lookup


def _terms(data: dict, key: str, default_replace: str) -> tuple[Term, ...]:
    raw = data.get(key, [])
    if not isinstance(raw, list):
        raise ValueError(f"redact.toml 的 {key} 要寫成 [[{key}]] 表格陣列")
    out: list[Term] = []
    seen: set[tuple[str, str]] = set()
    for i, item in enumerate(raw, start=1):
        where = f"redact.toml 的 [[{key}]] 第 {i} 筆"
        if not isinstance(item, dict):
            raise ValueError(f"{where}格式不對")
        if ("text" in item) == ("words" in item):
            raise ValueError(f"{where}要寫 text（單一詞）或 words（多個詞）其中一個")
        rep = item.get("replace", default_replace)
        if not isinstance(rep, str):
            raise ValueError(f"{where} replace 應為字串")
        words = [item["text"]] if "text" in item else item["words"]
        if not isinstance(words, list) or not words:
            raise ValueError(f"{where} words 要寫成非空的字串陣列")
        for w in words:
            if not isinstance(w, str) or not w.strip():
                raise ValueError(f"{where}有空白或不是字串的詞")
            t = Term(w.strip(), rep)
            if (t.text.casefold(), rep) not in seen:
                seen.add((t.text.casefold(), rep))
                out.append(t)
    return tuple(out)


def parse_terms(data: dict) -> RedactTerms:
    unknown = set(data) - {"names", "euphemisms"}
    if unknown:
        raise ValueError(f"redact.toml 有不認得的區段：{'、'.join(sorted(unknown))}")
    names = _terms(data, "names", DEFAULT_NAME_REPLACE)
    euphemisms = _terms(data, "euphemisms", DEFAULT_EUPHEMISM_REPLACE)
    _check_conflicts(names + euphemisms)
    return RedactTerms(names=names, euphemisms=euphemisms, loaded=True)


def load_terms(path: str | Path | None = None) -> RedactTerms:
    """讀禁用詞清單；檔案不存在＝空清單（loaded=False）。格式錯誤丟 ValueError（寧可不匯出）。"""
    p = Path(path).expanduser() if path else default_config_path()
    if not p.is_file():
        return NO_TERMS
    with p.open("rb") as f:
        return parse_terms(tomllib.load(f))


def apply_terms(
    text: str, terms: tuple[Term, ...], category: str, counts: MutableMapping[str, int]
) -> str:
    """字面比對（英文不分大小寫），長的詞先換；一次掃過。counts[category] 累加替換處數。"""
    if not text or not terms:
        return text
    lookup = _check_conflicts(terms)
    keys = sorted(lookup, key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(k) for k in keys), re.IGNORECASE)

    def sub(m: re.Match[str]) -> str:
        counts[category] = counts.get(category, 0) + 1
        return lookup[m.group().casefold()]

    return pattern.sub(sub, text)
