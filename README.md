# 台股選股研究工作台

這是一個網頁版台股研究工具。前端是單頁 `index.html`，後端是 FastAPI `server.py`。

## 功能

- 個股分析：依短線、波段、長線取得股價、量能、法人與營收資料並產生規則分數。
- 個股透明化：顯示資料狀態、分數拆解與價格走勢圖。
- 每日 Top 10：從全市場近期股價資料篩選資金候選股，再進行完整評分，並顯示候選來源、量能倍數與資金熱度。
- Top 10 排除 ETF/ETN：排名只納入一般個股，排除 `00` 開頭或名稱含 ETF、ETN、債、期貨等標的。
- Gemini 摘要：有設定 Gemini API key 時，將規則分析整理成繁體中文摘要。

所有內容僅供研究參考，不構成投資建議。

## 介面

- 首頁只保留股票輸入、分析週期、個股分析、每日 Top 10 與結果區。
- 個股結果會顯示收盤價、研究分數、觀察支撐區、觀察壓力區、資料狀態、分數拆解、價格走勢、規則理由與 Gemini 摘要。
- Top 10 結果會顯示候選來源、排名、研究分數、量能倍數、日內漲跌、成交金額、資金熱度與分數拆解。

## 安裝

```bash
cd /Users/hao/Documents/stock
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 啟動

```bash
.venv/bin/uvicorn server:app --host 127.0.0.1 --port 8000
```

打開：

```text
http://127.0.0.1:8000
```

## 環境變數

```bash
export FINMIND_TOKEN="你的 FinMind token，可選"
export GEMINI_API_KEY="你的 Gemini API key，可選"
export GEMINI_MODEL="gemini-3.1-flash-lite"
```

沒有 `GEMINI_API_KEY` 時，個股分析仍會完成，只會回傳：

```text
未設定 Gemini API key，已略過 AI 摘要。
```

## API

```text
GET /api/analyze?id={股票名稱或代碼}&mode={short|swing|long}
GET /api/top10?mode={short|swing|long}&limit=10&candidate_limit=50
```

`mode` 說明：

- `short`：短線，近 30 日。
- `swing`：波段，近 90 日。
- `long`：長線，近 365 日。

## 資料與限制

- 資料來源為 FinMind API。
- `TaiwanStockPrice` 與 `TaiwanStockInfo` 是核心資料；若無法取得，API 會回傳錯誤。
- 法人與營收資料可能因 FinMind free level 或 Sponsor 權限限制而缺失；缺失時系統會略過該部分，不讓整個分析失敗。
- 若 FinMind free level 不開放全市場股價資料，Top 10 會改用大型高流動股備援名單逐檔抓真實資料。
- Top 10 會排除 ETF/ETN 類商品；個股分析仍可手動查詢 ETF。
- Gemini Free tier 可能將提交內容用於改善產品。請不要送入敏感資料，API key 只應放在後端環境變數。

## 驗證

```bash
python3 -m py_compile server.py
```

啟動後可測試：

```text
http://127.0.0.1:8000/api/analyze?id=2330&mode=short
http://127.0.0.1:8000/api/top10?mode=short&limit=10&candidate_limit=20
```
