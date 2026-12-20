"""打包腳本：雜湊不符要停、不打包個人資料（不連網）。"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_web  # noqa: E402

DATA = b"file"
SHA256 = hashlib.sha256(DATA).hexdigest()
SHA512 = "sha512-" + base64.b64encode(hashlib.sha512(DATA).digest()).decode()


def test_check():
    assert build_web.check(DATA, sha256=SHA256)
    assert build_web.check(DATA, integrity=SHA512)
    assert not build_web.check(b"other", sha256=SHA256)
    assert not build_web.check(b"other", integrity=SHA512)
    assert not build_web.check(DATA)  # 沒給雜湊就不放行


def test_download_stops_on_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(
        build_web.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b"tampered")
    )
    with pytest.raises(SystemExit, match="雜湊不符"):
        build_web.download("https://example.com/a.whl", cache=tmp_path, sha256=SHA256)
    assert list(tmp_path.iterdir()) == []


def test_download_ignores_tampered_cache(tmp_path, monkeypatch):
    (tmp_path / "a.whl").write_bytes(b"tampered")
    monkeypatch.setattr(build_web.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(DATA))
    assert build_web.download("https://example.com/a.whl", cache=tmp_path, sha256=SHA256) == DATA
    assert (tmp_path / "a.whl").read_bytes() == DATA


def test_tar_rejects_path_escape():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo("package/../../evil")
        info.size = len(DATA)
        t.addfile(info, io.BytesIO(DATA))
    with pytest.raises(SystemExit, match="路徑可疑"):
        build_web.tar_files(buf.getvalue(), "package/")


def test_app_zip_has_only_program_files(tmp_path):
    fx = tmp_path / "fx.csv"
    fx.write_text("date,usd_twd\n", "utf-8")
    data = build_web.app_zip(fx)
    assert data == build_web.app_zip(fx)  # 內容相同就產生相同的檔案
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert "src/tj/web_app.py" in names and "fx/usd_twd_cbc.csv" in names
    allowed = re.compile(
        r"src/tj/[\w/]+\.py|migrations/\w+\.sql|config/fees\.toml|scripts/demo\.py|fx/usd_twd_cbc\.csv"
    )
    assert [n for n in names if not allowed.fullmatch(n)] == []


def test_lock_pins_every_file():
    lock = json.loads((ROOT / "web" / "lock.json").read_text("utf-8"))
    items = [lock["pyodide"], *lock["packages"].values()]
    assert all(re.fullmatch(r"[0-9a-f]{64}", p["sha256"]) for p in items)
    assert lock["stlite"]["integrity"].startswith("sha512-")
    assert all(p["url"].startswith("https://") for p in [*items, lock["stlite"]])


def test_page_allows_only_own_site():
    html = (ROOT / "web" / "index.html").read_text("utf-8")
    csp = re.search(r'Content-Security-Policy" content="([^"]+)"', html).group(1)
    rules = dict(part.strip().split(" ", 1) for part in csp.split(";"))
    assert rules["default-src"] == "'none'"
    assert rules["connect-src"] == "'self'"
    assert rules["form-action"] == "'none'"
    assert "http" not in csp and "*" not in csp and "'unsafe-eval'" not in csp
