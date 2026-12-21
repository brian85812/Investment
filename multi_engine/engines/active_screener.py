"""Engine ②: Active Stock Screener (US Nasdaq-100 EV/Sales + TW Top 50 Non-Financial P/E).

Upgraded to v2026.12-U9 (verified on 20Y zero-survivorship-bias + TW_Top50 + 2,000-path MC):
- Score = w_mom * z_score(R_63d - R_benchmark_63d) - w_val * z_score(Val_rel_3y_pct)
- Weighting (v2026.12-U9 RankTilt): linearly assign weights by rank from 13.0% (#1) down to 7.0% (#10),
  with a ±3.0% lazy keep-band on kept holdings.
- US: Nasdaq-100 universe, EV/Sales valuation (SEC XBRL PIT EV/Sales with P/S fallback),
      monthly rebalance, buy Top 10, retain existing holdings in Top 20.
- TW: Dynamic TWSE Top 50 Non-Financials (~38 stocks), daily official P/E (TTM) valuation
      (P/B when IR0001 < 220MA; strictly T-1 causal shift, scaled by live price ratio),
      quarterly rebalance (3/6/9/12), buy Top 10, retain existing holdings in Top 25.
"""

from __future__ import annotations

import calendar
import gzip
import json
import pickle
import time
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests
import yfinance as yf

from .cta_engine import drop_incomplete_session_bars

DASHBOARD_DIR = Path(__file__).resolve().parent.parent
STOCK_ROOT = DASHBOARD_DIR.parent.parent
CACHE_DIR = DASHBOARD_DIR / "cache"
TW_PER_LIVE_DIR = CACHE_DIR / "tw_per_live"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
TW_PER_LIVE_DIR.mkdir(parents=True, exist_ok=True)

SEED_DIR = DASHBOARD_DIR / "seed_data"
US_SEED_GZ = SEED_DIR / "us_seed_900d.json.gz"
TW_SEED_GZ = SEED_DIR / "tw_seed_900d.json.gz"

_US_SEED_MEM: Optional[dict] = None
_TW_SEED_MEM: Optional[dict] = None


def _load_us_seed_gz() -> Optional[dict]:
    global _US_SEED_MEM
    if _US_SEED_MEM is not None:
        return _US_SEED_MEM
    if not US_SEED_GZ.exists():
        return None
    try:
        with gzip.open(US_SEED_GZ, "rb") as f:
            _US_SEED_MEM = json.loads(f.read().decode("utf-8"))
        return _US_SEED_MEM
    except Exception:
        return None


def _load_tw_seed_gz() -> Optional[dict]:
    global _TW_SEED_MEM
    if _TW_SEED_MEM is not None:
        return _TW_SEED_MEM
    if not TW_SEED_GZ.exists():
        return None
    try:
        with gzip.open(TW_SEED_GZ, "rb") as f:
            _TW_SEED_MEM = json.loads(f.read().decode("utf-8"))
        return _TW_SEED_MEM
    except Exception:
        return None


US_PANELS_PKL = STOCK_ROOT / "research" / "qqq_20y_lev_20261205" / "data" / "panels_20y.pkl"
US_EV_SALES_PKL = STOCK_ROOT / "research" / "val_universe_audit_20261214" / "raw" / "us_ndx20y_extra_val.pkl"
MACRO_REGIMES_PKL = STOCK_ROOT / "research" / "val_universe_audit_20261214" / "raw" / "macro_regimes_20y.pkl"
TW_PANEL_150_PKL = STOCK_ROOT / "research" / "val_universe_audit_20261214" / "raw" / "tw150_panel.pkl"
TW_PRICES_PKL = STOCK_ROOT / "research" / "qqq_final_audit_20261206" / "raw" / "tw_prices_20y.pkl"
TW_IR0001_JSON = STOCK_ROOT / "research" / "qqq_final_audit_20261206" / "raw" / "tw_ir0001.json"

TW_PER_CACHE_DIRS = [
    TW_PER_LIVE_DIR,
    STOCK_ROOT / "research" / "val_universe_audit_20261214" / "raw" / "tw_finmind_20y",
    STOCK_ROOT / "research" / "val_universe_audit_20261214" / "raw" / "tw_finmind",
    STOCK_ROOT / "research" / "qqq_final_audit_20261206" / "raw" / "tw_rev",
]

# Offline fallback matching verified 2026-12 TWSE Top 50 Non-Financials (38 stocks)
TW50_NON_FIN_FALLBACK: Dict[str, str] = {
    "2330": "台積電", "2454": "聯發科", "2317": "鴻海", "2308": "台達電", "3711": "日月光投控",
    "1303": "南亞", "2412": "中華電", "2383": "台光電", "2382": "廣達", "2303": "聯電",
    "2408": "南亞科", "3037": "欣興", "3017": "奇鋐", "2345": "智邦", "6669": "緯穎",
    "2327": "國巨*", "6505": "台塑化", "2344": "華邦電", "2059": "川湖", "2379": "瑞昱",
    "2357": "華碩", "3231": "緯創", "3653": "健策", "2360": "致茂", "2368": "金像電",
    "3443": "創意", "3008": "大立光", "7769": "鴻勁", "3045": "台灣大", "2301": "光寶科",
    "1216": "統一", "4904": "遠傳", "8046": "南電", "1301": "台塑", "4958": "臻鼎-KY",
    "1326": "台化", "2603": "長榮", "6446": "藥華藥",
}

# Exported symbols kept synchronized for external callers/tests
TW_NON_FIN: List[str] = list(TW50_NON_FIN_FALLBACK.keys())
TW_NAME_MAP: Dict[str, str] = dict(TW50_NON_FIN_FALLBACK)


