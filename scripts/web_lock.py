"""產生 web/lock.json：網頁版要放進網站的第三方檔案清單（版本、下載網址、雜湊）。

    uv run python scripts/web_lock.py

只有要升級版本時才跑；平常打包（scripts/build_web.py）只照 web/lock.json 下載並核對，
雜湊不對就停。Pyodide 內建套件的雜湊來自 Pyodide 自己的鎖檔，其餘來自 PyPI。
"""

from __future__ import annotations

import hashlib
import json
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "web" / "lock.json"
PYODIDE = "314.0.3"
CDN = f"https://cdn.jsdelivr.net/pyodide/v{PYODIDE}/full/"
CORE = (
    f"https://github.com/pyodide/pyodide/releases/download/{PYODIDE}/pyodide-core-{PYODIDE}.tar.bz2"
)
STLITE = "1.14.0"

# 網頁要載入的最上層套件（streamlit 與 stlite 的 wheel 由 stlite 自己帶）
ROOTS = (
    "altair anyio itsdangerous micropip numpy packaging pandas pdfplumber pillow protobuf pyarrow"
    " pyodide-http python-multipart starlette typing-extensions tzdata"
).split()
# Pyodide 沒有內建、從 PyPI 拿的：名稱 → (版本, import 名稱, 依賴)
PYPI = {
    "itsdangerous": ("2.2.0", ["itsdangerous"], []),
    "jsonschema-specifications": ("2025.9.1", ["jsonschema_specifications"], ["referencing"]),
    "pdfminer-six": ("20260107", ["pdfminer"], ["charset-normalizer", "cryptography"]),
    # pdfplumber 0.11.11 起要 Pillow 13，瀏覽器內建的是 12.2 → 停在 0.11.10
    "pdfplumber": ("0.11.10", ["pdfplumber"], ["pdfminer-six", "pillow", "pypdfium2"]),
    "pypdfium2": ("5.15.2", ["pypdfium2", "pypdfium2_raw"], []),
    "python-multipart": ("0.0.37", ["multipart", "python_multipart"], []),
}


def get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as r:
        return r.read()


def pypi_entry(name: str) -> dict:
    version, imports, depends = PYPI[name]
    files = json.loads(get(f"https://pypi.org/pypi/{name}/{version}/json"))["urls"]
    wheels = [f for f in files if f["filename"].endswith(("none-any.whl", "_wasm32.whl"))]
    if len(wheels) != 1:
        raise SystemExit(f"{name} {version}：應該只有一個可用的 wheel，找到 {len(wheels)} 個")
    return {
        "name": name,
        "version": version,
        "file_name": wheels[0]["filename"],
        "url": wheels[0]["url"],
        "sha256": wheels[0]["digests"]["sha256"],
        "imports": imports,
        "depends": depends,
        "install_dir": "site",
        "package_type": "package",
        "unvendored_tests": False,
    }


def main() -> int:
    upstream = json.loads(get(CDN + "pyodide-lock.json"))
    known = {k.replace("_", "-"): v for k, v in upstream["packages"].items()}
    packages: dict[str, dict] = {}
    todo = list(ROOTS)
    while todo:
        name = todo.pop().replace("_", "-")
        if name in packages:
            continue
        if name in PYPI:
            entry = pypi_entry(name)
        else:
            entry = {**known[name], "url": CDN + known[name]["file_name"]}
        entry["depends"] = [d.replace("_", "-") for d in entry["depends"]]
        packages[name] = entry
        todo += entry["depends"]
    meta = json.loads(get(f"https://registry.npmjs.org/@stlite/browser/{STLITE}"))
    lock = {
        "stlite": {
            "version": STLITE,
            "url": meta["dist"]["tarball"],
            "integrity": meta["dist"]["integrity"],
        },
        "pyodide": {
            "version": PYODIDE,
            "url": CORE,
            "sha256": hashlib.sha256(get(CORE)).hexdigest(),
            "info": upstream["info"],
        },
        "packages": dict(sorted(packages.items())),
    }
    OUT.write_text(json.dumps(lock, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"已寫入 {OUT.name}：{len(packages)} 個套件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
