-- 002_dual_market_dividend.sql — 台股＋美股、配息、費用來源
-- 不修改 001。init_db() 會在同一個交易內執行本檔並寫入 schema_version = 2。
-- 只用 ADD COLUMN（不重建資料表），M1 資料庫升級不會遺失既有資料。
--
-- fills.fx_to_twd 在 001 已存在（TWD 交易為 1；美股為成交日 USD→TWD 匯率，手動輸入）。

-- 每筆交易的配息總額（原幣，選填，預設 0）。換算台幣時用賣出那筆的匯率（暫定）。
ALTER TABLE trades ADD COLUMN dividend REAL NOT NULL DEFAULT 0 CHECK (dividend >= 0);

-- 費用來源：0 = 依 config/fees.toml 自動試算；1 = 使用者手動輸入（以對帳單為準）
ALTER TABLE fills ADD COLUMN fee_manual INTEGER NOT NULL DEFAULT 0 CHECK (fee_manual IN (0, 1));

-- M1 的台幣成交若匯率留空，補成 1
UPDATE fills SET fx_to_twd = 1 WHERE currency = 'TWD' AND fx_to_twd IS NULL;
