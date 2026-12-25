"""Engine ③: Weekly Tradable Macro CTA (GLD -> 1OZ, IEF -> 10Y, USO -> MCL).

v2026.12-U8 Golden Combo parity with `research/val_universe_audit_20261214`:
- 126MA / 200MA dual trend signal (+1 / 0 / -1)
- 63-day annualized volatility targeting (floor 8%) with 3% risk budget and 5% deadband
  (signal == 0 flattens immediately), evaluated every Friday / last trading day of ISO week
- Per-asset total-portfolio caps: GLD/USO ±15% (±25% US pool), IEF ±25% (±41.7% US pool)
  to eliminate 20Y low-vol Treasury risk-parity cap starvation
- Weekly Friday VIX 10MA > 22 panic multiplier (×1.75, locked Friday close -> next Mon exec)
"""

from __future__ import annotations

import json
import pickle
import ssl
import time
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yfinance as yf

DASHBOARD_DIR = Path(__file__).resolve().parent.parent
CACHE_DIR = DASHBOARD_DIR / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
RESEARCH_CTA_PKL = (
    DASHBOARD_DIR.parent.parent
    / "research"
    / "qqq_final_audit_20261206"
    / "raw"
    / "tradable_cta_etfs_20y.pkl"
)

CTA_SPECS = [
    {
        "key": "GLD",
        "signal_ticker": "GLD",
        "name": "黃金趨勢線",
        "futures_symbol": "1OZ",
        "futures_name": "1盎司微黃金 1OZ (現金結算)",
        "multiplier": 1.0,  # 1 troy oz (~$2,650-$4,000 notional)
        "sizing_mode": "price_mult",
        "unit_notional_usd": None,
        "direction_invert": False,
        "quote_ticker": "GC=F",
        "default_price": 2650.0,
        "max_w": 0.15,
        "currency": "USD",
    },
    {
        "key": "IEF",
        "signal_ticker": "IEF",
        "name": "美債趨勢線",
        "futures_symbol": "10Y",
        "futures_name": "微10年美債殖利率 10Y (⚠️反向)",
        "multiplier": 10.0,  # DV01 = $10 per bp (0.01% yield move)
        "sizing_mode": "dv01_yield",
        "unit_notional_usd": 13888.89,  # $10 / (7.2y modified duration * 0.0001)
        "direction_invert": True,
        "quote_ticker": "^TNX",
        "default_price": 4.25,
        "max_w": 0.25,
        "currency": "USD",
    },
    {
        "key": "USO",
        "signal_ticker": "USO",
        "name": "原油趨勢線",
        "futures_symbol": "MCL",
        "futures_name": "微輕原油 MCL",
        "multiplier": 100.0,  # 100 barrels
        "sizing_mode": "price_mult",
        "unit_notional_usd": None,
        "direction_invert": False,
        "quote_ticker": "CL=F",
        "default_price": 70.0,
        "max_w": 0.15,
        "currency": "USD",
    },
]


def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm for Easter Sunday."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday_of_month(year: int, month: int, weekday: int, nth: int) -> date:
    d = date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + timedelta(days=offset + 7 * (nth - 1))


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    if month == 12:
        d = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        d = date(year, month + 1, 1) - timedelta(days=1)
    offset = (d.weekday() - weekday) % 7
    return d - timedelta(days=offset)


def _observed_fixed_holiday(year: int, month: int, day: int) -> date:
    d = date(year, month, day)
    if d.weekday() == 5:  # Saturday -> observed Friday
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> observed Monday
        return d + timedelta(days=1)
    return d


def is_us_market_holiday(d: date) -> bool:
    """Return True if d is an NYSE full market holiday."""
    y = d.year
    holidays = {
        _observed_fixed_holiday(y, 1, 1),      # New Year's Day (current year)
        _observed_fixed_holiday(y + 1, 1, 1),  # New Year's Day next year (if Dec 31 is Fri)
        _nth_weekday_of_month(y, 1, 0, 3),     # MLK Day
        _nth_weekday_of_month(y, 2, 0, 3),     # Presidents' Day
        _easter_sunday(y) - timedelta(days=2), # Good Friday
        _last_weekday_of_month(y, 5, 0),       # Memorial Day
        _observed_fixed_holiday(y, 7, 4),      # Independence Day
        _nth_weekday_of_month(y, 9, 0, 1),     # Labor Day
        _nth_weekday_of_month(y, 11, 3, 4),    # Thanksgiving
        _observed_fixed_holiday(y, 12, 25),    # Christmas
    }
    if y >= 2022:
        holidays.add(_observed_fixed_holiday(y, 6, 19))  # Juneteenth
    return d in holidays


