"""Optional Satellite Engine: Weekly Friday BTC-USD > 50MA (IBIT 5%, Never-Refill / >8% Harvest).

v2026.12-U10 specifications:
- Signal: BTC-USD daily close (UTC complete bars only) vs 50-day simple moving average (50MA).
- Locked strictly every Friday UTC close -> next bar execution (no midweek whipsaw flips).
- Allocation: 5% target of grand total net worth (spot ETF IBIT, strictly unlevered, isolated from core margin).
- One-Way Ratchet / Never-Refill: harvest excess above 8% back to US/TW core; never refill from core if below 5%.
"""

from __future__ import annotations

import pickle
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np
import pandas as pd
import yfinance as yf

from .cta_engine import _fetch_yahoo_direct, drop_incomplete_session_bars

DASHBOARD_DIR = Path(__file__).resolve().parent.parent
CACHE_DIR = DASHBOARD_DIR / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
IBIT_CACHE_PKL = CACHE_DIR / "ibit_satellite_recent.pkl"
RESEARCH_FOUR_ROUTES_PKL = (
    DASHBOARD_DIR.parent.parent
    / "research"
    / "val_universe_audit_20261214"
    / "raw"
    / "four_routes_market_cache.pkl"
)


def drop_incomplete_btc_bars(
    ser: pd.Series,
    now_utc: Optional[datetime] = None,
) -> pd.Series:
    """Drop today's incomplete UTC bar (and any future bar) for 24/7 BTC-USD."""
    if ser is None or len(ser) == 0:
        return ser
    clean = ser.dropna().sort_index().astype(float)
    if hasattr(clean.index, "tz") and clean.index.tz is not None:
        clean.index = clean.index.tz_convert("UTC").tz_localize(None)
    clean = clean[~clean.index.duplicated(keep="last")]
    if now_utc is None:
        now_dt = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        now_dt = now_utc.replace(tzinfo=timezone.utc)
    else:
        now_dt = now_utc.astimezone(timezone.utc)

    idx_dates = pd.DatetimeIndex(clean.index).date
    keep_mask = idx_dates < now_dt.date()
    return clean.loc[keep_mask].copy()


def compute_btc_50ma_series(
    btc_close: pd.Series,
    ma_win: int = 50,
) -> pd.DataFrame:
    """Compute causal Friday-locked BTC-USD > 50MA trend signal."""
    px = btc_close.dropna().sort_index().astype(float)
    if hasattr(px.index, "tz") and px.index.tz is not None:
        px.index = px.index.tz_convert("UTC").tz_localize(None)
    px = px[~px.index.duplicated(keep="last")]
    n = len(px)
    if n < 25:
        raise ValueError(f"Insufficient BTC-USD bars for {ma_win}MA calculation: {n}")

    min_p = max(20, int(ma_win * 0.7))
    sma = px.rolling(ma_win, min_periods=min_p).mean()
    sma_arr = sma.to_numpy(dtype=np.float64)
    px_arr = px.to_numpy(dtype=np.float64)
    raw_on = np.where(np.isfinite(sma_arr), px_arr > sma_arr, False).astype(bool)
    is_friday = np.asarray(px.index.weekday == 4, dtype=bool)

    # 1) Backtest execution flag: check sig_idx = t - 1 (Friday close locks next bar execution)
    exec_on = np.zeros(n, dtype=bool)
    cur_exec = False
    for t in range(1, n):
        sig_idx = t - 1
        if bool(is_friday[sig_idx]) and np.isfinite(sma_arr[sig_idx]):
            cur_exec = bool(raw_on[sig_idx])
        exec_on[t] = cur_exec

    # 2) Close-of-day settled active flag (updates on Friday closes)
    eod_on = np.zeros(n, dtype=bool)
    cur_eod = False
    events: List[dict] = []
    for t in range(n):
        if bool(is_friday[t]) and np.isfinite(sma_arr[t]):
            nxt = bool(raw_on[t])
            if nxt != cur_eod:
                events.append({
                    "date": px.index[t].strftime("%Y-%m-%d"),
                    "from_on": bool(cur_eod),
                    "to_on": bool(nxt),
                    "btc_close": round(float(px_arr[t]), 2),
                    "sma_50": round(float(sma_arr[t]), 2),
                })
                cur_eod = nxt
        eod_on[t] = cur_eod

    df_out = pd.DataFrame({
        "close": px_arr,
        "sma_50": sma_arr,
        "raw_on": raw_on,
        "exec_on": exec_on,
        "eod_on": eod_on,
        "is_friday": is_friday,
    }, index=px.index)
    df_out.attrs["events"] = events
    return df_out


def _extract_yf_close(df: pd.DataFrame, ticker: str) -> Optional[pd.Series]:
    if df is None or len(df) == 0:
        return None
    try:
        close_obj = df["Close"] if "Close" in df.columns else df
        if isinstance(close_obj, pd.DataFrame):
            if ticker in close_obj.columns:
                ser = close_obj[ticker]
            else:
                ser = close_obj.iloc[:, 0]
        else:
            ser = close_obj
        ser = ser.dropna().sort_index().astype(float)
        return ser if len(ser) > 0 else None
    except Exception:
        return None


