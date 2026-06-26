from __future__ import annotations

import os
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from math import exp, log, sqrt, tanh
from pathlib import Path
from typing import Any

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse


APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / ".data"
PREDICTION_DB_PATH = DATA_DIR / "predictions.db"
FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
TOP10_CACHE_SECONDS = 60 * 30
PRICE_CACHE_SECONDS = 60 * 60
TOP10_DEFAULT_CANDIDATE_LIMIT = 50
GEMINI_DEFAULT_MODEL = "gemini-3.1-flash-lite"
MODEL_VERSION = "trend-v2.1"
MODE_CONFIG = {
    "short": {
        "history_days": 365,
        "forecast_days": 30,
        "forecast_sessions": 22,
        "lookback_sessions": 120,
        "momentum_windows": (5, 20, 60),
        "momentum_weights": (0.45, 0.35, 0.20),
        "max_change": 0.20,
        "trend_shrink": 0.75,
        "score_weights": {"technical": 0.55, "chip": 0.35, "basic": 0.10},
        "chip_days": 5,
    },
    "swing": {
        "history_days": 730,
        "forecast_days": 90,
        "forecast_sessions": 65,
        "lookback_sessions": 180,
        "momentum_windows": (20, 60, 120),
        "momentum_weights": (0.35, 0.40, 0.25),
        "max_change": 0.30,
        "trend_shrink": 0.55,
        "score_weights": {"technical": 0.45, "chip": 0.30, "basic": 0.25},
        "chip_days": 10,
    },
    "long": {
        "history_days": 1825,
        "forecast_days": 365,
        "forecast_sessions": 260,
        "lookback_sessions": 260,
        "momentum_windows": (60, 120, 240),
        "momentum_weights": (0.20, 0.35, 0.45),
        "max_change": 0.45,
        "trend_shrink": 0.35,
        "score_weights": {"technical": 0.25, "chip": 0.15, "basic": 0.60},
        "chip_days": 20,
    },
}
FREE_LEVEL_MARKERS = (
    "your level is free",
    "please update your user level",
    "sponsor",
)
DEFAULT_STOCK_NAMES = {
    "2330": "台積電",
    "2317": "鴻海",
    "2454": "聯發科",
    "2308": "台達電",
    "2382": "廣達",
    "2412": "中華電",
    "2881": "富邦金",
    "2882": "國泰金",
    "2891": "中信金",
    "2303": "聯電",
    "3711": "日月光投控",
    "2603": "長榮",
    "1303": "南亞",
    "2002": "中鋼",
    "3008": "大立光",
    "1216": "統一",
    "5871": "中租-KY",
    "5880": "合庫金",
    "3045": "台灣大",
    "1590": "亞德客-KY",
}

