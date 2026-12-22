import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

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

    def test_root_wsgi_entrypoint_and_health_warming(self):
        client = dash_app.app.test_client()
        orig_payload = dash_app._cache["payload"]
        orig_updating = dash_app._cache["is_updating"]
        orig_err = dash_app._cache["last_error"]
        try:
            dash_app._cache["payload"] = None
            dash_app._cache["is_updating"] = False
            dash_app._cache["last_error"] = None
            with patch.object(dash_app, "_ensure_background_started") as mock_bg, \
                 patch.object(dash_app, "_fetch_remote_snapshot", return_value=None) as mock_snap:
                resp_health = client.get("/health")
                self.assertEqual(resp_health.status_code, 200)
                self.assertEqual(resp_health.get_json()["status"], "warming")
                mock_bg.assert_called_once()

                resp_api = client.get("/api/dashboard")
                self.assertEqual(resp_api.status_code, 202)
                self.assertEqual(resp_api.get_json()["status"], "warming")
                mock_snap.assert_called_once()

            dash_app._cache["last_error"] = "boom"
            resp_err = client.get("/health")
            self.assertEqual(resp_err.status_code, 503)
            self.assertEqual(resp_err.get_json()["status"], "error")

            if (DASH_DIR.parent / "sc_legacy_app.py").exists():
                import importlib
                parent_str = str(DASH_DIR.parent)
                added = False
                if parent_str not in sys.path:
                    sys.path.insert(0, parent_str)
                    added = True
                try:
                    # Import root web_dashboard/app.py cleanly without colliding with cached `app` (multi_engine/app.py)
                    import importlib.util
                    root_app_path = DASH_DIR.parent / "app.py"
                    spec = importlib.util.spec_from_file_location("root_wsgi_app_test", str(root_app_path))
                    root_mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(root_mod)
                    self.assertIsNotNone(root_mod.app)
                    self.assertTrue(hasattr(root_mod, "legacy_sc_app"))
                    self.assertIsNot(root_mod.app, root_mod.legacy_sc_app)
                    html = root_mod.app.test_client().get("/").get_data(as_text=True)
                    self.assertIn("多引擎", html)
                    self.assertIn("cloud-sync-btn", html)
                    self.assertIn("sync-modal", html)
                    self.assertNotIn("最近目標變更", html)
                finally:
                    if added:
                        sys.path.remove(parent_str)
        finally:
            dash_app._cache["payload"] = orig_payload
            dash_app._cache["is_updating"] = orig_updating
            dash_app._cache["last_error"] = orig_err

    def test_api_dashboard_surfaces_recent_error_without_202_loop(self):
        import time
        client = dash_app.app.test_client()
        orig_payload = dash_app._cache["payload"]
        orig_updating = dash_app._cache["is_updating"]
        orig_err = dash_app._cache["last_error"]
        orig_err_at = dash_app._cache["last_error_at"]
        try:
            dash_app._cache["payload"] = None
            dash_app._cache["is_updating"] = False
            dash_app._cache["last_error"] = "Yahoo rate limited"
            dash_app._cache["last_error_at"] = time.time()
            with patch.object(dash_app, "_ensure_background_started") as mock_bg:
                resp = client.get("/api/dashboard")
                self.assertEqual(resp.status_code, 503)
                body = resp.get_json()
                self.assertEqual(body["status"], "error")
                self.assertEqual(body["error"], "Yahoo rate limited")
                mock_bg.assert_not_called()
        finally:
            dash_app._cache["payload"] = orig_payload
            dash_app._cache["is_updating"] = orig_updating
            dash_app._cache["last_error"] = orig_err
            dash_app._cache["last_error_at"] = orig_err_at

    def test_fetch_remote_snapshot_populates_cache_and_source(self):
        from unittest.mock import MagicMock
        orig_payload = dash_app._cache["payload"]
        orig_source = dash_app._cache["source"]
        orig_err = dash_app._cache["last_error"]
        orig_err_at = dash_app._cache["last_error_at"]
        orig_snap_err = dash_app._cache["snapshot_error"]
        sample = {"strategy_version": "v2026.12-U10", "scheme_c": {"us": {}}, "cta": {"legs": []}, "semivol": {"active_scale": 1.0}}
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = sample
        try:
            dash_app._cache["payload"] = None
            dash_app._cache["source"] = None
            dash_app._cache["last_error"] = "old err"
            dash_app._cache["last_error_at"] = 123.0
            dash_app._cache["snapshot_error"] = "old snap err"
            with patch.object(dash_app.requests, "get", return_value=mock_resp), \
                 patch.object(dash_app, "_save_last_payload") as mock_save:
                got = dash_app._fetch_remote_snapshot(timeout=5)
                self.assertEqual(got, sample)
                self.assertEqual(dash_app._cache["payload"], sample)
                self.assertEqual(dash_app._cache["source"], "github_pages_snapshot")
                self.assertIsNone(dash_app._cache["last_error"])
                self.assertEqual(dash_app._cache["last_error_at"], 0.0)
                self.assertIsNone(dash_app._cache["snapshot_error"])
                mock_save.assert_called_once_with(sample)
        finally:
            dash_app._cache["payload"] = orig_payload
            dash_app._cache["source"] = orig_source
            dash_app._cache["last_error"] = orig_err
            dash_app._cache["last_error_at"] = orig_err_at
            dash_app._cache["snapshot_error"] = orig_snap_err

    def test_api_dashboard_sync_snapshot_returns_200_on_first_hit(self):
        client = dash_app.app.test_client()
        orig_payload = dash_app._cache["payload"]
        orig_updating = dash_app._cache["is_updating"]
        orig_err = dash_app._cache["last_error"]
        orig_source = dash_app._cache["source"]
        sample = {"strategy_version": "v2026.12-U10", "scheme_c": {"us": {}}, "cta": {"legs": []}, "semivol": {"active_scale": 1.0}}

        def fake_fetch(timeout=6):
            dash_app._cache["payload"] = sample
            dash_app._cache["source"] = "github_pages_snapshot"
            return sample

        try:
            dash_app._cache["payload"] = None
            dash_app._cache["is_updating"] = False
            dash_app._cache["last_error"] = None
            dash_app._cache["source"] = None
            with patch.object(dash_app, "_fetch_remote_snapshot", side_effect=fake_fetch) as mock_snap, \
                 patch.object(dash_app, "_ensure_background_started") as mock_bg:
                resp = client.get("/api/dashboard")
                self.assertEqual(resp.status_code, 200)
                body = resp.get_json()
                self.assertEqual(body["strategy_version"], "v2026.12-U10")
                self.assertEqual(body["_meta"]["source"], "github_pages_snapshot")
                mock_snap.assert_called_once()
                mock_bg.assert_called_once()
        finally:
            dash_app._cache["payload"] = orig_payload
            dash_app._cache["is_updating"] = orig_updating
            dash_app._cache["last_error"] = orig_err
            dash_app._cache["source"] = orig_source


if __name__ == "__main__":
    unittest.main()