def is_us_early_close_day(d: date) -> bool:
    """Return True for NYSE 13:00 ET early-close sessions (Day after Thanksgiving, Dec 24, Jul 3)."""
    if d.weekday() >= 5 or is_us_market_holiday(d):
        return False
    tg = _nth_weekday_of_month(d.year, 11, 3, 4)
    if d == tg + timedelta(days=1):
        return True
    if d.month == 12 and d.day == 24:
        return True
    if d.month == 7 and d.day == 3 and date(d.year, 7, 4).weekday() < 5:
        return True
    return False


def drop_incomplete_session_bars(
    obj: pd.Series | pd.DataFrame,
    market: str = "US",
    now_dt: Optional[datetime] = None,
) -> pd.Series | pd.DataFrame:
    """Drop today's intraday partial bar (or future bar) before computing EOD signals."""
    if obj is None or len(obj) == 0:
        return obj
    if market.upper() == "US":
        tz = ZoneInfo("America/New_York")
        cutoff = None
    else:
        tz = ZoneInfo("Asia/Taipei")
        cutoff = (13, 45)
    if now_dt is None:
        now_loc = datetime.now(tz)
    elif now_dt.tzinfo is None:
        now_loc = now_dt.replace(tzinfo=tz)
    else:
        now_loc = now_dt.astimezone(tz)

    idx_dates = pd.DatetimeIndex(obj.index).date
    today_loc = now_loc.date()
    if market.upper() == "US":
        cutoff = (13, 15) if is_us_early_close_day(today_loc) else (16, 15)
    if now_loc.weekday() < 5 and (now_loc.hour, now_loc.minute) < cutoff:
        keep_mask = idx_dates < today_loc
    else:
        keep_mask = idx_dates <= today_loc
    return obj.loc[keep_mask].copy()


def week_end_mask(dates: pd.DatetimeIndex) -> np.ndarray:
    """True on the last trading bar of each ISO calendar week.

    For historical bars (t < n-1), compares ISO year-week with bar t+1.
    For the final live bar (t = n-1), returns True if Friday (weekday >= 4) OR
    Thursday immediately preceding an NYSE Friday holiday (e.g. Good Friday).
    """
    s = pd.Series(dates)
    iso = s.dt.isocalendar()
    yw = iso["year"].astype(int) * 100 + iso["week"].astype(int)
    mask = (yw != yw.shift(-1)).to_numpy(dtype=bool, copy=True)
    if len(dates) > 0:
        last_d = dates[-1].date()
        is_fri_or_later = last_d.weekday() >= 4
        is_thu_before_us_holiday = (last_d.weekday() == 3) and is_us_market_holiday(last_d + timedelta(days=1))
        mask[-1] = bool(is_fri_or_later or is_thu_before_us_holiday)
    return mask