app = FastAPI(title="Web Taiwan Stock Selection API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

_top10_cache: dict[tuple[str, int, int], tuple[float, dict[str, Any]]] = {}
_price_cache: dict[tuple[str, str, str, bool], tuple[float, list[dict[str, Any]], str]] = {}


class StockResolver:
    def __init__(self) -> None:
        self._stocks: list[dict[str, str]] | None = None

    def resolve(self, query: str) -> dict[str, str]:
        value = query.strip()
        if not value:
            raise HTTPException(status_code=400, detail="請輸入股票名稱或代碼。")

        if value.isdigit():
            return {
                "stock_id": value,
                "stock_name": DEFAULT_STOCK_NAMES.get(value, value),
            }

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

        try:
            data = finmind("TaiwanStockInfo")
        except HTTPException as exc:
            if exc.status_code == 503:
                return [{"stock_id": stock_id, "stock_name": name} for stock_id, name in DEFAULT_STOCK_NAMES.items()]
            raise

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
    daily, institutional, revenue, price_source = load_stock_data(stock["stock_id"], mode)
    reconcile_predictions(stock["stock_id"], daily)
    result = score_stock(daily, institutional, revenue, mode, price_source=price_source)
    result["prediction_record"] = record_prediction(stock, mode, result)
    result["live_performance"] = prediction_performance(stock["stock_id"], mode)
    result["ai_summary"] = gemini_summary(stock, mode, result)
    return {"stock_id": stock["stock_id"], "stock_name": stock["stock_name"], "mode": mode, "result": result}


@app.get("/api/prediction-performance")
def prediction_performance_api(
    id: str = Query(..., description="股票名稱或代碼"),
    mode: str | None = Query(None, description="short, swing, long, or all"),
) -> dict[str, Any]:
    stock = resolver.resolve(id)
    if mode is not None:
        mode_config(mode)
    return {
        "stock_id": stock["stock_id"],
        "stock_name": stock["stock_name"],
        "mode": mode or "all",
        "performance": prediction_performance(stock["stock_id"], mode),
    }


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
        analysis_daily = candidate["daily"]
        price_source = "原始收盤價"
        if mode != "short":
            try:
                analysis_daily, price_source = load_price_data(stock_id, start, end, prefer_adjusted=False)
            except HTTPException:
                # Top 10 可在個股長歷史資料暫時不可用時降級，並以資料充足度反映可信度。
                pass
        institutional = finmind_optional(
            "TaiwanStockInstitutionalInvestorsBuySell",
            data_id=stock_id,
            start_date=start,
            end_date=end,
        )
        revenue = finmind_optional("TaiwanStockMonthRevenue", data_id=stock_id, start_date=start, end_date=end)
        result = score_stock(analysis_daily, institutional, revenue, mode, price_source=price_source)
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
                "ranking_score": result["ranking_score"],
            }
        )

    stocks = sorted(
        stocks,
        key=lambda item: (item["ranking_score"], item["data_coverage"], item["_trading_money"]),
        reverse=True,
    )[:limit]
    candidate_source = stocks[0].get("_candidate_source") if stocks else "unknown"
    for stock in stocks:
        stock.pop("_trading_money", None)
        stock.pop("_candidate_source", None)
        stock.pop("ai_summary", None)

    forecast_start, forecast_end = forecast_period(mode)
    response = {
        "mode": mode,
        "history_start": start,
        "history_end": end,
        "forecast_start": forecast_start.isoformat(),
        "forecast_end": forecast_end.isoformat(),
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
        raise HTTPException(status_code=503, detail=finmind_connection_detail(exc)) from exc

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


def finmind_connection_detail(exc: requests.RequestException) -> str:
    message = str(exc)
    lowered = message.lower()
    if any(
        marker in lowered
        for marker in (
            "failed to resolve",
            "nameresolutionerror",
            "nodename nor servname",
            "temporary failure in name resolution",
        )
    ):
        return (
            "FinMind API 網域解析失敗（api.finmindtrade.com）。"
            "請確認目前網路可連外，或檢查 DNS / VPN / Proxy 設定後再試。"
        )
    if "timed out" in lowered or "timeout" in lowered:
        return "FinMind API 連線逾時，請稍後再試或確認網路連線。"
    return f"FinMind 資料 API 連線失敗：{message}"


def mode_start(mode: str) -> date:
    config = mode_config(mode)
    return date.today() - timedelta(days=int(config["history_days"]))


def mode_config(mode: str) -> dict[str, Any]:
    config = MODE_CONFIG.get(mode)
    if config is None:
        raise HTTPException(status_code=400, detail="分析模式只能是 short、swing 或 long。")
    return config


def forecast_period(mode: str) -> tuple[date, date]:
    config = mode_config(mode)
    start = date.today()
    # 今天算預測第 1 天，所以 N 天預測的終點是今天往後 N - 1 天。
    end = start + timedelta(days=int(config["forecast_days"]) - 1)
    return start, end


def load_stock_data(
    stock_id: str,
    mode: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str]:
    start = mode_start(mode).isoformat()
    end = date.today().isoformat()
    daily, price_source = load_price_data(stock_id, start, end)
    institutional = finmind_optional(
        "TaiwanStockInstitutionalInvestorsBuySell",
        data_id=stock_id,
        start_date=start,
        end_date=end,
    )
    revenue = finmind_optional("TaiwanStockMonthRevenue", data_id=stock_id, start_date=start, end_date=end)
    return daily, institutional, revenue, price_source


def load_price_data(
    stock_id: str,
    start: str,
    end: str,
    prefer_adjusted: bool = True,
) -> tuple[list[dict[str, Any]], str]:
    cache_key = (stock_id, start, end, prefer_adjusted)
    cached = _price_cache.get(cache_key)
    if cached and time.time() - cached[0] < PRICE_CACHE_SECONDS:
        return cached[1], cached[2]

    adjusted = (
        finmind_optional(
            "TaiwanStockPriceAdj",
            data_id=stock_id,
            start_date=start,
            end_date=end,
        )
        if prefer_adjusted
        else []
    )
    if adjusted:
        result = (adjusted, "還原股價")
    else:
        result = (
            finmind("TaiwanStockPrice", data_id=stock_id, start_date=start, end_date=end),
            "原始收盤價",
        )
    _price_cache[cache_key] = (time.time(), result[0], result[1])
    return result


def prediction_connection() -> sqlite3.Connection:
    PREDICTION_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(PREDICTION_DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS predictions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            stock_id TEXT NOT NULL,
            stock_name TEXT NOT NULL,
            mode TEXT NOT NULL,
            forecast_date TEXT NOT NULL,
            basis_date TEXT NOT NULL,
            target_date TEXT NOT NULL,
            start_price REAL NOT NULL,
            estimated_price REAL NOT NULL,
            range_low REAL NOT NULL,
            range_high REAL NOT NULL,
            direction TEXT NOT NULL,
            model_version TEXT NOT NULL,
            actual_date TEXT,
            actual_price REAL,
            direction_hit INTEGER,
            absolute_error_pct REAL,
            interval_hit INTEGER,
            created_at TEXT NOT NULL,
            evaluated_at TEXT,
            UNIQUE(stock_id, mode, forecast_date, model_version)
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_predictions_pending ON predictions(stock_id, target_date, actual_price)"
    )
    connection.commit()
    return connection


def record_prediction(stock: dict[str, str], mode: str, result: dict[str, Any]) -> dict[str, Any]:
    forecast = result["forecast"]
    now = datetime.now(timezone.utc).isoformat()
    connection = prediction_connection()
    try:
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO predictions (
                stock_id, stock_name, mode, forecast_date, basis_date, target_date,
                start_price, estimated_price, range_low, range_high, direction,
                model_version, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                stock["stock_id"],
                stock["stock_name"],
                mode,
                forecast["start"],
                forecast["basis_end"],
                forecast["end"],
                forecast["start_price"],
                forecast["estimated_price"],
                forecast["range_low"],
                forecast["range_high"],
                forecast["direction"],
                MODEL_VERSION,
                now,
            ),
        )
        connection.commit()
        row = connection.execute(
            """
            SELECT id, forecast_date, target_date, model_version, created_at
            FROM predictions
            WHERE stock_id = ? AND mode = ? AND forecast_date = ? AND model_version = ?
            """,
            (stock["stock_id"], mode, forecast["start"], MODEL_VERSION),
        ).fetchone()
        return {
            "id": int(row["id"]),
            "status": "saved" if cursor.rowcount == 1 else "existing",
            "forecast_date": row["forecast_date"],
            "target_date": row["target_date"],
            "model_version": row["model_version"],
        }
    finally:
        connection.close()