def _resolve_tw50_non_fin_universe(
    refresh_live: bool = True,
    ttl_sec: int = 86400 * 7,
) -> Tuple[List[str], Dict[str, str], str]:
    """Resolve current TWSE Top 50 Non-Financials via TWSE OpenAPI, cached JSON, or panel fallback."""
    uni_cache = CACHE_DIR / "tw50_universe.json"
    if uni_cache.exists():
        try:
            obj = json.loads(uni_cache.read_text(encoding="utf-8"))
            codes = obj.get("codes") or []
            names = obj.get("names") or {}
            age = time.time() - uni_cache.stat().st_mtime
            if len(codes) >= 30 and (not refresh_live or age < ttl_sec):
                return codes, names, str(obj.get("source", "TWSE_OpenAPI_Top50_NoFin_Cached"))
        except Exception:
            pass

    if refresh_live:
        try:
            r_info = requests.get("https://openapi.twse.com.tw/v1/opendata/t187ap03_L", timeout=15)
            r_px = requests.get("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", timeout=15)
            r_fm = requests.get(
                "https://api.finmindtrade.com/api/v4/data",
                params={"dataset": "TaiwanStockInfo"},
                timeout=15,
            )
            info_map = {str(x.get("公司代號", "")).strip(): x for x in r_info.json()}
            px_map = {str(x.get("Code", "")).strip(): x for x in r_px.json()}
            fm_cat: Dict[str, str] = {}
            fm_name: Dict[str, str] = {}
            if r_fm.status_code == 200:
                for row in r_fm.json().get("data", []):
                    sid = str(row.get("stock_id", "")).strip()
                    fm_cat[sid] = str(row.get("industry_category", "")).strip()
                    fm_name[sid] = str(row.get("stock_name", "")).strip()

            ranked = []
            for code, inf in info_map.items():
                if not (len(code) == 4 and code.isdigit() and not code.startswith("00")):
                    continue
                px_row = px_map.get(code)
                if not px_row:
                    continue
                try:
                    c_px = float(str(px_row.get("ClosingPrice", "")).replace(",", ""))
                    sh = float(str(inf.get("已發行普通股數或TDR原股發行股數", "")).replace(",", ""))
                except Exception:
                    continue
                if c_px <= 0 or sh <= 0:
                    continue
                ind_code = str(inf.get("產業別", "")).strip()
                ind_cat = fm_cat.get(code, ind_code)
                is_fin = ("金融" in ind_cat) or (ind_code == "17")
                nm = str(inf.get("公司簡稱", fm_name.get(code, code))).strip()
                ranked.append((c_px * sh, code, nm, is_fin))

            ranked.sort(key=lambda x: x[0], reverse=True)
            top50 = ranked[:50]
            codes = [c for _, c, _, is_f in top50 if not is_f]
            names = {c: nm for _, c, nm, is_f in top50 if not is_f}
            if len(codes) >= 30:
                payload = {
                    "codes": codes,
                    "names": names,
                    "asof": date.today().strftime("%Y-%m-%d"),
                    "source": "TWSE_OpenAPI_Top50_NoFin",
                }
                uni_cache.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                return codes, names, "TWSE_OpenAPI_Top50_NoFin"
        except Exception:
            pass

    if uni_cache.exists():
        try:
            obj = json.loads(uni_cache.read_text(encoding="utf-8"))
            if len(obj.get("codes") or []) >= 30:
                return obj["codes"], obj.get("names") or {}, str(obj.get("source", "TWSE_OpenAPI_Top50_NoFin_Cached"))
        except Exception:
            pass

    if TW_PANEL_150_PKL.exists():
        try:
            tw_p = pickle.loads(TW_PANEL_150_PKL.read_bytes())
            meta = tw_p["meta"]
            sub = meta[meta["is_top50"] & (~meta["is_fin"])]
            codes = list(sub.index.astype(str))
            names = {str(c): str(sub.loc[c, "name"]) for c in sub.index}
            if len(codes) >= 30:
                return codes, names, "tw150_panel_Top50_NoFin"
        except Exception:
            pass

    return list(TW50_NON_FIN_FALLBACK.keys()), dict(TW50_NON_FIN_FALLBACK), "Embedded_Top50_NoFin_Fallback"


def compute_rebalance_diff(
    ranked_rows: List[dict],
    current_holdings: List[str],
    top_n: int = 10,
    buffer_n: int = 20,
    symbol_key: str = "ticker",
) -> dict:
    """Apply exact buffer rule: keep held stocks within Top `buffer_n` (and passing quality), fill up to `top_n`."""
    clean_held = []
    seen = set()
    for raw in current_holdings:
        sym = str(raw or "").strip().upper()
        if sym and sym not in seen:
            clean_held.append(sym)
            seen.add(sym)

    by_sym = {str(r[symbol_key]).upper(): r for r in ranked_rows}
    keep: List[dict] = []
    sell: List[dict] = []

    for sym in clean_held:
        row = by_sym.get(sym)
        if row is not None and int(row["rank"]) <= buffer_n and row.get("rev_filter_pass", True):
            keep.append(row)
        else:
            sell.append({
                symbol_key: sym,
                "name": (row or {}).get("name", sym),
                "rank": (row or {}).get("rank"),
                "reason": (
                    "營收成長濾網剔除"
                    if (row is not None and not row.get("rev_filter_pass", True))
                    else f"跌出前 {buffer_n} 保護帶"
                ),
            })

    keep_syms = {str(r[symbol_key]).upper() for r in keep}
    buy: List[dict] = []
    need = max(0, top_n - len(keep))
    for row in ranked_rows:
        if len(buy) >= need:
            break
        sym = str(row[symbol_key]).upper()
        if sym not in keep_syms and row.get("rev_filter_pass", True):
            buy.append(row)

    target = keep + buy
    return {
        "keep": keep,
        "sell": sell,
        "buy": buy,
        "target_symbols": [str(r[symbol_key]).upper() for r in target],
    }


def _rolling_percentile_last_df(df: pd.DataFrame, window: int = 756, min_periods: int = 252) -> pd.DataFrame:
    arr = df.to_numpy(dtype=np.float64)
    n_rows, n_cols = arr.shape
    out = np.full((n_rows, n_cols), np.nan, dtype=np.float64)
    for t in range(min_periods - 1, n_rows):
        s = max(0, t - window + 1)
        win = arr[s : t + 1]
        cur = arr[t]
        cnt = np.sum(np.isfinite(win), axis=0)
        valid = np.isfinite(cur) & (cnt >= min_periods)
        if valid.any():
            out[t, valid] = np.sum(win[:, valid] <= cur[valid], axis=0) / cnt[valid]
    return pd.DataFrame(out, index=df.index, columns=df.columns)


def compute_rank_tilt_weights(k: int, tilt_hi: float = 1.30, tilt_lo: float = 0.70) -> List[float]:
    """Return normalized linear rank-tilt weights summing to 1.0 (e.g. 13.0% -> 7.0% for k=10)."""
    if k <= 0:
        return []
    if k == 1 or abs(tilt_hi - tilt_lo) < 1e-9:
        return [1.0 / float(k)] * k
    arr = np.linspace(float(tilt_hi), float(tilt_lo), k)
    arr = arr / float(np.sum(arr))
    return [float(x) for x in arr]


def _score_universe_snapshot(
    rel_mom: pd.Series,
    val_pct: pd.Series,
    w_mom: float = 0.5,
    w_val: float = 0.5,
) -> pd.Series:
    valid = rel_mom.notna() & val_pct.notna()
    r = rel_mom[valid]
    v = val_pct[valid]
    r_std = float(r.std(ddof=0))
    v_std = float(v.std(ddof=0))
    z_r = (r - float(r.mean())) / r_std if r_std > 1e-12 else r * 0.0
    z_v = (v - float(v.mean())) / v_std if v_std > 1e-12 else v * 0.0
    return float(w_mom) * z_r - float(w_val) * z_v