def compute_cta_leg_series(
    px: pd.Series,
    fast_ma: int = 126,
    slow_ma: int = 200,
    vol_tgt: float = 0.03,
    max_w: float = 0.15,
    deadband: float = 0.05,
) -> pd.DataFrame:
    """Compute daily raw weights and Friday-locked active weights for one CTA asset.

    Exact parity with `build_cta_param`:
    - sma_f = rolling(fast_ma, min_periods=max(20, int(fast_ma*0.75)))
    - sma_s = rolling(slow_ma, min_periods=max(20, int(slow_ma*0.75)))
    - v63 = (pct_change().rolling(63, min_periods=30).std() * sqrt(252)).clip(lower=0.08).fillna(0.15)
    - On each bar t >= 1, checks `sig_idx = t - 1` (close signal executed next day, gated on weekly_mask[sig_idx]).
      Also exposes `eod_tgt_today` (the target weight calculated using bar t's own close for live EOD decision).
    """
    px = px.dropna().sort_index().astype(float)
    n = len(px)
    if n < 60:
        raise ValueError(f"Insufficient bars for CTA calculation: {n}")

    min_fast = max(20, int(fast_ma * 0.75))
    min_slow = max(20, int(slow_ma * 0.75))
    sma_f = px.rolling(fast_ma, min_periods=min_fast).mean()
    sma_s = px.rolling(slow_ma, min_periods=min_slow).mean()
    v63 = px.pct_change().rolling(63, min_periods=30).std() * np.sqrt(252.0)
    v63 = v63.clip(lower=0.08).fillna(0.15)

    sig_arr = 0.5 * np.where(px > sma_f, 1.0, -1.0) + 0.5 * np.where(px > sma_s, 1.0, -1.0)
    raw_w = np.clip(sig_arr * (vol_tgt / v63.to_numpy(dtype=np.float64)), -max_w, max_w)
    wk_mask = week_end_mask(px.index)

    # Next-day execution position tracking (matches build_cta_param bit-for-bit)
    exec_w = np.zeros(n, dtype=np.float64)
    cur_w = float(raw_w[0])
    exec_w[0] = cur_w
    for t in range(1, n):
        sig_idx = t - 1
        allow = bool(wk_mask[sig_idx])
        tgt = float(raw_w[sig_idx])
        if allow and (abs(tgt - cur_w) >= deadband or (tgt == 0.0 and cur_w != 0.0)):
            cur_w = tgt
        exec_w[t] = cur_w

    # Close-of-day settled active weight (after today's close triggers if today is week_end)
    eod_w = np.zeros(n, dtype=np.float64)
    cur_eod = float(raw_w[0])
    eod_w[0] = cur_eod
    events = []
    for t in range(1, n):
        tgt = float(raw_w[t])
        if bool(wk_mask[t]) and (abs(tgt - cur_eod) >= deadband or (tgt == 0.0 and cur_eod != 0.0)):
            events.append({
                "date": px.index[t].strftime("%Y-%m-%d"),
                "from_w": round(cur_eod, 4),
                "to_w": round(tgt, 4),
            })
            cur_eod = tgt
        eod_w[t] = cur_eod

    df_out = pd.DataFrame({
        "close": px.to_numpy(dtype=np.float64),
        "sma_fast": sma_f.to_numpy(dtype=np.float64),
        "sma_slow": sma_s.to_numpy(dtype=np.float64),
        "vol_63d": v63.to_numpy(dtype=np.float64),
        "signal": sig_arr,
        "raw_weight": raw_w,
        "exec_weight": exec_w,
        "eod_weight": eod_w,
        "is_week_end": wk_mask,
    }, index=px.index)
    df_out.attrs["events"] = events
    return df_out


def _fetch_yahoo_direct(ticker: str, days: int = 800) -> Optional[pd.Series]:
    try:
        ctx = ssl.create_default_context()
        p2 = int(time.time()) + 86400
        p1 = p2 - days * 86400
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
            f"?period1={p1}&period2={p2}&interval=1d&events=div%2Csplits"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        res = payload["chart"]["result"][0]
        ts = res["timestamp"]
        adj = list(res["indicators"]["adjclose"][0]["adjclose"])
        meta = res.get("meta") or {}
        if len(ts) > 0 and len(adj) > 0 and (adj[-1] is None or not np.isfinite(float(adj[-1]))):
            rmp = meta.get("regularMarketPrice")
            rmt = meta.get("regularMarketTime")
            reg_end = ((meta.get("currentTradingPeriod") or {}).get("regular") or {}).get("end")
            if (
                rmp is not None
                and np.isfinite(float(rmp))
                and float(rmp) > 0
                and rmt is not None
                and reg_end is not None
                and time.time() >= float(reg_end) + 300
            ):
                try:
                    ex_tz = ZoneInfo(meta.get("exchangeTimezoneName") or "America/New_York")
                except Exception:
                    ex_tz = ZoneInfo("UTC")
                bar_d = datetime.fromtimestamp(float(ts[-1]), tz=ex_tz).date()
                rmt_d = datetime.fromtimestamp(float(rmt), tz=ex_tz).date()
                if bar_d == rmt_d:
                    adj[-1] = float(rmp)
        idx = pd.to_datetime(ts, unit="s", utc=True).tz_convert("America/New_York").tz_localize(None).normalize()
        ser = pd.Series(adj, index=idx, dtype=float).dropna()
        return ser[~ser.index.duplicated(keep="last")].sort_index()
    except Exception:
        return None


