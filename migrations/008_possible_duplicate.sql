-- 008_possible_duplicate.sql — 交易列表「來源」與「可能重複」
-- 不修改 001～007。只新增欄位，不動既有資料。
--
-- 來源（手動／IBKR 匯入／元大匯入）不另存欄位：直接由 fills.source 判斷
--   （001 起每筆成交都有 source，匯入的交易只有匯入成交、手動交易只有 'manual'），
--   所以舊資料不需要回填，也不會和成交資料不一致。
-- trades.possible_duplicate：匯入對帳單時，和匯入成交「同帳戶、同日、同代號、同方向、同股數」的
--   手動交易標成 1；只是提醒，不會自動刪除。使用者確認不是重複後可清除（改回 0）。

ALTER TABLE trades ADD COLUMN possible_duplicate INTEGER NOT NULL DEFAULT 0
    CHECK (possible_duplicate IN (0, 1));