def _normalize_ibit_series(ser: Optional[pd.Series]) -> Optional[pd.Series]:
    if ser is None or len(ser) == 0:
        return None
    clean = ser.dropna().sort_index().astype(float)
    if hasattr(clean.index, "tz") and clean.index.tz is not None:
        clean.index = clean.index.tz_localize(None)
    clean = clean[~clean.index.duplicated(keep="last")]
    clean = drop_incomplete_session_bars(clean, market="US")
    return clean if len(clean) > 0 else None


def _load_research_fallback() -> Tuple[Optional[pd.Series], Optional[pd.Series]]:
    if not RESEARCH_FOUR_ROUTES_PKL.exists():
        return None, None
    try:
        with open(RESEARCH_FOUR_ROUTES_PKL, "rb") as f:
            raw = pickle.load(f)
        if not isinstance(raw, dict):
            return None, None
        btc = None
        ibit = None
        for k in ("btc_close", "BTC-USD", "btc"):
            if k in raw and isinstance(raw[k], pd.Series) and len(raw[k]) >= 40:
                btc = raw[k].dropna().sort_index().astype(float)
                break
        for k in ("ibit_close", "IBIT", "ibit"):
            if k in raw and isinstance(raw[k], pd.Series) and len(raw[k]) >= 1:
                ibit = raw[k].dropna().sort_index().astype(float)
                break
        if btc is None and isinstance(raw.get("prices"), pd.DataFrame):
            px_df = raw["prices"]
            if "BTC-USD" in px_df.columns:
                btc = px_df["BTC-USD"].dropna().sort_index().astype(float)
            if "IBIT" in px_df.columns:
                ibit = px_df["IBIT"].dropna().sort_index().astype(float)
        if btc is not None:
            btc = drop_incomplete_btc_bars(btc)
        ibit = _normalize_ibit_series(ibit)
        return btc, ibit
    except Exception:
        return None, None


def fetch_ibit_satellite_prices(
    cache_ttl_sec: int = 3600 * 4,
) -> Tuple[Optional[pd.Series], Optional[pd.Series]]:
    """Fetch recent BTC-USD and IBIT series with local cache and graceful offline fallbacks."""
    cached_btc: Optional[pd.Series] = None
    cached_ibit: Optional[pd.Series] = None
    if IBIT_CACHE_PKL.exists():
        try:
            with open(IBIT_CACHE_PKL, "rb") as f:
                cached = pickle.load(f)
            if isinstance(cached, dict):
                if isinstance(cached.get("BTC-USD"), pd.Series):
                    cached_btc = drop_incomplete_btc_bars(cached["BTC-USD"])
                if isinstance(cached.get("IBIT"), pd.Series):
                    cached_ibit = _normalize_ibit_series(cached["IBIT"])
            age = time.time() - IBIT_CACHE_PKL.stat().st_mtime
            if age < cache_ttl_sec and cached_btc is not None and len(cached_btc) >= 40 and cached_ibit is not None:
                return cached_btc, cached_ibit
        except Exception:
            pass

    btc_ser: Optional[pd.Series] = None
    ibit_ser: Optional[pd.Series] = None

    # Primary: yfinance
    try:
        df_btc = yf.download("BTC-USD", period="1y", auto_adjust=True, progress=False)
        s = _extract_yf_close(df_btc, "BTC-USD")
        if s is not None:
            s = drop_incomplete_btc_bars(s)
            if len(s) >= 40:
                btc_ser = s
    except Exception:
        pass

    try:
        df_ibit = yf.download("IBIT", period="6mo", auto_adjust=True, progress=False)
        s = _normalize_ibit_series(_extract_yf_close(df_ibit, "IBIT"))
        if s is not None and len(s) >= 1:
            ibit_ser = s
    except Exception:
        pass

    # Secondary: direct Yahoo chart API
    if btc_ser is None:
        s = _fetch_yahoo_direct("BTC-USD", days=400)
        if s is not None:
            s = drop_incomplete_btc_bars(s)
            if len(s) >= 40:
                btc_ser = s

    if ibit_ser is None:
        s = _normalize_ibit_series(_fetch_yahoo_direct("IBIT", days=180))
        if s is not None and len(s) >= 1:
            ibit_ser = s

    # Tertiary: stale cache fallback
    if btc_ser is None and cached_btc is not None and len(cached_btc) >= 40:
        btc_ser = cached_btc
    if ibit_ser is None and cached_ibit is not None:
        ibit_ser = cached_ibit

    # Quaternary: research pickle fallback
    if btc_ser is None or ibit_ser is None:
        fb_btc, fb_ibit = _load_research_fallback()
        if btc_ser is None and fb_btc is not None and len(fb_btc) >= 40:
            btc_ser = fb_btc
        if ibit_ser is None and fb_ibit is not None:
            ibit_ser = fb_ibit

    if btc_ser is not None and len(btc_ser) >= 40 and ibit_ser is not None and len(ibit_ser) >= 1:
        try:
            with open(IBIT_CACHE_PKL, "wb") as f:
                pickle.dump({"BTC-USD": btc_ser, "IBIT": ibit_ser}, f)
        except Exception:
            pass

    return btc_ser, ibit_ser


