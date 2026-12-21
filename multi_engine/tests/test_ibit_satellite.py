import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

DASH_DIR = Path(__file__).resolve().parent.parent
if str(DASH_DIR) not in sys.path:
    sys.path.insert(0, str(DASH_DIR))

from engines.ibit_satellite import (
    compute_btc_50ma_series,
    compute_ibit_satellite_dashboard,
    drop_incomplete_btc_bars,
)


class TestIbitSatellite(unittest.TestCase):
    def test_drop_incomplete_btc_bars(self):
        dates = pd.date_range("2026-12-15", periods=6, freq="D", tz="UTC")
        ser = pd.Series([100.0, 101.0, 102.0, 103.0, 104.0, 105.0], index=dates)
        cleaned = drop_incomplete_btc_bars(ser, now_utc=datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(str(cleaned.index[-1].date()), "2026-12-18")
        self.assertEqual(len(cleaned), 4)

    def test_friday_only_50ma_causality_and_no_midweek_flip(self):
        # Starts Monday 2026-10-05; stay flat at 100 for 55 days so 50MA=100
        dates = pd.date_range("2026-10-05", periods=75, freq="D")
        vals = np.full(len(dates), 100.0, dtype=np.float64)
        # Midweek spike on Wed 2026-12-02 (index 58) & Thu 2026-12-03 (index 59), then drop back before Friday
        wed_idx = dates.get_loc(pd.Timestamp("2026-12-02"))
        fri_idx = dates.get_loc(pd.Timestamp("2026-12-04"))
        fri2_idx = dates.get_loc(pd.Timestamp("2026-12-11"))
        vals[wed_idx] = 150.0
        vals[wed_idx + 1] = 140.0
        vals[fri_idx] = 95.0  # Friday below 50MA -> stays OFF
        # Next week spike sustained through Friday 2026-12-11
        vals[fri_idx + 1 : fri2_idx + 1] = 160.0
        vals[fri2_idx + 1 :] = 165.0

        df = compute_btc_50ma_series(pd.Series(vals, index=dates), ma_win=50)
        # Midweek spike must NOT flip eod_on or exec_on
        self.assertFalse(bool(df["eod_on"].iloc[wed_idx]))
        self.assertFalse(bool(df["eod_on"].iloc[wed_idx + 1]))
        self.assertFalse(bool(df["eod_on"].iloc[fri_idx]))
        self.assertFalse(bool(df["eod_on"].iloc[fri_idx + 2]))  # Sunday still locked OFF
        # Friday 2026-12-11 close flips eod_on ON; Saturday exec_on becomes ON
        self.assertTrue(bool(df["eod_on"].iloc[fri2_idx]))
        self.assertFalse(bool(df["exec_on"].iloc[fri2_idx]))
        self.assertTrue(bool(df["exec_on"].iloc[fri2_idx + 1]))

    def test_ibit_dashboard_payload_and_degraded_fallback(self):
        dates = pd.date_range("2026-09-01", periods=110, freq="D")
        vals = np.linspace(50000.0, 42000.0, len(dates))
        ib_dates = pd.bdate_range("2026-11-01", periods=30)
        ib_vals = np.full(len(ib_dates), 25.82)

        snap = compute_ibit_satellite_dashboard(
            btc_series=pd.Series(vals, index=dates),
            ibit_series=pd.Series(ib_vals, index=ib_dates),
            ma_win=50,
            target_weight=0.05,
            trim_cap=0.08,
        )
        self.assertFalse(snap["degraded"])
        self.assertFalse(snap["active_signal_on"])
        self.assertEqual(snap["target_weight"], 0.05)
        self.assertEqual(snap["trim_cap"], 0.08)
        self.assertTrue(snap["never_refill"])
        self.assertEqual(snap["ibit_price"], 25.82)
        self.assertIsNotNone(snap["btc_sma50"])
        self.assertLess(snap["dist_to_50ma_pct"], 0.0)
        self.assertEqual(len(snap["history"]), 60)

        deg = compute_ibit_satellite_dashboard(btc_series=None, ibit_series=pd.Series(ib_vals, index=ib_dates))
        self.assertTrue(deg["degraded"])
        self.assertFalse(deg["active_signal_on"])
        self.assertEqual(deg["ibit_price"], 25.82)


if __name__ == "__main__":
    unittest.main()