def _load_or_fetch_us_vix(
    refresh_live: bool = True,
    cache_ttl_sec: int = 3600 * 4,
) -> Optional[pd.Series]:
    """Load cached/live ^VIX close series with incomplete-session filtering."""
    parts: List[pd.Series] = []
    if MACRO_REGIMES_PKL.exists():
        try:
            m_pkg = pickle.loads(MACRO_REGIMES_PKL.read_bytes())
            v_base = m_pkg.get("vix")
            if isinstance(v_base, pd.Series) and not v_base.empty:
                parts.append(v_base.dropna().astype(float))
        except Exception:
            pass
    else:
        us_seed = _load_us_seed_gz()
        if us_seed and us_seed.get("vix_dates") and us_seed.get("vix_vals"):
            v_idx = pd.to_datetime(us_seed["vix_dates"])
            v_ser = pd.Series(us_seed["vix_vals"], index=v_idx, dtype=float).dropna()
            if not v_ser.empty:
                parts.append(v_ser)

    vix_cache = CACHE_DIR / "us_vix_recent.pkl"
    live_vix: Optional[pd.Series] = None
    if vix_cache.exists():
        age = time.time() - vix_cache.stat().st_mtime
        if not refresh_live or age < cache_ttl_sec:
            try:
                live_vix = pickle.loads(vix_cache.read_bytes())
            except Exception:
                live_vix = None

    if live_vix is None and refresh_live:
        try:
            dl = yf.download("^VIX", period="6mo", auto_adjust=False, progress=False)
            s_v = dl["Close"].iloc[:, 0] if isinstance(dl["Close"], pd.DataFrame) else dl["Close"]
            s_v = s_v.dropna().astype(float).sort_index()
            if hasattr(s_v.index, "tz") and s_v.index.tz is not None:
                s_v.index = s_v.index.tz_localize(None)
            vix_cache.write_bytes(pickle.dumps(s_v))
            live_vix = s_v
        except Exception:
            live_vix = None

    if live_vix is not None and len(live_vix) > 0:
        live_vix = drop_incomplete_session_bars(live_vix, market="US").dropna()
        if len(live_vix) > 0:
            parts.append(live_vix)

    if not parts:
        return None
    comb = pd.concat(parts).sort_index()
    if hasattr(comb.index, "tz") and comb.index.tz is not None:
        comb.index = comb.index.tz_localize(None)
    return comb[~comb.index.duplicated(keep="last")]


def _calendar_countdown(today: date, is_quarterly: bool = False) -> Tuple[int, bool, str]:
    if not is_quarterly:
        last_day = calendar.monthrange(today.year, today.month)[1]
        end_dt = date(today.year, today.month, last_day)
    else:
        qm = next(m for m in (3, 6, 9, 12) if m >= today.month)
        last_day = calendar.monthrange(today.year, qm)[1]
        end_dt = date(today.year, qm, last_day)
    days_left = (end_dt - today).days
    return days_left, days_left <= 3, end_dt.strftime("%Y-%m-%d")


def _stitch_live_prices_split_safe(
    adj_hist: pd.DataFrame,
    cls_hist: pd.DataFrame,
    live_adj: pd.DataFrame,
    live_cls: pd.DataFrame,
    tickers: List[str],
    val_hist: Optional[pd.DataFrame] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame, Optional[pd.DataFrame]]:
    """Stitch live bars onto historical adjusted prices & valuations immune to splits/dividends.

    For each ticker, anchors on the latest finite overlap date <= hist_end inside live_adj so
    the growth factor `new_live_adj / anchor_live_adj` shares a single consistent split basis.
    Raw `new_cls` is preserved in `cls_all` for real-world share-count sizing.
    """
    hist_end = adj_hist.index[-1]
    new_dates = live_cls.index[live_cls.index > hist_end]
    if len(new_dates) == 0:
        return adj_hist, cls_hist, val_hist

    new_cls_raw = live_cls.reindex(index=new_dates, columns=[t for t in tickers if t in live_cls.columns]).reindex(columns=tickers)
    cls_all = pd.concat([cls_hist, new_cls_raw]).sort_index().ffill()

    new_adj_stitched = pd.DataFrame(index=new_dates, columns=tickers, dtype=np.float64)
    new_val_stitched = pd.DataFrame(index=new_dates, columns=tickers, dtype=np.float64) if val_hist is not None else None
    val_ff = val_hist.ffill() if val_hist is not None else None
    overlap_idx = live_adj.index[live_adj.index <= hist_end]

    for tk in tickers:
        if tk not in live_adj.columns:
            continue
        live_new_s = pd.to_numeric(live_adj.reindex(index=new_dates)[tk], errors="coerce")
        if live_new_s.notna().sum() == 0:
            continue

        anchor_dt = None
        if len(overlap_idx) > 0:
            live_ov_s = pd.to_numeric(live_adj.loc[overlap_idx, tk], errors="coerce").dropna()
            if not live_ov_s.empty:
                hist_ov_s = pd.to_numeric(adj_hist[tk].reindex(live_ov_s.index), errors="coerce").dropna()
                common_dt = live_ov_s.index.intersection(hist_ov_s.index)
                if len(common_dt) > 0:
                    cand_dt = common_dt[-1]
                    a_live = float(live_ov_s.loc[cand_dt])
                    a_hist = float(hist_ov_s.loc[cand_dt])
                    if np.isfinite(a_live) and a_live > 0 and np.isfinite(a_hist) and a_hist > 0:
                        anchor_dt = cand_dt
                        factor = live_new_s / a_live
                        new_adj_stitched[tk] = a_hist * factor
                        if new_val_stitched is not None and val_ff is not None and tk in val_ff.columns:
                            a_val = val_ff.loc[anchor_dt, tk]
                            if np.isfinite(a_val) and float(a_val) > 0:
                                new_val_stitched[tk] = float(a_val) * factor

        if anchor_dt is None:
            # Rare fallback (no overlap date): keep ratio only if finite & positive
            h_last_s = pd.to_numeric(adj_hist[tk], errors="coerce").dropna()
            if not h_last_s.empty:
                h_last = float(h_last_s.iloc[-1])
                new_adj_stitched[tk] = live_new_s
                if new_val_stitched is not None and val_ff is not None and tk in val_ff.columns and h_last > 0:
                    v_last_s = pd.to_numeric(val_ff[tk], errors="coerce").dropna()
                    if not v_last_s.empty and float(v_last_s.iloc[-1]) > 0:
                        new_val_stitched[tk] = float(v_last_s.iloc[-1]) * (live_new_s / h_last)

    adj_all = pd.concat([adj_hist, new_adj_stitched]).sort_index().ffill()
    val_all = pd.concat([val_hist, new_val_stitched]).sort_index().ffill() if val_hist is not None else None
    return adj_all, cls_all, val_all