def fetch_cta_etf_prices(cache_ttl_sec: int = 3600 * 4) -> Dict[str, pd.Series]:
    cache_path = CACHE_DIR / "cta_etfs_recent.pkl"
    if cache_path.exists():
        age = time.time() - cache_path.stat().st_mtime
        if age < cache_ttl_sec:
            try:
                with open(cache_path, "rb") as f:
                    cached_map = pickle.load(f)
                return {
                    k: drop_incomplete_session_bars(v, market="US")
                    for k, v in cached_map.items()
                }
            except Exception:
                pass

    tickers = [s["signal_ticker"] for s in CTA_SPECS]
    out: Dict[str, pd.Series] = {}

    trailing_nan_tickers = set()
    try:
        df = yf.download(tickers, period="3y", auto_adjust=True, progress=False)
        close_df = df["Close"] if isinstance(df.columns, pd.MultiIndex) else df[["Close"]]
        for tk in tickers:
            if tk in close_df.columns:
                raw_tk = close_df[tk].sort_index()
                if len(raw_tk) > 0 and pd.isna(raw_tk.iloc[-1]):
                    trailing_nan_tickers.add(tk)
                ser = raw_tk.dropna().astype(float)
                if hasattr(ser.index, "tz") and ser.index.tz is not None:
                    ser.index = ser.index.tz_localize(None)
                ser = drop_incomplete_session_bars(ser, market="US")
                if len(ser) >= 220:
                    out[tk] = ser
    except Exception:
        pass

    for tk in tickers:
        if tk not in out or tk in trailing_nan_tickers:
            ser = _fetch_yahoo_direct(tk, days=900)
            if ser is not None:
                ser = drop_incomplete_session_bars(ser, market="US")
            if ser is not None and len(ser) >= 220:
                if tk not in out or ser.index[-1] > out[tk].index[-1]:
                    out[tk] = ser

    # Graceful offline fallback to research cache if Yahoo is completely unreachable
    if len(out) < len(tickers) and RESEARCH_CTA_PKL.exists():
        try:
            with open(RESEARCH_CTA_PKL, "rb") as f:
                cached = pickle.load(f)
            for tk in tickers:
                if tk not in out and tk in cached:
                    out[tk] = cached[tk].dropna().iloc[-750:]
        except Exception:
            pass

    if len(out) == len(tickers):
        try:
            with open(cache_path, "wb") as f:
                pickle.dump(out, f)
        except Exception:
            pass

    return out


def _load_or_fetch_vix_series(cache_ttl_sec: int = 3600 * 4) -> Optional[pd.Series]:
    """Load recent ^VIX daily closes (reusing cache/us_vix_recent.pkl)."""
    cache_path = CACHE_DIR / "us_vix_recent.pkl"
    if cache_path.exists():
        age = time.time() - cache_path.stat().st_mtime
        if age < cache_ttl_sec:
            try:
                ser = pickle.loads(cache_path.read_bytes())
                if isinstance(ser, pd.Series) and len(ser) >= 20:
                    return drop_incomplete_session_bars(ser.dropna().sort_index().astype(float), market="US")
            except Exception:
                pass

    ser_out: Optional[pd.Series] = None
    try:
        df = yf.download("^VIX", period="2y", auto_adjust=True, progress=False)
        close_col = df["Close"] if "Close" in df.columns else df.iloc[:, 0]
        if isinstance(close_col, pd.DataFrame):
            close_col = close_col.iloc[:, 0]
        ser = close_col.dropna().sort_index().astype(float)
        if hasattr(ser.index, "tz") and ser.index.tz is not None:
            ser.index = ser.index.tz_localize(None)
        ser = drop_incomplete_session_bars(ser[~ser.index.duplicated(keep="last")], market="US")
        if len(ser) >= 20:
            ser_out = ser
    except Exception:
        pass

    if ser_out is None:
        ser = _fetch_yahoo_direct("^VIX", days=600)
        if ser is not None:
            ser = drop_incomplete_session_bars(ser, market="US")
            if len(ser) >= 20:
                ser_out = ser

    if ser_out is not None:
        try:
            cache_path.write_bytes(pickle.dumps(ser_out))
        except Exception:
            pass
        return ser_out

    if cache_path.exists():
        try:
            ser = pickle.loads(cache_path.read_bytes())
            if isinstance(ser, pd.Series) and len(ser) >= 10:
                return drop_incomplete_session_bars(ser.dropna().sort_index().astype(float), market="US")
        except Exception:
            pass
    return None


