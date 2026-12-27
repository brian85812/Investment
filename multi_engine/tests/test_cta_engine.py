import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

DASH_DIR = Path(__file__).resolve().parent.parent
RESEARCH_AUDIT_DIR = DASH_DIR.parent.parent / "research" / "qqq_final_audit_20261206"
for p in (DASH_DIR, RESEARCH_AUDIT_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from engines.cta_engine import (
    CTA_SPECS,
    compute_cta_dashboard,
    compute_cta_leg_series,
    compute_weekly_vix_boost_series,
    drop_incomplete_session_bars,
    week_end_mask,
)
try:
    from audit_cta_comprehensive_robustness import build_cta_param
except ImportError:
    build_cta_param = None


class TestCtaEngine(unittest.TestCase):
    @unittest.skipIf(build_cta_param is None, "requires local research/ dir")
    def test_exact_parity_with_research_build_cta_param(self):
        rng = np.random.default_rng(7)
        dates = pd.bdate_range("2022-01-03", periods=450)
        rets = rng.normal(0.0004, 0.015, size=len(dates))
        px = pd.Series(100.0 * np.cumprod(1.0 + rets), index=dates, name="GLD")

        df_dash = compute_cta_leg_series(px, fast_ma=126, slow_ma=200, vol_tgt=0.03, max_w=0.15, deadband=0.05)

        m_us = np.ones(len(dates), dtype=bool)
        rf_us = np.zeros(len(dates), dtype=np.float64)
        wk = week_end_mask(dates)
        etfs = pd.DataFrame({"GLD": px})
        ex_res, lv_res = build_cta_param(
            etfs, m_us, rf_us, assets=("GLD",), fast_ma=126, slow_ma=200,
            vol_tgt=0.03, max_w=0.15, deadband=0.05, cost_bps=0.0, sp_ann=0.0, weekly_mask=wk,
        )

        np.testing.assert_allclose(np.abs(df_dash["exec_weight"].to_numpy()), lv_res, atol=1e-12)
        # Check exact return parity: ex_res[t] == exec_weight[t] * r[t]
        r_a = px.pct_change().fillna(0.0).to_numpy()
        expected_ex = df_dash["exec_weight"].to_numpy() * r_a
        expected_ex[0] = 0.0
        np.testing.assert_allclose(expected_ex, ex_res, atol=1e-12)

    def test_zero_signal_flattens_immediately_past_deadband(self):
        # Construct series sitting right between 126MA and 200MA after an uptrend so signal == 0
        dates = pd.bdate_range("2023-01-02", periods=260)
        vals = np.concatenate([
            np.linspace(100.0, 140.0, 220),
            np.linspace(132.0, 130.0, 40),
        ])
        px = pd.Series(vals, index=dates)
        df = compute_cta_leg_series(px, deadband=0.14)  # large deadband would block normal moves, but 0 flattens
        zero_fri = df[(df["signal"] == 0.0) & df["is_week_end"]]
        self.assertGreater(len(zero_fri), 0)
        self.assertEqual(float(zero_fri.iloc[-1]["eod_weight"]), 0.0)

    def test_midweek_final_bar_does_not_trigger_friday_rule(self):
        # End on a Wednesday (weekday=2); is_week_end[-1] must be False
        dates = pd.bdate_range("2025-01-01", "2026-12-09")
        self.assertEqual(dates[-1].weekday(), 2)
        wk = week_end_mask(dates)
        self.assertFalse(bool(wk[-1]))

    def test_cta_specs_use_fine_micro_contracts(self):
        by_key = {s["key"]: s for s in CTA_SPECS}
        self.assertEqual(by_key["GLD"]["futures_symbol"], "1OZ")
        self.assertEqual(by_key["GLD"]["multiplier"], 1.0)
        self.assertAlmostEqual(float(by_key["GLD"]["max_w"]), 0.15)
        self.assertFalse(by_key["GLD"]["direction_invert"])

        self.assertEqual(by_key["IEF"]["futures_symbol"], "10Y")
        self.assertEqual(by_key["IEF"]["sizing_mode"], "dv01_yield")
        self.assertAlmostEqual(float(by_key["IEF"]["max_w"]), 0.25)
        self.assertTrue(by_key["IEF"]["direction_invert"])
        self.assertAlmostEqual(float(by_key["IEF"]["unit_notional_usd"]), 13888.89, places=2)

        self.assertEqual(by_key["USO"]["futures_symbol"], "MCL")
        self.assertAlmostEqual(float(by_key["USO"]["max_w"]), 0.15)
        self.assertEqual(by_key["USO"]["multiplier"], 100.0)

    def test_u8_golden_combo_ief_cap25_and_weekly_vix_boost(self):
        # Smooth upward series (~7.5% ann vol) -> uncapped 3%/vol is ~40%, should cap at 0.25 for IEF
        dates = pd.bdate_range("2025-01-06", periods=260)
        rets = np.array([0.004 if i % 2 == 0 else -0.0025 for i in range(len(dates))], dtype=float)
        px_lowvol = pd.Series(100.0 * np.cumprod(1.0 + rets), index=dates)
        df_ief = compute_cta_leg_series(px_lowvol, fast_ma=126, slow_ma=200, vol_tgt=0.03, max_w=0.25, deadband=0.05)
        self.assertGreater(float(df_ief.iloc[-1]["eod_weight"]), 0.20)
        self.assertAlmostEqual(float(df_ief.iloc[-1]["eod_weight"]), 0.25, places=3)

        # Weekly Friday VIX boost lock: Mon..Thu spike > 22 before Friday must NOT flip eod_boost mid-week
        # Pick 2026-12-07 (Mon) .. 2026-12-16 (Wed)
        v_dates = pd.bdate_range("2026-11-16", "2026-12-16")
        v_vals = np.full(len(v_dates), 18.0, dtype=float)
        # Spike on Friday 2026-12-11 so 10MA > 22
        v_vals[v_dates >= pd.Timestamp("2026-12-04")] = 28.0
        # Drop back below 22 midweek on Mon-Wed (2026-12-14..16) with very low prints -> should stay locked at 1.35 until Fri 12/18
        v_vals[v_dates >= pd.Timestamp("2026-12-14")] = 5.0
        vix_ser = pd.Series(v_vals, index=v_dates)
        df_vb = compute_weekly_vix_boost_series(v_dates, vix_ser, thr=22.0, mult=1.75)
        self.assertAlmostEqual(float(df_vb.loc[pd.Timestamp("2026-12-11"), "eod_boost"]), 1.75, places=4)
        self.assertAlmostEqual(float(df_vb.loc[pd.Timestamp("2026-12-16"), "eod_boost"]), 1.75, places=4)

        # Also test midweek jump > 22 BEFORE Friday does NOT flip eod_boost yet
        v_vals2 = np.full(len(v_dates), 16.0, dtype=float)
        v_vals2[v_dates >= pd.Timestamp("2026-12-14")] = 40.0  # Mon-Wed only -> Fri 12/11 had 16 <= 22
        df_vb2 = compute_weekly_vix_boost_series(v_dates, pd.Series(v_vals2, index=v_dates), thr=22.0, mult=1.75)
        self.assertAlmostEqual(float(df_vb2.loc[pd.Timestamp("2026-12-11"), "eod_boost"]), 1.00, places=4)
        self.assertAlmostEqual(float(df_vb2.loc[pd.Timestamp("2026-12-16"), "eod_boost"]), 1.00, places=4)

        # compute_cta_dashboard end-to-end with high Friday VIX, mid VIX (21 > 20 default), vs calm Friday VIX
        px_map = {"GLD": px_lowvol, "IEF": px_lowvol, "USO": px_lowvol}
        vix_high = pd.Series(28.0, index=dates)
        vix_mid = pd.Series(21.0, index=dates)
        vix_calm = pd.Series(16.0, index=dates)
        dash_hi = compute_cta_dashboard(prices_map=px_map, vix_series=vix_high)
        dash_mid = compute_cta_dashboard(prices_map=px_map, vix_series=vix_mid)
        dash_lo = compute_cta_dashboard(prices_map=px_map, vix_series=vix_calm)
        self.assertEqual(dash_hi["vix_boost_thr"], 20.0)
        self.assertEqual(dash_mid["vix_boost_thr"], 20.0)
        self.assertEqual(dash_lo["vix_boost_thr"], 20.0)
        self.assertTrue(dash_hi["vix_boost_active"])
        self.assertTrue(dash_mid["vix_boost_active"])
        self.assertFalse(dash_lo["vix_boost_active"])
        self.assertIn("vix_boost_last_change", dash_hi)
        self.assertIn("vix_boost_last_change", dash_lo)
        if dash_hi["vix_boost_last_change"] is not None:
            for k in ("date", "from_mult", "to_mult"):
                self.assertIn(k, dash_hi["vix_boost_last_change"])
        by_leg_hi = {l["key"]: l for l in dash_hi["legs"]}
        by_leg_lo = {l["key"]: l for l in dash_lo["legs"]}
        self.assertAlmostEqual(by_leg_lo["GLD"]["active_total_weight"], 0.15, places=3)
        self.assertAlmostEqual(by_leg_lo["IEF"]["active_total_weight"], 0.25, places=3)
        self.assertAlmostEqual(by_leg_hi["GLD"]["active_total_weight"], round(0.15 * 1.75, 4), places=3)
        self.assertAlmostEqual(by_leg_hi["IEF"]["active_total_weight"], round(0.25 * 1.75, 4), places=3)

    def test_week_end_mask_triggers_thursday_before_us_friday_holiday(self):
        # 2026-04-02 is Thursday before Good Friday (2026-04-03) -> must trigger
        dates_gf = pd.bdate_range("2026-03-23", "2026-04-02")
        self.assertEqual(dates_gf[-1].weekday(), 3)
        self.assertTrue(bool(week_end_mask(dates_gf)[-1]))

        # 2026-07-02 is Thursday before observed July 3 (Independence Day 2026-07-04 is Sat) -> must trigger
        dates_jul = pd.bdate_range("2026-06-22", "2026-07-02")
        self.assertEqual(dates_jul[-1].weekday(), 3)
        self.assertTrue(bool(week_end_mask(dates_jul)[-1]))

        # 2026-12-10 is regular Thursday before normal Friday -> must NOT trigger
        dates_reg = pd.bdate_range("2026-12-01", "2026-12-10")
        self.assertEqual(dates_reg[-1].weekday(), 3)
        self.assertFalse(bool(week_end_mask(dates_reg)[-1]))

    def test_drop_incomplete_session_bars_us_and_tw(self):
        idx = pd.to_datetime(["2026-12-11", "2026-12-14", "2026-12-15"])
        ser = pd.Series([100.0, 101.0, 102.0], index=idx)

        # US midday on 2026-12-15 (11:30 ET < 16:15 ET) -> drop 2026-12-15
        us_midday = datetime(2026, 12, 15, 11, 30, tzinfo=ZoneInfo("America/New_York"))
        res_us_mid = drop_incomplete_session_bars(ser, market="US", now_dt=us_midday)
        self.assertEqual(list(res_us_mid.index.strftime("%Y-%m-%d")), ["2026-12-11", "2026-12-14"])

        # US after close on 2026-12-15 (16:20 ET >= 16:15 ET) -> keep 2026-12-15
        us_close = datetime(2026, 12, 15, 16, 20, tzinfo=ZoneInfo("America/New_York"))
        res_us_cls = drop_incomplete_session_bars(ser, market="US", now_dt=us_close)
        self.assertEqual(list(res_us_cls.index.strftime("%Y-%m-%d")), ["2026-12-11", "2026-12-14", "2026-12-15"])

        # TW intraday on 2026-12-15 (10:30 Taipei < 13:45) -> drop 2026-12-15
        tw_mid = datetime(2026, 12, 15, 10, 30, tzinfo=ZoneInfo("Asia/Taipei"))
        res_tw_mid = drop_incomplete_session_bars(ser, market="TW", now_dt=tw_mid)
        self.assertEqual(list(res_tw_mid.index.strftime("%Y-%m-%d")), ["2026-12-11", "2026-12-14"])

    def test_10y_dynamic_modified_duration_scaling(self):
        from engines.cta_engine import compute_10y_unit_notional_usd

        u_low, d_low = compute_10y_unit_notional_usd(2.0)
        u_mid, d_mid = compute_10y_unit_notional_usd(4.25)
        u_hi, d_hi = compute_10y_unit_notional_usd(7.0)
        # Higher yield -> shorter modified duration -> larger equivalent notional per $10 DV01 contract
        self.assertGreater(d_low, d_mid)
        self.assertGreater(d_mid, d_hi)
        self.assertLess(u_low, u_mid)
        self.assertLess(u_mid, u_hi)
        self.assertAlmostEqual(u_mid, 10.0 / (d_mid * 0.0001), delta=25.0)


if __name__ == "__main__":
    unittest.main()