def reconcile_predictions(stock_id: str, daily: list[dict[str, Any]]) -> int:
    prices = [
        (str(item.get("date") or ""), number(item.get("close")))
        for item in sorted(daily, key=lambda item: item.get("date", ""))
        if str(item.get("date") or "") and number(item.get("close")) > 0
    ]
    if not prices:
        return 0

    latest_date = prices[-1][0]
    connection = prediction_connection()
    evaluated = 0
    try:
        pending = connection.execute(
            """
            SELECT id, target_date, start_price, estimated_price, range_low, range_high, direction
            FROM predictions
            WHERE stock_id = ? AND actual_price IS NULL AND target_date <= ?
            ORDER BY target_date
            """,
            (stock_id, latest_date),
        ).fetchall()
        for prediction in pending:
            actual = next((item for item in prices if item[0] >= prediction["target_date"]), None)
            if actual is None:
                continue
            actual_date, actual_price = actual
            actual_change = actual_price / prediction["start_price"] - 1
            actual_direction = "偏多" if actual_change > 0.01 else "偏空" if actual_change < -0.01 else "盤整"
            direction_hit = int(actual_direction == prediction["direction"])
            absolute_error_pct = abs(prediction["estimated_price"] - actual_price) / actual_price * 100
            interval_hit = int(prediction["range_low"] <= actual_price <= prediction["range_high"])
            connection.execute(
                """
                UPDATE predictions
                SET actual_date = ?, actual_price = ?, direction_hit = ?,
                    absolute_error_pct = ?, interval_hit = ?, evaluated_at = ?
                WHERE id = ?
                """,
                (
                    actual_date,
                    actual_price,
                    direction_hit,
                    absolute_error_pct,
                    interval_hit,
                    datetime.now(timezone.utc).isoformat(),
                    prediction["id"],
                ),
            )
            evaluated += 1
        connection.commit()
        return evaluated
    finally:
        connection.close()