def compute_us_screener(
    refresh_live: bool = True,
    cache_ttl_sec: int = 3600 * 6,
) -> Tuple[dict, Optional[pd.Series]]:
    """Compute US Nasdaq-100 monthly Top 25 rankings (EV/Sales) & Top 10 daily active return."""
    if US_PANELS_PKL.exists():
        with open(US_PANELS_PKL, "rb") as f:
            us_pkg = pickle.load(f)

        in_ndx_last = us_pkg["in_ndx_all"].iloc[-1]
        ndx_tickers = sorted([t for t, flag in in_ndx_last.items() if bool(flag) and t in us_pkg["adj_close"].columns])

        adj_hist = us_pkg["adj_close"][ndx_tickers].iloc[-900:].copy()
        cls_hist = us_pkg["close"][ndx_tickers].iloc[-900:].copy()
        qqq_hist = us_pkg["qqq_adj_close"].iloc[-900:].copy()
        ps_hist = us_pkg["PS"][ndx_tickers].iloc[-900:].copy()

        # Prefer PIT EV/Sales from SEC companyfacts, falling back to P/S for ADRs lacking SEC XBRL
        if US_EV_SALES_PKL.exists():
            try:
                with open(US_EV_SALES_PKL, "rb") as f:
                    evs_pkg = pickle.load(f)
                evs_df = evs_pkg["ev_sales_raw"].reindex(index=cls_hist.index, columns=ndx_tickers)
                val_hist = evs_df.combine_first(ps_hist)
            except Exception:
                val_hist = ps_hist
        else:
            val_hist = ps_hist
    else:
        us_seed = _load_us_seed_gz()
        if not us_seed:
            raise FileNotFoundError(f"Missing US panels cache ({US_PANELS_PKL}) and seed ({US_SEED_GZ})")
        ndx_tickers = sorted(list(us_seed["ndx_tickers"]))
        us_idx = pd.to_datetime(us_seed["dates"])
        adj_hist = pd.DataFrame(us_seed["adj_close"], index=us_idx, dtype=float).reindex(columns=ndx_tickers)
        cls_hist = pd.DataFrame(us_seed["close"], index=us_idx, dtype=float).reindex(columns=ndx_tickers)
        qqq_hist = pd.Series(us_seed["qqq_adj_close"], index=us_idx, dtype=float)
        val_hist = pd.DataFrame(us_seed["val_raw"], index=us_idx, dtype=float).reindex(columns=ndx_tickers)

    hist_end = adj_hist.index[-1]

    live_cache = CACHE_DIR / "us_live_prices.pkl"
    live_df_cls = None
    live_df_adj = None
    if refresh_live or live_cache.exists():
        if live_cache.exists():
            age = time.time() - live_cache.stat().st_mtime
            if not refresh_live or age < cache_ttl_sec:
                try:
                    with open(live_cache, "rb") as f:
                        pkg_c = pickle.load(f)
                    live_df_cls, live_df_adj = pkg_c["close"], pkg_c["adj_close"]
                except Exception:
                    live_df_cls = None
        if live_df_cls is None and refresh_live:
            try:
                dl = yf.download(ndx_tickers + ["QQQ"], period="6mo", auto_adjust=False, progress=False)
                live_df_cls = dl["Close"]
                live_df_adj = dl["Adj Close"] if "Adj Close" in dl.columns.get_level_values(0) else dl["Close"]
                for df_x in (live_df_cls, live_df_adj):
                    if hasattr(df_x.index, "tz") and df_x.index.tz is not None:
                        df_x.index = df_x.index.tz_localize(None)
                with open(live_cache, "wb") as f:
                    pickle.dump({"close": live_df_cls, "adj_close": live_df_adj}, f)
            except Exception:
                live_df_cls = None

    if live_df_cls is not None and not live_df_cls.empty:
        live_df_cls = drop_incomplete_session_bars(live_df_cls, market="US").dropna(how="all")
        live_df_adj = drop_incomplete_session_bars(live_df_adj, market="US").dropna(how="all")
        new_dates = live_df_cls.index[live_df_cls.index > hist_end]
        if len(new_dates) > 0:
            adj_all, cls_all, val_all = _stitch_live_prices_split_safe(
                adj_hist, cls_hist, live_df_adj, live_df_cls, ndx_tickers, val_hist=val_hist
            )
            if "QQQ" in live_df_adj.columns:
                ov_q = live_df_adj.index[live_df_adj.index <= hist_end]
                q_live_new = pd.to_numeric(live_df_adj.reindex(index=new_dates)["QQQ"], errors="coerce").dropna()
                if len(ov_q) > 0 and len(q_live_new) > 0:
                    q_live_ov = pd.to_numeric(live_df_adj.loc[ov_q, "QQQ"], errors="coerce").dropna()
                    q_hist_ov = pd.to_numeric(qqq_hist.reindex(q_live_ov.index), errors="coerce").dropna()
                    c_q = q_live_ov.index.intersection(q_hist_ov.index)
                    if len(c_q) > 0 and float(q_live_ov.loc[c_q[-1]]) > 0:
                        new_qqq = float(q_hist_ov.loc[c_q[-1]]) * (q_live_new / float(q_live_ov.loc[c_q[-1]]))
                    else:
                        new_qqq = q_live_new
                else:
                    new_qqq = q_live_new
                qqq_all = pd.concat([qqq_hist, new_qqq]).sort_index().reindex(adj_all.index).ffill()
            else:
                qqq_all = qqq_hist.reindex(adj_all.index).ffill()
        else:
            adj_all, cls_all, qqq_all, val_all = adj_hist, cls_hist, qqq_hist, val_hist
    else:
        adj_all, cls_all, qqq_all, val_all = adj_hist, cls_hist, qqq_hist, val_hist

    val_all = val_all.where((val_all > 0) & (val_all <= 200))
    val_rel_all = val_all.div(val_all.median(axis=1), axis=0)
    val_rel_pct_df = _rolling_percentile_last_df(val_rel_all.iloc[-820:], window=756, min_periods=252)

    mom63 = adj_all / adj_all.shift(63) - 1.0
    qqq_m63 = qqq_all / qqq_all.shift(63) - 1.0
    rel_m63 = mom63.sub(qqq_m63, axis=0)

    last_mom = mom63.iloc[-1]
    last_rel_m = rel_m63.iloc[-1]
    last_val_pct = val_rel_pct_df.iloc[-1]
    last_cls = cls_all.iloc[-1]
    last_val = val_all.iloc[-1]

    # Option A (U7): US switches to Mom 70% / EV/Sales 30% only when QQQ < 200MA AND VIX(10MA) > 22
    qqq_ma200 = qqq_all.rolling(200, min_periods=180).mean()
    vix_ser = _load_or_fetch_us_vix(refresh_live=refresh_live)
    if vix_ser is not None and len(vix_ser) > 0:
        vix_aligned = vix_ser.reindex(qqq_all.index).ffill()
        vix_ma10 = vix_aligned.rolling(10, min_periods=5).mean()
        us_stress_ser = ((qqq_all < qqq_ma200) & (vix_ma10 > 22.0)).fillna(False)
        vix_10_now = round(float(vix_ma10.iloc[-1]), 2) if np.isfinite(vix_ma10.iloc[-1]) else None
    else:
        us_stress_ser = pd.Series(False, index=qqq_all.index)
        vix_10_now = None

    is_stress_now = bool(us_stress_ser.iloc[-1])
    wm_now, wv_now = (0.70, 0.30) if is_stress_now else (0.50, 0.50)
    qqq_dist_200 = (
        round(float((qqq_all.iloc[-1] / qqq_ma200.iloc[-1] - 1.0) * 100.0), 2)
        if np.isfinite(qqq_ma200.iloc[-1]) and qqq_ma200.iloc[-1] > 0
        else None
    )

    scores = _score_universe_snapshot(last_rel_m, last_val_pct, w_mom=wm_now, w_val=wv_now).sort_values(ascending=False)
    tilt_w10 = compute_rank_tilt_weights(10, 1.30, 0.70)

    ranked_rows: List[dict] = []
    for rk, (tk, sc_val) in enumerate(scores.items(), start=1):
        zone = "TOP10_BUY" if rk <= 10 else ("TOP20_KEEP" if rk <= 20 else "EXIT")
        vr = round(float(last_val.get(tk, np.nan)), 2) if np.isfinite(last_val.get(tk, np.nan)) else None
        vp = round(float(last_val_pct.get(tk, 0.0)) * 100.0, 1)
        ranked_rows.append({
            "rank": rk,
            "ticker": tk,
            "name": tk,
            "close": round(float(last_cls.get(tk, np.nan)), 2),
            "mom_63d_pct": round(float(last_mom.get(tk, 0.0)) * 100.0, 2),
            "rel_mom_63d_pct": round(float(last_rel_m.get(tk, 0.0)) * 100.0, 2),
            "val_ratio": vr,
            "val_rel_3y_pct": vp,
            "ps_ratio": vr,
            "ps_rel_3y_pct": vp,
            "score": round(float(sc_val), 3),
            "target_weight_pct": round(tilt_w10[rk - 1] * 100.0, 2) if rk <= 10 else None,
            "zone": zone,
            "rev_filter_pass": True,
        })

    top10_now = [r["ticker"] for r in ranked_rows[:10]]
    ret_mat = adj_all.pct_change().fillna(0.0).iloc[-320:]
    ym = ret_mat.index.year * 100 + ret_mat.index.month
    rebal = (ym != pd.Series(ym, index=ret_mat.index).shift(-1)).to_numpy(dtype=bool)
    dt0 = ret_mat.index[0]
    if dt0 in rel_m63.index and dt0 in val_rel_pct_df.index:
        st0 = bool(us_stress_ser.get(dt0, False))
        wm0, wv0 = (0.70, 0.30) if st0 else (0.50, 0.50)
        sc0 = _score_universe_snapshot(rel_m63.loc[dt0], val_rel_pct_df.loc[dt0], w_mom=wm0, w_val=wv0).sort_values(ascending=False)
        cur_hold = list(sc0.index[:10]) if len(sc0) >= 10 else list(top10_now)
    else:
        cur_hold = list(top10_now)
    cur_weights = np.array(compute_rank_tilt_weights(len(cur_hold), 1.30, 0.70), dtype=np.float64)

    r_us_act = np.zeros(len(ret_mat), dtype=np.float64)
    for t in range(1, len(ret_mat)):
        dt_prev = ret_mat.index[t - 1]
        if rebal[t - 1] and dt_prev in rel_m63.index and dt_prev in val_rel_pct_df.index:
            st_t = bool(us_stress_ser.get(dt_prev, False))
            wmt, wvt = (0.70, 0.30) if st_t else (0.50, 0.50)
            sc_t = _score_universe_snapshot(rel_m63.loc[dt_prev], val_rel_pct_df.loc[dt_prev], w_mom=wmt, w_val=wvt).sort_values(ascending=False)
            if len(sc_t) >= 10:
                rk_map = {k: i + 1 for i, k in enumerate(sc_t.index)}
                keep = [k for k in cur_hold if rk_map.get(k, 999) <= 20]
                for k in sc_t.index:
                    if len(keep) >= 10:
                        break
                    if k not in keep:
                        keep.append(k)
                keep.sort(key=lambda k: rk_map.get(k, 999))
                cur_hold = keep
                cur_weights = np.array(compute_rank_tilt_weights(len(cur_hold), 1.30, 0.70), dtype=np.float64)
        if cur_hold:
            r_day = ret_mat[cur_hold].iloc[t].to_numpy(dtype=np.float64)
            r_us_act[t] = float(np.dot(cur_weights, r_day))
    us_act_ser = pd.Series(r_us_act, index=ret_mat.index)

    asof_dt = adj_all.index[-1]
    days_left, is_win, end_str = _calendar_countdown(asof_dt.date(), is_quarterly=False)
    val_stale_days = int((asof_dt.date() - hist_end.date()).days)
    price_map = {
        str(tk).upper(): round(float(px), 2)
        for tk, px in last_cls.items()
        if np.isfinite(px) and float(px) > 0
    }

    return {
        "asof_date": asof_dt.strftime("%Y-%m-%d"),
        "val_base_date": hist_end.strftime("%Y-%m-%d"),
        "val_stale_warning": bool(val_stale_days > 110),
        "universe_count": len(scores),
        "universe_label": "Nasdaq-100 非金融",
        "val_metric": "EV/Sales",
        "val_label": "3年相對 EV/Sales 分位",
        "val_ratio_label": "EV/Sales倍數",
        "top_n": 10,
        "buffer_n": 20,
        "weight_mode": "rank_tilt_130_070",
        "weight_label": "排名線性傾斜 13% → 7% (免動帶 ±3%)",
        "rank_tilt_hi": 1.30,
        "rank_tilt_lo": 0.70,
        "lazy_keep_band_pct": 3.0,
        "rank_tilt_weights_pct": [round(x * 100.0, 2) for x in tilt_w10],
        "rebalance_freq": "每月底最後交易日",
        "next_rebalance_date": end_str,
        "days_to_rebalance": days_left,
        "is_rebalance_window": is_win,
        "default_top10": top10_now,
        "price_map": price_map,
        "regime_mode": "STRESS_M70V30" if is_stress_now else "NORMAL_M50V50",
        "regime_is_stress": is_stress_now,
        "regime_label": (
            "🔴 熊市恐慌切換（QQQ < 200MA 且 VIX10 > 22 ➔ 動能 70% / EV/Sales 30%）"
            if is_stress_now
            else "🟢 正常市況（動能 50% / EV/Sales 50%）"
        ),
        "regime_rule": "QQQ < 200MA 且 VIX(10MA) > 22 時切換為 70% 動能 / 30% 估值",
        "regime_weights": {"mom": wm_now, "val": wv_now},
        "regime_metrics": {"qqq_dist_200ma_pct": qqq_dist_200, "vix_10ma": vix_10_now},
        "ranked": ranked_rows[:30],
    }, us_act_ser


