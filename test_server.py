from __future__ import annotations

import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import server
from server import forecast_stock, score_stock


def sample_prices(points: int = 1300, daily_growth: float = 0.0004) -> list[dict[str, object]]:
    start = date(2021, 1, 1)
    price = 100.0
    rows: list[dict[str, object]] = []
    for index in range(points):
        price *= 1 + daily_growth
        rows.append(
            {
                "date": (start + timedelta(days=index)).isoformat(),
                "close": price,
                "open": price * 0.998,
                "max": price * 1.01,
                "min": price * 0.99,
                "Trading_Volume": 1_000_000 + index * 100,
            }
        )
    return rows


class ForecastTests(unittest.TestCase):
    def test_forecast_starts_today_and_contains_estimate(self) -> None:
        forecast = forecast_stock(sample_prices(), "long")

        self.assertEqual(forecast["start"], date.today().isoformat())
        self.assertEqual(
            forecast["end"],
            (date.today() + timedelta(days=364)).isoformat(),
        )
        self.assertLess(forecast["range_low"], forecast["estimated_price"])
        self.assertGreater(forecast["range_high"], forecast["estimated_price"])
        self.assertGreater(forecast["backtest"]["samples"], 0)

    def test_smooth_shrinkage_does_not_pin_to_hard_cap(self) -> None:
        forecast = forecast_stock(sample_prices(daily_growth=0.005), "short")

        self.assertLess(forecast["change_pct"], 22.15)
        self.assertGreater(forecast["change_pct"], 0)

    def test_missing_datasets_are_unknown_instead_of_zero(self) -> None:
        result = score_stock(sample_prices(), [], [], "short")

        self.assertIsNone(result["score_breakdown"]["chip"])
        self.assertIsNone(result["score_breakdown"]["basic"])
        self.assertEqual(result["data_coverage"], 55)

    def test_prediction_is_saved_once_per_day_and_model(self) -> None:
        with TemporaryDirectory() as directory, patch.object(
            server,
            "PREDICTION_DB_PATH",
            Path(directory) / "predictions.db",
        ):
            result = score_stock(sample_prices(), [], [], "short")
            stock = {"stock_id": "2330", "stock_name": "台積電"}

            first = server.record_prediction(stock, "short", result)
            second = server.record_prediction(stock, "short", result)
            performance = server.prediction_performance("2330", "short")

            self.assertEqual(first["status"], "saved")
            self.assertEqual(second["status"], "existing")
            self.assertEqual(performance["total"], 1)
            self.assertEqual(performance["pending"], 1)

    def test_mature_prediction_is_reconciled_with_actual_price(self) -> None:
        with TemporaryDirectory() as directory, patch.object(
            server,
            "PREDICTION_DB_PATH",
            Path(directory) / "predictions.db",
        ):
            result = score_stock(sample_prices(), [], [], "short")
            target = date.today() - timedelta(days=10)
            result["forecast"].update(
                {
                    "start": (target - timedelta(days=30)).isoformat(),
                    "basis_end": (target - timedelta(days=31)).isoformat(),
                    "end": target.isoformat(),
                    "start_price": 100,
                    "estimated_price": 110,
                    "range_low": 95,
                    "range_high": 120,
                    "direction": "偏多",
                }
            )
            server.record_prediction({"stock_id": "2330", "stock_name": "台積電"}, "short", result)

            evaluated = server.reconcile_predictions(
                "2330",
                [
                    {"date": (target - timedelta(days=1)).isoformat(), "close": 100},
                    {"date": target.isoformat(), "close": 108},
                ],
            )
            performance = server.prediction_performance("2330", "short")

            self.assertEqual(evaluated, 1)
            self.assertEqual(performance["evaluated"], 1)
            self.assertEqual(performance["direction_hit_rate"], 100)
            self.assertEqual(performance["interval_coverage_rate"], 100)


if __name__ == "__main__":
    unittest.main()