def prediction_performance(stock_id: str, mode: str | None = None) -> dict[str, Any]:
    connection = prediction_connection()
    try:
        where = "stock_id = ?"
        params: list[Any] = [stock_id]
        if mode is not None:
            where += " AND mode = ?"
            params.append(mode)
        row = connection.execute(
            f"""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN actual_price IS NOT NULL THEN 1 ELSE 0 END) AS evaluated,
                AVG(CASE WHEN actual_price IS NOT NULL THEN direction_hit END) AS direction_rate,
                AVG(absolute_error_pct) AS mean_error,
                AVG(CASE WHEN actual_price IS NOT NULL THEN interval_hit END) AS interval_rate,
                MAX(evaluated_at) AS last_evaluated_at
            FROM predictions
            WHERE {where}
            """,
            params,
        ).fetchone()
        total = int(row["total"] or 0)
        evaluated = int(row["evaluated"] or 0)
        return {
            "total": total,
            "pending": total - evaluated,
            "evaluated": evaluated,
            "direction_hit_rate": round(float(row["direction_rate"]) * 100, 2) if evaluated else None,
            "mean_error_pct": round(float(row["mean_error"]), 2) if evaluated else None,
            "interval_coverage_rate": round(float(row["interval_rate"]) * 100, 2) if evaluated else None,
            "last_evaluated_at": row["last_evaluated_at"],
            "minimum_reliable_samples": 20,
            "status": "collecting" if evaluated < 20 else "available",
        }
    finally:
        connection.close()


def score_stock(
    daily: list[dict[str, Any]],
    institutional: list[dict[str, Any]],
    revenue: list[dict[str, Any]],
    mode: str,
    price_source: str = "原始收盤價",
) -> dict[str, Any]:
    ordered = sorted(daily, key=lambda item: item.get("date", ""))
    latest = ordered[-1]
    close_price = number(latest.get("close"))
    open_price = number(latest.get("open"))
    high_price = number(latest.get("max"))
    low_price = number(latest.get("min"))

    technical_strength, technical_reasons, technical_available = score_technical(ordered, mode)
    chip_strength, chip_reasons, chip_available = score_chip(institutional, mode)
    basic_strength, basic_reasons, basic_available = score_basic(revenue)
    strengths = {
        "technical": (technical_strength, technical_available),
        "chip": (chip_strength, chip_available),
        "basic": (basic_strength, basic_available),
    }
    score_weights = mode_config(mode)["score_weights"]
    available_weight = sum(score_weights[key] for key, (_, available) in strengths.items() if available)
    weighted_strength = sum(
        score_weights[key] * strength
        for key, (strength, available) in strengths.items()
        if available
    )
    score = round(weighted_strength / available_weight * 100) if available_weight > 0 else 0
    forecast = forecast_stock(ordered, mode)
    component_coverage = available_weight * 100
    data_coverage = round(component_coverage * (0.5 + 0.5 * forecast["data_sufficiency"] / 100))
    forecast_signal = max(0, min(100, 50 + forecast["risk_adjusted_return"] * 15))
    ranking_score = round(
        score * 0.50
        + forecast_signal * 0.25
        + forecast["model_confidence"] * 0.15
        + data_coverage * 0.10,
        2,
    )

    return {
        "price": close_price,
        "open": open_price,
        "high": high_price,
        "low": low_price,
        "score": score,
        "ranking_score": ranking_score,
        "data_coverage": data_coverage,
        "suggestion": suggestion_for_score(score),
        "buy_zone": round(close_price * 0.97, 2),
        "sell_zone": round(close_price * 1.08, 2),
        "reasons": chip_reasons + basic_reasons + technical_reasons or ["資料已取得，但未觸發明確加分訊號。"],
        "technical_reasons": technical_reasons,
        "chip_reasons": chip_reasons,
        "basic_reasons": basic_reasons,
        "data_points": len(ordered),
        "score_breakdown": {
            "technical": round(technical_strength * 100) if technical_available else None,
            "chip": round(chip_strength * 100) if chip_available else None,
            "basic": round(basic_strength * 100) if basic_available else None,
        },
        "data_status": {
            "price": {"available": True, "count": len(ordered)},
            "institutional": {"available": bool(institutional), "count": len(institutional)},
            "revenue": {"available": bool(revenue), "count": len(revenue)},
        },
        "price_history": price_history(ordered),
        "price_source": price_source,
        "forecast": forecast,
    }