def _load_or_fetch_tw_per(
    code: str,
    target_end_str: str,
    refresh_live: bool,
    rate_limit_flag: List[bool],
) -> List[dict]:
    """Load daily FinMind PER from local caches, refreshing only if missing or stale > 14 days."""
    best_rows: List[dict] = []
    best_last_dt = ""
    candidates = [
        TW_PER_LIVE_DIR / f"per_live_{code}.json",
        TW_PER_CACHE_DIRS[1] / f"per20y_{code}.json",
        TW_PER_CACHE_DIRS[2] / f"per_{code}.json",
        TW_PER_CACHE_DIRS[3] / f"per_{code}.json",
    ]
    for p in candidates:
        if not p.exists() or p.stat().st_size < 30:
            continue
        try:
            rows = json.loads(p.read_text(encoding="utf-8")).get("data", [])
            if rows:
                dt_last = str(rows[-1].get("date", ""))
                if len(rows) >= len(best_rows) and dt_last >= best_last_dt:
                    best_rows = rows
                    best_last_dt = dt_last
        except Exception:
            pass

    if not best_rows:
        tw_seed = _load_tw_seed_gz()
        seed_rows = (tw_seed or {}).get("per_pbr", {}).get(code)
        if seed_rows:
            best_rows = [{"date": r[0], "PER": r[1], "PBR": r[2]} for r in seed_rows]
            best_last_dt = str(best_rows[-1]["date"])

    cutoff_dt = (pd.Timestamp(target_end_str) - pd.Timedelta(days=14)).strftime("%Y-%m-%d")
    if refresh_live and not rate_limit_flag[0] and (not best_rows or best_last_dt < cutoff_dt):
        try:
            r = requests.get(
                "https://api.finmindtrade.com/api/v4/data",
                params={"dataset": "TaiwanStockPER", "data_id": code, "start_date": "2022-01-01"},
                timeout=15,
            )
            if r.status_code == 200:
                rows_new = r.json().get("data", [])
                if rows_new:
                    out_p = TW_PER_LIVE_DIR / f"per_live_{code}.json"
                    out_p.write_text(r.text, encoding="utf-8")
                    time.sleep(0.15)
                    return rows_new
            elif r.status_code in (402, 429):
                rate_limit_flag[0] = True
        except Exception:
            pass
    return best_rows


