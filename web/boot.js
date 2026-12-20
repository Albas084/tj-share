// 啟動網頁版：先確定只有一個分頁在用，再載入 Python。全部檔案都來自同一個網站。
const version = new URL(import.meta.url).searchParams.get("v");
const here = (path) => new URL(path, document.baseURI).href;
const notice = document.getElementById("notice");
const say = (text) => {
  document.getElementById("notice-text").textContent = text;
  const retry = document.getElementById("retry");
  retry.hidden = false;
  retry.onclick = () => location.reload();
};

async function start() {
  // 請瀏覽器不要自動清掉資料（不一定會答應，所以畫面上仍提醒要下載備份）
  navigator.storage?.persist?.().catch(() => {});
  const { mount } = await import("./stlite/stlite.js");
  notice.hidden = true;
  mount(
    {
      entrypoint: "main.py",
      files: { "main.py": { url: here(`main.py?v=${version}`) } },
      archives: [{ url: here(`app.zip?v=${version}`), format: "zip" }],
      pyodideUrl: here("pyodide/pyodide.mjs"),
      // 版本與雜湊都在 pyodide/pyodide-lock.json，不查 PyPI
      prebuiltPackageNames: ["altair", "anyio", "itsdangerous", "numpy", "packaging", "pandas",
        "pdfplumber", "pillow", "protobuf", "pyarrow", "pyodide-http", "python-multipart",
        "starlette", "typing-extensions", "tzdata"],
      requirements: [],
      idbfsMountpoints: ["/tj-data"],
      streamlitConfig: {
        "browser.gatherUsageStats": false,
        "client.showErrorDetails": "none",
        "client.toolbarMode": "viewer",
      },
    },
    document.getElementById("root"),
  );
}

// 兩個分頁同時開會互相蓋掉對方的存檔 → 第二個分頁不啟動
if (!navigator.locks) {
  say("這個瀏覽器太舊，沒辦法保護存檔。請更新瀏覽器後再試。");
} else {
  navigator.locks.request("tj-journal", { ifAvailable: true }, async (lock) => {
    if (!lock) {
      say("交易日誌已經在另一個分頁打開了。為了不弄壞資料，一次只能開一個；關掉另一個再按下面的按鈕。");
      return;
    }
    try {
      await start();
    } catch {
      notice.hidden = false;
      say("載入失敗。請檢查網路後再試一次；已經存的資料不受影響。");
      return;
    }
    await new Promise(() => {}); // 鎖一直拿著，分頁關掉時瀏覽器自動放開
  });
}