def forecast_stock(daily: list[dict[str, Any]], mode: str) -> dict[str, Any]:
    """以多週期動能、趨勢收縮與波動情境產生可解釋的預測。"""
    config = mode_config(mode)
    closes = [number(item.get("close")) for item in daily if number(item.get("close")) > 0]
    if not closes:
        raise HTTPException(status_code=404, detail="沒有足夠股價資料可進行預測。")

    lookback_sessions = int(config["lookback_sessions"])
    sample = closes[-lookback_sessions:]
    start_price = sample[-1]
    projected_log_return, agreement = projected_log_return_for_closes(sample, config)

    log_returns = [
        max(-0.15, min(0.15, log(sample[index] / sample[index - 1])))
        for index in range(1, len(sample))
        if sample[index - 1] > 0 and sample[index] > 0
    ]
    projected_volatility = ewma_volatility(log_returns) * sqrt(int(config["forecast_sessions"]))
    scenario_width = max(0.04, min(0.55, projected_volatility * 1.28))

    estimated_price = max(0.01, start_price * exp(projected_log_return))
    range_low = max(0.01, estimated_price * exp(-scenario_width))
    range_high = estimated_price * exp(scenario_width)
    projected_change = exp(projected_log_return) - 1
    forecast_start, forecast_end = forecast_period(mode)
    direction = "偏多" if projected_change > 0.01 else "偏空" if projected_change < -0.01 else "盤整"
    data_sufficiency = min(1, len(sample) / lookback_sessions)
    backtest = backtest_forecast(closes, config)
    base_confidence = 30 * data_sufficiency + 20 * agreement
    if backtest["samples"] >= 3:
        base_confidence += 20 * backtest["direction_hit_rate"] / 100
        base_confidence += 10 * min(1, backtest["samples"] / 8)
        base_confidence -= min(25, (backtest["mean_error_pct"] or 0) / 2)
    model_confidence = round(max(0, min(80, base_confidence)))
    risk_adjusted_return = projected_log_return / max(projected_volatility, 0.03)

    return {
        "start": forecast_start.isoformat(),
        "end": forecast_end.isoformat(),
        "horizon_days": int(config["forecast_days"]),
        "basis_end": str(daily[-1].get("date") or ""),
        "start_price": round(start_price, 2),
        "estimated_price": round(estimated_price, 2),
        "range_low": round(range_low, 2),
        "range_high": round(range_high, 2),
        "change_pct": round(projected_change * 100, 2),
        "direction": direction,
        "data_sufficiency": round(data_sufficiency * 100),
        "model_confidence": model_confidence,
        "risk_adjusted_return": round(risk_adjusted_return, 4),
        "scenario_level": 80,
        "backtest": backtest,
        "method": "多週期動能收縮＋EWMA 波動＋走勢回測",
    }


