# 台股＋美股交易日誌（試用版）

匯入元大和 IBKR 的對帳單，看到**換成台幣的已實現損益、費用**，並檢討每一筆交易。

- 資料只留在你的電腦。沒有帳號、不回傳使用紀錄。
- 不下單、不連券商、不提供投資建議。
- 這是試用版：元大 PDF 和 IBKR CSV 的格式每個人可能不同，匯入失敗是可能發生的，請先用「預演」看結果。

## 網頁版（不用安裝）

**https://albas084.github.io/tj-share/**

用電腦的瀏覽器打開就能用，第一次要下載約 60 MB。在 Chromium 系列（Chrome、Edge）測過；Firefox、Safari 和手機還沒測。

- **對帳單、密碼和交易都不會上傳。** 程式在你的瀏覽器裡執行，網頁只准連自己的網站（用 CSP 擋掉其他連線）。
- 資料自動存在這個瀏覽器裡。清除瀏覽資料、換電腦或換瀏覽器就看不到，請在「備份與刪除」下載備份；備份檔沒有加密。
- 對帳單匯入完就丟掉，PDF 密碼不存。
- 「刪除全部資料」會清掉這個瀏覽器裡的交易、自動備份、費用報表和折扣。
- 一次只能開一個分頁，避免互相蓋掉存檔。
- 不要在共用的電腦上用：能用同一個瀏覽器的人就看得到。
- IBKR 的 Activity Statement 下載時格式選 CSV、語言選英文。

網頁版只有匯入、已實現損益和費用、抱幾天的比較；逐筆檢討、持股和資產成長要用下面的電腦版。網頁版下載的備份檔可以直接當電腦版的 `data/journal.db`。

自己打包：`uv run python scripts/build_web.py --fx data/fx/usd_twd_cbc.csv --serve`，再打開 http://127.0.0.1:8597 。整個 `dist/web/` 可以放到任何靜態網站。用到的第三方檔案列在 `web/lock.json`，雜湊不符就不打包。

## 安裝（電腦版）

需要 [uv](https://docs.astral.sh/uv/getting-started/installation/)（會自動下載 Python 3.14）。在這個資料夾打開終端機：

```
uv sync
```

## 先看示範畫面

不用匯入任何東西：

```
uv run python scripts/demo.py
```

瀏覽器打開 http://localhost:8501 。畫面上方會寫「示範資料」，裡面的價格、匯率、損益和大盤走勢全部是假的。看完在終端機按 `Ctrl+C` 結束。

## 用你自己的資料

### 1. 抓匯率（有美股才需要）

```
uv run python scripts/fetch_fx_cbc.py
```

### 2. 匯入對帳單

每次都**先預演**，確認筆數和金額沒問題，再加 `--commit` 真的寫入。寫入前會自動備份，同一份重複匯入不會重複記。

**元大**：證券電子綜合月對帳單 PDF。可以給一個檔案或整個資料夾。

```
uv run python scripts/import_yuanta.py 對帳單資料夾 --account 元大
uv run python scripts/import_yuanta.py 對帳單資料夾 --account 元大 --commit
```

會在終端機問 PDF 密碼，密碼不顯示也不存檔。

**IBKR**：Activity Statement，格式選 CSV。多個年份請放同一個資料夾一起匯入，買賣才配得起來。

```
uv run python scripts/import_ibkr.py 對帳單資料夾 --account IBKR
uv run python scripts/import_ibkr.py 對帳單資料夾 --account IBKR --commit
```

`--account` 是你自己取的名稱，**不要填帳號**。

### 3. 抓股價（要看未實現損益和資產成長才需要）

```
uv run python scripts/fetch_prices.py
```

### 4. 打開畫面

```
uv run streamlit run app/Home.py
```

## 費用

匯入的交易用對帳單上的實際費用。只有**手動輸入**的交易才會試算，請先改 `config/fees.toml`：

- 元大：`fee_discount` 預設 1.0（不打折），改成你的折扣，例如六折填 0.6。
- IBKR：預設是 Pro Tiered 的估計值，不是官方現值，以你的對帳單為準。

## 會連到哪裡

只有你執行下面兩個指令時才會連網，打開畫面和匯入都不會：

| 指令 | 連到 | 送出什麼 |
|---|---|---|
| `fetch_fx_cbc.py` | 中央銀行網站 | 只讀網頁，不送你的資料 |
| `fetch_prices.py` | Yahoo Finance | **你持有過的股票代號**和日期區間；不含股數和金額 |

安裝時 `uv` 會從網路下載 Python 和套件。

## 資料放在哪裡、怎麼刪除

全部在這個資料夾的 `data/`：

- `data/journal.db`：你的交易。
- `data/backups/`：自動備份。
- `data/imports/yuanta/.cache/`：元大對帳單解開後的內容（**沒有加密**，讓你下次不用再輸入密碼；不想留就在匯入時加 `--no-cache`）。
- `data/fx/`：匯率。
- `data/demo/`：示範資料。

**刪掉整個 `data/` 資料夾，就刪除全部資料**，包括備份，無法復原。

## 損益怎麼算

- 先進先出配對買賣。淨損益 = 賣出金額 − 買進金額 − 手續費 − 稅。
- 台幣損益：買進和賣出各用成交當天的匯率，所以包含匯差。假日沿用前一個營業日。
- 報酬率 = 淨損益 ÷（買進金額 + 買進費用），分成不含息和含息兩種。
- 只支援股票、ETF 和 IBKR 選擇權；其他券商還不支援。

## 開發

```
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

測試只用合成資料。請不要把對帳單、`data/` 或 `.env` 放進 git。

## 授權

MIT，全文在 [LICENSE](LICENSE)。網頁版用到的第三方套件各有自己的授權，列在 `web/THIRD_PARTY.txt`。
