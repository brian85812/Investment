import sys
import unittest
from datetime import date
from pathlib import Path

DASH_DIR = Path(__file__).resolve().parent.parent
if str(DASH_DIR) not in sys.path:
    sys.path.insert(0, str(DASH_DIR))

from build_static import format_telegram_summary
from engines.rollover_radar import compute_all_rollovers
import app as dash_app


class TestRolloverAndSummary(unittest.TestCase):
    def test_five_rollovers_valid(self):
        cards = compute_all_rollovers(today_tw=date(2026, 12, 10), today_us=date(2026, 12, 10))
        self.assertEqual(len(cards), 5)
        syms = [c["symbol"] for c in cards]
        self.assertEqual(syms, ["TMF / TX", "MNQ / NQ", "1OZ", "MCL", "10Y"])
        for c in cards:
            self.assertGreaterEqual(c["days_left"], 0)
            self.assertIn(c["phase"], ("hold", "watch", "go", "deadline"))
            self.assertRegex(c["deadline_date"], r"^\d{4}-\d{2}-\d{2}$")

    def test_rollovers_handle_us_holidays_and_weekend_mcl(self):
        cards = compute_all_rollovers(today_tw=date(2026, 4, 2), today_us=date(2026, 4, 2))
        self.assertEqual(len(cards), 5)
        by_sym = {c["symbol"]: c for c in cards}
        # Apr 2026 MCL expires 3 US biz days prior to Mar 25, 2026 (Mar 20), so on Apr 2 it rolls to May (K6)
        self.assertTrue(by_sym["MCL"]["contract_pair"].startswith("MCLK6"))
        for c in cards:
            self.assertGreaterEqual(c["days_left"], 0)

    def test_telegram_summary_formatting(self):
        sample = {
            "asof": {"us": "2026-12-09", "tw": "2026-12-10"},
            "global_status": {"has_action": True, "items": ["SV25 煞車觸發 ➔ 75%"]},
            "scheme_c": {
                "us": {"raw_sc_target": 2.4, "final_target_lev": 1.44, "state_label": "正常趨勢"},
                "tw": {"raw_sc_target": 3.0, "final_target_lev": 1.80, "state_label": "正常趨勢"},
            },
            "semivol": {"downside_semivol_pct": 31.2, "active_scale": 0.75, "emerg_triggered_on_latest_bar": True},
            "cta": {"legs": [
                {"futures_symbol": "1OZ", "signal_ticker": "GLD", "direction_label": "做多 (+1)", "active_total_weight": 0.12, "direction_invert": False},
                {"futures_symbol": "10Y", "signal_ticker": "IEF", "direction_label": "做空 (-1)", "active_total_weight": -0.15, "direction_invert": True},
                {"futures_symbol": "MCL", "signal_ticker": "USO", "direction_label": "空手 (0)", "active_total_weight": 0.0, "direction_invert": False},
            ]},
            "ibit_satellite": {
                "btc_close": 47253.4,
                "btc_sma50": 60221.48,
                "dist_to_50ma_pct": -21.53,
                "ibit_price": 25.82,
                "status_label": "🟡 趨勢空手 (0% 停泊短債)",
            },
        }
        txt = format_telegram_summary(sample)
        self.assertIn("MNQ", txt)
        self.assertIn("SV25_db15", txt)
        self.assertIn("平日急煞", txt)
        self.assertIn("1OZ", txt)
        self.assertIn("10Y", txt)
        self.assertIn("反向", txt)
        self.assertIn("75%", txt)
        self.assertIn("IBIT", txt)
        self.assertIn("50MA", txt)
        self.assertIn("永不補血", txt)

    def test_api_dashboard_returns_202_during_warmup_then_200(self):
        client = dash_app.app.test_client()
        orig_payload = dash_app._cache["payload"]
        orig_updating = dash_app._cache["is_updating"]
        try:
            dash_app._cache["payload"] = None
            dash_app._cache["is_updating"] = True
            resp_warm = client.get("/api/dashboard")
            self.assertEqual(resp_warm.status_code, 202)
            self.assertEqual(resp_warm.get_json()["status"], "warming")

            dash_app._cache["payload"] = {"ok": True, "scheme_c": {}, "cta": {}, "semivol": {}}
            dash_app._cache["is_updating"] = True
            resp_ok = client.get("/api/dashboard")
            self.assertEqual(resp_ok.status_code, 200)
            body = resp_ok.get_json()
            self.assertTrue(body["ok"])
            self.assertTrue(body["_meta"]["is_updating"])
            self.assertNotIn("_meta", dash_app._cache["payload"])
        finally:
            dash_app._cache["payload"] = orig_payload
            dash_app._cache["is_updating"] = orig_updating


if __name__ == "__main__":
    unittest.main()