def projected_log_return_for_closes(closes: list[float], config: dict[str, Any]) -> tuple[float, float]:
    horizon = int(config["forecast_sessions"])
    projections: list[tuple[float, float]] = []
    for window, weight in zip(config["momentum_windows"], config["momentum_weights"]):
        actual_window = min(int(window), len(closes) - 1)
        if actual_window < 3 or closes[-actual_window - 1] <= 0:
            continue
        window_return = log(closes[-1] / closes[-actual_window - 1])
        projections.append((window_return / actual_window * horizon, float(weight)))

    if not projections:
        return 0, 0
    total_weight = sum(weight for _, weight in projections)
    raw_projection = sum(value * weight for value, weight in projections) / total_weight
    data_sufficiency = min(1, len(closes) / int(config["lookback_sessions"]))
    shrunk_projection = raw_projection * float(config["trend_shrink"]) * (0.5 + 0.5 * data_sufficiency)
    max_log_return = log(1 + float(config["max_change"]))
    smooth_projection = max_log_return * tanh(shrunk_projection / max_log_return)
    positive_weight = sum(weight for value, weight in projections if value > 0)
    negative_weight = sum(weight for value, weight in projections if value < 0)
    agreement = max(positive_weight, negative_weight) / total_weight
    return smooth_projection, agreement


def ewma_volatility(returns: list[float], decay: float = 0.94) -> float:
    if not returns:
        return 0
    weighted_sum = 0.0
    total_weight = 0.0
    weight = 1.0
    mean_return = average(returns)
    for value in reversed(returns):
        weighted_sum += weight * (value - mean_return) ** 2
        total_weight += weight
        weight *= decay
    return sqrt(weighted_sum / total_weight) if total_weight > 0 else 0


