"""Engine ④: Asymmetric Downside SemiVolatility Brake (SV25_db15 + Weekday Emergency Down-Brake 25%).

Mathematical parity with research `run_round1_sc_sv_audit.apply_semivol_brake_ext`:
- 21-day downside semivolatility: sqrt(252 * mean(min(r_core, 0)^2))
- raw_scale = clip(0.25 / dv_21, 0.25, 1.00)
- Friday / ISO week-end with deadband = 0.15:
  |tgt - cur| >= 0.15 or (tgt == 1.0 and cur < 0.999 and 1.0 - cur >= 0.15)
- Mon–Thu emergency down-brake (v2026.12-U9/U10):
  if cur - tgt >= emerg_daily_drop (0.25), brake down immediately (upward release stays Friday-only).
- Applies to Core (v2026.12-U10: 80% SC + US 65% / TW 45% Active) ONLY; CTA runs independently at 100%.
"""

from __future__ import annotations

from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from .cta_engine import week_end_mask


def compute_sv25_db15_series(
    r_core: np.ndarray,
    dates: pd.DatetimeIndex,
    td_yr: float = 262.0,
    win: int = 21,
    dv_tgt: float = 0.25,
    min_scale: float = 0.25,
    deadband: float = 0.15,
    emerg_daily_drop: Optional[float] = 0.25,
) -> pd.DataFrame:
    """Exact bit-for-bit parity with `apply_semivol_brake_ext` (v2026.12-U9 EmergDn25)."""
    n = len(r_core)
    if n != len(dates):
        raise ValueError("r_core length must match dates length")

    neg_sq = np.minimum(r_core, 0.0) ** 2
    min_p = max(10, int(win * 0.7))
    dv = np.sqrt(pd.Series(neg_sq).rolling(win, min_periods=min_p).mean().to_numpy() * td_yr)
    dv = np.where(np.isfinite(dv) & (dv > 0.03), dv, 0.18)
    raw = np.clip(dv_tgt / dv, min_scale, 1.00)
    wk_mask = week_end_mask(dates)

    # 1) Backtest execution scale: checks sig_idx = t - 1 (matches apply_semivol_brake_ext exact trajectory)
    exec_scale = np.ones(n, dtype=np.float64)
    cur = 1.0
    for t in range(1, n):
        sig_idx = t - 1
        allow = bool(wk_mask[sig_idx])
        tgt = float(raw[sig_idx])
        if allow:
            if abs(tgt - cur) >= deadband or (tgt == 1.0 and cur < 0.999 and 1.0 - cur >= deadband):
                cur = tgt
        elif emerg_daily_drop is not None and (cur - tgt) >= emerg_daily_drop:
            cur = tgt
        exec_scale[t] = cur

    # 2) Close-of-day active scale (after bar t closes)
    eod_scale = np.ones(n, dtype=np.float64)
    cur_eod = 1.0
    events: List[dict] = []
    for t in range(1, n):
        tgt = float(raw[t])
        is_fri = bool(wk_mask[t])
        trig_type = None
        if is_fri:
            if abs(tgt - cur_eod) >= deadband or (tgt == 1.0 and cur_eod < 0.999 and 1.0 - cur_eod >= deadband):
                trig_type = "friday"
        elif emerg_daily_drop is not None and (cur_eod - tgt) >= emerg_daily_drop:
            trig_type = "emerg_down"

        if trig_type is not None:
            events.append({
                "date": dates[t].strftime("%Y-%m-%d"),
                "from_scale": round(cur_eod, 4),
                "to_scale": round(tgt, 4),
                "dv_pct": round(float(dv[t]) * 100.0, 2),
                "trigger_type": trig_type,
            })
            cur_eod = tgt
        eod_scale[t] = cur_eod

    df_out = pd.DataFrame({
        "r_core": r_core,
        "downside_semivol": dv,
        "raw_scale": raw,
        "exec_scale": exec_scale,
        "eod_scale": eod_scale,
        "is_week_end": wk_mask,
    }, index=dates)
    df_out.attrs["events"] = events
    return df_out


def build_shadow_core_returns(
    us_sc_ret_series: pd.Series,
    tw_sc_ret_series: pd.Series,
    us_active_ret_series: Optional[pd.Series] = None,
    tw_active_ret_series: Optional[pd.Series] = None,
    us_weight: float = 0.60,
    w_sc: float = 0.80,
    w_act: float = 0.40,
    w_act_us: Optional[float] = None,
    w_act_tw: Optional[float] = None,
) -> pd.Series:
    """Construct the Shadow Core daily return series (v2026.12-U10: 60% US [65Act+80SC] + 40% TW [45Act+80SC]).

    Falls back gracefully to market index proxy if active constituent daily history is missing.
    Defaults w_act_us/w_act_tw to w_act (0.40) when omitted for backward compatibility.
    """
    union_idx = us_sc_ret_series.index.union(tw_sc_ret_series.index).sort_values()

    r_us_sc = us_sc_ret_series.reindex(union_idx).fillna(0.0)
    r_tw_sc = tw_sc_ret_series.reindex(union_idx).fillna(0.0)

    fallback_markets: List[str] = []
    if us_active_ret_series is not None and len(us_active_ret_series) > 10:
        r_us_act = us_active_ret_series.reindex(union_idx).fillna(0.0)
    else:
        bench_us = us_sc_ret_series.attrs.get("bench_ret") if hasattr(us_sc_ret_series, "attrs") else None
        if isinstance(bench_us, pd.Series) and len(bench_us) > 10:
            r_us_act = bench_us.reindex(union_idx).fillna(0.0)
        else:
            r_us_act = r_us_sc * 0.5
        fallback_markets.append("US")

    if tw_active_ret_series is not None and len(tw_active_ret_series) > 10:
        r_tw_act = tw_active_ret_series.reindex(union_idx).fillna(0.0)
    else:
        bench_tw = tw_sc_ret_series.attrs.get("bench_ret") if hasattr(tw_sc_ret_series, "attrs") else None
        if isinstance(bench_tw, pd.Series) and len(bench_tw) > 10:
            r_tw_act = bench_tw.reindex(union_idx).fillna(0.0)
        else:
            r_tw_act = r_tw_sc * 0.5
        fallback_markets.append("TW")

    eff_w_us = w_act if w_act_us is None else float(w_act_us)
    eff_w_tw = w_act if w_act_tw is None else float(w_act_tw)

    # Zero-double-count core approximation (small rf drift cancels around 0)
    r_us_core = eff_w_us * r_us_act + w_sc * r_us_sc
    r_tw_core = eff_w_tw * r_tw_act + w_sc * r_tw_sc
    r_dual = us_weight * r_us_core + (1.0 - us_weight) * r_tw_core
    r_dual.iloc[0] = 0.0
    r_dual.attrs["active_fallback"] = fallback_markets
    return r_dual


