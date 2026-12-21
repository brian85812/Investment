import sys
import unittest
from pathlib import Path

DASH_DIR = Path(__file__).resolve().parent.parent
if str(DASH_DIR) not in sys.path:
    sys.path.insert(0, str(DASH_DIR))

import pandas as pd

from engines.active_screener import (
    _score_universe_snapshot,
    compute_rank_tilt_weights,
    compute_rebalance_diff,
    compute_tw_screener,
    compute_us_screener,
)


class TestActiveScreener(unittest.TestCase):
    def test_buffer_keep_sell_and_quality_filter(self):
        ranked = []
        for rk in range(1, 31):
            sym = f"STK{rk:02d}"
            # Rank 4 fails TW bottom-20% revenue quality filter
            rev_ok = False if rk == 4 else True
            ranked.append({
                "rank": rk,
                "ticker": sym,
                "name": sym,
                "rev_filter_pass": rev_ok,
            })

        # Hold #1 (keep), #15 (keep inside Top 20 buffer), #4 (failed rev filter -> sell), #25 (outside Top 20 -> sell)
        diff = compute_rebalance_diff(
            ranked,
            current_holdings=["STK01", "STK15", "STK04", "STK25"],
            top_n=10,
            buffer_n=20,
            symbol_key="ticker",
        )
        self.assertEqual([r["ticker"] for r in diff["keep"]], ["STK01", "STK15"])
        self.assertEqual([r["ticker"] for r in diff["sell"]], ["STK04", "STK25"])
        self.assertEqual(len(diff["target_symbols"]), 10)
        self.assertNotIn("STK04", diff["target_symbols"])
        self.assertNotIn("STK25", diff["target_symbols"])
        self.assertIn("STK15", diff["target_symbols"])
        self.assertIn("STK02", diff["target_symbols"])

    def test_u6_us_ev_sales_and_tw_top50_pe_offline(self):
        us_scr, us_ret = compute_us_screener(refresh_live=False)
        self.assertEqual(us_scr["val_metric"], "EV/Sales")
        self.assertEqual(len(us_scr["default_top10"]), 10)
        self.assertGreaterEqual(us_scr["universe_count"], 80)
        self.assertIsNotNone(us_ret)
        self.assertTrue(len(us_ret) >= 200)
        self.assertIsNotNone(us_scr["ranked"][0]["val_ratio"])
        self.assertTrue(0.0 <= us_scr["ranked"][0]["val_rel_3y_pct"] <= 100.0)
        self.assertIsInstance(us_scr.get("price_map"), dict)
        self.assertGreater(len(us_scr["price_map"]), 0)
        self.assertIn(us_scr.get("regime_mode"), ("NORMAL_M50V50", "STRESS_M70V30"))
        self.assertTrue(bool(us_scr.get("regime_label")))
        self.assertIsInstance(us_scr.get("regime_weights"), dict)
        self.assertIsInstance(us_scr.get("regime_metrics"), dict)

        tw_scr, tw_ret = compute_tw_screener(refresh_live=False)
        self.assertIn(tw_scr["val_metric"], ("PE_TTM", "PB"))
        self.assertEqual(len(tw_scr["default_top10"]), 10)
        self.assertGreaterEqual(tw_scr["universe_count"], 30)
        self.assertLessEqual(tw_scr["universe_count"], 45)
        self.assertIsNotNone(tw_ret)
        self.assertTrue(len(tw_ret) >= 200)
        self.assertIsInstance(tw_scr.get("price_map"), dict)
        self.assertGreater(len(tw_scr["price_map"]), 0)
        self.assertIn(tw_scr.get("regime_mode"), ("BULL_PE_TTM", "BEAR_PB"))
        self.assertTrue(bool(tw_scr.get("regime_label")))
        self.assertIsInstance(tw_scr.get("regime_weights"), dict)
        self.assertIsInstance(tw_scr.get("regime_metrics"), dict)
        ranked_codes = {r["code"] for r in tw_scr["ranked"]}
        for fin_code in ("2881", "2882", "2891", "2886"):
            self.assertNotIn(fin_code, ranked_codes)
        for stale_code in ("2498", "3673"):
            self.assertNotIn(stale_code, ranked_codes)

    def test_score_universe_snapshot_custom_weights(self):
        # Stock A: top momentum (+20%), expensive (0.85 val_pct)
        # Stock B: weak momentum (-10%), super cheap (0.10 val_pct)
        mom = pd.Series({"A": 0.20, "B": -0.10, "C": 0.05})
        val = pd.Series({"A": 0.85, "B": 0.10, "C": 0.50})
        sc_eq = _score_universe_snapshot(mom, val, w_mom=0.5, w_val=0.5)
        sc_stress = _score_universe_snapshot(mom, val, w_mom=0.7, w_val=0.3)
        # Under 50/50 they are symmetric; under 70/30 stress A strictly beats B
        self.assertGreater(float(sc_stress["A"]), float(sc_stress["B"]))
        self.assertGreater(float(sc_stress["A"] - sc_stress["B"]), float(sc_eq["A"] - sc_eq["B"]))

    def test_rank_tilt_weights_and_u9_payload(self):
        w10 = compute_rank_tilt_weights(10, 1.30, 0.70)
        self.assertEqual(len(w10), 10)
        self.assertAlmostEqual(sum(w10), 1.0, places=9)
        self.assertAlmostEqual(w10[0], 0.13, places=6)
        self.assertAlmostEqual(w10[-1], 0.07, places=6)

        us_scr, _ = compute_us_screener(refresh_live=False)
        tw_scr, _ = compute_tw_screener(refresh_live=False)
        for scr in (us_scr, tw_scr):
            self.assertEqual(scr.get("weight_mode"), "rank_tilt_130_070")
            self.assertEqual(scr.get("lazy_keep_band_pct"), 3.0)
            top10_wts = [r.get("target_weight_pct") for r in scr["ranked"][:10]]
            self.assertTrue(all(w is not None for w in top10_wts))
            self.assertAlmostEqual(sum(top10_wts), 100.0, delta=0.1)
            self.assertGreater(top10_wts[0], top10_wts[-1])
            self.assertIsNone(scr["ranked"][10].get("target_weight_pct"))

    def test_split_immunity_on_10_for_1_stock_split(self):
        from engines.active_screener import _stitch_live_prices_split_safe

        idx_hist = pd.bdate_range("2026-12-01", "2026-12-04")
        idx_live = pd.bdate_range("2026-12-02", "2026-12-08")
        # Historical pre-split price = $1000, EV/Sales = 10.0x
        adj_hist = pd.DataFrame({"AAA": [1000.0, 1000.0, 1000.0, 1000.0]}, index=idx_hist)
        cls_hist = pd.DataFrame({"AAA": [1000.0, 1000.0, 1000.0, 1000.0]}, index=idx_hist)
        val_hist = pd.DataFrame({"AAA": [10.0, 10.0, 10.0, 10.0]}, index=idx_hist)
        # Live Yahoo download retroactively adjusts prior prices by /10; stock rises +2% after split
        live_adj = pd.DataFrame({"AAA": [100.0, 100.0, 100.0, 102.0, 102.0]}, index=idx_live)
        live_cls = pd.DataFrame({"AAA": [1000.0, 1000.0, 1000.0, 102.0, 102.0]}, index=idx_live)

        adj_all, cls_all, val_all = _stitch_live_prices_split_safe(
            adj_hist, cls_hist, live_adj, live_cls, ["AAA"], val_hist=val_hist
        )
        # Adjusted price & EV/Sales must reflect +2% gain (NOT fake -90% split crash!)
        self.assertAlmostEqual(float(adj_all.loc["2026-12-08", "AAA"]), 1020.0, places=6)
        self.assertAlmostEqual(float(val_all.loc["2026-12-08", "AAA"]), 10.2, places=6)
        # Raw close must preserve actual post-split market quote for share-count sizing
        self.assertAlmostEqual(float(cls_all.loc["2026-12-08", "AAA"]), 102.0, places=6)


if __name__ == "__main__":
    unittest.main()
