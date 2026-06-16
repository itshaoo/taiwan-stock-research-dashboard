from __future__ import annotations

import os
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse


APP_DIR = Path(__file__).resolve().parent
FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
TOP10_CACHE_SECONDS = 60 * 30
TOP10_DEFAULT_CANDIDATE_LIMIT = 50
GEMINI_DEFAULT_MODEL = "gemini-3.1-flash-lite"
FREE_LEVEL_MARKERS = (
    "your level is free",
    "please update your user level",
    "sponsor",
)

app = FastAPI(title="Web Taiwan Stock Selection API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

_top10_cache: dict[tuple[str, int, int], tuple[float, dict[str, Any]]] = {}


class StockResolver:
    def __init__(self) -> None:
        self._stocks: list[dict[str, str]] | None = None

    def resolve(self, query: str) -> dict[str, str]:
        value = query.strip()
        if not value:
            raise HTTPException(status_code=400, detail="請輸入股票名稱或代碼。")

        stocks = self.all_stocks()
        exact_id = [stock for stock in stocks if stock["stock_id"] == value]
        if exact_id:
            return exact_id[0]

        exact_name = [stock for stock in stocks if stock["stock_name"] == value]
        if exact_name:
            return exact_name[0]

        partial = [stock for stock in stocks if value in stock["stock_name"]]
        if len(partial) == 1:
            return partial[0]
        if len(partial) > 1:
            names = "、".join(f'{stock["stock_name"]}({stock["stock_id"]})' for stock in partial[:10])
            raise HTTPException(status_code=400, detail=f"股票名稱符合多筆：{names}，請輸入更精確的名稱或代碼。")

        raise HTTPException(status_code=404, detail="找不到股票名稱或代碼。")

    def all_stocks(self) -> list[dict[str, str]]:
        if self._stocks is not None:
            return self._stocks

        data = finmind("TaiwanStockInfo")
        stocks: list[dict[str, str]] = []
        for item in data:
            stock_id = str(item.get("stock_id") or "").strip()
            stock_name = str(item.get("stock_name") or "").strip()
            if stock_id and stock_name and stock_id.isdigit():
                stocks.append({"stock_id": stock_id, "stock_name": stock_name})

        if not stocks:
            raise HTTPException(status_code=502, detail="台股總覽資料為空。")

        self._stocks = stocks
        return stocks


resolver = StockResolver()


@app.get("/")
def index() -> FileResponse:
    return FileResponse(APP_DIR / "index.html")


@app.get("/api/analyze")
def analyze(
    id: str = Query(..., description="股票名稱或代碼"),
    mode: str = Query("short", description="short, swing, or long"),
) -> dict[str, Any]:
    stock = resolver.resolve(id)
    daily, institutional, revenue = load_stock_data(stock["stock_id"], mode)
    result = score_stock(daily, institutional, revenue)
    result["ai_summary"] = gemini_summary(stock, mode, result)
    return {"stock_id": stock["stock_id"], "stock_name": stock["stock_name"], "mode": mode, "result": result}


@app.get("/api/foreign-alert")
def foreign_alert(
    id: str = Query(..., description="股票名稱或代碼"),
    mode: str = Query("short", description="short, swing, or long"),
) -> dict[str, Any]:
    stock = resolver.resolve(id)
    start = mode_start(mode).isoformat()
    end = date.today().isoformat()
    institutional = finmind_optional(
        "TaiwanStockInstitutionalInvestorsBuySell",
        data_id=stock["stock_id"],
        start_date=start,
        end_date=end,
    )
    return {
        "stock_id": stock["stock_id"],
        "stock_name": stock["stock_name"],
        "mode": mode,
        "foreign": foreign_summary(institutional),
    }


@app.get("/api/top10")
def top10(
    mode: str = Query("short", description="short, swing, or long"),
    limit: int = Query(10, ge=1, le=50),
    candidate_limit: int = Query(TOP10_DEFAULT_CANDIDATE_LIMIT, ge=10, le=200),
) -> dict[str, Any]:
    mode_start(mode)
    candidate_limit = max(candidate_limit, limit)
    cache_key = (mode, limit, candidate_limit)
    cached = _top10_cache.get(cache_key)
    if cached and time.time() - cached[0] < TOP10_CACHE_SECONDS:
        return cached[1]

    start = mode_start(mode).isoformat()
    end = date.today().isoformat()
    stocks: list[dict[str, Any]] = []

    for candidate in top10_candidates(candidate_limit):
        stock_id = candidate["stock_id"]
        institutional = finmind_optional(
            "TaiwanStockInstitutionalInvestorsBuySell",
            data_id=stock_id,
            start_date=start,
            end_date=end,
        )
        revenue = finmind_optional("TaiwanStockMonthRevenue", data_id=stock_id, start_date=start, end_date=end)
        result = score_stock(candidate["daily"], institutional, revenue)
        foreign = foreign_summary(institutional)
        stocks.append(
            {
                "stock_id": stock_id,
                "stock_name": candidate["stock_name"],
                **result,
                "foreign_alert": foreign["alert"],
                "foreign_message": foreign["message"],
                "_trading_money": candidate["trading_money"],
                "_candidate_source": candidate["candidate_source"],
                "capital_score": round(candidate["capital_score"], 2),
                "trading_money": round(candidate["trading_money"], 2),
                "volume_ratio": round(candidate["volume_ratio"], 2),
                "intraday_change": round(candidate["intraday_change"] * 100, 2),
            }
        )

    stocks = sorted(
        stocks,
        key=lambda item: (item["score"], item["foreign_alert"], item["_trading_money"]),
        reverse=True,
    )[:limit]
    candidate_source = stocks[0].get("_candidate_source") if stocks else "unknown"
    for stock in stocks:
        stock.pop("_trading_money", None)
        stock.pop("_candidate_source", None)
        stock.pop("ai_summary", None)

    response = {
        "mode": mode,
        "start": start,
        "end": end,
        "candidate_source": candidate_source or "unknown",
        "stocks": stocks,
    }
    _top10_cache[cache_key] = (time.time(), response)
    return response


def finmind(dataset: str, **params: str) -> list[dict[str, Any]]:
    query = {"dataset": dataset, **params}
    token = os.getenv("FINMIND_TOKEN")
    if token:
        query["token"] = token

    try:
        response = requests.get(FINMIND_URL, params=query, timeout=30)
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"FinMind 資料 API 連線失敗：{exc}") from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=f"FinMind 回傳非 JSON 格式（HTTP {response.status_code}）。") from exc

    message = str(payload.get("msg") or payload.get("message") or payload.get("detail") or "")
    if response.status_code in (401, 403) and "token" in message.lower():
        raise HTTPException(status_code=401, detail="FinMind token 無效或未授權。")
    if looks_like_free_level(message):
        raise HTTPException(status_code=402, detail=f"FinMind 資料集 {dataset} 需要升級帳號或 Sponsor 權限。")
    if response.status_code == 429 or "rate limit" in message.lower() or "too many" in message.lower():
        raise HTTPException(status_code=429, detail="FinMind 請求過於頻繁，請稍後再試或設定 FINMIND_TOKEN。")

    try:
        response.raise_for_status()
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"FinMind 資料 API 錯誤：{message or exc}") from exc

    status = payload.get("status")
    if status not in (200, "200", None):
        if looks_like_free_level(message):
            raise HTTPException(status_code=402, detail=f"FinMind 資料集 {dataset} 需要升級帳號或 Sponsor 權限。")
        raise HTTPException(status_code=502, detail=message or "FinMind 回傳錯誤。")

    data = payload.get("data")
    if not isinstance(data, list):
        raise HTTPException(status_code=502, detail="FinMind 回傳格式錯誤。")
    if not data:
        raise HTTPException(status_code=404, detail=f"{dataset} 沒有資料。")
    return data


