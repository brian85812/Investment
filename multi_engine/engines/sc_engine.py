"""Engine ①: Daily US (QQQ -> MNQ) & TW (IR0001 -> TMF) Scheme C v2026.11 x 0.80.

Safely imports the production `web_dashboard/app.py` via importlib under an isolated
module name (`sc_web_app`) so we reuse the exact tested multi-layer data pipeline and
Scheme C state machine with zero edits to `web_dashboard/`.
"""

from __future__ import annotations

import importlib.util
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd
import yfinance as yf

DASHBOARD_DIR = Path(__file__).resolve().parent.parent
STOCK_ROOT = DASHBOARD_DIR.parent.parent


def _resolve_web_dashboard_dir() -> Path:
    """Support both repo-embedded `web_dashboard/multi_engine/` and local `multi_engine_system/dashboard/`."""
    parent = DASHBOARD_DIR.parent
    if ((parent / "sc_legacy_app.py").exists() or (parent / "app.py").exists()) and (parent / "regime_health_check.py").exists():
        return parent
    return STOCK_ROOT / "web_dashboard"


WEB_DASHBOARD_DIR = _resolve_web_dashboard_dir()

_SC_MOD = None


def _load_sc_module():
    global _SC_MOD
    if _SC_MOD is not None:
        return _SC_MOD
    if not WEB_DASHBOARD_DIR.exists():
        return None
    wd_str = str(WEB_DASHBOARD_DIR)
    if wd_str not in sys.path:
        sys.path.insert(0, wd_str)
    legacy_path = WEB_DASHBOARD_DIR / "sc_legacy_app.py"
    app_path = legacy_path if legacy_path.exists() else (WEB_DASHBOARD_DIR / "app.py")
    if not app_path.exists():
        return None
    spec = importlib.util.spec_from_file_location("sc_web_app", str(app_path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sc_web_app"] = mod
    spec.loader.exec_module(mod)
    _SC_MOD = mod
    return mod


def replay_scheme_c_us_series(close_ser: pd.Series) -> pd.Series:
    """Exact reproduction of US QQQ Scheme C v2026.11 daily targets (t Close -> t+1 exec)."""
    s = close_ser.dropna().sort_index().astype(float)
    dates = s.index
    sma_fast = s.rolling(5).mean().to_numpy()
    sma_slow = s.rolling(220).mean().to_numpy()
    sma_bear = s.rolling(60).mean().to_numpy()
    high_bw = s.shift(1).rolling(8).max().to_numpy()
    low_bw = s.shift(1).rolling(8).min().to_numpy()
    low_v = s.rolling(20).min().to_numpy()
    close_arr = s.to_numpy()

    allocs = [0.0, 0.65, 0.85, 1.0]
    max_idx = len(allocs) - 1
    base_lev, max_lev, cooldown = 0.8, 3.0, 8
    in_trend, step_idx, last_action_idx = False, 0, -999
    pre_bull_on, v_rebound_on = False, False
    targets = np.full(len(dates), base_lev, dtype=np.float64)

    for i in range(len(dates)):
        c, sf, ss, sb, hb, lb, lv = (
            close_arr[i], sma_fast[i], sma_slow[i], sma_bear[i],
            high_bw[i], low_bw[i], low_v[i],
        )
        if np.isnan(ss) or np.isnan(hb) or np.isnan(lb):
            targets[i] = base_lev
            continue
        if sf < ss or c < ss:
            in_trend = False
            step_idx = 0
        elif sf >= ss and c >= ss and not in_trend:
            in_trend = True
            pre_bull_on = False

        if not in_trend:
            cur_b, is_deep = base_lev, False
            if np.isfinite(sb) and sb < ss * 0.97 and sf < sb:
                cur_b, is_deep, pre_bull_on, v_rebound_on = 0.4, True, False, False
            elif np.isfinite(sb):
                if c >= sb and sf >= sb:
                    if c > hb:
                        pre_bull_on = True
                else:
                    pre_bull_on = False
                if pre_bull_on:
                    cur_b = 1.0
            if not is_deep and np.isfinite(lv) and lv > 0:
                if not v_rebound_on and (c / lv - 1.0) >= 0.15:
                    v_rebound_on = True
                elif v_rebound_on and c < lb:
                    v_rebound_on = False
            target = 2.0 if (v_rebound_on and cur_b < 2.0) else cur_b
        else:
            pre_bull_on = False
            if i - last_action_idx >= cooldown:
                if c > hb and step_idx < max_idx and (np.isnan(sb) or sf >= sb):
                    step_idx += 1
                    last_action_idx = i
                elif c < lb and step_idx > 0:
                    step_idx -= 1
                    last_action_idx = i
            ap = allocs[step_idx]
            target = base_lev * (1.0 - ap) + max_lev * ap
            if v_rebound_on:
                if c < lb or target >= 2.0:
                    v_rebound_on = False
                else:
                    target = 2.0
            if ss > 0 and (c / ss) > 1.16:
                target = min(target, 1.8)
        targets[i] = target

    return pd.Series(targets, index=dates, dtype=float)


def replay_scheme_c_tw_series(close_ser: pd.Series) -> pd.Series:
    """Exact reproduction of TW IR0001 Scheme C v2026.11 daily targets."""
    s = close_ser.dropna().sort_index().astype(float)
    dates = s.index
    sma_fast = s.rolling(8).mean().to_numpy()
    sma_slow = s.rolling(220).mean().to_numpy()
    sma_bear = s.rolling(60).mean().to_numpy()
    high_bw = s.shift(1).rolling(15).max().to_numpy()
    low_bw = s.shift(1).rolling(25).min().to_numpy()
    low_v = s.rolling(20).min().to_numpy()
    close_arr = s.to_numpy()

    allocs = [0.0, 0.50, 0.75, 0.90, 1.0]
    max_idx = len(allocs) - 1
    base_lev, max_lev, cooldown = 1.0, 3.0, 10
    in_trend, step_idx, last_action_idx = False, 0, -999
    bear_counter, accel_left = 0, 0
    pre_bull_on, v_rebound_on = False, False
    targets = np.full(len(dates), base_lev, dtype=np.float64)

    for i in range(len(dates)):
        c, sf, ss, sb, hb, lb, lv = (
            close_arr[i], sma_fast[i], sma_slow[i], sma_bear[i],
            high_bw[i], low_bw[i], low_v[i],
        )
        if np.isnan(ss) or np.isnan(hb) or np.isnan(lb):
            targets[i] = base_lev
            continue
        if sf < ss or c < ss:
            in_trend, step_idx, accel_left = False, 0, 0
        elif sf >= ss and c >= ss and not in_trend:
            in_trend = True
            pre_bull_on = False
            if bear_counter >= 40:
                accel_left = 252
            bear_counter = 0

        if not in_trend:
            bear_counter += 1
            cur_b, is_deep = base_lev, False
            if np.isfinite(sb) and sb < ss * 0.97 and sf < sb:
                cur_b, is_deep, pre_bull_on, v_rebound_on = 0.5, True, False, False
            elif np.isfinite(sb):
                if c >= sb and sf >= sb:
                    if c > hb:
                        pre_bull_on = True
                else:
                    pre_bull_on = False
                if pre_bull_on:
                    cur_b = 1.2
            if not is_deep and np.isfinite(lv) and lv > 0:
                if not v_rebound_on and (c / lv - 1.0) >= 0.15:
                    v_rebound_on = True
                elif v_rebound_on and c < lb:
                    v_rebound_on = False
            target = 2.0 if (v_rebound_on and cur_b < 2.0) else cur_b
        else:
            pre_bull_on = False
            cur_base = 1.2 if accel_left > 0 else base_lev
            if accel_left > 0:
                accel_left -= 1
            if i - last_action_idx >= cooldown:
                if c > hb and step_idx < max_idx:
                    step_idx += 1
                    last_action_idx = i
                elif c < lb and step_idx > 0:
                    step_idx -= 1
                    last_action_idx = i
            ap = allocs[step_idx]
            target = cur_base * (1.0 - ap) + max_lev * ap
            if v_rebound_on:
                if c < lb or target >= 2.0:
                    v_rebound_on = False
                else:
                    target = 2.0
        targets[i] = target

    return pd.Series(targets, index=dates, dtype=float)


def _format_sc_card(raw_sig: dict, futures_symbol: str, multiplier: float, scale_factor: float = 0.80) -> dict:
    raw_t = float(raw_sig.get("target_today", 0.0))
    raw_y = float(raw_sig.get("target_yesterday", raw_t))
    eff_t = round(raw_t * scale_factor, 4)
    eff_y = round(raw_y * scale_factor, 4)
    state = raw_sig.get("strategy_state") or {}
    cd = state.get("cooldown") or {}
    close_px = float(raw_sig.get("close", 0.0))
    slow_ma = float(raw_sig.get("sma_slow_val", 0.0))

    return {
        "ticker": raw_sig.get("ticker"),
        "name": raw_sig.get("name"),
        "futures_symbol": futures_symbol,
        "multiplier": multiplier,
        "date": raw_sig.get("date"),
        "expected_session": raw_sig.get("expected_session"),
        "is_stale": bool(raw_sig.get("is_stale", False)),
        "data_status": raw_sig.get("data_status", "ok"),
        "source_layer": raw_sig.get("source_layer", "yfinance"),
        "close": round(close_px, 2),
        "spot_ref": raw_sig.get("spot_ref"),
        "sma_fast_val": round(float(raw_sig.get("sma_fast_val", 0.0)), 2),
        "sma_slow_val": round(slow_ma, 2),
        "ma220_dist_pct": round((close_px / slow_ma - 1.0) * 100.0, 2) if slow_ma > 0 else 0.0,
        "high_bw": round(float(raw_sig.get("high_bw", 0.0)), 2),
        "low_bw": round(float(raw_sig.get("low_bw", 0.0)), 2),
        "in_trend": bool(raw_sig.get("in_trend", False)),
        "step_idx": int(raw_sig.get("step_idx", 0)),
        "max_steps": int(raw_sig.get("max_steps", 3)),
        "raw_sc_target": round(raw_t, 2),
        "raw_sc_yesterday": round(raw_y, 2),
        "sc_80_target": eff_t,
        "sc_80_yesterday": eff_y,
        "sc_delta": round(eff_t - eff_y, 4),
        "signal_changed_today": bool(raw_sig.get("signal_changed_today", False)),
        "state_label": state.get("label", "未知"),
        "cooldown_active": bool(cd.get("active", False)),
        "cooldown_remaining": int(cd.get("remaining_days", 0)),
        "ext_guard_active": bool(raw_sig.get("ext_guard_active", False)),
        "deep_bear_active": bool(raw_sig.get("deep_bear_active", False)),
        "v_rebound_active": bool(raw_sig.get("v_rebound_active", False)),
        "last_signal_change": raw_sig.get("last_signal_change"),
        "explanation": raw_sig.get("explanation", ""),
    }


def simulate_scheme_c_daily_returns(
    ret_ser: pd.Series,
    targets_ser: pd.Series,
    sp_ann: float = 0.003,
    fut_cost_bps: float = 2.0,
    roll_bps_yr: float = 8.0,
) -> pd.Series:
    """Exact causal parity with research `simulate_scheme_c_window` (natural drift + +0.15x trim).

    Uses rf=0.0 to match `semivol_engine` zero-double-count Shadow Core construction.
    """
    r_arr = ret_ser.fillna(0.0).to_numpy(dtype=np.float64)
    t_arr = targets_ser.reindex(ret_ser.index).ffill().fillna(float(targets_ser.iloc[0])).to_numpy(dtype=np.float64)
    n = len(r_arr)
    out = np.zeros(n, dtype=np.float64)
    sp_daily = sp_ann / 252.0
    roll_daily = (roll_bps_yr / 10000.0) / 252.0
    cost_rate = fut_cost_bps / 10000.0

    sim_l = float(t_arr[0]) if n > 0 else 0.0
    for t in range(1, n):
        tgt = float(t_arr[t - 1])
        prev_tgt = float(t_arr[t - 2]) if t >= 2 else tgt
        trade_cost = 0.0
        if t >= 2 and round(tgt, 2) != round(prev_tgt, 2):
            is_step_down = round(tgt, 2) < round(prev_tgt, 2)
            if not (is_step_down and sim_l <= tgt):
                trade_cost = abs(tgt - sim_l) * cost_rate
                sim_l = tgt
        elif t >= 2 and sim_l > tgt + 0.15:
            trade_cost = (sim_l - tgt) * cost_rate
            sim_l = tgt

        rq = r_arr[t]
        b_cost = sim_l * (sp_daily + roll_daily)
        net_day = sim_l * rq - b_cost
        out[t] = (1.0 - trade_cost) * (1.0 + net_day) - 1.0
        if (1.0 + net_day) > 1e-9:
            sim_l = sim_l * (1.0 + rq) / (1.0 + net_day)
        else:
            sim_l = 0.0
    return pd.Series(out, index=ret_ser.index, dtype=float)


def fetch_live_quotes_for_sizing() -> dict:
    """Fetch reference futures/FX quotes for contract count sizing (graceful fallbacks)."""
    defaults = {
        "NQ_F": 21500.0,      # MNQ = $2 * index
        "TWII": 23000.0,      # TMF = NT$10 * index
        "GC_F": 2650.0,       # 1OZ = 1 oz * price (MGC = 10 oz)
        "ZN_F": 110.0,        # ZN = $1,000 * price
        "TNX": 4.25,          # 10Y Yield Futures (in %)
        "CL_F": 70.0,         # MCL = 100 bbl * price
        "USD_TWD": 32.5,
    }
    ticker_map = {
        "NQ_F": "NQ=F",
        "TWII": "^TWII",
        "GC_F": "GC=F",
        "ZN_F": "ZN=F",
        "TNX": "^TNX",
        "CL_F": "CL=F",
        "USD_TWD": "TWD=X",
    }
    fallback_keys = []
    try:
        df = yf.download(list(ticker_map.values()), period="10d", auto_adjust=False, progress=False)
        close_df = df["Close"] if isinstance(df.columns, pd.MultiIndex) else df[["Close"]]
        for k, tk in ticker_map.items():
            got = False
            if tk in close_df.columns:
                ser = close_df[tk].dropna().astype(float)
                if k == "USD_TWD" and len(ser) >= 5:
                    med = float(ser.median())
                    ser = ser[(ser / med - 1.0).abs() < 0.05]
                if len(ser) > 0 and np.isfinite(ser.iloc[-1]) and ser.iloc[-1] > 0:
                    defaults[k] = round(float(ser.iloc[-1]), 2)
                    got = True
            if not got:
                fallback_keys.append(k)
    except Exception:
        fallback_keys = list(ticker_map.keys())
    defaults["_fallback_keys"] = fallback_keys
    return defaults


def compute_sc_dashboard() -> Tuple[dict, pd.Series, pd.Series]:
    """Compute US & TW Scheme C signals plus daily SC strategy return series for Shadow Core."""
    sc_mod = _load_sc_module()
    if sc_mod is None:
        raise RuntimeError(f"Cannot locate web_dashboard/app.py at {WEB_DASHBOARD_DIR}")

    qqq_raw = sc_mod.compute_signal(
        name="美股 QQQ", ticker="QQQ",
        base_leverage=0.8, max_leverage=3.0,
        fast_ma=5, slow_ma=220, breakout_window=8, breakout_up=8, breakout_dn=8, cooldown=8,
        allocs=[0.0, 0.65, 0.85, 1.0],
        grace_days=0,
        extension_guard={"threshold": 1.16, "cap": 1.8},
        deep_bear_guard={"bear_ma": 60, "ratio": 0.97, "deep_base": 0.4, "add_above_bear": True},
        add_above_bear=True,
        pre_bull_boost=1.0,
        v_rebound_boost={"win": 20, "thresh": 0.15, "lev": 2.0},
    )
    tw_raw = sc_mod.compute_signal(
        name="台股 IR0001", ticker="IR0001",
        base_leverage=1.0, max_leverage=3.0,
        fast_ma=8, slow_ma=220, breakout_window=15, breakout_up=15, breakout_dn=25, cooldown=10,
        allocs=[0.0, 0.50, 0.75, 0.90, 1.0],
        grace_days=0,
        bull_acceleration={"enable": True, "accel_base": 1.2, "accel_days": 252, "min_bear_days": 40},
        deep_bear_guard={"bear_ma": 60, "ratio": 0.97, "deep_base": 0.5},
        add_above_bear=False,
        pre_bull_boost=1.2,
        v_rebound_boost={"win": 20, "thresh": 0.15, "lev": 2.0},
    )

    if qqq_raw is None or tw_raw is None:
        raise RuntimeError("Scheme C signal returned None for QQQ or IR0001")

    # Fetch daily series to compute lagged SC strategy daily returns for SV25_db15 Shadow Core
    df_qqq = sc_mod.fetch_robust_market_data("QQQ")
    df_tw = sc_mod.fetch_robust_market_data("IR0001")

    def _to_naive_close(df: pd.DataFrame, col: str = "Close") -> pd.Series:
        s = df[col] if col in df.columns else df["Close"]
        s = s.dropna().astype(float).sort_index()
        if hasattr(s.index, "tz") and s.index.tz is not None:
            s.index = s.index.tz_localize(None)
        s.index = s.index.normalize()
        return s[~s.index.duplicated(keep="last")]

    qqq_adj = _to_naive_close(df_qqq, "Close")
    qqq_sig = _to_naive_close(df_qqq, "Raw Close" if "Raw Close" in df_qqq.columns else "Close")
    tw_px = _to_naive_close(df_tw, "Close")

    us_targets = replay_scheme_c_us_series(qqq_sig).reindex(qqq_adj.index).ffill().fillna(0.8)
    tw_targets = replay_scheme_c_tw_series(tw_px)

    r_qqq = qqq_adj.pct_change().fillna(0.0)
    r_tw = tw_px.pct_change().fillna(0.0)

    r_us_sc = simulate_scheme_c_daily_returns(r_qqq, us_targets, sp_ann=0.003).iloc[-300:]
    r_tw_sc = simulate_scheme_c_daily_returns(r_tw, tw_targets, sp_ann=0.005).iloc[-300:]
    r_us_sc.attrs["bench_ret"] = r_qqq.iloc[-300:]
    r_tw_sc.attrs["bench_ret"] = r_tw.iloc[-300:]

    us_card = _format_sc_card(qqq_raw, futures_symbol="MNQ", multiplier=2.0, scale_factor=0.80)
    tw_card = _format_sc_card(tw_raw, futures_symbol="TMF", multiplier=10.0, scale_factor=0.80)

    # Also capture spot TWII ref if available on IR0001 card
    quotes = fetch_live_quotes_for_sizing()
    if isinstance(tw_card.get("spot_ref"), dict) and tw_card["spot_ref"].get("close"):
        quotes["TWII"] = round(float(tw_card["spot_ref"]["close"]), 2)
        if isinstance(quotes.get("_fallback_keys"), list) and "TWII" in quotes["_fallback_keys"]:
            quotes["_fallback_keys"].remove("TWII")

    return {
        "us": us_card,
        "tw": tw_card,
        "quotes": quotes,
    }, r_us_sc, r_tw_sc