def compute_semivol_dashboard(
    r_dual: pd.Series,
    dv_tgt: float = 0.25,
    min_scale: float = 0.25,
    deadband: float = 0.15,
    emerg_daily_drop: Optional[float] = 0.25,
) -> dict:
    """Produce UI-ready SV25_db15 + Weekday Emergency Down-Brake card payload."""
    fallback_markets = list(r_dual.attrs.get("active_fallback", [])) if hasattr(r_dual, "attrs") else []
    r_dual = r_dual.dropna().sort_index()
    yrs = max(0.5, (r_dual.index[-1] - r_dual.index[0]).days / 365.25)
    td_yr = len(r_dual) / yrs

    df_sv = compute_sv25_db15_series(
        r_dual.to_numpy(dtype=np.float64),
        r_dual.index,
        td_yr=td_yr,
        win=21,
        dv_tgt=dv_tgt,
        min_scale=min_scale,
        deadband=deadband,
        emerg_daily_drop=emerg_daily_drop,
    )
    events = df_sv.attrs.get("events", [])
    last_ev = events[-1] if events else None

    last_row = df_sv.iloc[-1]
    cur_scale = float(last_row["eod_scale"])
    raw_scale = float(last_row["raw_scale"])
    dv_now = float(last_row["downside_semivol"])
    bar_date = df_sv.index[-1].strftime("%Y-%m-%d")

    triggered_today = last_ev is not None and last_ev["date"] == bar_date
    emerg_triggered_today = bool(triggered_today and last_ev.get("trigger_type") == "emerg_down")
    would_trigger_fri = (
        abs(raw_scale - cur_scale) >= deadband
        or (raw_scale == 1.0 and cur_scale < 0.999 and 1.0 - cur_scale >= deadband)
    )

    if cur_scale >= 0.999:
        status_label = "全速運轉 (100%)"
        status_class = "bull"
    elif cur_scale >= 0.65:
        status_label = f"溫和降速 ({cur_scale * 100:.0f}%)"
        status_class = "warning"
    else:
        status_label = f"危機急煞 ({cur_scale * 100:.0f}%)"
        status_class = "bear"

    # Compute exact downside semivol thresholds needed to step down, step up, or emergency brake
    down_trigger_scale = max(min_scale, cur_scale - deadband)
    up_trigger_scale = min(1.0, cur_scale + deadband)
    dv_to_step_down = (dv_tgt / down_trigger_scale) if cur_scale > min_scale + 1e-6 else None
    dv_to_step_up = (dv_tgt / up_trigger_scale) if cur_scale < 0.999 else None
    dv_to_emerg_down = None
    if emerg_daily_drop is not None and (cur_scale - min_scale) >= (emerg_daily_drop - 1e-9):
        emerg_trigger_scale = max(min_scale, cur_scale - emerg_daily_drop)
        dv_to_emerg_down = dv_tgt / emerg_trigger_scale

    hist_tail = df_sv.iloc[-45:]
    history = [
        {
            "date": idx.strftime("%Y-%m-%d"),
            "dv_pct": round(float(r["downside_semivol"]) * 100.0, 2),
            "raw_scale_pct": round(float(r["raw_scale"]) * 100.0, 1),
            "active_scale_pct": round(float(r["eod_scale"]) * 100.0, 1),
        }
        for idx, r in hist_tail.iterrows()
    ]

    return {
        "asof_date": bar_date,
        "downside_semivol_pct": round(dv_now * 100.0, 2),
        "target_dv_pct": round(dv_tgt * 100.0, 1),
        "deadband_pct": round(deadband * 100.0, 1),
        "emerg_daily_drop_pct": round(emerg_daily_drop * 100.0, 1) if emerg_daily_drop else None,
        "raw_scale": round(raw_scale, 4),
        "active_scale": round(cur_scale, 4),
        "status_label": status_label,
        "status_class": status_class,
        "would_trigger_friday": bool(would_trigger_fri),
        "triggered_on_latest_bar": bool(triggered_today),
        "emerg_triggered_on_latest_bar": emerg_triggered_today,
        "dv_to_step_down_pct": round(dv_to_step_down * 100.0, 2) if dv_to_step_down else None,
        "dv_to_step_up_pct": round(dv_to_step_up * 100.0, 2) if dv_to_step_up else None,
        "dv_to_emerg_down_pct": round(dv_to_emerg_down * 100.0, 2) if dv_to_emerg_down else None,
        "last_change": last_ev,
        "history": history,
        "annualized_td": round(td_yr, 1),
        "degraded_fallback": fallback_markets,
    }
