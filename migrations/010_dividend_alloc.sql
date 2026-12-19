-- 010_dividend_alloc.sql — IBKR 股利／預扣稅依除息日持股分配到交易
-- 不修改 001～009。只新增欄位與表，不動既有資料。
--
-- trades.dividend_tax：預扣稅（原幣，正數 = 被扣的稅；退稅會讓它變小）。與 trades.dividend 分開，
--   不從股利扣掉，報表可分別看。
-- import_cash_events.ex_date：除息日 'YYYY-MM-DD'。匯入時只有對帳單有除息日欄才填；
--   分配時依序取 對帳單欄位 → 描述解析 → 付款日（event_date），結果寫回 ex_date／ex_date_source。
-- import_cash_events.ex_date_source：'COLUMN'｜'DESCRIPTION'｜'DIVIDEND'（預扣稅沿用同日股利的除息日）｜
--   'PAYMENT'（找不到除息日，用付款日，摘要 ⚠）。
-- import_cash_events.allocated_at：已分配時間；非 NULL = 這筆股利／預扣稅已分配過，重複匯入不再分配。
--   找不到持股的維持 NULL，下次匯入或執行分配時會再試。
-- import_dividend_allocations：每筆現金事件分到哪一筆交易、用多少股數、分到多少金額（帶正負號的原始金額）。
--   部分平倉拆批時，新批次繼承對應比例（inherited = 1）。

ALTER TABLE trades ADD COLUMN dividend_tax REAL NOT NULL DEFAULT 0;
ALTER TABLE import_cash_events ADD COLUMN ex_date TEXT;
ALTER TABLE import_cash_events ADD COLUMN ex_date_source TEXT;
ALTER TABLE import_cash_events ADD COLUMN allocated_at TEXT;

CREATE TABLE IF NOT EXISTS import_dividend_allocations (
    id              INTEGER PRIMARY KEY,
    cash_event_id   INTEGER NOT NULL REFERENCES import_cash_events(id),
    trade_id        INTEGER NOT NULL REFERENCES trades(id) ON DELETE CASCADE,
    quantity        REAL    NOT NULL,
    amount          REAL    NOT NULL,
    inherited       INTEGER NOT NULL DEFAULT 0,
    allocated_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (cash_event_id, trade_id)
);
CREATE INDEX IF NOT EXISTS idx_import_div_trade ON import_dividend_allocations(trade_id);
