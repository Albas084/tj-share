-- 007_split_adjust.sql — IBKR 分割／反向分割自動調整未平倉批次
-- 不修改 001～006。只新增欄位與表，不動既有資料。
--
-- import_cash_events.event_time：公司行動的對帳單當地時間 'YYYY-MM-DD HH:MM:SS'（Date/Time 欄），
--   用來判斷分割前／後的成交。舊資料是 NULL（退回只用 event_date）。
-- import_split_lots：每個分割套用到哪一筆開倉成交（fill），是「同一個公司行動只套用一次」的依據。
--   split_key = 'YYYY-MM-DD|代號|新:舊'（例 '2024-06-07|TMF|1:10'）。
--   部分平倉拆批時，新拆出的批次會繼承原批次的紀錄（inherited = 1），避免被重複調整。

ALTER TABLE import_cash_events ADD COLUMN event_time TEXT;

CREATE TABLE IF NOT EXISTS import_split_lots (
    id              INTEGER PRIMARY KEY,
    source          TEXT    NOT NULL,
    split_key       TEXT    NOT NULL,
    account_id      INTEGER NOT NULL REFERENCES accounts(id),
    fill_id         INTEGER NOT NULL REFERENCES fills(id) ON DELETE CASCADE,
    qty_before      REAL    NOT NULL,
    qty_after       REAL    NOT NULL,
    price_before    REAL    NOT NULL,
    price_after     REAL    NOT NULL,
    inherited       INTEGER NOT NULL DEFAULT 0,
    applied_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (split_key, fill_id)
);
CREATE INDEX IF NOT EXISTS idx_import_split_fill ON import_split_lots(fill_id);
