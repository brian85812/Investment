import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

from unittest.mock import patch

import pandas as pd

DASH_DIR = Path(__file__).resolve().parent.parent
if str(DASH_DIR) not in sys.path:
    sys.path.insert(0, str(DASH_DIR))

import health_check as hc
from health_check import (
    evaluate_hy_oas,
    evaluate_periodic_calendar,
    format_health_telegram,
    load_local_env,
    send_telegram_message,
    should_send_alert,
)


class TestHealthCheck(unittest.TestCase):
    def test_hy_oas_thresholds(self):
        idx = pd.bdate_range("2026-10-01", periods=30)
        g = evaluate_hy_oas(pd.Series([3.20] * 30, index=idx))
        y = evaluate_hy_oas(pd.Series([4.50] * 30, index=idx))
        r = evaluate_hy_oas(pd.Series([5.80] * 30, index=idx))
        u = evaluate_hy_oas(None)

        self.assertEqual(g["status"], "green")
        self.assertEqual(y["status"], "yellow")
        self.assertEqual(r["status"], "red")
        self.assertEqual(u["status"], "unknown")

    def test_silent_sentinel_notification_gate(self):
        base_rep = {
            "as_of_date": "2026-11-12",
            "has_red": False,
            "periodic": {"has_periodic_action": False, "reminders": []},
        }
        send_ok, rsn = should_send_alert(base_rep, mode="auto", as_of_date=date(2026, 11, 12))
        self.assertFalse(send_ok)
        self.assertEqual(rsn, "silent_sentinel_ok")

        red_rep = {**base_rep, "has_red": True}
        send_red, rsn_red = should_send_alert(red_rep, mode="auto", as_of_date=date(2026, 11, 12))
        self.assertTrue(send_red)
        self.assertEqual(rsn_red, "red_alarm")

        jan_rep = {**base_rep, "as_of_date": "2027-01-01"}
        send_jan, rsn_jan = should_send_alert(jan_rep, mode="auto", as_of_date=date(2027, 1, 1))
        self.assertTrue(send_jan)
        self.assertEqual(rsn_jan, "annual_or_semiannual_report")

        fri_rep = {**base_rep, "periodic": {"has_periodic_action": True, "reminders": [{"text": "CTA"}]}}
        send_fri, rsn_fri = should_send_alert(fri_rep, mode="auto", as_of_date=date(2026, 11, 13))
        self.assertTrue(send_fri)
        self.assertEqual(rsn_fri, "periodic_action")

    def test_periodic_calendar_and_telegram_formatting(self):
        fake_dash = {
            "scheme_c": {"us": {"signal_changed_today": False}, "tw": {"signal_changed_today": False}},
            "semivol": {"triggered_on_latest_bar": False, "active_scale": 1.0},
            "cta": {"any_action_latest": True},
            "ibit_satellite": {"triggered_on_latest_friday": True, "active_signal_on": True},
            "screener": {
                "us": {"is_rebalance_window": False, "default_top10": ["NVDA"]},
                "tw": {"is_rebalance_window": True, "days_to_rebalance": 2, "default_top10": ["2330", "2317"]},
            },
            "rollovers": [{"symbol": "MNQ / NQ", "phase": "go", "badge": "🎯 轉倉", "contract_pair": "MNQZ6->MNQH7", "deadline_date": "2026-12-18"}],
        }
        per = evaluate_periodic_calendar(fake_dash, date(2026, 12, 29))
        self.assertTrue(per["has_periodic_action"])
        self.assertGreaterEqual(len(per["reminders"]), 4)
        self.assertTrue(any("IBIT" in r["text"] for r in per["reminders"]))

        report = {
            "as_of_date": "2026-12-29",
            "overall_status": "yellow",
            "hy_oas": {"status": "green", "label": "🟢 信貸環境正常 (3.10% / 310bps)"},
            "sc_regime": {
                "available": True,
                "alarm4": {"us": {"vol_1y_pct": 20.5}, "tw": {"vol_1y_pct": 24.0}},
                "alarm2": {"us": {"breaks_2y": 3}, "tw": {"breaks_2y": 2}},
                "alarm3": {"latest_pct": 4.2},
                "layer4": {"redline_b": {"current_uw_days": 45}},
                "red_items": [],
            },
            "periodic": per,
        }
        txt = format_health_telegram(report)
        self.assertIn("HY OAS", txt)
        self.assertIn("鬧鐘④", txt)
        self.assertIn("2330", txt)

    def test_load_local_env_respects_quotes_comments_and_existing_vars(self):
        with tempfile.TemporaryDirectory() as tmpd:
            env_f = Path(tmpd) / ".env"
            env_f.write_text(
                '# comment line\n'
                'TEST_ME_VAR1="quoted_value"\n'
                "export TEST_ME_VAR2='single_q'\n"
                'TEST_ME_EXISTING=should_not_override\n',
                encoding="utf-8",
            )
            os.environ["TEST_ME_EXISTING"] = "keep_me"
            os.environ.pop("TEST_ME_VAR1", None)
            os.environ.pop("TEST_ME_VAR2", None)
            try:
                load_local_env(env_f)
                self.assertEqual(os.environ.get("TEST_ME_VAR1"), "quoted_value")
                self.assertEqual(os.environ.get("TEST_ME_VAR2"), "single_q")
                self.assertEqual(os.environ.get("TEST_ME_EXISTING"), "keep_me")
            finally:
                for k in ("TEST_ME_VAR1", "TEST_ME_VAR2", "TEST_ME_EXISTING"):
                    os.environ.pop(k, None)

    def test_load_local_env_bom_placeholder_and_txt_fallback(self):
        with tempfile.TemporaryDirectory() as tmpd:
            txt_f = Path(tmpd) / ".env.txt"
            txt_f.write_bytes(
                b"\xef\xbb\xbf"
                + (
                    "TEST_ME_REAL=12345:abcDEF\n"
                    "TEST_ME_PH1=你的_Telegram_Bot_Token\n"
                    "TEST_ME_PH2=your_chat_id\n"
                ).encode("utf-8")
            )
            for k in ("TEST_ME_REAL", "TEST_ME_PH1", "TEST_ME_PH2"):
                os.environ.pop(k, None)
            try:
                with patch.object(hc, "DASHBOARD_DIR", Path(tmpd)):
                    loaded = load_local_env()
                self.assertEqual(loaded, 1)
                self.assertEqual(os.environ.get("TEST_ME_REAL"), "12345:abcDEF")
                self.assertIsNone(os.environ.get("TEST_ME_PH1"))
                self.assertIsNone(os.environ.get("TEST_ME_PH2"))
            finally:
                for k in ("TEST_ME_REAL", "TEST_ME_PH1", "TEST_ME_PH2"):
                    os.environ.pop(k, None)

    def test_format_health_telegram_html_escaping(self):
        report = {
            "as_of_date": "2026-12-11",
            "overall_status": "yellow",
            "hy_oas": {"status": "green", "label": "🟢 <safe & sound>"},
            "sc_regime": {"available": False, "error": "<bad_err>"},
            "periodic": {
                "reminders": [
                    {"text": "📆 MNQ / NQ (MNQZ6->MNQH7) & <tag>"},
                ]
            },
        }
        txt = format_health_telegram(report)
        self.assertIn("<b>多引擎體制哨兵＋週期巡檢 (2026-12-11)</b>", txt)
        self.assertIn("🟢 &lt;safe &amp; sound&gt;", txt)
        self.assertIn("&lt;bad_err&gt;", txt)
        self.assertIn("MNQZ6-&gt;MNQH7", txt)
        self.assertIn("&lt;tag&gt;", txt)
        self.assertNotIn("<tag>", txt)

    def test_send_telegram_force_notify_fails_when_missing_creds(self):
        with patch.dict(os.environ, {"TG_BOT_TOKEN": "", "TG_CHAT_ID": ""}, clear=False):
            res_force = send_telegram_message("hello", {"as_of_date": "2026-12-11"}, mode="force-notify")
            self.assertFalse(res_force["ok"])
            self.assertTrue(res_force["skipped"])

            res_auto = send_telegram_message("hello", {"as_of_date": "2026-12-11"}, mode="auto")
            self.assertTrue(res_auto["ok"])
            self.assertTrue(res_auto["skipped"])


if __name__ == "__main__":
    unittest.main()