def compute_weekly_vix_boost_series(
    dates: pd.DatetimeIndex,
    vix_series: Optional[pd.Series],
    thr: float = 22.0,
    mult: float = 1.75,
) -> pd.DataFrame:
    """Compute Friday-locked CTA panic multiplier (VIX 10MA > thr -> mult, else 1.0)."""
    dates = pd.DatetimeIndex(dates).sort_values()
    n = len(dates)
    wk_mask = week_end_mask(dates)

    if vix_series is None or len(vix_series.dropna()) < 5:
        df_deg = pd.DataFrame({
            "vix_10ma": np.full(n, np.nan, dtype=np.float64),
            "exec_boost": np.ones(n, dtype=np.float64),
            "eod_boost": np.ones(n, dtype=np.float64),
            "is_week_end": wk_mask,
        }, index=dates)
        df_deg.attrs["degraded"] = True
        df_deg.attrs["events"] = []
        return df_deg

    v_clean = vix_series.dropna().sort_index().astype(float)
    v_clean = v_clean[~v_clean.index.duplicated(keep="last")]
    v10_raw = v_clean.rolling(10, min_periods=5).mean()
    v10_aligned = v10_raw.reindex(v10_raw.index.union(dates)).sort_index().ffill().reindex(dates)
    v10_arr = v10_aligned.to_numpy(dtype=np.float64)

    exec_boost = np.ones(n, dtype=np.float64)
    cur_exec = 1.0
    for t in range(1, n):
        sig_idx = t - 1
        if bool(wk_mask[sig_idx]) and np.isfinite(v10_arr[sig_idx]):
            cur_exec = float(mult) if v10_arr[sig_idx] > thr else 1.0
        exec_boost[t] = cur_exec

    eod_boost = np.ones(n, dtype=np.float64)
    cur_eod = 1.0
    events = []
    for t in range(1, n):
        if bool(wk_mask[t]) and np.isfinite(v10_arr[t]):
            nxt = float(mult) if v10_arr[t] > thr else 1.0
            if abs(nxt - cur_eod) > 1e-9:
                events.append({
                    "date": dates[t].strftime("%Y-%m-%d"),
                    "from_mult": round(cur_eod, 4),
                    "to_mult": round(nxt, 4),
                    "vix_10ma": round(float(v10_arr[t]), 2),
                })
                cur_eod = nxt
        eod_boost[t] = cur_eod

    df_out = pd.DataFrame({
        "vix_10ma": v10_arr,
        "exec_boost": exec_boost,
        "eod_boost": eod_boost,
        "is_week_end": wk_mask,
    }, index=dates)
    df_out.attrs["degraded"] = False
    df_out.attrs["events"] = events
    return df_out


def compute_10y_unit_notional_usd(yield_pct: Optional[float] = None) -> tuple[float, float]:
    """Compute dynamic 10Y futures DV01-equivalent IEF notional using 8.5y par-bond modified duration.

    Returns (unit_notional_usd, modified_duration_years).
    """
    y_pct = 4.25 if (yield_pct is None or not np.isfinite(float(yield_pct))) else float(yield_pct)
    y = float(np.clip(y_pct / 100.0, 0.005, 0.15))
    # Semi-annual coupon par bond with 8.5y maturity (matching IEF 7-10y Treasury ETF target)
    mod_dur = (1.0 - (1.0 + y / 2.0) ** (-17.0)) / y
    unit_notional = 10.0 / (mod_dur * 0.0001)
    return round(unit_notional, 2), round(mod_dur, 2)