def finmind_optional(dataset: str, **params: str) -> list[dict[str, Any]]:
    try:
        return finmind(dataset, **params)
    except HTTPException as exc:
        if exc.status_code in (402, 404):
            return []
        raise


def looks_like_free_level(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in FREE_LEVEL_MARKERS)


def mode_start(mode: str) -> date:
    today = date.today()
    if mode == "short":
        return today - timedelta(days=30)
    if mode == "swing":
        return today - timedelta(days=90)
    if mode == "long":
        return today - timedelta(days=365)
    raise HTTPException(status_code=400, detail="分析模式只能是 short、swing 或 long。")


def load_stock_data(stock_id: str, mode: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    start = mode_start(mode).isoformat()
    end = date.today().isoformat()
    daily = finmind("TaiwanStockPrice", data_id=stock_id, start_date=start, end_date=end)
    institutional = finmind_optional(
        "TaiwanStockInstitutionalInvestorsBuySell",
        data_id=stock_id,
        start_date=start,
        end_date=end,
    )
    revenue = finmind_optional("TaiwanStockMonthRevenue", data_id=stock_id, start_date=start, end_date=end)
    return daily, institutional, revenue


def score_stock(
    daily: list[dict[str, Any]],
    institutional: list[dict[str, Any]],
    revenue: list[dict[str, Any]],
) -> dict[str, Any]:
    ordered = sorted(daily, key=lambda item: item.get("date", ""))
    latest = ordered[-1]
    close_price = number(latest.get("close"))
    open_price = number(latest.get("open"))
    high_price = number(latest.get("max"))
    low_price = number(latest.get("min"))

    technical_score, technical_reasons = score_technical(ordered)
    chip_score, chip_reasons = score_chip(institutional)
    basic_score, basic_reasons = score_basic(revenue)
    score = min(100, technical_score + chip_score + basic_score)

    return {
        "price": close_price,
        "open": open_price,
        "high": high_price,
        "low": low_price,
        "score": score,
        "suggestion": suggestion_for_score(score),
        "buy_zone": round(close_price * 0.97, 2),
        "sell_zone": round(close_price * 1.08, 2),
        "reasons": chip_reasons + basic_reasons + technical_reasons or ["資料已取得，但未觸發明確加分訊號。"],
        "technical_reasons": technical_reasons,
        "chip_reasons": chip_reasons,
        "basic_reasons": basic_reasons,
        "data_points": len(ordered),
        "score_breakdown": {
            "technical": technical_score,
            "chip": chip_score,
            "basic": basic_score,
        },
        "data_status": {
            "price": {"available": True, "count": len(ordered)},
            "institutional": {"available": bool(institutional), "count": len(institutional)},
            "revenue": {"available": bool(revenue), "count": len(revenue)},
        },
        "price_history": price_history(ordered),
    }


def score_technical(daily: list[dict[str, Any]]) -> tuple[int, list[str]]:
    if not daily:
        return 0, []

    latest = daily[-1]
    close_price = number(latest.get("close"))
    open_price = number(latest.get("open"))
    high_price = number(latest.get("max"))
    low_price = number(latest.get("min"))
    closes = [number(item.get("close")) for item in daily if number(item.get("close")) > 0]
    score = 0
    reasons: list[str] = []

    if close_price > open_price > 0:
        score += 15
        reasons.append("收盤價高於開盤價，短線轉強")

    if len(closes) >= 5 and close_price > average(closes[-5:]):
        score += 10
        reasons.append("站上 5 日均線")

    if len(closes) >= 20 and average(closes[-5:]) > average(closes[-20:]):
        score += 10
        reasons.append("短均線高於月均線，均線偏多")

    if close_price > 0 and (high_price - low_price) / close_price > 0.03:
        score += 10
        reasons.append("日內波動放大，有資金進出跡象")

    latest_volume = first_number(latest, ["Trading_Volume", "trading_volume"])
    recent_volumes = [first_number(item, ["Trading_Volume", "trading_volume"]) for item in daily[-6:-1]]
    avg_volume = average([value for value in recent_volumes if value > 0])
    if latest_volume > 0 and avg_volume > 0 and latest_volume > avg_volume * 1.2:
        score += 10
        reasons.append("成交量較近 5 日均量放大")

    return score, reasons


def score_chip(institutional: list[dict[str, Any]]) -> tuple[int, list[str]]:
    summary = foreign_summary(institutional)
    if summary["buy_days"] >= 2 and summary["net_buy"] > 0:
        return 25, ["外資近 3 日偏買方"]
    if summary["net_buy"] > 0:
        return 10, ["外資近 3 日合計買超"]
    return 0, []


def score_basic(revenue: list[dict[str, Any]]) -> tuple[int, list[str]]:
    if not revenue:
        return 0, []

    ordered = sorted(revenue, key=lambda item: item.get("date", ""))
    latest = ordered[-1]
    latest_revenue = number(latest.get("revenue"))
    previous = [number(item.get("revenue")) for item in ordered[-4:-1]]
    previous_average = average([value for value in previous if value > 0])
    score = 0
    reasons: list[str] = []

    if latest_revenue > 0 and previous_average > 0 and latest_revenue > previous_average:
        score += 15
        reasons.append("最新月營收高於近 3 月平均")

    latest_month = str(latest.get("date") or "")[-5:]
    same_month_history = [
        item for item in ordered[:-1] if str(item.get("date") or "").endswith(latest_month)
    ]
    if same_month_history:
        last_year_revenue = number(same_month_history[-1].get("revenue"))
        if last_year_revenue > 0 and latest_revenue > last_year_revenue:
            score += 10
            reasons.append("營收年增")

    return score, reasons


def foreign_summary(institutional: list[dict[str, Any]]) -> dict[str, Any]:
    by_date: dict[str, float] = {}
    for item in institutional:
        investor_name = str(item.get("name") or item.get("institutional_investor") or "")
        if "外資" not in investor_name and "Foreign" not in investor_name:
            continue

        trade_date = str(item.get("date") or "")
        buy = number(item.get("buy"))
        sell = number(item.get("sell"))
        net_buy = number(item.get("buy_sell"), buy - sell)
        by_date[trade_date] = by_date.get(trade_date, 0) + net_buy

    recent = [by_date[key] for key in sorted(by_date.keys())[-3:]]
    buy_days = sum(1 for value in recent if value > 0)
    net_buy = int(sum(recent))
    alert = buy_days >= 2 and net_buy > 0
    return {
        "alert": alert,
        "buy_days": buy_days,
        "net_buy": net_buy,
        "message": f"近 3 日外資買超 {buy_days} 天，合計 {net_buy:,} 股",
    }


def top10_candidates(candidate_limit: int) -> list[dict[str, Any]]:
    stock_names = {
        stock["stock_id"]: stock["stock_name"]
        for stock in resolver.all_stocks()
        if is_top10_eligible_stock(stock["stock_id"], stock["stock_name"])
    }
    start = (date.today() - timedelta(days=35)).isoformat()
    end = date.today().isoformat()
    try:
        market_daily = finmind("TaiwanStockPrice", start_date=start, end_date=end)
    except HTTPException as exc:
        if exc.status_code == 402:
            return liquid_stock_candidates(stock_names, start, end, candidate_limit)
        raise
    daily_by_stock: dict[str, list[dict[str, Any]]] = {}

    for item in market_daily:
        stock_id = str(item.get("stock_id") or "").strip()
        if stock_id in stock_names:
            daily_by_stock.setdefault(stock_id, []).append(item)

    candidates: list[dict[str, Any]] = []
    for stock_id, daily in daily_by_stock.items():
        ordered = sorted(daily, key=lambda item: item.get("date", ""))
        if not ordered:
            continue

        latest = ordered[-1]
        close_price = number(latest.get("close"))
        open_price = number(latest.get("open"))
        trading_money = first_number(latest, ["Trading_money", "trading_money"])
        latest_volume = first_number(latest, ["Trading_Volume", "trading_volume"])
        volume_window = [first_number(item, ["Trading_Volume", "trading_volume"]) for item in ordered[-20:]]
        avg_volume = average([value for value in volume_window if value > 0])
        volume_ratio = latest_volume / avg_volume if avg_volume > 0 else 0
        intraday_change = (close_price - open_price) / open_price if open_price > 0 else 0

        if close_price <= 0 or trading_money <= 0:
            continue

        capital_score = trading_money * (1 + min(volume_ratio, 5) * 0.08)
        if close_price > open_price:
            capital_score *= 1.1
        if intraday_change > 0:
            capital_score *= 1 + min(intraday_change, 0.07)

        candidates.append(
            {
                "stock_id": stock_id,
                "stock_name": stock_names[stock_id],
                "daily": ordered,
                "capital_score": capital_score,
                "trading_money": trading_money,
                "volume_ratio": volume_ratio,
                "intraday_change": intraday_change,
                "candidate_source": "全市場資金候選",
            }
        )

    if not candidates:
        raise HTTPException(status_code=404, detail="無法從全市場股價資料篩選候選股。")

    return sorted(candidates, key=lambda item: item["capital_score"], reverse=True)[:candidate_limit]


def liquid_stock_candidates(
    stock_names: dict[str, str],
    start: str,
    end: str,
    candidate_limit: int,
) -> list[dict[str, Any]]:
    liquid_ids = [
        "2330",
        "2317",
        "2454",
        "2308",
        "2382",
        "2412",
        "2881",
        "2882",
        "2891",
        "2303",
        "3711",
        "2603",
        "1303",
        "2002",
        "3008",
        "1216",
        "5871",
        "5880",
        "3045",
        "1590",
    ]
    candidates: list[dict[str, Any]] = []
    for stock_id in liquid_ids[:candidate_limit]:
        if stock_id not in stock_names:
            continue
        try:
            daily = finmind("TaiwanStockPrice", data_id=stock_id, start_date=start, end_date=end)
        except HTTPException:
            continue

        ordered = sorted(daily, key=lambda item: item.get("date", ""))
        if not ordered:
            continue
        latest = ordered[-1]
        close_price = number(latest.get("close"))
        open_price = number(latest.get("open"))
        trading_money = first_number(latest, ["Trading_money", "trading_money"])
        latest_volume = first_number(latest, ["Trading_Volume", "trading_volume"])
        volume_window = [first_number(item, ["Trading_Volume", "trading_volume"]) for item in ordered[-20:]]
        avg_volume = average([value for value in volume_window if value > 0])
        volume_ratio = latest_volume / avg_volume if avg_volume > 0 else 0
        intraday_change = (close_price - open_price) / open_price if open_price > 0 else 0
        capital_score = trading_money or close_price * latest_volume
        capital_score *= 1 + min(volume_ratio, 5) * 0.08
        if intraday_change > 0:
            capital_score *= 1 + min(intraday_change, 0.07)

        candidates.append(
            {
                "stock_id": stock_id,
                "stock_name": stock_names[stock_id],
                "daily": ordered,
                "capital_score": capital_score,
                "trading_money": trading_money,
                "volume_ratio": volume_ratio,
                "intraday_change": intraday_change,
                "candidate_source": "大型高流動股備援",
            }
        )

    if not candidates:
        raise HTTPException(status_code=404, detail="FinMind free level 無法取得全市場資料，也無法取得大型股候選資料。")
    return sorted(candidates, key=lambda item: item["capital_score"], reverse=True)


def is_top10_eligible_stock(stock_id: str, stock_name: str) -> bool:
    normalized_id = stock_id.strip()
    normalized_name = stock_name.strip().upper()
    if not normalized_id.isdigit():
        return False
    if normalized_id.startswith("00"):
        return False
    excluded_name_markers = ("ETF", "ETN", "指數投資證券", "債", "期貨")
    return not any(marker in normalized_name for marker in excluded_name_markers)


def gemini_summary(stock: dict[str, str], mode: str, result: dict[str, Any]) -> str:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return "未設定 Gemini API key，已略過 AI 摘要。"

    model = os.getenv("GEMINI_MODEL", GEMINI_DEFAULT_MODEL)
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    prompt = (
        "請用繁體中文，用台股研究助理口吻整理以下規則分析結果。"
        "請避免承諾獲利，明確提醒僅供研究參考，不構成投資建議。"
        "分析週期中的 short 代表短線，不代表做空或空方。"
        f"\n股票：{stock['stock_name']}({stock['stock_id']})"
        f"\n分析週期：{mode_label(mode)}"
        f"\n價格：{result['price']}"
        f"\n分數：{result['score']}"
        f"\n參考訊號：{result['suggestion']}"
        f"\n理由：{'、'.join(result['reasons'])}"
    )

    try:
        response = requests.post(
            url,
            params={"key": api_key},
            json={"contents": [{"parts": [{"text": prompt}]}]},
            timeout=45,
        )
        response.raise_for_status()
        payload = response.json()
    except requests.RequestException as exc:
        return f"Gemini API 呼叫失敗：{exc}"
    except ValueError:
        return "Gemini API 回傳格式無法解析。"

    return extract_gemini_text(payload) or "Gemini API 已回應，但沒有文字內容。"


def extract_gemini_text(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    for candidate in payload.get("candidates", []):
        content = candidate.get("content") or {}
        for part in content.get("parts", []):
            text = part.get("text")
            if text:
                parts.append(str(text))
    return "\n".join(parts).strip()


def price_history(daily: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "date": str(item.get("date") or ""),
            "close": number(item.get("close")),
            "volume": first_number(item, ["Trading_Volume", "trading_volume"]),
        }
        for item in daily
        if number(item.get("close")) > 0
    ]


def suggestion_for_score(score: int) -> str:
    if score >= 75:
        return "偏多觀察"
    if score >= 50:
        return "中性觀察"
    return "保守觀察"


def mode_label(mode: str) -> str:
    return {
        "short": "短線",
        "swing": "波段",
        "long": "長線",
    }.get(mode, mode)


def first_number(item: dict[str, Any], keys: list[str], default: float = 0) -> float:
    for key in keys:
        value = number(item.get(key), default=None)
        if value is not None:
            return value
    return default


def number(value: Any, default: float | None = 0) -> float:
    try:
        if value in ("", None):
            if default is None:
                return None  # type: ignore[return-value]
            return default
        return float(value)
    except (TypeError, ValueError):
        if default is None:
            return None  # type: ignore[return-value]
        return default


def average(values: list[float]) -> float:
    if not values:
        return 0
    return sum(values) / len(values)
