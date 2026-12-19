-- 014_options.sql — 選擇權（IBKR Equity and Index Options），
-- 不修改 001～013，只新增欄位。
--
-- instruments.asset_type：選擇權記 'OPTION'（股票仍是 'STOCK'）。
-- multiplier：每口代表的股數，股票 1、選擇權通常 100；損益、市值、成本一律 數量 × 價格 × multiplier。
-- underlying／expiry（'YYYY-MM-DD'）／strike／put_call（'C'｜'P'）：選擇權才有，股票為 NULL。
-- 選擇權代號沿用 IBKR Trades 寫法（例 'NVDA 17DEC27 100 C'），抓價時才轉 OCC 代號。
-- daily_prices.source = 'ibkr_statement'：對帳單結束日的 IBKR 標價，yfinance 不得覆寫（程式控制）。
ALTER TABLE instruments ADD COLUMN multiplier REAL NOT NULL DEFAULT 1 CHECK (multiplier > 0);
ALTER TABLE instruments ADD COLUMN underlying TEXT;
ALTER TABLE instruments ADD COLUMN expiry TEXT;
ALTER TABLE instruments ADD COLUMN strike REAL;
ALTER TABLE instruments ADD COLUMN put_call TEXT CHECK (put_call IS NULL OR put_call IN ('C', 'P'));