def backtest_forecast(closes: list[float], config: dict[str, Any]) -> dict[str, Any]:
    horizon = int(config["forecast_sessions"])
    minimum_train = max(config["momentum_windows"]) + 5
    last_origin = len(closes) - horizon
    if last_origin < minimum_train:
        return {"samples": 0, "direction_hit_rate": 0, "mean_error_pct": None}

    step = max(5, horizon // 2)
    origins = list(range(minimum_train, last_origin + 1, step))[-8:]
    hits = 0
    errors: list[float] = []
    for origin in origins:
        predicted, _ = projected_log_return_for_closes(closes[:origin], config)
        actual = log(closes[origin - 1 + horizon] / closes[origin - 1])
        if (predicted >= 0 and actual >= 0) or (predicted < 0 and actual < 0):
            hits += 1
        errors.append(abs((exp(predicted) - 1) - (exp(actual) - 1)) * 100)
    return {
        "samples": len(origins),
        "direction_hit_rate": round(hits / len(origins) * 100),
        "mean_error_pct": round(average(errors), 2),
    }


def score_technical(daily: list[dict[str, Any]], mode: str) -> tuple[float, list[str], bool]:
    if not daily:
        return 0, [], False

    latest = daily[-1]
    close_price = number(latest.get("close"))
    open_price = number(latest.get("open"))
    closes = [number(item.get("close")) for item in daily if number(item.get("close")) > 0]
    signals: list[tuple[bool, float, str]] = []
    reasons: list[str] = []
    latest_volume = first_number(latest, ["Trading_Volume", "trading_volume"])
    recent_volumes = [first_number(item, ["Trading_Volume", "trading_volume"]) for item in daily[-21:-1]]
    avg_volume = average([value for value in recent_volumes if value > 0])

    if mode == "short":
        if open_price > 0:
            signals.append((close_price > open_price, 0.15, "當日收紅，短線買盤較強"))
        if len(closes) >= 20:
            signals.extend(
                [
                    (close_price > average(closes[-20:]), 0.20, "股價站上月均線"),
                    (average(closes[-5:]) > average(closes[-20:]), 0.25, "5 日均線高於月均線"),
                    (closes[-1] > closes[-20], 0.20, "近 20 個交易日動能偏多"),
                ]
            )
        if avg_volume > 0:
            signals.append((latest_volume > avg_volume * 1.2, 0.20, "成交量高於近 20 日均量"))
    elif mode == "swing":
        if len(closes) >= 60:
            signals.extend(
                [
                    (close_price > average(closes[-20:]), 0.20, "股價站上月均線"),
                    (average(closes[-20:]) > average(closes[-60:]), 0.35, "月均線高於季均線"),
                    (closes[-1] > closes[-60], 0.30, "近 60 個交易日波段動能偏多"),
                ]
            )
        if avg_volume > 0:
            signals.append((latest_volume > avg_volume, 0.15, "量能高於近 20 日均量"))
    else:
        if len(closes) >= 120:
            signals.extend(
                [
                    (close_price > average(closes[-60:]), 0.25, "股價站上季均線"),
                    (average(closes[-60:]) > average(closes[-120:]), 0.35, "季均線高於半年均線"),
                    (closes[-1] > closes[-120], 0.25, "近半年價格趨勢偏多"),
                ]
            )
        if len(closes) >= 240:
            signals.append((closes[-1] > closes[-240], 0.15, "近一年價格趨勢偏多"))

    if not signals:
        return 0, [], False
    total_weight = sum(weight for _, weight, _ in signals)
    for passed, _, reason in signals:
        if passed:
            reasons.append(reason)
    strength = sum(weight for passed, weight, _ in signals if passed) / total_weight
    return strength, reasons, True


def score_chip(institutional: list[dict[str, Any]], mode: str) -> tuple[float, list[str], bool]:
    by_date = foreign_net_by_date(institutional)
    if not by_date:
        return 0, [], False
    chip_days = int(mode_config(mode)["chip_days"])
    recent = [by_date[key] for key in sorted(by_date.keys())[-chip_days:]]
    buy_days = sum(1 for value in recent if value > 0)
    net_buy = sum(recent)
    strength = 0.7 * buy_days / len(recent) + 0.3 * (1 if net_buy > 0 else 0)
    reasons = []
    if net_buy > 0:
        reasons.append(f"外資近 {len(recent)} 個交易日合計買超")
    if buy_days / len(recent) >= 0.6:
        reasons.append(f"外資近 {len(recent)} 個交易日多數站在買方")
    return strength, reasons, True


def score_basic(revenue: list[dict[str, Any]]) -> tuple[float, list[str], bool]:
    if not revenue:
        return 0, [], False

    ordered = sorted(revenue, key=lambda item: item.get("date", ""))
    latest = ordered[-1]
    latest_revenue = number(latest.get("revenue"))
    previous = [number(item.get("revenue")) for item in ordered[-4:-1]]
    previous_average = average([value for value in previous if value > 0])
    signals: list[bool] = []
    reasons: list[str] = []

    if latest_revenue > 0 and previous_average > 0:
        passed = latest_revenue > previous_average
        signals.append(passed)
        if passed:
            reasons.append("最新月營收高於近 3 月平均")

    latest_month = str(latest.get("date") or "")[-5:]
    same_month_history = [
        item for item in ordered[:-1] if str(item.get("date") or "").endswith(latest_month)
    ]
    if same_month_history:
        last_year_revenue = number(same_month_history[-1].get("revenue"))
        if last_year_revenue > 0:
            passed = latest_revenue > last_year_revenue
            signals.append(passed)
            if passed:
                reasons.append("營收年增")

    if not signals:
        return 0, [], False
    return sum(1 for signal in signals if signal) / len(signals), reasons, True


def foreign_net_by_date(institutional: list[dict[str, Any]]) -> dict[str, float]:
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
    return by_date


def foreign_summary(institutional: list[dict[str, Any]]) -> dict[str, Any]:
    by_date = foreign_net_by_date(institutional)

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
    start = (date.today() - timedelta(days=180)).isoformat()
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
        f"\n預測期間：{result['forecast']['start']} 至 {result['forecast']['end']}"
        f"\n預估價格：{result['forecast']['estimated_price']}"
        f"\n預估區間：{result['forecast']['range_low']} 至 {result['forecast']['range_high']}"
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
