-- 009_fx_source.sql — 成交匯率來源
-- 不修改 001～008。只新增可為空的欄位，不動既有資料。
--
-- fills.fx_source：NULL = 手動輸入（或舊資料）；'CBC' = 成交當地日期的央行收盤匯率；
--   'CBC_CARRIED' = 當天沒有資料（假日、休市），沿用前一個有值的營業日。
-- fills.fx_date：實際採用的匯率日期（YYYY-MM-DD）；手動輸入為 NULL。

ALTER TABLE fills ADD COLUMN fx_source TEXT;
ALTER TABLE fills ADD COLUMN fx_date TEXT;