def compute_cta_dashboard(
    prices_map: Optional[Dict[str, pd.Series]] = None,
    us_share: float = 0.60,
    vol_tgt: float = 0.03,
    max_w: float = 0.15,
    deadband: float = 0.05,
    vix_series: Optional[pd.Series] = None,
    vix_boost_thr: float = 22.0,
    vix_boost_mult: float = 1.75,
    tnx_yield_pct: Optional[float] = None,
) -> dict:
    """Compute complete Weekly Macro CTA snapshot for GLD / IEF / USO (v2026.12-U8 Golden Combo)."""
    if prices_map is None:
        prices_map = fetch_cta_etf_prices()
    if vix_series is None:
        vix_series = _load_or_fetch_vix_series()

    legs: List[dict] = []
    any_action_latest = False
    latest_date = None
    vix10_latest: Optional[float] = None
    vix_boost_scale_latest = 1.0
    vix_boost_changed_today = False
    vix_would_boost_friday = False
    vix_degraded = False
    vix_boost_last_change = None

    for spec in CTA_SPECS:
        tk = spec["signal_ticker"]
        ser = prices_map.get(tk)
        if ser is None or len(ser) < 200:
            continue

        leg_max_w = float(spec.get("max_w", max_w))
        df_leg = compute_cta_leg_series(ser, fast_ma=126, slow_ma=200, vol_tgt=vol_tgt, max_w=leg_max_w, deadband=deadband)
        df_vb = compute_weekly_vix_boost_series(df_leg.index, vix_series, thr=vix_boost_thr, mult=vix_boost_mult)
        if df_vb.attrs.get("degraded"):
            vix_degraded = True
        vb_events = df_vb.attrs.get("events", [])
        if vb_events:
            vix_boost_last_change = vb_events[-1]

        events = df_leg.attrs.get("events", [])
        last_ev = events[-1] if events else None

        row = df_leg.iloc[-1]
        prev_row = df_leg.iloc[-2]
        vb_row = df_vb.iloc[-1]
        vb_prev = df_vb.iloc[-2]
        bar_dt = df_leg.index[-1]
        bar_date_str = bar_dt.strftime("%Y-%m-%d")
        if latest_date is None or bar_date_str > latest_date:
            latest_date = bar_date_str

        is_fri_bar = bool(row["is_week_end"]) or (bar_dt.weekday() == 4)
        cur_locked = float(prev_row["eod_weight"])
        eod_active = float(row["eod_weight"])
        raw_now = float(row["raw_weight"])

        active_boost = float(vb_row["eod_boost"])
        prev_boost = float(vb_prev["eod_boost"])
        v10_val = float(vb_row["vix_10ma"]) if np.isfinite(vb_row["vix_10ma"]) else None
        if v10_val is not None:
            vix10_latest = round(v10_val, 2)
        vix_boost_scale_latest = active_boost
        would_boost_fri = bool(v10_val is not None and v10_val > vix_boost_thr)
        would_boost_scale = float(vix_boost_mult) if would_boost_fri else 1.0
        vix_would_boost_friday = would_boost_fri
        boost_flipped_today = abs(active_boost - prev_boost) > 1e-6
        if boost_flipped_today:
            vix_boost_changed_today = True

        eff_active_w = round(eod_active * active_boost, 4)
        eff_prev_w = round(cur_locked * prev_boost, 4)
        eff_raw_w = round(raw_now * would_boost_scale, 4)

        # Preview whether today's close WOULD trigger on Friday (useful Mon-Thu!)
        would_trigger = (
            abs(raw_now - eod_active) >= deadband
            or (raw_now == 0.0 and eod_active != 0.0)
            or (abs(would_boost_scale - active_boost) > 1e-6 and abs(eod_active) > 1e-6)
        )
        triggered_this_week = (
            (last_ev is not None and last_ev["date"] == bar_date_str)
            or (boost_flipped_today and abs(eod_active) > 1e-6)
        )
        if triggered_this_week:
            any_action_latest = True

        dir_val = float(row["signal"])
        dir_label = "做多 (+1)" if dir_val > 0.5 else ("做空 (-1)" if dir_val < -0.5 else "空手 (0)")
        dir_class = "bull" if dir_val > 0.5 else ("bear" if dir_val < -0.5 else "neutral")

        close_px = float(row["close"])
        ma126 = float(row["sma_fast"])
        ma200 = float(row["sma_slow"])

        inv = bool(spec.get("direction_invert", False))
        unit_notional_val = spec.get("unit_notional_usd")
        mod_dur_val = None
        if spec.get("sizing_mode") == "dv01_yield":
            unit_notional_val, mod_dur_val = compute_10y_unit_notional_usd(tnx_yield_pct)
        legs.append({
            "key": tk,
            "name": spec["name"],
            "signal_ticker": tk,
            "futures_symbol": spec["futures_symbol"],
            "futures_name": spec["futures_name"],
            "multiplier": spec["multiplier"],
            "max_w": leg_max_w,
            "sizing_mode": spec.get("sizing_mode", "price_mult"),
            "unit_notional_usd": unit_notional_val,
            "modified_duration": mod_dur_val,
            "direction_invert": inv,
            "order_direction_note": "債多=賣出(空)10Y / 債空=買進(多)10Y" if inv else "",
            "quote_ticker": spec["quote_ticker"],
            "default_price": spec["default_price"],
            "date": bar_date_str,
            "close": round(close_px, 2),
            "sma_126": round(ma126, 2),
            "sma_200": round(ma200, 2),
            "dist_126_pct": round((close_px / ma126 - 1.0) * 100.0, 2) if ma126 > 0 else 0.0,
            "dist_200_pct": round((close_px / ma200 - 1.0) * 100.0, 2) if ma200 > 0 else 0.0,
            "vol_63d_pct": round(float(row["vol_63d"]) * 100.0, 2),
            "direction": dir_val,
            "direction_label": dir_label,
            "direction_class": dir_class,
            "base_raw_total_weight": round(raw_now, 4),
            "base_active_total_weight": round(eod_active, 4),
            "vix_boost_scale": active_boost,
            "raw_total_weight": eff_raw_w,
            "active_total_weight": eff_active_w,
            "active_us_weight": round(eff_active_w / us_share, 4),
            "prev_eod_weight": eff_prev_w,
            "diff_from_active": round(eff_raw_w - eff_active_w, 4),
            "would_trigger_friday": bool(would_trigger),
            "triggered_on_latest_bar": bool(triggered_this_week),
            "is_friday_session": bool(is_fri_bar),
            "last_change": last_ev,
        })

    total_abs_weight = round(sum(abs(x["active_total_weight"]) for x in legs), 4)
    total_net_weight = round(sum(x["active_total_weight"] for x in legs), 4)
    vix_boost_active = vix_boost_scale_latest > 1.01
    if vix_degraded:
        vix_boost_label = "⚠️ VIX 抓取降級，暫維持 CTA ×1.00"
    elif vix_boost_active:
        vix_boost_label = f"⚡ VIX10 {vix10_latest:.1f} > {vix_boost_thr:.0f}：CTA 恐慌加碼 ×{vix_boost_mult:.2f} 啟動"
    elif vix_would_boost_friday and vix10_latest is not None:
        vix_boost_label = f"🟠 VIX10 {vix10_latest:.1f} > {vix_boost_thr:.0f}（盤中預告・待週五鎖定 ×{vix_boost_mult:.2f}，現行 ×1.00）"
    elif vix10_latest is not None:
        vix_boost_label = f"🟢 VIX10 {vix10_latest:.1f} ≤ {vix_boost_thr:.0f}：CTA 常態 ×1.00"
    else:
        vix_boost_label = "🟢 CTA 常態 ×1.00"

    return {
        "asof_date": latest_date or datetime.now().strftime("%Y-%m-%d"),
        "rule_summary": f"每週五收盤計算・下週一調倉（126/200MA + 63日波動3%｜金/油±15%・美債±25%｜週五 VIX10>{vix_boost_thr:.0f} 加碼×{vix_boost_mult:.2f}）",
        "vix_10ma": vix10_latest,
        "vix_boost_thr": float(vix_boost_thr),
        "vix_boost_mult": float(vix_boost_mult),
        "vix_boost_scale": vix_boost_scale_latest,
        "vix_boost_active": vix_boost_active,
        "vix_boost_changed_today": vix_boost_changed_today,
        "vix_boost_last_change": vix_boost_last_change,
        "vix_would_boost_friday": vix_would_boost_friday,
        "vix_boost_label": vix_boost_label,
        "vix_degraded": vix_degraded,
        "total_abs_weight": total_abs_weight,
        "total_us_gross": round(total_abs_weight / us_share, 4),
        "total_net_weight": total_net_weight,
        "any_action_latest": any_action_latest,
        "legs": legs,
    }
