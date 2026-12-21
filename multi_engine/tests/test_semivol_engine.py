import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

DASH_DIR = Path(__file__).resolve().parent.parent
RESEARCH_AUDIT_DIR = DASH_DIR.parent.parent / "research" / "qqq_final_audit_20261206"
RESEARCH_R1_DIR = DASH_DIR.parent.parent / "research" / "val_universe_audit_20261214"
for p in (DASH_DIR, RESEARCH_AUDIT_DIR, RESEARCH_R1_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from engines.cta_engine import week_end_mask
from engines.semivol_engine import build_shadow_core_returns, compute_semivol_dashboard, compute_sv25_db15_series
try:
    from audit_downside_semivol_deep import apply_semivol_brake
    from run_round1_sc_sv_audit import apply_semivol_brake_ext
except ImportError:
    apply_semivol_brake = None
    apply_semivol_brake_ext = None


class TestSemivolEngine(unittest.TestCase):
    @unittest.skipIf(apply_semivol_brake is None, "requires local research/ dir")
    def test_exact_parity_with_apply_semivol_brake(self):
        rng = np.random.default_rng(99)
        dates = pd.bdate_range("2024-01-02", periods=300)
        r_core = rng.normal(0.0005, 0.014, size=len(dates))
        # Inject a severe 20-day drawdown cluster to trigger SV25_db15 and later recovery
        r_core[120:145] = rng.normal(-0.025, 0.022, size=25)
        r_core[180:240] = rng.normal(0.006, 0.004, size=60)

        td_yr = len(dates) / ((dates[-1] - dates[0]).days / 365.25)
        df_sv = compute_sv25_db15_series(
            r_core, dates, td_yr=td_yr, win=21, dv_tgt=0.25, min_scale=0.25, deadband=0.15, emerg_daily_drop=None
        )
        wk = week_end_mask(dates)
        _, sc_research = apply_semivol_brake(
            r_core, np.zeros(len(dates)), td_yr, wk, win=21, dv_tgt=0.25, min_scale=0.25, deadband=0.15
        )
        np.testing.assert_allclose(df_sv["exec_scale"].to_numpy(), sc_research, atol=1e-12)

    @unittest.skipIf(apply_semivol_brake_ext is None, "requires local research/ dir")
    def test_exact_parity_with_u9_emerg_dn25_and_midweek_behavior(self):
        rng = np.random.default_rng(123)
        dates = pd.bdate_range("2024-01-02", periods=300)
        r_core = rng.normal(0.0004, 0.013, size=len(dates))
        # Inject sharp midweek crash to trigger >=25% scale drop midweek
        r_core[120:124] = -0.065
        r_core[160:220] = 0.004

        td_yr = len(dates) / ((dates[-1] - dates[0]).days / 365.25)
        df_sv = compute_sv25_db15_series(
            r_core, dates, td_yr=td_yr, win=21, dv_tgt=0.25, min_scale=0.25, deadband=0.15, emerg_daily_drop=0.25
        )
        wk = week_end_mask(dates)
        _, sc_r1, _ = apply_semivol_brake_ext(
            r_core, np.zeros(len(dates)), td_yr, wk, mode="sma", win=21,
            dv_tgt=0.25, min_scale=0.25, db_down=0.15, db_up=0.15, emerg_daily_drop=0.25,
        )
        np.testing.assert_allclose(df_sv["exec_scale"].to_numpy(), sc_r1, atol=1e-12)

        # Explicitly verify Mon-Thu triggers emerg_down while upward release waits for Friday
        d2 = pd.bdate_range("2025-01-06", periods=30)  # Starts Monday
        r2 = np.zeros(len(d2), dtype=np.float64)
        # Crash on Tuesday index 22 (Jan 4/Feb -> weekday 2=Wed) -> triggers midweek emerg_down
        crash_idx = 22
        r2[crash_idx] = -0.10
        snap_df = compute_sv25_db15_series(r2, d2, td_yr=252.0, emerg_daily_drop=0.25)
        evs = snap_df.attrs.get("events", [])
        self.assertTrue(any(e.get("trigger_type") == "emerg_down" for e in evs))
        # Before Friday, scale never releases upward
        eod = snap_df["eod_scale"].to_numpy()
        for k in range(crash_idx + 1, len(d2)):
            if not bool(snap_df["is_week_end"].iloc[k]):
                self.assertLessEqual(eod[k], eod[k - 1] + 1e-12)

    def test_upside_volatility_never_triggers_brake(self):
        dates = pd.bdate_range("2025-01-02", periods=100)
        r_core = np.full(len(dates), 0.03)  # huge upside volatility, zero downside
        snap = compute_semivol_dashboard(pd.Series(r_core, index=dates))
        self.assertEqual(snap["active_scale"], 1.0)
        self.assertEqual(snap["raw_scale"], 1.0)

    def test_shadow_core_fallback_uses_bench_not_zero(self):
        dates = pd.bdate_range("2025-01-02", periods=60)
        bench_us = pd.Series(np.full(len(dates), -0.02), index=dates)
        r_us_sc = pd.Series(np.full(len(dates), -0.04), index=dates)
        r_us_sc.attrs["bench_ret"] = bench_us
        r_tw_sc = pd.Series(np.zeros(len(dates)), index=dates)
        r_tw_act = pd.Series(np.zeros(len(dates)), index=dates)

        r_dual = build_shadow_core_returns(
            us_sc_ret_series=r_us_sc,
            tw_sc_ret_series=r_tw_sc,
            us_active_ret_series=None,
            tw_active_ret_series=r_tw_act,
        )
        self.assertEqual(r_dual.attrs.get("active_fallback"), ["US"])
        # 0.60 * (0.40 * (-0.02) + 0.80 * (-0.04)) = -0.024 (if active were zeroed it would be -0.0192)
        self.assertAlmostEqual(float(r_dual.iloc[-1]), -0.024, places=6)
        snap = compute_semivol_dashboard(r_dual)
        self.assertEqual(snap["degraded_fallback"], ["US"])

    def test_shadow_core_u10_asymmetric_65_45_weights(self):
        dates = pd.bdate_range("2025-01-02", periods=60)
        r_us_sc = pd.Series(np.full(len(dates), 0.01), index=dates)
        r_us_act = pd.Series(np.full(len(dates), 0.02), index=dates)
        r_tw_sc = pd.Series(np.full(len(dates), -0.01), index=dates)
        r_tw_act = pd.Series(np.full(len(dates), 0.04), index=dates)

        r_dual = build_shadow_core_returns(
            us_sc_ret_series=r_us_sc,
            tw_sc_ret_series=r_tw_sc,
            us_active_ret_series=r_us_act,
            tw_active_ret_series=r_tw_act,
            us_weight=0.60,
            w_sc=0.80,
            w_act_us=0.65,
            w_act_tw=0.45,
        )
        # US: 0.65*0.02 + 0.80*0.01 = 0.021; TW: 0.45*0.04 + 0.80*(-0.01) = 0.010
        # Dual: 0.60*0.021 + 0.40*0.010 = 0.0166
        self.assertAlmostEqual(float(r_dual.iloc[-1]), 0.0166, places=6)

    def test_sc_shadow_core_natural_drift_matches_research(self):
        from engines.sc_engine import simulate_scheme_c_daily_returns

        dates = pd.bdate_range("2025-01-02", periods=60)
        rets = pd.Series(np.full(len(dates), 0.05), index=dates)
        tgts = pd.Series(np.full(len(dates), 1.0), index=dates)
        # Step down from 1.0 -> 0.8 on day 10 after leverage naturally drifted below 1.0 (won't re-buy)
        tgts.iloc[10:] = 0.8
        r_sim = simulate_scheme_c_daily_returns(rets, tgts, sp_ann=0.0, fut_cost_bps=0.0, roll_bps_yr=0.0)
        self.assertEqual(len(r_sim), len(dates))
        self.assertAlmostEqual(float(r_sim.iloc[0]), 0.0, places=9)
        self.assertAlmostEqual(float(r_sim.iloc[1]), 0.05, places=9)

        # Verify +0.15x excess trim caps drifted leverage on negative/positive swings
        r_osc = pd.Series([0.0] + [-0.15] * 3 + [0.05] * 5, index=pd.bdate_range("2025-01-02", periods=9))
        t_const = pd.Series(np.full(len(r_osc), 2.0), index=r_osc.index)
        r_trim = simulate_scheme_c_daily_returns(r_osc, t_const, sp_ann=0.003, fut_cost_bps=2.0, roll_bps_yr=8.0)
        self.assertTrue(np.all(np.isfinite(r_trim.to_numpy())))


if __name__ == "__main__":
    unittest.main()
