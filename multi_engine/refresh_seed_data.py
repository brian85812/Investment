"""Standalone Quarterly Seed & Fundamentals Auto-Refresher (zero research/ dependency).

Updates:
  - seed_data/us_seed_900d.json.gz  (split-safe rolling 900d NDX prices + live EV/Sales + ^VIX)
  - seed_data/tw_seed_900d.json.gz  (split-safe rolling 900d TWSE Top50 Non-Fin + FinMind PER/PBR + IR0001)
  - cache/tw50_universe.json        (latest TWSE OpenAPI Top50 Non-Fin constituent list)

Safety guards:
  - Atomic temp-file write via os.replace
  - Never overwrites seed files if < 80 US tickers or < 30 TW codes fetched
  - Ratio-bounds live Yahoo EV/Sales against split-adjusted prior [0.25, 4.0] to reject garbage
  - Merges FinMind PER/PBR rows without losing prior history on rate-limit
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
import requests
import yfinance as yf

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

DASHBOARD_DIR = Path(__file__).resolve().parent
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

from engines.active_screener import (
    CACHE_DIR,
    SEED_DIR,
    TW_SEED_GZ,
    US_SEED_GZ,
    _resolve_tw50_non_fin_universe,
    _stitch_live_prices_split_safe,
)
from engines.cta_engine import drop_incomplete_session_bars

SEED_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR.mkdir(parents=True, exist_ok=True)


def _round_list(arr: np.ndarray, decimals: int = 4) -> List:
    return [round(float(v), decimals) if np.isfinite(v) else None for v in arr]


def _df_to_col_map(df: pd.DataFrame, decimals: int = 4) -> Dict[str, List]:
    return {str(c): _round_list(df[c].to_numpy(dtype=np.float64), decimals) for c in df.columns}


def _write_gz_atomic(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(".json.gz.tmp")
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    with gzip.open(tmp, "wb", compresslevel=9) as f:
        f.write(raw)
    os.replace(tmp, path)


def _fetch_yf_ev_sales_ratio(ticker: str) -> Optional[float]:
    try:
        info = yf.Ticker(ticker).info or {}
        for k in ("enterpriseToRevenue", "priceToSalesTrailing12Months"):
            v = info.get(k)
            if v is not None:
                fv = float(v)
                if np.isfinite(fv) and 0.0 < fv <= 200.0:
                    return fv
    except Exception:
        pass
    return None


def refresh_us_seed(skip_yf_info: bool = False) -> bool:
    if not US_SEED_GZ.exists():
        print(f"❌ Missing US seed file: {US_SEED_GZ}")
        return False

    with gzip.open(US_SEED_GZ, "rb") as f:
        seed = json.loads(f.read().decode("utf-8"))

    tickers = sorted(list(seed["ndx_tickers"]))
    idx_old = pd.to_datetime(seed["dates"])
    adj_hist = pd.DataFrame(seed["adj_close"], index=idx_old, dtype=float).reindex(columns=tickers)
    cls_hist = pd.DataFrame(seed["close"], index=idx_old, dtype=float).reindex(columns=tickers)
    qqq_hist = pd.Series(seed["qqq_adj_close"], index=idx_old, dtype=float)
    val_hist = pd.DataFrame(seed["val_raw"], index=idx_old, dtype=float).reindex(columns=tickers)

    print(f"📥 Downloading 1y US prices for {len(tickers)} NDX tickers + QQQ + ^VIX...")
    dl = yf.download(tickers + ["QQQ", "^VIX"], period="1y", auto_adjust=False, progress=False)
    live_cls = dl["Close"]
    live_adj = dl["Adj Close"] if "Adj Close" in dl.columns.get_level_values(0) else dl["Close"]
    for d in (live_cls, live_adj):
        if hasattr(d.index, "tz") and d.index.tz is not None:
            d.index = d.index.tz_localize(None)
    live_cls = drop_incomplete_session_bars(live_cls, market="US").dropna(how="all")
    live_adj = drop_incomplete_session_bars(live_adj, market="US").dropna(how="all")

    valid_tks = [t for t in tickers if t in live_adj.columns and live_adj[t].dropna().shape[0] > 5]
    if len(valid_tks) < 80:
        print(f"❌ Coverage guard triggered: only {len(valid_tks)} US tickers fetched; aborting US seed overwrite.")
        return False

    adj_all, cls_all, val_all = _stitch_live_prices_split_safe(
        adj_hist, cls_hist, live_adj, live_cls, tickers, val_hist=val_hist
    )

    # Stitch QQQ cleanly
    hist_end = qqq_hist.index[-1]
    new_dates = live_adj.index[live_adj.index > hist_end]
    if "QQQ" in live_adj.columns and len(new_dates) > 0:
        ov_q = live_adj.index[live_adj.index <= hist_end]
        q_new = pd.to_numeric(live_adj.reindex(index=new_dates)["QQQ"], errors="coerce").dropna()
        q_ov = pd.to_numeric(live_adj.loc[ov_q, "QQQ"], errors="coerce").dropna() if len(ov_q) > 0 else pd.Series(dtype=float)
        q_h_ov = pd.to_numeric(qqq_hist.reindex(q_ov.index), errors="coerce").dropna()
        cq = q_ov.index.intersection(q_h_ov.index)
        if len(cq) > 0 and float(q_ov.loc[cq[-1]]) > 0:
            q_new = float(q_h_ov.loc[cq[-1]]) * (q_new / float(q_ov.loc[cq[-1]]))
        qqq_all = pd.concat([qqq_hist, q_new]).sort_index().reindex(adj_all.index).ffill()
    else:
        qqq_all = qqq_hist.reindex(adj_all.index).ffill()

    # Optional fundamental EV/Sales refresh on latest bar (ratio-bounded against split-adjusted prior)
    updated_ev = 0
    if not skip_yf_info:
        print("🔄 Refreshing latest EV/Sales ratios from Yahoo Finance (.info)...")
        last_dt = val_all.index[-1]
        for tk in tickers:
            prior = val_all.loc[last_dt, tk]
            live_v = _fetch_yf_ev_sales_ratio(tk)
            if live_v is not None:
                if not np.isfinite(prior) or float(prior) <= 0 or (0.25 <= live_v / float(prior) <= 4.0):
                    val_all.loc[last_dt, tk] = live_v
                    updated_ev += 1
            time.sleep(0.05)
        print(f"   Updated {updated_ev}/{len(tickers)} tickers with fresh EV/Sales.")

    # Merge ^VIX
    vix_dates_old = seed.get("vix_dates") or []
    vix_vals_old = seed.get("vix_vals") or []
    v_parts = []
    if vix_dates_old and vix_vals_old:
        v_parts.append(pd.Series(vix_vals_old, index=pd.to_datetime(vix_dates_old), dtype=float).dropna())
    if "^VIX" in live_cls.columns:
        v_parts.append(pd.to_numeric(live_cls["^VIX"], errors="coerce").dropna())
    if v_parts:
        v_comb = pd.concat(v_parts).sort_index()
        v_comb = v_comb[~v_comb.index.duplicated(keep="last")].iloc[-400:]
        vix_dates = [d.strftime("%Y-%m-%d") for d in v_comb.index]
        vix_vals = _round_list(v_comb.to_numpy(dtype=np.float64), 3)
    else:
        vix_dates, vix_vals = vix_dates_old, vix_vals_old

    # Keep rolling 900 trading days
    adj_all = adj_all.iloc[-900:]
    cls_all = cls_all.reindex(adj_all.index).ffill()
    qqq_all = qqq_all.reindex(adj_all.index).ffill()
    val_all = val_all.reindex(adj_all.index).ffill()

    payload = {
        "ndx_tickers": tickers,
        "dates": [d.strftime("%Y-%m-%d") for d in adj_all.index],
        "adj_close": _df_to_col_map(adj_all, 4),
        "close": _df_to_col_map(cls_all, 4),
        "qqq_adj_close": _round_list(qqq_all.to_numpy(dtype=np.float64), 4),
        "val_raw": _df_to_col_map(val_all, 4),
        "vix_dates": vix_dates,
        "vix_vals": vix_vals,
    }
    _write_gz_atomic(US_SEED_GZ, payload)
    print(f"✅ US seed refreshed -> {adj_all.index[-1].date()} ({US_SEED_GZ.stat().st_size / 1024:.1f} KB, EV updated: {updated_ev})")
    return True


def refresh_tw_seed() -> bool:
    if not TW_SEED_GZ.exists():
        print(f"❌ Missing TW seed file: {TW_SEED_GZ}")
        return False

    with gzip.open(TW_SEED_GZ, "rb") as f:
        seed = json.loads(f.read().decode("utf-8"))

    codes, _names, uni_src = _resolve_tw50_non_fin_universe(refresh_live=True, ttl_sec=0)
    print(f"📥 TW universe resolved ({uni_src}): {len(codes)} stocks")
    old_codes = list(seed.get("codes") or [])
    all_codes = sorted(set(old_codes) | set(codes))

    idx_old = pd.to_datetime(seed["dates"])
    adj_hist = pd.DataFrame(seed["adj_close"], index=idx_old, dtype=float).reindex(columns=all_codes)
    cls_hist = pd.DataFrame(seed["close"], index=idx_old, dtype=float).reindex(columns=all_codes)

    ym_list = [f"{c}.TW" for c in all_codes]
    print(f"📥 Downloading 1y TW prices for {len(all_codes)} codes...")
    dl = yf.download(ym_list, period="1y", auto_adjust=False, progress=False)
    live_cls = dl["Close"].rename(columns={f"{c}.TW": c for c in all_codes})
    live_adj = (dl["Adj Close"] if "Adj Close" in dl.columns.get_level_values(0) else dl["Close"]).rename(
        columns={f"{c}.TW": c for c in all_codes}
    )
    for d in (live_cls, live_adj):
        if hasattr(d.index, "tz") and d.index.tz is not None:
            d.index = d.index.tz_localize(None)
    live_cls = drop_incomplete_session_bars(live_cls, market="TW").dropna(how="all")
    live_adj = drop_incomplete_session_bars(live_adj, market="TW").dropna(how="all")

    valid_codes = [c for c in codes if c in live_adj.columns and live_adj[c].dropna().shape[0] > 5]
    if len(valid_codes) < 30:
        print(f"❌ Coverage guard triggered: only {len(valid_codes)} TW codes fetched; aborting TW seed overwrite.")
        return False

    # Backfill brand-new Top50 constituents with 4y history if absent in old seed
    brand_new = [c for c in codes if c not in old_codes]
    if brand_new:
        try:
            dl_new = yf.download([f"{c}.TW" for c in brand_new], period="4y", auto_adjust=False, progress=False)
            c_new = dl_new["Close"].rename(columns={f"{c}.TW": c for c in brand_new}) if isinstance(dl_new.columns, pd.MultiIndex) else None
            a_new = dl_new["Adj Close"].rename(columns={f"{c}.TW": c for c in brand_new}) if isinstance(dl_new.columns, pd.MultiIndex) and "Adj Close" in dl_new.columns.get_level_values(0) else c_new
            if c_new is not None and a_new is not None:
                for c in brand_new:
                    if c in c_new.columns and c_new[c].dropna().shape[0] > 50:
                        s_c = c_new[c].dropna()
                        s_a = a_new[c].dropna()
                        s_c.index = pd.to_datetime(s_c.index).tz_localize(None)
                        s_a.index = pd.to_datetime(s_a.index).tz_localize(None)
                        cls_hist[c] = s_c.reindex(cls_hist.index).ffill()
                        adj_hist[c] = s_a.reindex(adj_hist.index).ffill()
        except Exception:
            pass

    adj_all, cls_all, _ = _stitch_live_prices_split_safe(adj_hist, cls_hist, live_adj, live_cls, all_codes, val_hist=None)
    adj_all = adj_all.iloc[-900:]
    cls_all = cls_all.reindex(adj_all.index).ffill()

    # Refresh IR0001 total return index
    ir_ser = pd.Series(seed["ir0001_vals"], index=pd.to_datetime(seed["ir0001_dates"]), dtype=float).dropna().sort_index()
    try:
        from engines.sc_engine import _load_sc_module
        sc_mod = _load_sc_module()
        if sc_mod is not None:
            ir_df = sc_mod.fetch_robust_market_data("IR0001")
            s_ir = ir_df["Close"].dropna().astype(float)
            if hasattr(s_ir.index, "tz") and s_ir.index.tz is not None:
                s_ir.index = s_ir.index.tz_localize(None)
            s_ir = drop_incomplete_session_bars(s_ir.sort_index(), market="TW")
            extra = s_ir[s_ir.index > ir_ser.index[-1]]
            if len(extra) > 0:
                ir_ser = pd.concat([ir_ser, extra]).sort_index()
    except Exception as exc:
        print(f"⚠️ IR0001 refresh skipped: {exc}")

    # Merge FinMind PER/PBR gently without losing history
    per_pbr: Dict[str, List[List]] = dict(seed.get("per_pbr") or {})
    target_cut = (adj_all.index[-1] - pd.Timedelta(days=14)).strftime("%Y-%m-%d")
    rate_limited = False
    refreshed_per = 0
    for c in all_codes:
        old_rows = per_pbr.get(c) or []
        last_dt = old_rows[-1][0] if old_rows else ""
        if rate_limited or (old_rows and last_dt >= target_cut):
            continue
        try:
            r = requests.get(
                "https://api.finmindtrade.com/api/v4/data",
                params={"dataset": "TaiwanStockPER", "data_id": c, "start_date": "2022-01-01"},
                timeout=15,
            )
            if r.status_code == 200:
                data_rows = r.json().get("data") or []
                if data_rows:
                    merged = {row[0]: row for row in old_rows}
                    for rec in data_rows:
                        dt = str(rec.get("date", ""))
                        if not dt or dt < "2022-01-01":
                            continue
                        per = rec.get("PER")
                        pbr = rec.get("PBR")
                        per_v = round(float(per), 3) if per not in (None, "") and np.isfinite(float(per)) else None
                        pbr_v = round(float(pbr), 3) if pbr not in (None, "") and np.isfinite(float(pbr)) else None
                        merged[dt] = [dt, per_v, pbr_v]
                    per_pbr[c] = sorted(merged.values(), key=lambda x: x[0])
                    refreshed_per += 1
                time.sleep(0.20)
            elif r.status_code in (402, 429):
                rate_limited = True
                print(f"⚠️ FinMind rate-limited at {c}; keeping existing rows for remaining codes.")
        except Exception:
            pass

    payload = {
        "codes": all_codes,
        "dates": [d.strftime("%Y-%m-%d") for d in adj_all.index],
        "close": _df_to_col_map(cls_all, 3),
        "adj_close": _df_to_col_map(adj_all, 4),
        "ir0001_dates": [d.strftime("%Y-%m-%d") for d in ir_ser.index],
        "ir0001_vals": _round_list(ir_ser.to_numpy(dtype=np.float64), 3),
        "per_pbr": per_pbr,
    }
    _write_gz_atomic(TW_SEED_GZ, payload)
    print(f"✅ TW seed refreshed -> {adj_all.index[-1].date()} ({TW_SEED_GZ.stat().st_size / 1024:.1f} KB, PER refreshed: {refreshed_per})")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh standalone seed_data/*.json.gz")
    parser.add_argument("--us-only", action="store_true")
    parser.add_argument("--tw-only", action="store_true")
    parser.add_argument("--skip-yf-info", action="store_true")
    args = parser.parse_args()

    ok = True
    if not args.tw_only:
        ok = refresh_us_seed(skip_yf_info=args.skip_yf_info) and ok
    if not args.us_only:
        ok = refresh_tw_seed() and ok
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
