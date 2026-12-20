"""把純瀏覽器網頁版打包到 dist/web/（整個資料夾放到任何靜態網站就能用）。

    uv run python scripts/build_web.py                  # 打包（沒有匯率檔）
    uv run python scripts/build_web.py --fx 匯率.csv     # 連同 fetch_fx_cbc.py 抓的匯率一起放
    uv run python scripts/build_web.py --serve          # 打包後在 http://127.0.0.1:8597 打開

第三方檔案只照 web/lock.json 下載，雜湊不對就停；下載過的放在 ~/.cache/tj-web/。
只打包下面列出的程式檔，不會碰 data/。
"""

from __future__ import annotations

import argparse
import base64
import functools
import hashlib
import http.server
import io
import json
import shutil
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
DIST = ROOT / "dist" / "web"
CACHE = Path.home() / ".cache" / "tj-web"
CORE_FILES = ("pyodide.mjs", "pyodide.asm.mjs", "pyodide.asm.wasm", "python_stdlib.zip")
# 網頁用不到的模組不放進去（抓股價、資產組合、費率以外的設定都不需要）
APP_FILES = ("src/tj/**/*.py", "migrations/*.sql", "config/fees.toml", "scripts/demo.py")


def check(data: bytes, *, sha256: str | None = None, integrity: str | None = None) -> bool:
    """雜湊要相符；兩種都沒給就當作不符（不放行沒核對過的檔案）。"""
    if sha256:
        return hashlib.sha256(data).hexdigest() == sha256
    if integrity and integrity.startswith("sha512-"):
        return base64.b64encode(hashlib.sha512(data).digest()).decode() == integrity[7:]
    return False


def download(url: str, *, cache: Path = CACHE, **expect: str) -> bytes:
    path = cache / url.rsplit("/", 1)[1]
    if path.is_file():
        data = path.read_bytes()
        if check(data, **expect):
            return data
    with urllib.request.urlopen(url, timeout=300) as r:
        data = r.read()
    if not check(data, **expect):
        raise SystemExit(f"雜湊不符，停止打包：{path.name}")
    cache.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def tar_files(data: bytes, prefix: str) -> dict[str, bytes]:
    """讀出壓縮檔裡 prefix 底下的一般檔案（不解到磁碟；路徑可疑就停）。"""
    out = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        for m in t.getmembers():
            if not m.isfile() or not m.name.startswith(prefix):
                continue
            rel = m.name.removeprefix(prefix)
            if rel.startswith("/") or ".." in Path(rel).parts:
                raise SystemExit(f"壓縮檔路徑可疑：{m.name}")
            out[rel] = t.extractfile(m).read()
    return out


def pyodide_lock(lock: dict) -> bytes:
    """只含網頁用得到的套件的 Pyodide 鎖檔（Pyodide 載入時會再核對一次 sha256）。"""
    packages = {
        name: {k: v for k, v in p.items() if k != "url"} for name, p in lock["packages"].items()
    }
    return json.dumps({"info": lock["pyodide"]["info"], "packages": packages}).encode()


def app_zip(fx: Path | None) -> bytes:
    """本專案的程式（固定時間戳記，內容相同就產生相同的檔案）。"""
    files = {
        p.relative_to(ROOT).as_posix(): p.read_bytes()
        for pattern in APP_FILES
        for p in ROOT.glob(pattern)
        if p.is_file()
    }
    if fx is not None:
        files["fx/usd_twd_cbc.csv"] = fx.read_bytes()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(files):
            z.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), files[name])
    return buf.getvalue()


def build(out: Path = DIST, *, fx: Path | None = None) -> int:
    """打包到 out（先清空），回傳總位元組數。"""
    lock = json.loads((WEB / "lock.json").read_text("utf-8"))
    files: dict[str, bytes] = {}
    st = lock["stlite"]
    for rel, data in tar_files(
        download(st["url"], integrity=st["integrity"]), "package/build/"
    ).items():
        if not rel.endswith((".map", ".d.ts")):
            files[f"stlite/{rel}"] = data
    py = lock["pyodide"]
    core = tar_files(download(py["url"], sha256=py["sha256"]), "pyodide/")
    for name in CORE_FILES:
        files[f"pyodide/{name}"] = core[name]
    for p in lock["packages"].values():
        files[f"pyodide/{p['file_name']}"] = download(p["url"], sha256=p["sha256"])
    files["pyodide/pyodide-lock.json"] = pyodide_lock(lock)
    files["app.zip"] = app_zip(fx)
    files["main.py"] = (WEB / "main.py").read_bytes()
    files["boot.js"] = (WEB / "boot.js").read_bytes()
    files["THIRD_PARTY.txt"] = (WEB / "THIRD_PARTY.txt").read_bytes()
    files[".nojekyll"] = b""
    # 每次內容有變就換網址參數，避免瀏覽器拿到舊的程式配新的頁面
    version = hashlib.sha256(files["app.zip"] + files["main.py"] + files["boot.js"]).hexdigest()[
        :12
    ]
    html = (WEB / "index.html").read_text("utf-8")
    files["index.html"] = html.replace("__VERSION__", version).encode()

    if out.exists():
        shutil.rmtree(out)
    for rel, data in files.items():
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return sum(map(len, files.values()))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="打包純瀏覽器網頁版到 dist/web/")
    ap.add_argument("--fx", type=Path, help="fetch_fx_cbc.py 產生的匯率 CSV")
    ap.add_argument("--serve", action="store_true", help="打包後在本機打開")
    ap.add_argument("--port", type=int, default=8597)
    args = ap.parse_args(argv)
    if args.fx and not args.fx.is_file():
        print(f"找不到匯率檔：{args.fx}", file=sys.stderr)
        return 1
    size = build(fx=args.fx)
    print(f"已打包到 {DIST.relative_to(ROOT)}（{size / 1e6:.0f} MB）")
    if not args.fx:
        print("沒有放匯率檔：美元交易會顯示「沒算進台幣」")
    if args.serve:
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=DIST)
        print(f"打開 http://127.0.0.1:{args.port}")
        http.server.ThreadingHTTPServer(("127.0.0.1", args.port), handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