def compute_ibit_satellite_dashboard(
    btc_series: Optional[pd.Series] = None,
    ibit_series: Optional[pd.Series] = None,
    ma_win: int = 50,
    target_weight: float = 0.05,
    trim_cap: float = 0.08,
) -> dict:
    """Compute UI/API-ready payload for the 5% IBIT (BTC-USD > 50MA) Never-Refill satellite."""
    if btc_series is None and ibit_series is None:
        btc_series, ibit_series = fetch_ibit_satellite_prices()

    rule_summary = (
        f"每週五 UTC 收盤判定 BTC-USD > {ma_win}MA｜目標 {target_weight * 100:.0f}% 總資產現貨 IBIT"
        f"（嚴禁槓桿・永不補血・>{trim_cap * 100:.0f}% 單向收割回主盤）"
    )

    ibit_price: Optional[float] = None
    ibit_asof_date: Optional[str] = None
    if ibit_series is not None and len(ibit_series.dropna()) > 0:
        ib_clean = ibit_series.dropna().sort_index().astype(float)
        ibit_price = round(float(ib_clean.iloc[-1]), 2)
        ibit_asof_date = ib_clean.index[-1].strftime("%Y-%m-%d")

    if btc_series is None or len(btc_series.dropna()) < 40:
        return {
            "asof_date": None,
            "latest_friday_date": None,
            "btc_close": None,
            "btc_sma50": None,
            "dist_to_50ma_pct": None,
            "ibit_price": ibit_price,
            "ibit_asof_date": ibit_asof_date,
            "ma_win": int(ma_win),
            "target_weight": float(target_weight),
            "trim_cap": float(trim_cap),
            "never_refill": True,
            "raw_signal_on": False,
            "active_signal_on": False,
            "triggered_on_latest_friday": False,
            "would_flip_friday": False,
            "status_label": "🟡 資料暫缺 (暫維持 0% 空手停短債)",
            "status_class": "neutral",
            "last_change": None,
            "history": [],
            "rule_summary": rule_summary,
            "degraded": True,
        }

    df = compute_btc_50ma_series(btc_series, ma_win=ma_win)
    events = df.attrs.get("events", [])
    last_ev = events[-1] if events else None

    last_row = df.iloc[-1]
    last_dt = df.index[-1]
    asof_date = last_dt.strftime("%Y-%m-%d")
    btc_close = float(last_row["close"])
    btc_sma50 = float(last_row["sma_50"]) if np.isfinite(last_row["sma_50"]) else None
    dist_pct = ((btc_close / btc_sma50 - 1.0) * 100.0) if (btc_sma50 is not None and btc_sma50 > 0) else None
    raw_on = bool(last_row["raw_on"])
    active_on = bool(last_row["eod_on"])

    fri_rows = df.loc[df["is_friday"]]
    latest_friday_date = fri_rows.index[-1].strftime("%Y-%m-%d") if len(fri_rows) > 0 else None
    triggered_on_latest_friday = bool(
        last_ev is not None
        and latest_friday_date is not None
        and last_ev["date"] == latest_friday_date
        and (last_dt - pd.Timestamp(latest_friday_date)).days <= 3
    )
    would_flip_friday = bool(raw_on != active_on)

    if active_on:
        status_label = f"🟢 趨勢多頭 (持有 {target_weight * 100:.0f}% IBIT)"
        status_class = "bull"
    else:
        status_label = "🟡 趨勢空手 (0% 停泊短債)"
        status_class = "neutral"

    hist_tail = df.iloc[-60:]
    history = [
        {
            "date": idx.strftime("%Y-%m-%d"),
            "close": round(float(r["close"]), 2),
            "sma50": round(float(r["sma_50"]), 2) if np.isfinite(r["sma_50"]) else None,
            "active_on": bool(r["eod_on"]),
        }
        for idx, r in hist_tail.iterrows()
    ]

    return {
        "asof_date": asof_date,
        "latest_friday_date": latest_friday_date,
        "btc_close": round(btc_close, 2),
        "btc_sma50": round(btc_sma50, 2) if btc_sma50 is not None else None,
        "dist_to_50ma_pct": round(dist_pct, 2) if dist_pct is not None else None,
        "ibit_price": ibit_price,
        "ibit_asof_date": ibit_asof_date,
        "ma_win": int(ma_win),
        "target_weight": float(target_weight),
        "trim_cap": float(trim_cap),
        "never_refill": True,
        "raw_signal_on": raw_on,
        "active_signal_on": active_on,
        "triggered_on_latest_friday": triggered_on_latest_friday,
        "would_flip_friday": would_flip_friday,
        "status_label": status_label,
        "status_class": status_class,
        "last_change": last_ev,
        "history": history,
        "rule_summary": rule_summary,
        "degraded": False,
    }