def compute_tw_screener(
    refresh_live: bool = True,
    cache_ttl_sec: int = 3600 * 6,
) -> Tuple[dict, Optional[pd.Series]]:
    """Compute TW latest Top 50 Non-Financials quarterly rankings (P/E TTM) & active returns."""
    codes, name_map, uni_src = _resolve_tw50_non_fin_universe(refresh_live=refresh_live)
    tw_seed = _load_tw_seed_gz()

    if TW_IR0001_JSON.exists():
        ir_rows = json.loads(TW_IR0001_JSON.read_text(encoding="utf-8"))["data"]
        df_ir = pd.DataFrame(ir_rows)
        df_ir["dt"] = pd.to_datetime(df_ir["date"])
        ir_ser = df_ir.set_index("dt")["price"].astype(float).sort_index()
    elif tw_seed and tw_seed.get("ir0001_dates"):
        ir_ser = pd.Series(tw_seed["ir0001_vals"], index=pd.to_datetime(tw_seed["ir0001_dates"]), dtype=float).dropna().sort_index()
    else:
        raise FileNotFoundError(f"Missing TW benchmark cache ({TW_IR0001_JSON}) and seed ({TW_SEED_GZ})")
    ir_ser = ir_ser[~ir_ser.index.duplicated(keep="last")]
    ir_ser = ir_ser[ir_ser.index >= pd.Timestamp("2020-01-01")]

    # Merge historical close / adj_close from tw150_panel.pkl (primary), tw_prices_20y.pkl, or tw_seed_900d.json.gz
    cls_cols: Dict[str, pd.Series] = {}
    adj_cols: Dict[str, pd.Series] = {}
    if TW_PANEL_150_PKL.exists():
        tw150_pkg = pickle.loads(TW_PANEL_150_PKL.read_bytes())
        for c in codes:
            if c in tw150_pkg["adj_close"].columns:
                cls_cols[c] = tw150_pkg["close"][c].dropna()
                adj_cols[c] = tw150_pkg["adj_close"][c].dropna()
    missing_hist = [c for c in codes if c not in adj_cols]
    if missing_hist and TW_PRICES_PKL.exists():
        tw20_pkg = pickle.loads(TW_PRICES_PKL.read_bytes())
        for c in missing_hist:
            if c in tw20_pkg["adj_close"].columns:
                cls_cols[c] = tw20_pkg["close"][c].dropna()
                adj_cols[c] = tw20_pkg["adj_close"][c].dropna()
        missing_hist = [c for c in codes if c not in adj_cols]
    if missing_hist and tw_seed and tw_seed.get("dates"):
        seed_idx = pd.to_datetime(tw_seed["dates"])
        seed_cls_map = tw_seed.get("close") or {}
        seed_adj_map = tw_seed.get("adj_close") or {}
        for c in missing_hist:
            if c in seed_adj_map and c in seed_cls_map:
                cls_cols[c] = pd.Series(seed_cls_map[c], index=seed_idx, dtype=float).dropna()
                adj_cols[c] = pd.Series(seed_adj_map[c], index=seed_idx, dtype=float).dropna()
        missing_hist = [c for c in codes if c not in adj_cols]

    # Fetch 4y history for any newly promoted TW50 constituent missing from local panels
    if missing_hist and refresh_live:
        try:
            dl_new = yf.download([f"{c}.TW" for c in missing_hist], period="4y", auto_adjust=False, group_by="ticker", progress=False)
            for c in missing_hist:
                yt = f"{c}.TW"
                try:
                    sub = dl_new[yt] if isinstance(dl_new.columns, pd.MultiIndex) else dl_new
                    cl = sub["Close"].dropna()
                    ac = (sub["Adj Close"] if "Adj Close" in sub.columns else sub["Close"]).dropna()
                    if len(cl) > 200:
                        cl.index = pd.to_datetime(cl.index).tz_localize(None)
                        ac.index = pd.to_datetime(ac.index).tz_localize(None)
                        cls_cols[c] = cl
                        adj_cols[c] = ac
                except Exception:
                    pass
        except Exception:
            pass

    codes = [c for c in codes if c in adj_cols]
    tw_cls_hist = pd.DataFrame({c: cls_cols[c] for c in codes}).sort_index().ffill(limit=5).iloc[-900:]
    tw_adj_hist = pd.DataFrame({c: adj_cols[c] for c in codes}).sort_index().ffill(limit=5).iloc[-900:]
    for d in (tw_cls_hist, tw_adj_hist):
        if hasattr(d.index, "tz") and d.index.tz is not None:
            d.index = d.index.tz_localize(None)
    hist_end = tw_adj_hist.index[-1]

    live_cache = CACHE_DIR / "tw_live_prices_u6.pkl"
    live_cls = live_adj = live_ir = None
    if refresh_live or live_cache.exists():
        if live_cache.exists():
            age = time.time() - live_cache.stat().st_mtime
            if not refresh_live or age < cache_ttl_sec:
                try:
                    with open(live_cache, "rb") as f:
                        pkg_c = pickle.load(f)
                    live_cls, live_adj, live_ir = pkg_c["close"], pkg_c["adj_close"], pkg_c.get("ir0001")
                    if not set(codes).issubset(set(live_adj.columns)):
                        live_cls = None
                except Exception:
                    live_cls = None
        if live_cls is None and refresh_live:
            try:
                ym_list = [f"{c}.TW" for c in codes]
                dl = yf.download(ym_list, period="6mo", auto_adjust=False, progress=False)
                c_df = dl["Close"].rename(columns={f"{c}.TW": c for c in codes})
                a_df = (dl["Adj Close"] if "Adj Close" in dl.columns.get_level_values(0) else dl["Close"]).rename(
                    columns={f"{c}.TW": c for c in codes}
                )
                for d in (c_df, a_df):
                    if hasattr(d.index, "tz") and d.index.tz is not None:
                        d.index = d.index.tz_localize(None)
                try:
                    from .sc_engine import _load_sc_module
                    sc_mod = _load_sc_module()
                    if sc_mod is not None:
                        ir_df_live = sc_mod.fetch_robust_market_data("IR0001")
                        s_ir = ir_df_live["Close"].dropna().astype(float)
                        if hasattr(s_ir.index, "tz") and s_ir.index.tz is not None:
                            s_ir.index = s_ir.index.tz_localize(None)
                        live_ir = s_ir.sort_index()
                except Exception:
                    pass
                live_cls, live_adj = c_df, a_df
                with open(live_cache, "wb") as f:
                    pickle.dump({"close": live_cls, "adj_close": live_adj, "ir0001": live_ir}, f)
            except Exception:
                live_cls = None

    if live_ir is not None and len(live_ir) > 0:
        live_ir = drop_incomplete_session_bars(live_ir, market="TW")

    if live_cls is not None and not live_cls.empty:
        live_cls = drop_incomplete_session_bars(live_cls, market="TW").dropna(how="all")
        live_adj = drop_incomplete_session_bars(live_adj, market="TW").dropna(how="all")
        new_dates = live_cls.index[live_cls.index > hist_end]
        if len(new_dates) > 0:
            adj_all, cls_all, _ = _stitch_live_prices_split_safe(
                tw_adj_hist, tw_cls_hist, live_adj, live_cls, codes, val_hist=None
            )
        else:
            cls_all, adj_all = tw_cls_hist, tw_adj_hist
    else:
        cls_all, adj_all = tw_cls_hist, tw_adj_hist

    if live_ir is not None and len(live_ir) > 0:
        ir_extra = live_ir[live_ir.index > ir_ser.index[-1]]
        if len(ir_extra) > 0:
            ir_ser = pd.concat([ir_ser, ir_extra]).sort_index()
    tw_dates = cls_all.index
    ir_aligned = ir_ser.reindex(tw_dates).ffill()
    end_str_dt = tw_dates[-1].strftime("%Y-%m-%d")

    # Load strict T-1 official daily PER & PBR; scale tail bars after last FinMind bar by live Close ratio
    pe_panel: Dict[str, pd.Series] = {}
    pb_panel: Dict[str, pd.Series] = {}
    rate_limit_flag = [False]
    for code in codes:
        rows = _load_or_fetch_tw_per(code, end_str_dt, refresh_live=refresh_live, rate_limit_flag=rate_limit_flag)
        if len(rows) < 200:
            continue
        df_p = pd.DataFrame(rows)
        df_p["dt"] = pd.to_datetime(df_p["date"])
        df_p = df_p.sort_values("dt").drop_duplicates("dt", keep="last").set_index("dt")
        s_pe_raw = pd.to_numeric(df_p["PER"], errors="coerce").dropna() if "PER" in df_p.columns else pd.Series(dtype=float)
        if s_pe_raw.empty:
            continue
        last_pe_dt = s_pe_raw.index[-1]
        s_pe_shifted = s_pe_raw.shift(1).reindex(tw_dates).ffill(limit=5)
        tail_mask = tw_dates > last_pe_dt
        if tail_mask.any() and last_pe_dt in adj_all.index and np.isfinite(adj_all.loc[last_pe_dt, code]) and adj_all.loc[last_pe_dt, code] > 0:
            base_a = float(adj_all.loc[last_pe_dt, code])
            base_pe = float(s_pe_raw.iloc[-1])
            s_pe_shifted.loc[tail_mask] = base_pe * (adj_all.loc[tail_mask, code] / base_a)
        pe_panel[code] = s_pe_shifted

        if "PBR" in df_p.columns:
            s_pb_raw = pd.to_numeric(df_p["PBR"], errors="coerce").dropna()
            if not s_pb_raw.empty:
                last_pb_dt = s_pb_raw.index[-1]
                s_pb_shifted = s_pb_raw.shift(1).reindex(tw_dates).ffill(limit=5)
                pb_tail = tw_dates > last_pb_dt
                if pb_tail.any() and last_pb_dt in adj_all.index and np.isfinite(adj_all.loc[last_pb_dt, code]) and adj_all.loc[last_pb_dt, code] > 0:
                    base_a_pb = float(adj_all.loc[last_pb_dt, code])
                    base_pb = float(s_pb_raw.iloc[-1])
                    s_pb_shifted.loc[pb_tail] = base_pb * (adj_all.loc[pb_tail, code] / base_a_pb)
                pb_panel[code] = s_pb_shifted

    active_codes = [c for c in codes if c in pe_panel]
    pe_all = pd.DataFrame({c: pe_panel[c] for c in active_codes}, index=tw_dates)
    pe_all = pe_all.where((pe_all > 0) & (pe_all <= 300))

    pe_rel_all = pe_all.div(pe_all.median(axis=1), axis=0)
    pe_rel_pct_df = _rolling_percentile_last_df(pe_rel_all.iloc[-820:], window=756, min_periods=252)

    pb_all = pd.DataFrame({c: pb_panel[c] for c in active_codes if c in pb_panel}, index=tw_dates).reindex(columns=active_codes)
    pb_all = pb_all.where((pb_all > 0) & (pb_all <= 100))
    pb_rel_all = pb_all.div(pb_all.median(axis=1), axis=0)
    pb_rel_pct_df = _rolling_percentile_last_df(pb_rel_all.iloc[-820:], window=756, min_periods=252)

    ir_ma220 = ir_aligned.rolling(220, min_periods=200).mean()
    tw_bear_ser = (ir_aligned < ir_ma220).fillna(False)
    is_bear_now = bool(tw_bear_ser.iloc[-1])
    ir_dist_220 = (
        round(float((ir_aligned.iloc[-1] / ir_ma220.iloc[-1] - 1.0) * 100.0), 2)
        if np.isfinite(ir_ma220.iloc[-1]) and ir_ma220.iloc[-1] > 0
        else None
    )

    mom63 = adj_all[active_codes] / adj_all[active_codes].shift(63) - 1.0
    ir_m63 = ir_aligned / ir_aligned.shift(63) - 1.0
    rel_m63 = mom63.sub(ir_m63, axis=0)

    last_mom = mom63.iloc[-1]
    last_rel_m = rel_m63.iloc[-1]
    if is_bear_now and pb_rel_pct_df.iloc[-1].notna().sum() >= 10:
        last_val_pct = pb_rel_pct_df.iloc[-1].combine_first(pe_rel_pct_df.iloc[-1])
        last_val_raw = pb_all.iloc[-1]
    else:
        last_val_pct = pe_rel_pct_df.iloc[-1]
        last_val_raw = pe_all.iloc[-1]
    last_cls = cls_all[active_codes].iloc[-1]

    scores = _score_universe_snapshot(last_rel_m, last_val_pct, w_mom=0.5, w_val=0.5).sort_values(ascending=False)
    tilt_w10 = compute_rank_tilt_weights(10, 1.30, 0.70)

    ranked_rows: List[dict] = []
    for rk, (cd, sc_val) in enumerate(scores.items(), start=1):
        zone = "TOP10_BUY" if rk <= 10 else ("TOP25_KEEP" if rk <= 25 else "EXIT")
        raw_v = last_val_raw.get(cd, np.nan)
        vr = round(float(raw_v), 2 if is_bear_now else 1) if np.isfinite(raw_v) else None
        vp = round(float(last_val_pct.get(cd, 0.0)) * 100.0, 1)
        ranked_rows.append({
            "rank": rk,
            "code": cd,
            "ticker": cd,
            "name": f"{cd} {name_map.get(cd, '')}".strip(),
            "close": round(float(last_cls.get(cd, np.nan)), 2),
            "mom_63d_pct": round(float(last_mom.get(cd, 0.0)) * 100.0, 2),
            "rel_mom_63d_pct": round(float(last_rel_m.get(cd, 0.0)) * 100.0, 2),
            "val_ratio": vr,
            "val_rel_3y_pct": vp,
            "pe_ratio": vr,
            "ps_rel_3y_pct": vp,
            "ttm_rev_yoy_pct": None,
            "rev_filter_pass": True,
            "score": round(float(sc_val), 3),
            "target_weight_pct": round(tilt_w10[rk - 1] * 100.0, 2) if rk <= 10 else None,
            "zone": zone,
        })

    top10_now = [r["code"] for r in ranked_rows[:10]]
    ret_mat = adj_all[active_codes].pct_change().fillna(0.0).iloc[-320:]

    def _tw_val_row(dt_ts):
        if bool(tw_bear_ser.get(dt_ts, False)) and dt_ts in pb_rel_pct_df.index:
            s_pb = pb_rel_pct_df.loc[dt_ts]
            if s_pb.notna().sum() >= 10:
                return s_pb.combine_first(pe_rel_pct_df.loc[dt_ts])
        return pe_rel_pct_df.loc[dt_ts]

    dt0 = ret_mat.index[0]
    if dt0 in rel_m63.index and dt0 in pe_rel_pct_df.index:
        sc0 = _score_universe_snapshot(rel_m63.loc[dt0], _tw_val_row(dt0), w_mom=0.5, w_val=0.5).sort_values(ascending=False)
        cur_hold = list(sc0.index[:10]) if len(sc0) >= 10 else list(top10_now)
    else:
        cur_hold = list(top10_now)
    cur_weights = np.array(compute_rank_tilt_weights(len(cur_hold), 1.30, 0.70), dtype=np.float64)

    r_tw_act = np.zeros(len(ret_mat), dtype=np.float64)
    yq = ret_mat.index.year * 10 + ((ret_mat.index.month - 1) // 3 + 1)
    rebal_q = (yq != pd.Series(yq, index=ret_mat.index).shift(-1)).to_numpy(dtype=bool)
    for t in range(1, len(ret_mat)):
        dt_prev = ret_mat.index[t - 1]
        if rebal_q[t - 1] and dt_prev in rel_m63.index and dt_prev in pe_rel_pct_df.index:
            sc_t = _score_universe_snapshot(rel_m63.loc[dt_prev], _tw_val_row(dt_prev), w_mom=0.5, w_val=0.5).sort_values(ascending=False)
            if len(sc_t) >= 10:
                rk_map = {k: i + 1 for i, k in enumerate(sc_t.index)}
                keep = [k for k in cur_hold if rk_map.get(k, 999) <= 25]
                for k in sc_t.index:
                    if len(keep) >= 10:
                        break
                    if k not in keep:
                        keep.append(k)
                keep.sort(key=lambda k: rk_map.get(k, 999))
                cur_hold = keep
                cur_weights = np.array(compute_rank_tilt_weights(len(cur_hold), 1.30, 0.70), dtype=np.float64)
        if cur_hold:
            r_day = ret_mat[cur_hold].iloc[t].to_numpy(dtype=np.float64)
            r_tw_act[t] = float(np.dot(cur_weights, r_day))
    tw_act_ser = pd.Series(r_tw_act, index=ret_mat.index)

    asof_dt = tw_dates[-1]
    days_left, is_win, end_str = _calendar_countdown(asof_dt.date(), is_quarterly=True)
    price_map = {
        str(cd).upper(): round(float(px), 2)
        for cd, px in last_cls.items()
        if np.isfinite(px) and float(px) > 0
    }

    return {
        "asof_date": asof_dt.strftime("%Y-%m-%d"),
        "universe_count": len(scores),
        "universe_label": f"台股最新前50大非金融 ({len(scores)}檔)",
        "universe_source": uni_src,
        "val_metric": "PB" if is_bear_now else "PE_TTM",
        "val_label": "3年相對 P/B 分位 (熊市切換)" if is_bear_now else "3年相對 P/E 分位",
        "val_ratio_label": "P/B 倍數" if is_bear_now else "P/E (TTM)",
        "regime_mode": "BEAR_PB" if is_bear_now else "BULL_PE_TTM",
        "regime_is_stress": is_bear_now,
        "regime_label": (
            "🔴 熊市切換 P/B（IR0001 < 220MA ➔ 淨值地板 50% / 動能 50%）"
            if is_bear_now
            else "🟢 正常市況（IR0001 ≥ 220MA ➔ 動能 50% / P/E 50%）"
        ),
        "regime_rule": "IR0001 < 220MA 時由 P/E (TTM) 切換為 P/B（維持 50/50）",
        "regime_weights": {"mom": 0.5, "val": 0.5},
        "regime_metrics": {"ir_dist_220ma_pct": ir_dist_220},
        "top_n": 10,
        "buffer_n": 25,
        "weight_mode": "rank_tilt_130_070",
        "weight_label": "排名線性傾斜 13% → 7% (免動帶 ±3%)",
        "rank_tilt_hi": 1.30,
        "rank_tilt_lo": 0.70,
        "lazy_keep_band_pct": 3.0,
        "rank_tilt_weights_pct": [round(x * 100.0, 2) for x in tilt_w10],
        "rev_yoy_cutoff_pct": None,
        "rebalance_freq": "每季末（3/6/9/12 月底）",
        "next_rebalance_date": end_str,
        "days_to_rebalance": days_left,
        "is_rebalance_window": is_win,
        "default_top10": top10_now,
        "price_map": price_map,
        "ranked": ranked_rows[:35],
    }, tw_act_ser
