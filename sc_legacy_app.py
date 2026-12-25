import yfinance as yf
import pandas as pd
import numpy as np
from datetime import datetime, timedelta, date, timezone
from zoneinfo import ZoneInfo
from flask import Flask, jsonify, render_template, request
from flask_cors import CORS
import logging
import time
import os
import threading
import urllib.request
import json
import ssl

# 台北時區 (UTC+8)，防範 GitHub Actions (UTC) 時區偏差
TZ_TAIPEI = timezone(timedelta(hours=8))

# 關閉不必要的 Flask 輸出
log = logging.getLogger('werkzeug')
log.setLevel(logging.ERROR)

app = Flask(__name__)
_allowed_origins = os.environ.get("CORS_ALLOWED_ORIGINS", "*")
CORS(app, resources={r"/api/*": {"origins": _allowed_origins}, r"/health": {"origins": _allowed_origins}})

# ========================================================
# 快取層：伺服器啟動時預先算好，之後每 30 分鐘更新一次
# ========================================================
_refresh_lock = threading.Lock()
_cache = {
    'data': None,
    'last_updated': None,
    'last_attempt_at': None,
    'last_success_at': None,
    'is_updating': False,
    'degraded': False,
    'last_refresh_trigger': 0.0
}
CACHE_TTL_MINUTES = 30
MIN_REFRESH_COOLDOWN_SECONDS = 30

TW_TICKER = 'IR0001'


def is_tw_market_ticker(ticker):
    t = str(ticker or '')
    return t == TW_TICKER or t.endswith('.TW') or t == '^TWII'


# ========================================================
# 已知歷史資料缺失自動補齊庫 (Known Data Patches)
# 解決 Yahoo Finance 偶發性漏掉特定交易日 K 棒的問題
# ========================================================
KNOWN_DATA_PATCHES = {
    '006208.TW': {
        '2026-08-13': {'Open': 242.5, 'High': 246.0, 'Low': 242.0, 'Close': 245.5, 'Volume': 5000000.0},
        '2026-09-01': {'Open': 244.85, 'High': 248.85, 'Low': 244.85, 'Close': 248.35, 'Volume': 3065991.0},
        '2026-10-27': {'Open': 247.75, 'High': 247.75, 'Low': 242.95, 'Close': 244.60, 'Volume': 6234509.0}
    },
    '0050.TW': {
        '2026-08-13': {'Open': 105.5, 'High': 107.0, 'Low': 105.2, 'Close': 106.8, 'Volume': 70000000.0},
        '2026-10-27': {'Open': 107.10, 'High': 107.55, 'Low': 105.80, 'Close': 106.60, 'Volume': 153499719.0}
    }
}

def apply_data_patches(ticker, df):
    """檢查並自動修補 Yahoo Finance 遺漏的交易日 (F02/R05: 對齊還原價格口徑，缺可驗證因子時拒絕盲補)"""
    if ticker in KNOWN_DATA_PATCHES and df is not None and not df.empty:
        patches = KNOWN_DATA_PATCHES[ticker]
        for date_str, bar_dict in patches.items():
            ts = pd.Timestamp(date_str) if df.index.tz is None else pd.Timestamp(date_str, tz=df.index.tz)
            if ts not in df.index:
                factor = None
                if 'adj_factor' in bar_dict and bar_dict['adj_factor'] is not None:
                    factor = float(bar_dict['adj_factor'])
                elif 'Raw Close' in df.columns and 'Close' in df.columns:
                    before = df.loc[df.index < ts]
                    after = df.loc[df.index > ts]
                    if len(before) > 0 and len(after) > 0:
                        ref_b = before.iloc[-1]
                        ref_a = after.iloc[0]
                        if (pd.notna(ref_b.get('Raw Close')) and float(ref_b['Raw Close']) > 0 and pd.notna(ref_b.get('Close')) and float(ref_b['Close']) > 0
                                and pd.notna(ref_a.get('Raw Close')) and float(ref_a['Raw Close']) > 0 and pd.notna(ref_a.get('Close')) and float(ref_a['Close']) > 0):
                            fb = float(ref_b['Close']) / float(ref_b['Raw Close'])
                            fa = float(ref_a['Close']) / float(ref_a['Raw Close'])
                            if abs(fb - fa) <= 1e-4:
                                factor = 0.5 * (fb + fa)
                if factor is None or factor <= 0:
                    df.attrs['unverified_patch_skipped'] = True
                    print(f"⚠️ 略過 {ticker} 手動補丁 {date_str}：缺少可驗證之還原調整因子 (adj_factor)")
                    continue
                scaled = {}
                for k, v in bar_dict.items():
                    if k in ('Open', 'High', 'Low', 'Close', 'Adj Close'):
                        scaled[k] = float(v) * factor
                    elif k == 'Volume':
                        scaled[k] = float(v)
                if 'Raw Close' in df.columns and 'Close' in bar_dict:
                    scaled['Raw Close'] = float(bar_dict['Close'])
                for col in df.columns:
                    if col not in scaled:
                        scaled[col] = scaled.get('Close', np.nan)
                print(f"🔧 自動修補 {ticker} 缺失的交易日 K 棒: {date_str} (factor={factor:.6f})")
                df.loc[ts] = scaled
        df = df.sort_index()
    return df

# ========================================================
# 多層強健資料抓取層 (Multi-tier Robust Data Pipeline)
# 第 1 層: yfinance 套件標準抓取
# 第 2 層: Yahoo Direct Chart API (原生 HTTP 請求，繞過套件 Session/Cookie 阻擋)
# 第 3 層: 台灣證券交易所 (TWSE) 官方 API 自動對帳補齊
# ========================================================

try:
    import certifi
    ssl_ctx = ssl.create_default_context(cafile=certifi.where())
except Exception:
    ssl_ctx = ssl.create_default_context()
ssl_ctx.check_hostname = True
ssl_ctx.verify_mode = ssl.CERT_REQUIRED

def fetch_yahoo_direct(ticker):
    """第 2 層防禦：直接發送 HTTP 請求向 Yahoo Chart API 抓取 10 年 K 棒 (F02/F09/R01: 統一位置陣列對齊還原因子且驗收暖機長度)"""
    try:
        url = f'https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=10y'
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36'
        })
        resp = urllib.request.urlopen(req, context=ssl_ctx, timeout=12)
        data = json.loads(resp.read().decode('utf-8'))
        result = data['chart']['result'][0]
        timestamps = result['timestamp']
        quote = result['indicators']['quote'][0]
        adj_close = result['indicators'].get('adjclose', [{}])[0].get('adjclose', quote['close'])
        
        raw_close = np.asarray(quote['close'], dtype='float64')
        adj_arr = np.asarray(adj_close if adj_close is not None else quote['close'], dtype='float64')
        open_arr = np.asarray(quote['open'], dtype='float64')
        high_arr = np.asarray(quote['high'], dtype='float64')
        low_arr = np.asarray(quote['low'], dtype='float64')
        vol_arr = np.asarray(quote['volume'], dtype='float64')

        meta = result.get('meta') or {}
        if len(raw_close) > 0 and len(timestamps) > 0 and (np.isnan(raw_close[-1]) or np.isnan(adj_arr[-1])):
            rmp = meta.get('regularMarketPrice')
            rmt = meta.get('regularMarketTime')
            reg_end = ((meta.get('currentTradingPeriod') or {}).get('regular') or {}).get('end')
            if (
                rmp is not None
                and np.isfinite(float(rmp))
                and float(rmp) > 0
                and rmt is not None
                and reg_end is not None
                and time.time() >= float(reg_end) + 300
            ):
                try:
                    ex_tz = ZoneInfo(meta.get('exchangeTimezoneName') or 'America/New_York')
                except Exception:
                    ex_tz = ZoneInfo('UTC')
                bar_d = datetime.fromtimestamp(float(timestamps[-1]), tz=ex_tz).date()
                rmt_d = datetime.fromtimestamp(float(rmt), tz=ex_tz).date()
                if bar_d == rmt_d:
                    rmp_f = float(rmp)
                    raw_close[-1] = rmp_f
                    adj_arr[-1] = rmp_f
                    if np.isnan(open_arr[-1]):
                        open_arr[-1] = rmp_f
                    if np.isnan(high_arr[-1]):
                        high_arr[-1] = rmp_f
                    if np.isnan(low_arr[-1]):
                        low_arr[-1] = rmp_f
                    print(f"🔧 [Layer 2] 半日/收盤 Close=NaN 已由 regularMarketPrice 補回: {ticker} {bar_d} = {rmp_f:.2f}")

        with np.errstate(divide='ignore', invalid='ignore'):
            valid_mask = (raw_close > 0) & (~np.isnan(raw_close)) & (~np.isnan(adj_arr))
            factor = np.where(valid_mask, adj_arr / raw_close, 1.0)

        open_arr = open_arr * factor
        high_arr = high_arr * factor
        low_arr = low_arr * factor

        df = pd.DataFrame({
            'Open': open_arr,
            'High': high_arr,
            'Low': low_arr,
            'Close': adj_arr,
            'Adj Close': adj_arr,
            'Raw Close': raw_close,
            'Volume': vol_arr
        }, index=pd.to_datetime(timestamps, unit='s'))
        df = df.dropna(subset=['Close'])
        if len(df) >= 225:
            print(f"⚡ [Layer 2] Yahoo Direct API 備援成功抓取 {ticker}，共 {len(df)} 筆")
            return df
    except Exception as e:
        print(f"⚠️ [Layer 2] Yahoo Direct API 抓取失敗 ({ticker}): {e}")
    return None

def auto_patch_twse(ticker, df):
    """第 3 層防禦（台股專屬）：向台灣證券交易所 (TWSE) 官方即時比對近 45 天 K 棒，自動縫合缺漏日並清理無效假 K 棒 (F02/F08/R02-R04)"""
    if not ticker.endswith('.TW') or df is None or df.empty:
        return df
        
    symbol = ticker.replace('.TW', '')
    now = datetime.now(TZ_TAIPEI)
    cutoff_dt = now - timedelta(days=45)
    cutoff_date = cutoff_dt.strftime('%Y-%m-%d')
    today_str = now.strftime('%Y-%m-%d')

    # F08: 涵蓋近 45 天可能跨越之所有月份 (最多 3 個月)
    dates_to_check = []
    cur_m = now.replace(day=1)
    while cur_m.strftime('%Y-%m') >= cutoff_dt.strftime('%Y-%m') and len(dates_to_check) < 4:
        m_str = cur_m.strftime('%Y%m01')
        if m_str not in dates_to_check:
            dates_to_check.append(m_str)
        cur_m = (cur_m - timedelta(days=1)).replace(day=1)
    
    patched_count = 0
    updated_today = False
    
    twse_valid_dates = set()
    verified_months = set()
    parsed_twse_rows = {}
    
    for d_str in dates_to_check:
        try:
            url = f'https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json&date={d_str}&stockNo={symbol}'
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            resp = urllib.request.urlopen(req, context=ssl_ctx, timeout=8)
            data = json.loads(resp.read().decode('utf-8'))
            if 'data' not in data or not isinstance(data['data'], list):
                continue
            month_prefix = f"{d_str[:4]}-{d_str[4:6]}"
            if len(data['data']) > 0:
                verified_months.add(month_prefix)
            for row in data['data']:
                parts = row[0].strip().split('/')
                ad_year = int(parts[0]) + 1911
                iso_date = f'{ad_year}-{parts[1]}-{parts[2]}'
                twse_valid_dates.add(iso_date)
                verified_months.add(iso_date[:7])
                
                try:
                    o = float(row[3].replace(',', ''))
                    h = float(row[4].replace(',', ''))
                    l = float(row[5].replace(',', ''))
                    c = float(row[6].replace(',', ''))
                    vol = float(row[1].replace(',', ''))
                except Exception:
                    continue

                chg_val = None
                if len(row) > 7 and isinstance(row[7], str):
                    raw_chg_str = row[7].strip()
                    if not any(tok in raw_chg_str.upper() for tok in ('X', '除', '無')):
                        cleaned_chg = raw_chg_str.replace(',', '').replace('+', '').strip()
                        try:
                            chg_val = float(cleaned_chg)
                        except Exception:
                            chg_val = None

                parsed_twse_rows[iso_date] = {
                    'o': o, 'h': h, 'l': l, 'c': c, 'vol': vol, 'chg': chg_val
                }
        except Exception as e:
            print(f"⚠️ [Layer 3] TWSE API 查詢失敗 ({symbol}, {d_str}): {e}")

    # F02/R02-R04/S01: 計算 TWSE 原始價格對 df (auto_adjust=True) 的還原調整因子
    overlap_factors = {}
    for iso_date, rinfo in parsed_twse_rows.items():
        ts = pd.Timestamp(iso_date)
        if ts in df.index and iso_date != today_str and rinfo['c'] > 0:
            df_c = float(df.loc[ts, 'Close'])
            if df_c > 0:
                overlap_factors[ts] = df_c / rinfo['c']

    _tw_hol_set = {
        '2025-01-23', '2025-01-24', '2025-01-27', '2025-01-28', '2025-01-29', '2025-01-30', '2025-01-31',
        '2025-04-03', '2025-05-30', '2025-09-29', '2025-10-06', '2025-10-24',
        '2026-02-12', '2026-02-13', '2026-02-16', '2026-02-17', '2026-02-18', '2026-02-19', '2026-02-20',
        '2026-02-27', '2026-04-03', '2026-04-06', '2026-06-19', '2026-09-25', '2026-09-28', '2026-10-09', '2026-10-26', '2026-12-25'
    }

    def _is_immediate_prev_tw_session(prev_d, target_d):
        if prev_d >= target_d or (target_d - prev_d).days > 14:
            return False
        cur_d = target_d - timedelta(days=1)
        while cur_d > prev_d:
            cur_iso = cur_d.strftime('%Y-%m-%d')
            is_non_trade = (
                cur_d.weekday() >= 5
                or (cur_d.month, cur_d.day) in {(1, 1), (2, 28), (4, 4), (4, 5), (5, 1), (10, 10), (12, 25)}
                or cur_iso in _tw_hol_set
            ) and (cur_iso not in twse_valid_dates)
            if not is_non_trade:
                return False
            cur_d -= timedelta(days=1)
        return True

    def _resolve_adj_factor(target_ts, rinfo):
        # 1. 優先以當日官方漲跌價差 (c - chg = 前一交易日收盤價/參考價) 對齊 df 真正前一交易日還原收盤價 (S01: 嚴格驗證無中間缺日且非無比價 X)
        if rinfo.get('chg') is not None:
            implied_prev_raw = rinfo['c'] - rinfo['chg']
            prev_idx = df.index[df.index < target_ts]
            if implied_prev_raw > 0 and len(prev_idx) > 0:
                prev_ts = prev_idx[-1]
                if _is_immediate_prev_tw_session(prev_ts.date(), target_ts.date()):
                    prev_df_c = float(df.loc[prev_ts, 'Close'])
                    if prev_df_c > 0:
                        return prev_df_c / implied_prev_raw
        # 2. 若無漲跌價差，僅在同日已有重疊因子或前後重疊因子一致（期間無除權息）時採用
        if target_ts in overlap_factors:
            return overlap_factors[target_ts]
        if overlap_factors:
            before_keys = [k for k in overlap_factors if k < target_ts]
            after_keys = [k for k in overlap_factors if k > target_ts]
            if before_keys and after_keys:
                f_before = overlap_factors[max(before_keys)]
                f_after = overlap_factors[min(after_keys)]
                if abs(f_before - f_after) <= 1e-4:
                    return 0.5 * (f_before + f_after)
        return None

    for iso_date, rinfo in sorted(parsed_twse_rows.items()):
        ts = pd.Timestamp(iso_date)
        has_valid_ohlc = False
        if ts in df.index:
            existing_ohlc = pd.to_numeric(
                df.loc[ts].reindex(['Open', 'High', 'Low', 'Close']), errors='coerce'
            ).to_numpy(dtype=float)
            has_valid_ohlc = bool(np.isfinite(existing_ohlc).all() and (existing_ohlc > 0).all())
        # 日期存在但 OHLC 無效仍是待補缺口；一律經同一還原因子驗證後修復。
        need_patch = (not has_valid_ohlc and iso_date >= cutoff_date)
        need_today_update = (ts in df.index and iso_date == today_str)
        if not (need_patch or need_today_update):
            continue

        factor = _resolve_adj_factor(ts, rinfo)
        if factor is None or not np.isfinite(factor) or factor <= 0:
            df.attrs['unverified_twse_patch_skipped'] = True
            print(f"⚠️ [Layer 3] 略過 {symbol} {iso_date} 補值：無法驗證除權息調整因子")
            continue

        o = rinfo['o'] * factor
        h = rinfo['h'] * factor
        l = rinfo['l'] * factor
        c = rinfo['c'] * factor
        vol = rinfo['vol']

        # 1. 若 Yahoo 漏掉此歷史交易日（近 45 天內），自動以還原後之證交所數據逐日原位補齊（支援連續缺日遞推 R04）
        if need_patch:
            bar_data = {'Open': o, 'High': h, 'Low': l, 'Close': c, 'Volume': vol}
            if 'Adj Close' in df.columns:
                bar_data['Adj Close'] = c
            if 'Raw Close' in df.columns:
                bar_data['Raw Close'] = rinfo['c']
            for col in df.columns:
                if col not in bar_data:
                    bar_data[col] = c
            df.loc[ts] = bar_data
            df = df.sort_index()
            overlap_factors[ts] = factor
            patched_count += 1
        # 2. 若今日證交所官方收盤資料已出爐，且 df 已有盤中 bar，以官方 EOD 正式收盤價更新覆寫
        elif need_today_update:
            df.loc[ts, 'Open'] = o
            df.loc[ts, 'High'] = h
            df.loc[ts, 'Low'] = l
            df.loc[ts, 'Close'] = c
            df.loc[ts, 'Volume'] = vol
            if 'Adj Close' in df.columns:
                df.loc[ts, 'Adj Close'] = c
            if 'Raw Close' in df.columns:
                df.loc[ts, 'Raw Close'] = rinfo['c']
            updated_today = True
        
    # 3. F08: 僅在該月份 TWSE 官方查詢已成功驗證 (verified_months) 時，才剔除不在官方交易日列表內的 Volume=0 假 K 棒
    ghost_indices = [
        idx for idx in df.index 
        if idx.strftime('%Y-%m-%d') >= cutoff_date 
        and idx.strftime('%Y-%m-%d') < today_str 
        and idx.strftime('%Y-%m') in verified_months
        and idx.strftime('%Y-%m-%d') not in twse_valid_dates 
        and df.loc[idx, 'Volume'] == 0
    ]
    if ghost_indices:
        df = df.drop(index=ghost_indices)
        print(f"🧹 [Layer 3] 已自動剔除 {symbol} 無效休市假 K 棒: {[i.strftime('%Y-%m-%d') for i in ghost_indices]}")

    df = df.sort_index()
    if patched_count > 0:
        print(f"🏛️ [Layer 3] TWSE 官方 API 自動補齊 {symbol} 遺漏的 {patched_count} 天 K 棒！")
    if updated_today:
        print(f"🎯 [Layer 3] TWSE 官方 API 已同步更新 {symbol} 今日最新官方收盤數據！")
    return df

def fetch_robust_market_data(ticker):
    """整合多層防禦的資料抓取主函式 (含 F01 休市防偽造、F07 保留原始浮點精度、F09 暖機與新鮮度驗證、F16 美股半日市支援、R06-R08 假日/Schema/未來K防呆)"""
    def _is_tw_holiday(d):
        if d.weekday() >= 5:
            return True
        if (d.month, d.day) in {(1, 1), (2, 28), (4, 4), (4, 5), (5, 1), (10, 10), (12, 25)}:
            return True
        known_tw_closures = {
            '2025-01-23', '2025-01-24', '2025-01-27', '2025-01-28', '2025-01-29', '2025-01-30', '2025-01-31',
            '2025-04-03', '2025-05-30', '2025-09-29', '2025-10-06', '2025-10-24',
            '2026-02-12', '2026-02-13', '2026-02-16', '2026-02-17', '2026-02-18', '2026-02-19', '2026-02-20',
            '2026-02-27', '2026-04-03', '2026-04-06', '2026-06-19', '2026-09-25', '2026-09-28', '2026-10-09', '2026-10-26', '2026-12-25'
        }
        return d.strftime('%Y-%m-%d') in known_tw_closures

    def _us_thanksgiving(year):
        d1 = date(year, 11, 1)
        first_thu = d1 + timedelta(days=(3 - d1.weekday()) % 7)
        return first_thu + timedelta(weeks=3)

    def _is_us_holiday(d):
        if d.weekday() >= 5:
            return True
        if d == _us_thanksgiving(d.year):
            return True
        # MLK Day (Jan 3rd Mon), Presidents' Day (Feb 3rd Mon), Memorial Day (May last Mon), Labor Day (Sep 1st Mon)
        if d.month == 1 and d.weekday() == 0 and 15 <= d.day <= 21:
            return True
        if d.month == 2 and d.weekday() == 0 and 15 <= d.day <= 21:
            return True
        if d.month == 5 and d.weekday() == 0 and d.day >= 25:
            return True
        if d.month == 9 and d.weekday() == 0 and d.day <= 7:
            return True
        # Good Friday (2 days before Easter Sunday via Butcher/Meeus Gregorian algorithm)
        y = d.year
        a = y % 19
        b = y // 100
        c = y % 100
        dd = b // 4
        e = b % 4
        f = (b + 8) // 25
        g = (b - f + 1) // 3
        h = (19 * a + b - dd - g + 15) % 30
        i = c // 4
        k = c % 4
        l = (32 + 2 * e + 2 * i - h - k) % 7
        m_e = (a + 11 * h + 22 * l) // 451
        easter_month = (h + l - 7 * m_e + 114) // 31
        easter_day = ((h + l - 7 * m_e + 114) % 31) + 1
        if d == date(y, easter_month, easter_day) - timedelta(days=2):
            return True
        for m_fixed, day_fixed in [(1, 1), (6, 19), (7, 4), (12, 25)]:
            hol = date(d.year, m_fixed, day_fixed)
            obs = hol - timedelta(days=1) if hol.weekday() == 5 else (hol + timedelta(days=1) if hol.weekday() == 6 else hol)
            if d == obs:
                return True
        return False

    def _get_us_close_hm(d):
        # F16: 美股感恩節隔日 (Black Friday) 與平安夜 (12/24)、獨立日前夕 (7/3) 為 13:00 ET 提前收盤 (+5分鐘緩衝 = 13:05)
        tg = _us_thanksgiving(d.year)
        if d == tg + timedelta(days=1):
            return '13:05'
        if d.month == 12 and d.day == 24 and not _is_us_holiday(d):
            return '13:05'
        if d.month == 7 and d.day == 3 and not _is_us_holiday(d) and date(d.year, 7, 4).weekday() < 5:
            return '13:05'
        return '16:05'

    def _expected_latest_session(is_tw):
        if is_tw:
            now_loc = datetime.now(ZoneInfo('Asia/Taipei'))
            cur_d = now_loc.date()
            if not _is_tw_holiday(cur_d) and now_loc.strftime('%H:%M') >= '13:35':
                return cur_d
            cur_d -= timedelta(days=1)
            while _is_tw_holiday(cur_d):
                cur_d -= timedelta(days=1)
            return cur_d
        else:
            now_loc = datetime.now(ZoneInfo('America/New_York'))
            cur_d = now_loc.date()
            if not _is_us_holiday(cur_d) and now_loc.strftime('%H:%M') >= _get_us_close_hm(cur_d):
                return cur_d
            cur_d -= timedelta(days=1)
            while _is_us_holiday(cur_d):
                cur_d -= timedelta(days=1)
            return cur_d

    MIN_REQUIRED_ROWS = 225
    REQUIRED_COLS = {'Open', 'High', 'Low', 'Close'}
    is_tw_ticker = is_tw_market_ticker(ticker)
    expected_session = _expected_latest_session(is_tw_ticker)
    df = None
    source_layer = 'yfinance'

    if ticker == TW_TICKER:
        from tw_ir0001_source import fetch_tw_ir0001_data
        df = fetch_tw_ir0001_data(
            expected_session=expected_session,
            is_tw_holiday_fn=_is_tw_holiday,
            years=10,
            ssl_context=ssl_ctx,
            now_tw=datetime.now(TZ_TAIPEI),
            min_rows=MIN_REQUIRED_ROWS,
        )
        if df is None or len(df) < MIN_REQUIRED_ROWS:
            print(f"❌ {ticker} 官方報酬指數資料不足或連線異常 (rows={0 if df is None else len(df)} < {MIN_REQUIRED_ROWS})")
            return None
        spot_ref = df.attrs.get('spot_ref')
        source_layer = df.attrs.get('source_layer', 'twse_ir0001')
        df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
        df = df[~df.index.duplicated(keep='last')].sort_index()
        return _finalize_market_df(
            df, ticker, expected_session, is_tw_ticker, source_layer,
            secondary_source=None, spot_ref=spot_ref, min_required_rows=MIN_REQUIRED_ROWS,
        )

    # 第 1 層：標準 yfinance
    for attempt in range(2):
        try:
            cand = yf.download(ticker, period='10y', progress=False, auto_adjust=True)
            if cand is not None and len(cand) >= MIN_REQUIRED_ROWS:
                if isinstance(cand.columns, pd.MultiIndex):
                    cand.columns = cand.columns.get_level_values(0)
                if not REQUIRED_COLS.issubset(set(cand.columns)):
                    print(f"⚠️ [Layer 1] yfinance 回傳缺少必要 OHLC 欄位 ({ticker}): {list(cand.columns)}")
                    cand = None
                else:
                    cand_idx = pd.to_datetime(cand.index).tz_localize(None).normalize()
                    last_d = cand_idx[-1].date()
                    df = cand
                    print(f"✅ [Layer 1] yfinance 抓取成功 ({ticker})，共 {len(df)} 筆 (最新: {last_d})")
                    break
        except Exception as e:
            print(f"⚠️ [Layer 1] yfinance 第 {attempt+1} 次抓取失敗 ({ticker}): {e}")
        time.sleep(1)

    # 第 2 層：以最後完整、已完成 session 判斷新鮮度；只落後一個 session 也嘗試備援。
    need_layer2 = (df is None or len(df) < MIN_REQUIRED_ROWS)
    source_last_valid_date = None
    if df is not None and len(df) > 0:
        source_ohlc = df[['Open', 'High', 'Low', 'Close']].apply(pd.to_numeric, errors='coerce').to_numpy(dtype=float)
        source_dates = pd.to_datetime(df.index).tz_localize(None).normalize()
        source_good = np.isfinite(source_ohlc).all(axis=1) & (source_ohlc > 0).all(axis=1)
        completed_dates = source_dates[source_good & (source_dates <= pd.Timestamp(expected_session))]
        if len(completed_dates) > 0:
            source_last_valid_date = completed_dates.max().date()
        need_layer2 = need_layer2 or source_last_valid_date is None or source_last_valid_date < expected_session

    if need_layer2:
        print(f"🔄 正在啟用第二層防禦 (Yahoo Direct API) 抓取 {ticker}...")
        direct_df = fetch_yahoo_direct(ticker)
        if direct_df is not None and len(direct_df) >= MIN_REQUIRED_ROWS and REQUIRED_COLS.issubset(set(direct_df.columns)):
            direct_ohlc = direct_df[['Open', 'High', 'Low', 'Close']].apply(pd.to_numeric, errors='coerce').to_numpy(dtype=float)
            direct_dates = pd.to_datetime(direct_df.index).tz_localize(None).normalize()
            direct_good = np.isfinite(direct_ohlc).all(axis=1) & (direct_ohlc > 0).all(axis=1)
            direct_completed = direct_dates[direct_good & (direct_dates <= pd.Timestamp(expected_session))]
            direct_last_valid_date = direct_completed.max().date() if len(direct_completed) > 0 else None
            if direct_last_valid_date is not None and (source_last_valid_date is None or direct_last_valid_date >= source_last_valid_date):
                df = direct_df
                source_layer = 'yahoo_direct'

    if df is None or len(df) < MIN_REQUIRED_ROWS:
        print(f"❌ {ticker} 資料不足或所有外部連線均告急 (rows={0 if df is None else len(df)} < {MIN_REQUIRED_ROWS})")
        return None

    # 清理欄位格式與時間戳標準化
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    if not REQUIRED_COLS.issubset(set(df.columns)):
        print(f"❌ {ticker} 資料表缺少必要 OHLC 欄位: {list(df.columns)}")
        return None

    df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
    df = df[~df.index.duplicated(keep='last')].sort_index()

    # 獨立美股來源：未授權或還原價驗證失敗時維持舊資料與 stale 警示。
    secondary_source = None
    if ticker == 'QQQ':
        from futu_source import repair_qqq_history
        df, secondary_source = repair_qqq_history(
            df, expected_session, lambda day: not _is_us_holiday(day), ssl_context=ssl_ctx)
        if secondary_source['status'] == 'repaired':
            source_layer += '+futu'
            print(f"✅ [獨立備援] 富途已驗證補齊 {ticker}：{','.join(secondary_source['patched_dates'])}")
        elif secondary_source['status'] != 'not_needed':
            print(f"⚠️ [獨立備援] {ticker} 未補價：{secondary_source['status']}")

    # 第 3 層：台股向 TWSE 自動對帳補齊與去假 K
    df = auto_patch_twse(ticker, df)

    # 執行已知手動補齊庫（雙重保險）
    df = apply_data_patches(ticker, df)

    df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
    df = df[~df.index.duplicated(keep='last')].sort_index()

    # F01: 針對台股交易日盤後，僅在「非休市日」且「fast_info 具備當日明確有效報價日期戳記」時才允許補今日 bar
    now = datetime.now(TZ_TAIPEI)
    today_str = now.strftime('%Y-%m-%d')
    today_ts = pd.Timestamp(today_str)
    if (is_tw_ticker and today_ts not in df.index and not _is_tw_holiday(now.date())
            and (now.hour > 13 or (now.hour == 13 and now.minute >= 35))):
        try:
            fi = yf.Ticker(ticker).fast_info
            obs_date = getattr(fi, 'observation_date', None) or getattr(fi, 'quote_date', None)
            stale_obs = getattr(fi, 'stale_observation_date', None)
            has_verified_today_quote = (obs_date == today_str) and (stale_obs is None or stale_obs == today_str)
            if has_verified_today_quote and fi.last_price is not None and not pd.isna(fi.last_price):
                c = float(fi.last_price)
                o = float(fi.open) if fi.open is not None and not pd.isna(fi.open) else c
                h = float(fi.day_high) if fi.day_high is not None and not pd.isna(fi.day_high) else c
                l = float(fi.day_low) if fi.day_low is not None and not pd.isna(fi.day_low) else c
                vol = float(fi.last_volume) if fi.last_volume is not None and not pd.isna(fi.last_volume) else 0.0
                bar_data = {'Open': o, 'High': h, 'Low': l, 'Close': c, 'Volume': vol}
                if 'Adj Close' in df.columns:
                    bar_data['Adj Close'] = c
                df = pd.concat([df, pd.DataFrame([bar_data], index=[today_ts])]).sort_index()
                print(f"⚡ [Layer 1.5] 已由經驗證之 fast_info 補上 {ticker} 今日 ({today_str}) 盤後收盤 K 棒！")
        except Exception as e:
            print(f"⚠️ fast_info 今日 K 棒補齊失敗 ({ticker}): {e}")

    # 針對最後一天即時報價 NaN 的容錯：若無法驗證為當日有效值則剔除該異常尾列
    return _finalize_market_df(
        df, ticker, expected_session, is_tw_ticker, source_layer,
        secondary_source=secondary_source, spot_ref=None, min_required_rows=MIN_REQUIRED_ROWS,
    )


def _finalize_market_df(df, ticker, expected_session, is_tw_ticker, source_layer, secondary_source=None, spot_ref=None, min_required_rows=225):
    def _is_tw_holiday(d):
        if d.weekday() >= 5:
            return True
        if (d.month, d.day) in {(1, 1), (2, 28), (4, 4), (4, 5), (5, 1), (10, 10), (12, 25)}:
            return True
        known_tw_closures = {
            '2025-01-23', '2025-01-24', '2025-01-27', '2025-01-28', '2025-01-29', '2025-01-30', '2025-01-31',
            '2025-04-03', '2025-05-30', '2025-09-29', '2025-10-06', '2025-10-24',
            '2026-02-12', '2026-02-13', '2026-02-16', '2026-02-17', '2026-02-18', '2026-02-19', '2026-02-20',
            '2026-02-27', '2026-04-03', '2026-04-06', '2026-06-19', '2026-09-25', '2026-09-28', '2026-10-09', '2026-10-26', '2026-12-25'
        }
        return d.strftime('%Y-%m-%d') in known_tw_closures

    def _is_us_holiday(d):
        if d.weekday() >= 5:
            return True
        d1 = date(d.year, 11, 1)
        if d == d1 + timedelta(days=(3 - d1.weekday()) % 7) + timedelta(weeks=3):
            return True
        if d.month == 1 and d.weekday() == 0 and 15 <= d.day <= 21:
            return True
        if d.month == 2 and d.weekday() == 0 and 15 <= d.day <= 21:
            return True
        if d.month == 5 and d.weekday() == 0 and d.day >= 25:
            return True
        if d.month == 9 and d.weekday() == 0 and d.day <= 7:
            return True
        y = d.year
        a, b, c = y % 19, y // 100, y % 100
        dd, e = b // 4, b % 4
        f = (b + 8) // 25
        g = (b - f + 1) // 3
        h = (19 * a + b - dd - g + 15) % 30
        i, k = c // 4, c % 4
        l = (32 + 2 * e + 2 * i - h - k) % 7
        m_e = (a + 11 * h + 22 * l) // 451
        easter_month = (h + l - 7 * m_e + 114) // 31
        easter_day = ((h + l - 7 * m_e + 114) % 31) + 1
        if d == date(y, easter_month, easter_day) - timedelta(days=2):
            return True
        for m_fixed, day_fixed in [(1, 1), (6, 19), (7, 4), (12, 25)]:
            hol = date(d.year, m_fixed, day_fixed)
            obs = hol - timedelta(days=1) if hol.weekday() == 5 else (hol + timedelta(days=1) if hol.weekday() == 6 else hol)
            if d == obs:
                return True
        return False

    def _get_us_close_hm(d):
        d1 = date(d.year, 11, 1)
        tg = d1 + timedelta(days=(3 - d1.weekday()) % 7) + timedelta(weeks=3)
        if d == tg + timedelta(days=1):
            return '13:05'
        if d.month == 12 and d.day == 24 and not _is_us_holiday(d):
            return '13:05'
        if d.month == 7 and d.day == 3 and not _is_us_holiday(d) and date(d.year, 7, 4).weekday() < 5:
            return '13:05'
        return '16:05'

    if len(df) > 0 and pd.isna(df['Close'].iloc[-1]):
        df = df.iloc[:-1]

    # 1. 根據各市場當地時區與半日市日曆 (F16/R08)，剔除「今日尚未收盤」、「休市日誤植」或「未來日期異常」的 K 棒
    if len(df) > 0:
        if is_tw_ticker:
            now_local = datetime.now(ZoneInfo('Asia/Taipei'))
            if df.index[-1].date() == now_local.date() and (_is_tw_holiday(now_local.date()) or now_local.strftime('%H:%M') < '13:35'):
                print(f"⏳ [EOD 防呆] 偵測到 {ticker} 尚未收盤或為休市日 ({now_local.strftime('%H:%M')})，剔除盤中/無效 K 棒: {df.index[-1].date()}")
                df = df.iloc[:-1]
        else:
            now_ny = datetime.now(ZoneInfo('America/New_York'))
            close_hm = _get_us_close_hm(now_ny.date())
            if df.index[-1].date() == now_ny.date() and (_is_us_holiday(now_ny.date()) or now_ny.strftime('%H:%M') < close_hm):
                print(f"⏳ [EOD 防呆] 偵測到 {ticker} 尚未收盤或為休市日 ({now_ny.strftime('%H:%M')} ET < {close_hm})，剔除盤中 K 棒: {df.index[-1].date()}")
                df = df.iloc[:-1]

        future_mask = np.array([d > expected_session for d in df.index.date], dtype=bool)
        if future_mask.any():
            print(f"🧹 [EOD 防呆] 剔除 {ticker} 超越最新有效交易日 ({expected_session}) 之未來/異常 K 棒共 {int(future_mask.sum())} 筆")
            df = df.loc[~future_mask]
            df.attrs['future_bars_dropped'] = True

    # F07: 不在指標與突破通道計算前將 Close 強制 round(2)，以保留真實還原價格突破並與 engine.py 100% 對齊；
    # 同時清理非有限值並附加上游新鮮度 metadata (F09/C8)
    df = df.replace([np.inf, -np.inf], np.nan).dropna(subset=['Open', 'High', 'Low', 'Close'])
    df = df[(df['Close'] > 0) & (df['Open'] > 0) & (df['High'] > 0) & (df['Low'] > 0)]
    if len(df) < min_required_rows:
        return None

    last_bar_date = df.index[-1].date()
    stale_days = max(0, (expected_session - last_bar_date).days)
    is_stale = stale_days > 0
    df.attrs['expected_session'] = expected_session.strftime('%Y-%m-%d')
    df.attrs['last_bar_date'] = last_bar_date.strftime('%Y-%m-%d')
    df.attrs['stale_days'] = int(stale_days)
    df.attrs['is_stale'] = bool(is_stale)
    df.attrs['data_status'] = 'stale' if is_stale else 'ok'
    df.attrs['source_layer'] = source_layer
    if secondary_source is not None:
        df.attrs['secondary_source'] = secondary_source
    if spot_ref is not None:
        df.attrs['spot_ref'] = spot_ref
    return df

def compute_signal(name, ticker, base_leverage, max_leverage, fast_ma, slow_ma, breakout_window, cooldown, allocs, grace_days=0, extension_guard=None, bull_acceleration=None, deep_bear_guard=None, add_above_bear=False, pre_bull_boost=None, breakout_up=None, breakout_dn=None, v_rebound_boost=None):
    """
    grace_days: 跌破年線容忍天數（美股 QQQ 與台股 IR0001 皆統一為 0，即當日收盤破線即確認退出）
    extension_guard: dict with {'threshold': 1.16, 'cap': 1.8} or None.
    bull_acceleration: dict with {'enable': True, 'accel_base': 1.2, 'accel_days': 252, 'min_bear_days': 40} or None.
    deep_bear_guard: dict with {'bear_ma': 60, 'ratio': 0.97, 'deep_base': 0.4, 'add_above_bear': True/False} or None.
    add_above_bear: 是否要求 FastMA >= 60MA 才允許向上突破升檔（美股 QQQ 啟用 D1-US 為 True，台股為 False）
    pre_bull_boost: E3b 季線右側總攻底倉（年線下若站穩 60MA 且突破 High_up，底倉升至美 1.0x / 台 1.2x）
    v_rebound_boost: dict with {'win': 20, 'thresh': 0.15, 'lev': 2.0} or None（V 轉先鋒無縫交棒）
    """
    df = fetch_robust_market_data(ticker)
    if df is None or len(df) == 0:
        return None

    df_attrs = dict(getattr(df, 'attrs', {}) or {})

    if isinstance(breakout_window, (tuple, list)):
        w_up, w_dn = breakout_window[0], breakout_window[1]
    else:
        w_up = breakout_up if breakout_up is not None else breakout_window
        w_dn = breakout_dn if breakout_dn is not None else breakout_window

    v_win = int(v_rebound_boost['win']) if v_rebound_boost else None
    v_thresh = float(v_rebound_boost['thresh']) if v_rebound_boost else None
    v_lev = float(v_rebound_boost['lev']) if v_rebound_boost else None

    min_len = max(slow_ma, w_up + 1, w_dn + 1, v_win or 0)
    if 'Close' not in df.columns or len(df) < min_len:
        return None

    max_idx = len(allocs) - 1
    in_trend = False
    step_idx = 0
    last_action_idx = -999
    target_history = []
    deep_bear_history = []
    pre_bull_history = []
    v_rebound_history = []

    sim_L = base_leverage
    last_action_event = None  # 記錄最近一次任何部位調整 (含加碼/減碼/+0.15x修剪)
    last_trim_event = None    # 專門記錄最近一次向下減碼或 +0.15x 超標修剪
    # 舊欄位保留相容；新欄位分列策略目標與 T+0 模擬自然漂移事件，均非實帳成交。
    last_signal_change_event = None
    last_excess_trim_event = None
    rf_ann = 0.045 if ticker == 'QQQ' else 0.013
    sp_ann = 0.003 if ticker == 'QQQ' else 0.005

    df = df.copy()
    df['SMA_fast'] = df['Close'].rolling(window=fast_ma).mean()
    df['SMA_slow'] = df['Close'].rolling(window=slow_ma).mean()
    # 與 engine.py 回測完全一致，以收盤價 Close 計算 N 日突破與跌破通道（支援不對稱通道 w_up / w_dn）
    df['High_bw'] = df['Close'].shift(1).rolling(window=w_up).max()
    df['Low_bw']  = df['Close'].shift(1).rolling(window=w_dn).min()
    
    subset_cols = ['Close', 'SMA_fast', 'SMA_slow', 'High_bw', 'Low_bw']
    if deep_bear_guard or add_above_bear or pre_bull_boost is not None:
        bear_w = deep_bear_guard.get('bear_ma', 60) if deep_bear_guard else 60
        df['SMA_bear'] = df['Close'].rolling(window=bear_w).mean()
        subset_cols.append('SMA_bear')
    if v_rebound_boost:
        df['Low_v'] = df['Close'].rolling(window=v_win).min()
        subset_cols.append('Low_v')

    df = df.replace([np.inf, -np.inf], np.nan).dropna(subset=subset_cols)
    if df.empty:
        return None

    ext_guard_active = False  # 追蹤最新一天是否觸發過熱冷卻
    bear_counter = 0
    accel_left = 0
    below_ma_counter = 0
    pre_bull_on = False
    v_rebound_on = False
    v_rebound_holding = False
    last_step_event = None  # 只觀測階梯升/降檔，超標模擬修剪不重設計時。
    bull_accel_on_data_bar = False

    for i in range(len(df)):
        step_before_bar = step_idx
        last_step_before_bar = last_action_idx
        bull_accel_on_data_bar = False
        was_v_rebound = v_rebound_history[-1] if v_rebound_history else False
        current_close = df['Close'].iloc[i]
        sma_fast = df['SMA_fast'].iloc[i]
        sma_slow = df['SMA_slow'].iloc[i]
        high_bw  = df['High_bw'].iloc[i]
        low_bw   = df['Low_bw'].iloc[i]
        sma_bear = df['SMA_bear'].iloc[i] if 'SMA_bear' in df.columns else np.nan
        low_v    = df['Low_v'].iloc[i] if 'Low_v' in df.columns else np.nan

        if current_close < sma_slow:
            below_ma_counter += 1
        else:
            below_ma_counter = 0

        # 1. 檢查是否觸發破線或死叉
        if sma_fast < sma_slow or below_ma_counter > grace_days:
            in_trend = False
            step_idx = 0
            accel_left = 0

        # 2. 檢查是否滿足多頭重啟條件 (雙條件同時滿足)
        elif sma_fast >= sma_slow and current_close >= sma_slow and not in_trend:
            in_trend = True
            pre_bull_on = False
            if bull_acceleration and bull_acceleration.get('enable', True) and bear_counter >= bull_acceleration.get('min_bear_days', 40):
                accel_left = bull_acceleration.get('accel_days', 252)
            bear_counter = 0

        # 3. 若處於防禦狀態 (not in_trend)，統一判定 C1 深熊減半、C1-A2 季線復原、E3b 季線右側總攻與 V 轉先鋒
        v_rebound_holding = False
        if not in_trend:
            bear_counter += 1
            ext_guard_active = False
            cur_b = base_leverage
            is_deep = False
            if deep_bear_guard and not pd.isna(sma_bear) and sma_bear < sma_slow * deep_bear_guard.get('ratio', 0.97) and sma_fast < sma_bear:
                cur_b = deep_bear_guard.get('deep_base', base_leverage)
                is_deep = True
                pre_bull_on = False
                v_rebound_on = False
            elif pre_bull_boost is not None and not pd.isna(sma_bear):
                if current_close >= sma_bear and sma_fast >= sma_bear:
                    if current_close > high_bw:
                        pre_bull_on = True
                else:
                    pre_bull_on = False
                if pre_bull_on:
                    cur_b = pre_bull_boost
            if v_rebound_boost and not is_deep and not pd.isna(low_v) and low_v > 0:
                if not v_rebound_on and (current_close / low_v - 1.0) >= v_thresh:
                    v_rebound_on = True
                elif v_rebound_on and current_close < low_bw:
                    v_rebound_on = False
            target = cur_b
            if v_rebound_on:
                if target < v_lev:
                    target = v_lev
                    v_rebound_holding = True
        else:
            # 4. 以下為 in_trend == True (多頭進攻狀態)，deep_bear 與 pre_bull 強制為 False
            is_deep = False
            pre_bull_on = False
            cur_base = base_leverage
            if bull_acceleration and in_trend and accel_left > 0:
                cur_base = bull_acceleration.get('accel_base', 1.2)
                bull_accel_on_data_bar = True
                accel_left -= 1

            req_bear = add_above_bear or (deep_bear_guard and deep_bear_guard.get('add_above_bear', False))
            if in_trend and (i - last_action_idx >= cooldown):
                if current_close > high_bw:
                    if step_idx < max_idx and (not req_bear or pd.isna(sma_bear) or sma_fast >= sma_bear):
                        step_idx += 1
                        last_action_idx = i
                elif current_close < low_bw:
                    if step_idx > 0:
                        step_idx -= 1
                        last_action_idx = i

            alloc_pct = allocs[step_idx]
            target = cur_base * (1 - alloc_pct) + max_leverage * alloc_pct

            # V 轉先鋒無縫交棒：若站上 220MA 但主階梯尚 < 2.0x，保底續抱至交棒或跌破 low_bw 止損
            if v_rebound_on:
                if current_close < low_bw:
                    v_rebound_on = False
                elif target >= v_lev:
                    v_rebound_on = False
                else:
                    target = v_lev
                    v_rebound_holding = True

            # === 乖離過熱冷卻器 (Extension Guard) ===
            ext_guard_active = False
            if extension_guard and sma_slow > 0:
                ext_ratio = current_close / sma_slow
                if ext_ratio > extension_guard['threshold']:
                    original_target = target
                    target = min(target, extension_guard['cap'])
                    if target < original_target:
                        ext_guard_active = True

        if last_action_idx != last_step_before_bar:
            last_step_event = {
                'date': df.index[i].strftime('%Y-%m-%d'),
                'kind': 'step_up' if step_idx > step_before_bar else 'step_down',
                'from_step': int(step_before_bar), 'to_step': int(step_idx),
            }

        # F06: 以真實日曆天數差 (gap_days / 365.0) 計算單市場模擬自然漂移，並遵守 no_buy_down 降檔不補買鐵律
        if i > 0:
            prev_close = df['Close'].iloc[i - 1]
            r_day = (current_close / prev_close) - 1.0 if prev_close > 0 else 0.0
            gap_days = max(int((df.index[i] - df.index[i - 1]).days), 1)
            net_day = (rf_ann * gap_days / 365.0) + sim_L * (r_day - (rf_ann + sp_ann) * gap_days / 365.0)
            sim_L = sim_L * (1.0 + r_day) / (1.0 + net_day) if (1.0 + net_day) > 0 else 0.0

        prev_t = target_history[-1] if len(target_history) > 0 else base_leverage
        bar_date_str = df.index[i].strftime('%Y-%m-%d')

        if i > 0 and round(target, 2) != round(prev_t, 2):
            # 發生系統目標槓桿改變 (換檔)
            if not in_trend:
                if is_deep and target < prev_t:
                    act_label = "C1深熊減半"
                elif v_rebound_holding and target > prev_t:
                    act_label = "V轉先鋒啟動"
                elif was_v_rebound and target < prev_t:
                    act_label = "V轉先鋒止損"
                elif pre_bull_on and target > prev_t:
                    act_label = "E3b季線總攻"
                elif target > prev_t:
                    act_label = "C1季線復原"
                else:
                    act_label = "破年線退底倉"
            else:
                if ext_guard_active and target < prev_t:
                    act_label = "過熱鎖利壓回"
                elif was_v_rebound and target < prev_t:
                    act_label = "V轉先鋒止損"
                elif target > prev_t:
                    act_label = "突破加碼" if not (prev_t <= 1.2 and step_idx == 0) else "站上年線重啟"
                elif ext_guard_active:
                    act_label = "過熱鎖利壓回"
                else:
                    act_label = "跌破通道減碼"

            is_step_down = round(target, 2) < round(prev_t, 2)
            no_buy_down_hold = bool(is_step_down and sim_L <= target)
            if no_buy_down_hold:
                act_label = f"{act_label}(實質已低免砍)"

            evt = {
                'date': bar_date_str,
                'idx': i,
                'from_lev': round(float(prev_t), 2),
                'to_lev': round(float(target), 2),
                'sim_pre_lev': round(float(sim_L), 2),
                'no_buy_down_hold': no_buy_down_hold,
                'type': act_label
            }
            last_action_event = evt
            last_signal_change_event = dict(
                evt,
                kind='signal_change',
                event_id=f"{ticker}|signal_change|{bar_date_str}|{evt['from_lev']:.2f}|{evt['to_lev']:.2f}"
            )
            if is_step_down:
                last_trim_event = evt
                if sim_L > target:
                    sim_L = target
            else:
                sim_L = target

        elif i > 0 and sim_L > target + 0.15:
            # 目標槓桿未變，但大跌導致自然槓桿突破 +0.15x 修剪線
            evt = {
                'date': bar_date_str,
                'idx': i,
                'from_lev': round(float(sim_L), 2),
                'to_lev': round(float(target), 2),
                'type': "+0.15x超標修剪"
            }
            last_action_event = evt
            last_trim_event = evt
            last_excess_trim_event = dict(
                evt,
                kind='excess_trim',
                event_id=f"{ticker}|excess_trim|{bar_date_str}|{evt['from_lev']:.2f}|{evt['to_lev']:.2f}"
            )
            sim_L = target
        elif i == 0:
            sim_L = target

        target_history.append(target)
        deep_bear_history.append(is_deep)
        pre_bull_history.append(pre_bull_on)
        v_rebound_history.append(v_rebound_holding)

    total_bars = len(df)
    if last_action_event:
        last_action_event['days_ago'] = (total_bars - 1) - last_action_event['idx']
    if last_trim_event:
        last_trim_event['days_ago'] = (total_bars - 1) - last_trim_event['idx']
    for event in (last_signal_change_event, last_excess_trim_event):
        if event is not None:
            event['days_ago'] = (total_bars - 1) - event['idx']

    # === 計算前一天的目標槓桿與顯示欄位 ===
    latest = df.iloc[-1]
    cur_p = round(float(latest['Close']), 2)
    f_ma = round(float(latest['SMA_fast']), 2)
    s_ma = round(float(latest['SMA_slow']), 2)
    h_bw = round(float(latest['High_bw']), 2)
    l_bw = round(float(latest['Low_bw']), 2)
    sma_bear_val = round(float(latest['SMA_bear']), 2) if 'SMA_bear' in latest and not pd.isna(latest['SMA_bear']) else None

    prev_target = round(target_history[-2], 2) if len(target_history) >= 2 else round(target_history[-1], 2)
    curr_target = round(target_history[-1], 2)
    trim_trigger = round(curr_target + 0.15, 2)
    lev_changed = curr_target != prev_target
    deep_bear_active = deep_bear_history[-1] if deep_bear_history else False
    pre_bull_active = pre_bull_history[-1] if pre_bull_history else False
    v_rebound_active = v_rebound_history[-1] if v_rebound_history else False

    # 狀態輸出只觀測既有決策；不改 target、last_action_idx、accel_left 或 sim_L。
    latest_date_str = latest.name.strftime('%Y-%m-%d')
    expected_sess = df_attrs.get('expected_session', latest_date_str)
    is_stale = bool(df_attrs.get('is_stale', False))
    stale_days = int(df_attrs.get('stale_days', 0))
    bear_w = deep_bear_guard.get('bear_ma', 60) if deep_bear_guard else 60
    ext_cap_val = extension_guard['cap'] if extension_guard else 1.8
    raw_close = float(latest['Close'])
    raw_fast = float(latest['SMA_fast'])
    raw_slow = float(latest['SMA_slow'])
    raw_bear = float(latest['SMA_bear']) if 'SMA_bear' in latest else None
    raw_low_v = float(latest['Low_v']) if 'Low_v' in latest and not pd.isna(latest['Low_v']) else None
    v_low_val = round(raw_low_v, 2) if (raw_low_v is not None and raw_low_v > 0) else None
    v_trigger_price = round(raw_low_v * (1.0 + v_thresh), 2) if (v_rebound_boost and raw_low_v is not None and raw_low_v > 0) else None
    v_rally_pct = round(((raw_close / raw_low_v) - 1.0) * 100.0, 1) if (v_rebound_boost and raw_low_v is not None and raw_low_v > 0) else None
    ext_ratio_raw = raw_close / raw_slow if raw_slow > 0 else 0.0
    ext_ratio_now = round(ext_ratio_raw, 4)
    ext_pct_now = round((ext_ratio_raw - 1) * 100, 1)
    breakout_up_now = bool(raw_close > float(latest['High_bw']))
    breakout_down_now = bool(raw_close < float(latest['Low_bw']))
    d1_enabled = bool(add_above_bear or (deep_bear_guard and deep_bear_guard.get('add_above_bear', False)))
    d1_blocked = bool(in_trend and d1_enabled and raw_bear is not None and raw_fast < raw_bear)
    extension_above = bool(in_trend and extension_guard and ext_ratio_raw > extension_guard['threshold'])
    grace_active = bool(in_trend and raw_close < raw_slow and below_ma_counter <= grace_days)
    recovered = bool(not in_trend and not deep_bear_active and not pre_bull_active and not v_rebound_active and raw_bear is not None
                     and (raw_fast >= raw_bear or (len(deep_bear_history) > 1 and deep_bear_history[-2])))

    elapsed = int((len(df) - 1) - last_action_idx) if last_step_event is not None else None
    remaining = max(0, int(cooldown) - elapsed) if elapsed is not None else 0
    timer_active = bool(last_step_event is not None and remaining > 0)
    cooldown_active = bool(in_trend and timer_active)
    step_event_on_bar = bool(last_step_event and last_action_idx == len(df) - 1)
    cooldown_blocked_on_bar = bool(in_trend and (len(df) - 1 - last_step_before_bar < cooldown))
    cooldown_state = {
        'active': cooldown_active, 'timer_active': timer_active,
        'applies_to_current_stage': bool(in_trend), 'total_days': int(cooldown),
        'elapsed_days': elapsed, 'remaining_days': int(remaining),
        'last_step_event_date': last_step_event['date'] if last_step_event else None,
        'last_step_event_kind': last_step_event['kind'] if last_step_event else None,
        'last_step_from': last_step_event['from_step'] if last_step_event else None,
        'last_step_to': last_step_event['to_step'] if last_step_event else None,
        'step_event_on_data_bar': step_event_on_bar, 'blocked_on_data_bar': cooldown_blocked_on_bar,
    }
    # active依本bar是否實際採加速底倉，含accel_left剛減到0的最後一天。
    bull_accel_active = bool(bull_accel_on_data_bar)
    bull_accel_days_left = int(accel_left) if bull_acceleration else 0
    acceleration_state = {
        'active': bull_accel_active,
        'days_remaining_after_data_bar': bull_accel_days_left,
        'days_including_data_bar': bull_accel_days_left + int(bull_accel_active),
    }
    exit_reasons = []
    if raw_fast < raw_slow:
        exit_reasons.append('fast_below_annual')
    if below_ma_counter > grace_days:
        exit_reasons.append('annual_grace_exhausted')
    if deep_bear_active:
        exit_reasons.append('deep_bear')
    blocked_actions = []
    for action, trigger in (('step_up', breakout_up_now), ('step_down', breakout_down_now)):
        reasons = []
        if not in_trend:
            reasons.append(('not_in_trend', '防禦狀態，階梯升降不啟用'))
        else:
            if cooldown_blocked_on_bar:
                reasons.append(('cooldown', '階梯冷卻同時限制升檔與降檔'))
            if action == 'step_up' and d1_blocked:
                reasons.append(('d1_filter', f'D1濾網：{fast_ma}MA仍低於{bear_w}MA，只限制階梯升檔'))
            if action == 'step_up' and step_before_bar >= max_idx:
                reasons.append(('max_step', '已在最高階梯'))
            if action == 'step_down' and step_before_bar <= 0:
                reasons.append(('base_step', '已在第0階梯'))
        blocked_actions.extend({'action': action, 'reason': reason, 'label': text,
                                'trigger_met': trigger, 'on_data_bar': True}
                               for reason, text in reasons)

    if deep_bear_active:
        stage, stage_label = 'defense_deep', 'C1深熊防禦'
    elif v_rebound_active and not in_trend:
        stage, stage_label = 'v_rebound', 'V轉先鋒(年線下)'
    elif v_rebound_active and in_trend and not ext_guard_active:
        stage, stage_label = 'v_rebound_handoff', 'V轉先鋒(待交棒)'
    elif pre_bull_active:
        stage, stage_label = 'e3b', 'E3b年線下季線總攻'
    elif recovered:
        stage, stage_label = 'defense_recovered', '常態防禦／季線復原'
    elif not in_trend:
        stage, stage_label = 'defense', '常態防禦底倉'
    elif ext_guard_active:
        stage, stage_label = 'extension', 'Extension Guard過熱封頂'
    elif bull_accel_active:
        stage, stage_label = 'bull_accel', '牛初加速'
    elif d1_blocked:
        stage, stage_label = 'd1_frozen', 'D1季線濾網限制升檔'
    elif step_idx == max_idx:
        stage, stage_label = 'full', '最高階梯'
    else:
        stage, stage_label = 'bull', '多頭階梯'
    flags = [flag for flag, active in (
        ('cooldown', cooldown_active), ('grace', grace_active), ('d1_filter', d1_blocked),
        ('extension', ext_guard_active), ('extension_threshold', extension_above),
        ('bull_accel', bull_accel_active), ('full', bool(in_trend and step_idx == max_idx)),
        ('c1_recovered', recovered), ('v_rebound', bool(v_rebound_active and not ext_guard_active))) if active]
    v_rebound_state = (
        {
            'enabled': True,
            'active': bool(v_rebound_active and not ext_guard_active),
            'win': v_win,
            'thresh_pct': round(v_thresh * 100.0, 1),
            'lev': v_lev,
            'low_val': v_low_val,
            'trigger_price': v_trigger_price,
            'rally_pct': v_rally_pct,
        }
        if v_rebound_boost else {'enabled': False, 'active': False}
    )
    state_label = stage_label
    if cooldown_active:
        direction = '減碼' if last_step_event['kind'] == 'step_down' else '加碼'
        state_label += f'｜{direction}後階梯冷卻'
    strategy_state = {
        'schema_version': 1, 'asof_date': latest_date_str,
        'asof_label': f'截至{latest_date_str}資料日狀態', 'stage': stage, 'label': state_label,
        'flags': flags, 'cooldown': cooldown_state,
        'grace': {'active': grace_active, 'days_elapsed': int(below_ma_counter),
                  'days_allowed': int(grace_days),
                  'days_remaining': max(0, int(grace_days) - int(below_ma_counter)),
                  'exit_after_consecutive_days': int(grace_days) + 1},
        'blocked_actions': blocked_actions,
        'priority_defense': {'active': bool(not in_trend), 'reasons': exit_reasons,
                             'bypasses_step_cooldown': True},
        'triggers': {'breakout_up': breakout_up_now, 'breakout_down': breakout_down_now},
        'bull_acceleration': acceleration_state,
        'extension': {'threshold_exceeded': extension_above, 'capping_active': bool(ext_guard_active),
                      'cap': float(ext_cap_val) if extension_guard else None},
        'd1': {'enabled': d1_enabled, 'blocked': d1_blocked},
        'v_rebound': v_rebound_state,
        'signal_change_on_data_bar': bool(lev_changed),
        'excess_trim_on_data_bar': bool(not lev_changed and last_excess_trim_event is not None
                                      and last_excess_trim_event['date'] == latest_date_str
                                      and last_excess_trim_event['days_ago'] == 0),
    }
    notes = [f'截至{latest_date_str}資料日狀態：{state_label}。',
             f'策略目標{curr_target:.2f}x，階梯{step_idx}/{max_idx}。']
    if step_event_on_bar:
        direction = '升檔' if last_step_event['kind'] == 'step_up' else '降檔'
        notes.append(f'該資料日階梯{direction}已形成，階梯冷卻從此日重新計時。')
    if cooldown_active:
        notes.append(f'最後階梯動作{last_step_event["date"]}，已過{elapsed}/{int(cooldown)}個市場交易日，'
                     f'尚餘{remaining}日；冷卻期間階梯升、降檔皆受限制。')
    if grace_active:
        notes.append(f'收盤低於年線第{below_ma_counter}/{grace_days}個容忍交易日；'
                     f'連續{grace_days + 1}日低於年線或快線低於年線，則優先轉防禦。')
    if not in_trend:
        if deep_bear_active:
            notes.append(f'季線低於年線{deep_bear_guard.get("ratio", .97):.2f}倍且快線低於季線，採深熊底倉。')
        elif v_rebound_active:
            notes.append(f'V轉先鋒啟動（近{v_win}日低點反彈達+{v_thresh*100:.0f}%，保底{v_lev:.1f}x；'
                         f'跌破{w_dn}日低點{l_bw:.2f}或落入C1深熊即退回底倉）。')
        elif pre_bull_active:
            notes.append(f'年線下季線總攻已啟動；維持須收盤與快線守住{bear_w}MA且未觸發深熊。')
        else:
            notes.append('依已驗收防禦條件採常態底倉，未符合季線總攻啟動條件。')
        if not deep_bear_active and not v_rebound_active and v_trigger_price is not None:
            notes.append(f'V轉先鋒待命門檻：收盤 ≥ {v_trigger_price:.2f}（{v_win}日低 {v_low_val:.2f} +{v_thresh*100:.0f}%，現 {v_rally_pct:+.1f}%）。')
    elif v_rebound_active and not ext_guard_active:
        notes.append(f'V轉先鋒待交棒（收復年線後保底{v_lev:.1f}x續抱，跌破{w_dn}日低點{l_bw:.2f}止損；主階梯升達≥{v_lev:.1f}x即無縫交棒）。')
    if d1_blocked:
        notes.append(f'D1：{fast_ma}MA低於{bear_w}MA，階梯升檔另被濾網阻擋；階梯降檔仍須通道與冷卻條件。')
    if extension_above:
        notes.append(f'年線乖離超過{extension_guard["threshold"]:.2f}倍，適用{ext_cap_val:.2f}x目標上限；'
                     '此上限不重設階梯冷卻，也不阻止底層階梯狀態推進。')
    if bull_accel_active:
        notes.append(f'本資料日使用牛初加速底倉{bull_acceleration.get("accel_base", 1.2):.1f}x，'
                     f'含本日尚{acceleration_state["days_including_data_bar"]}日，本日後尚{bull_accel_days_left}日。')
    if in_trend and step_idx == max_idx:
        notes.append('已在最高階梯；階梯減碼仍須跌破通道且冷卻完成。')
    notes.append('年線破線／快線低於年線的防禦及深熊底倉優先，均不受階梯冷卻限制；'
                 '模擬自然槓桿超標修剪不重設階梯計時。')
    if is_stale:
        notes.append(f'行情尚未更新至預期交易日{expected_sess}，上述僅為舊資料狀態。')
    notes.append('實帳是否買賣及淨額須依最新淨值、部位與入金試算確認。')
    explanation = ' '.join(notes)

    # === 組合回傳資料 ===
    return {
        'id': ticker.replace('.', '_').lower(),
        'name': name,
        'ticker': ticker,
        'date': latest_date_str,
        'signal_asof': latest_date_str,
        'expected_session': expected_sess,
        'is_stale': is_stale,
        'stale_days': stale_days,
        'data_status': 'stale' if is_stale else 'ok',
        'source_layer': df_attrs.get('source_layer', 'yfinance'),
        'secondary_source': df_attrs.get('secondary_source'),
        'spot_ref': df_attrs.get('spot_ref'),
        'close': cur_p,
        'in_trend': in_trend,
        'step_idx': step_idx,
        'max_steps': max_idx,
        'target_today': curr_target,
        'target_yesterday': prev_target,
        'trim_trigger_lev': trim_trigger,
        'sma_fast_val': f_ma,
        'sma_slow_val': s_ma,
        'fast_ma_len': fast_ma,
        'slow_ma_len': slow_ma,
        'bo_up_len': w_up,
        'bo_dn_len': w_dn,
        'high_bw': h_bw,
        'low_bw': l_bw,
        'base_leverage': base_leverage,
        'max_leverage': max_leverage,
        'strategy_state': strategy_state,
        'cooldown_active': cooldown_active,
        'cooldown_days_elapsed': elapsed,
        'cooldown_days_remaining': int(remaining),
        'cooldown_last_step_event_date': cooldown_state['last_step_event_date'],
        'explanation': explanation,
        'ext_guard_active': ext_guard_active,
        'ext_cap': ext_cap_val if extension_guard else None,
        'ext_ratio': round(ext_ratio_now, 4),
        'bull_accel_active': bull_accel_active,
        'bull_accel_days_left': bull_accel_days_left,
        'deep_bear_active': deep_bear_active,
        'pre_bull_active': pre_bull_active,
        'v_rebound_active': bool(v_rebound_active and not ext_guard_active),
        'v_rebound_lev': float(v_lev) if v_rebound_boost else None,
        'v_rebound_trigger_price': v_trigger_price,
        'v_rebound_low_val': v_low_val,
        'v_rebound_rally_pct': v_rally_pct,
        'sma_bear_val': sma_bear_val,
        'deep_bear_ratio': deep_bear_guard.get('ratio', 0.97) if deep_bear_guard else None,
        'last_action': last_action_event,
        'last_trim': last_trim_event,
        'last_signal_change': last_signal_change_event,
        'last_excess_trim': last_excess_trim_event,
        'signal_changed_today': bool(lev_changed),
        'excess_trim_today': bool(
            not lev_changed and last_excess_trim_event is not None
            and last_excess_trim_event['date'] == latest_date_str
            and last_excess_trim_event['days_ago'] == 0
        ),
        'sim_natural_lev': round(float(sim_L), 2),
        'sim_note': '模擬參考路徑（T+0簡化估算，非實帳）'
    }

def refresh_cache():
    """在背景 Thread 更新快取，不阻塞 web 請求 (F03: 嚴格區分新抓取成功與離線保底，且警告前綴冪等)"""
    lock = globals().get('_refresh_lock')
    if lock is not None:
        if not lock.acquire(blocking=False):
            return
    else:
        if _cache.get('is_updating'):
            return
    _cache['is_updating'] = True
    _cache['last_attempt_at'] = datetime.now()
    print("🔄 正在更新市場資料快取...")

    FALLBACK_PREFIX = "⚠️【連線維護中 · 沿用前次訊號】"

    try:
        old_data_map = {}
        if _cache.get('data'):
            for item in _cache['data']:
                old_data_map[item['ticker']] = item

        fresh_count = 0

        try:
            qqq = compute_signal(
                name="美股 QQQ", ticker="QQQ",
                base_leverage=0.8, max_leverage=3.0,
                fast_ma=5, slow_ma=220, breakout_window=8, breakout_up=8, breakout_dn=8, cooldown=8,
                allocs=[0.0, 0.65, 0.85, 1.0],
                grace_days=0,
                extension_guard={'threshold': 1.16, 'cap': 1.8},
                deep_bear_guard={'bear_ma': 60, 'ratio': 0.97, 'deep_base': 0.4, 'add_above_bear': True},
                add_above_bear=True,
                pre_bull_boost=1.0,
                v_rebound_boost={'win': 20, 'thresh': 0.15, 'lev': 2.0}
            )
        except Exception as e:
            print(f"⚠️ QQQ 訊號計算異常: {e}")
            qqq = None

        if qqq is not None:
            qqq['fallback_used'] = False
            if not qqq.get('is_stale', False) and qqq.get('data_status', 'ok') == 'ok':
                fresh_count += 1
        elif 'QQQ' in old_data_map:
            print("🛡️ [Layer 4] QQQ 啟動離線快取保底，沿用前次有效訊號")
            qqq = old_data_map['QQQ'].copy()
            qqq['fallback_used'] = True
            qqq['data_status'] = 'fallback_stale'
            if not qqq['explanation'].startswith(FALLBACK_PREFIX):
                qqq['explanation'] = FALLBACK_PREFIX + qqq['explanation']

        try:
            tw = compute_signal(
                name="台股 IR0001", ticker="IR0001",
                base_leverage=1.0, max_leverage=3.0,
                fast_ma=8, slow_ma=220, breakout_window=15, breakout_up=15, breakout_dn=25, cooldown=10,
                allocs=[0.0, 0.50, 0.75, 0.90, 1.0],
                grace_days=0,
                bull_acceleration={'enable': True, 'accel_base': 1.2, 'accel_days': 252, 'min_bear_days': 40},
                deep_bear_guard={'bear_ma': 60, 'ratio': 0.97, 'deep_base': 0.5},
                add_above_bear=False,
                pre_bull_boost=1.2,
                v_rebound_boost={'win': 20, 'thresh': 0.15, 'lev': 2.0}
            )
        except Exception as e:
            print(f"⚠️ IR0001 訊號計算異常: {e}")
            tw = None

        if tw is not None:
            tw['fallback_used'] = False
            if not tw.get('is_stale', False) and tw.get('data_status', 'ok') == 'ok':
                fresh_count += 1
        elif 'IR0001' in old_data_map:
            print("🛡️ [Layer 4] IR0001 啟動離線快取保底，沿用前次有效訊號")
            tw = old_data_map['IR0001'].copy()
            tw['fallback_used'] = True
            tw['data_status'] = 'fallback_stale'
            if not tw['explanation'].startswith(FALLBACK_PREFIX):
                tw['explanation'] = FALLBACK_PREFIX + tw['explanation']

        results = [x for x in [qqq, tw] if x is not None]
        if results:
            _cache['data'] = results
            if fresh_count == 2:
                _cache['last_updated'] = datetime.now()
                _cache['last_success_at'] = _cache['last_updated']
                _cache['degraded'] = False
                print(f"✅ 快取完整更新完成：{_cache['last_updated'].strftime('%Y-%m-%d %H:%M:%S')}")
            elif fresh_count == 1:
                _cache['degraded'] = True
                print("⚠️ 快取部分更新完成（單一市場降級或過期，標記 degraded）")
            else:
                _cache['degraded'] = True
                print("⚠️ 快取更新失敗或雙市場皆過期：不重設 last_updated 時間戳，標記 degraded")
        else:
            _cache['degraded'] = True
            print("❌ 快取更新失敗：所有資料均無法取得")
    except Exception as e:
        _cache['degraded'] = True
        print(f"❌ 快取更新例外：{e}")
    finally:
        _cache['is_updating'] = False
        if lock is not None:
            try:
                lock.release()
            except Exception:
                pass

def background_refresh():
    """每 30 分鐘自動重新整理一次"""
    while True:
        time.sleep(CACHE_TTL_MINUTES * 60)
        refresh_cache()

# ========================================================
# Flask Routes
# ========================================================
@app.route('/')
def index():
    return render_template('index.html')

_bg_thread_started = False

@app.route('/api/data')
def get_data():
    global _bg_thread_started
    
    if _cache['data'] is None:
        if not _cache['is_updating']:
            thread = threading.Thread(target=refresh_cache)
            thread.daemon = True
            thread.start()
            
            if not _bg_thread_started:
                bg_thread = threading.Thread(target=background_refresh)
                bg_thread.daemon = True
                bg_thread.start()
                _bg_thread_started = True
                
        return jsonify({'status': 'loading', 'message': '資料正在載入中，請稍候 30 秒後重新整理...'}), 202

    return jsonify(_cache['data'])

@app.route('/api/refresh', methods=['GET', 'POST'])
def force_refresh():
    """手動強制更新按鈕用 (F19: 加入權杖檢查與頻率節流保護)"""
    admin_token = os.environ.get('DASHBOARD_ADMIN_TOKEN', '').strip()
    if admin_token:
        req_token = request.headers.get('X-Admin-Token', '') or request.args.get('token', '')
        if req_token != admin_token:
            return jsonify({'status': 'forbidden', 'message': '未授權的強制更新請求'}), 403

    now_ts = time.time()
    last_trig = float(_cache.get('last_refresh_trigger', 0.0) or 0.0)
    if _cache.get('is_updating') or (now_ts - last_trig < MIN_REFRESH_COOLDOWN_SECONDS):
        return jsonify({'status': 'throttled', 'message': '更新已在進行中或冷卻時間內，請稍候'}), 429

    _cache['last_refresh_trigger'] = now_ts
    thread = threading.Thread(target=refresh_cache)
    thread.daemon = True
    thread.start()
    return jsonify({'status': 'ok', 'message': '正在背景更新，約 30 秒後重新整理頁面即可'})

@app.route('/health')
def health():
    """F03/R09/R10: 誠實反映雙市場完整性、快取真實年齡與呼叫當下是否已過期/降級"""
    def _is_tw_hol_live(d):
        if d.weekday() >= 5 or (d.month, d.day) in {(1, 1), (2, 28), (4, 4), (4, 5), (5, 1), (10, 10), (12, 25)}:
            return True
        return d.strftime('%Y-%m-%d') in {
            '2025-01-23', '2025-01-24', '2025-01-27', '2025-01-28', '2025-01-29', '2025-01-30', '2025-01-31',
            '2025-04-03', '2025-05-30', '2025-09-29', '2025-10-06', '2025-10-24',
            '2026-02-12', '2026-02-13', '2026-02-16', '2026-02-17', '2026-02-18', '2026-02-19', '2026-02-20',
            '2026-02-27', '2026-04-03', '2026-04-06', '2026-06-19', '2026-09-25', '2026-09-28', '2026-10-09', '2026-10-26', '2026-12-25'
        }

    def _is_us_hol_live(d):
        if d.weekday() >= 5:
            return True
        d1 = date(d.year, 11, 1)
        tg = d1 + timedelta(days=(3 - d1.weekday()) % 7) + timedelta(weeks=3)
        if d == tg:
            return True
        if (d.month == 1 and d.weekday() == 0 and 15 <= d.day <= 21) or (d.month == 2 and d.weekday() == 0 and 15 <= d.day <= 21):
            return True
        if (d.month == 5 and d.weekday() == 0 and d.day >= 25) or (d.month == 9 and d.weekday() == 0 and d.day <= 7):
            return True
        y = d.year
        a, b, c = y % 19, y // 100, y % 100
        dd, e = b // 4, b % 4
        f = (b + 8) // 25
        g = (b - f + 1) // 3
        h = (19 * a + b - dd - g + 15) % 30
        i, k = c // 4, c % 4
        l = (32 + 2 * e + 2 * i - h - k) % 7
        m_e = (a + 11 * h + 22 * l) // 451
        em, ed = (h + l - 7 * m_e + 114) // 31, ((h + l - 7 * m_e + 114) % 31) + 1
        if d == date(y, em, ed) - timedelta(days=2):
            return True
        for mf, dfix in [(1, 1), (6, 19), (7, 4), (12, 25)]:
            hol = date(d.year, mf, dfix)
            obs = hol - timedelta(days=1) if hol.weekday() == 5 else (hol + timedelta(days=1) if hol.weekday() == 6 else hol)
            if d == obs:
                return True
        return False

    def _live_expected_session(is_tw):
        if is_tw:
            now_loc = datetime.now(ZoneInfo('Asia/Taipei'))
            cur_d = now_loc.date()
            if not _is_tw_hol_live(cur_d) and now_loc.strftime('%H:%M') >= '13:35':
                return cur_d
            cur_d -= timedelta(days=1)
            while _is_tw_hol_live(cur_d):
                cur_d -= timedelta(days=1)
            return cur_d
        else:
            now_loc = datetime.now(ZoneInfo('America/New_York'))
            cur_d = now_loc.date()
            d1 = date(cur_d.year, 11, 1)
            tg = d1 + timedelta(days=(3 - d1.weekday()) % 7) + timedelta(weeks=3)
            close_hm = '13:05' if (cur_d == tg + timedelta(days=1) or (cur_d.month == 12 and cur_d.day == 24 and not _is_us_hol_live(cur_d)) or (cur_d.month == 7 and cur_d.day == 3 and not _is_us_hol_live(cur_d) and date(cur_d.year, 7, 4).weekday() < 5)) else '16:05'
            if not _is_us_hol_live(cur_d) and now_loc.strftime('%H:%M') >= close_hm:
                return cur_d
            cur_d -= timedelta(days=1)
            while _is_us_hol_live(cur_d):
                cur_d -= timedelta(days=1)
            return cur_d

    data = _cache.get('data') or []
    tickers = {item.get('ticker') for item in data if isinstance(item, dict)}
    has_both = ('QQQ' in tickers) and (TW_TICKER in tickers or '006208.TW' in tickers)
    any_fallback = any(item.get('fallback_used', False) for item in data if isinstance(item, dict))
    any_stale = any(item.get('is_stale', False) or item.get('data_status') in ('stale', 'fallback_stale') for item in data if isinstance(item, dict))

    for item in data:
        if not isinstance(item, dict):
            continue
        tkr = str(item.get('ticker', ''))
        d_str = item.get('date')
        try:
            bar_d = datetime.strptime(str(d_str), '%Y-%m-%d').date()
            exp_d = _live_expected_session(is_tw_market_ticker(tkr))
            if bar_d < exp_d:
                any_stale = True
        except Exception:
            any_stale = True

    is_degraded = bool(_cache.get('degraded', False)) or (not has_both) or any_fallback or any_stale

    if not data:
        status = 'error'
    elif is_degraded:
        status = 'degraded'
    else:
        status = 'ok'

    response = jsonify({
        'status': status,
        'market_count': len(data),
        'markets_complete': has_both,
        'degraded': is_degraded,
        'is_stale': any_stale,
        'cache_age': str(datetime.now() - _cache['last_updated']) if _cache.get('last_updated') else 'no cache yet',
        'last_updated': _cache['last_updated'].strftime('%Y-%m-%d %H:%M:%S') if _cache.get('last_updated') else None,
        'last_attempt_at': _cache['last_attempt_at'].strftime('%Y-%m-%d %H:%M:%S') if _cache.get('last_attempt_at') else None,
        'market_dates': {item.get('ticker'): item.get('date') for item in data if isinstance(item, dict)},
        'is_updating': _cache['is_updating']
    })
    response.status_code = 200 if status == 'ok' else 503
    return response

# ========================================================
# 🎯 期貨轉倉智能雷達 (Rollover Radar - F13/R11 時區/完整休市表/結算時刻修正)
# ========================================================
def compute_rollover_radar():
    now_tw = datetime.now(ZoneInfo('Asia/Taipei'))
    now_us = datetime.now(ZoneInfo('America/New_York'))
    today_tw = now_tw.date()
    today_us = now_us.date()
    
    known_tw_closures = {
        '2025-01-23', '2025-01-24', '2025-01-27', '2025-01-28', '2025-01-29', '2025-01-30', '2025-01-31',
        '2025-04-03', '2025-05-30', '2025-09-29', '2025-10-06', '2025-10-24',
        '2026-02-12', '2026-02-13', '2026-02-16', '2026-02-17', '2026-02-18', '2026-02-19', '2026-02-20',
        '2026-02-27', '2026-04-03', '2026-04-06', '2026-06-19', '2026-09-25', '2026-09-28', '2026-10-09', '2026-10-26', '2026-12-25'
    }

    # 1. 台指期結算計算 (每月第 3 個週三；遇休市順延至下一交易日；結算日 13:30 後切換下月；含農曆春節等完整期交所休市表 R11)
    def third_wed(year, month):
        d1 = date(year, month, 1)
        w1 = d1 + timedelta(days=(2 - d1.weekday()) % 7)
        d_settle = w1 + timedelta(weeks=2)
        while (d_settle.weekday() >= 5
               or (d_settle.month, d_settle.day) in {(1, 1), (2, 28), (4, 4), (4, 5), (5, 1), (10, 10), (12, 25)}
               or d_settle.strftime('%Y-%m-%d') in known_tw_closures):
            d_settle += timedelta(days=1)
        return d_settle
        
    y, m = today_tw.year, today_tw.month
    tw_settlement = third_wed(y, m)
    current_m = m
    next_m = m + 1 if m < 12 else 1
    if today_tw > tw_settlement or (today_tw == tw_settlement and now_tw.strftime('%H:%M') >= '13:30'):
        y, m = (y, m + 1) if m < 12 else (y + 1, 1)
        tw_settlement = third_wed(y, m)
        current_m = m
        next_m = m + 1 if m < 12 else 1
        
    tw_days_left = (tw_settlement - today_tw).days
    tw_cur_code = f"{current_m:02d}月"
    tw_next_code = f"{next_m:02d}月"
    
    if tw_days_left > 5:
        tw_badge = "⚪ 常規持有"
        tw_class = "neutral"
        tw_phase = "hold"
        tw_action = f"距結算還有 {tw_days_left} 個日曆天，安心持倉無需理會價差。"
    elif tw_days_left >= 3:
        tw_badge = "📋 開始觀察"
        tw_class = "warning"
        tw_phase = "watch"
        tw_action = f"結算倒數 {tw_days_left} 天，次月合約流動性逐步升溫，可每日觀察跨月價差。"
    elif tw_days_left in [1, 2]:
        tw_badge = "🎯 黃金轉倉窗"
        tw_class = "bull"
        tw_phase = "go"
        tw_action = "進入結算前 1~2 日慣例轉倉窗，請確認期貨商次月成交量與跨月價差後掛限價單換約！"
    else:
        tw_badge = "🚨 今日結算"
        tw_class = "bear"
        tw_phase = "deadline"
        tw_action = "今日 13:30 台北時間結算！請務必於結算前以跨月價差單完成換約避免部位中斷！"

    # 2. 美股那指期 (NQ/MNQ) 結算計算 (3/6/9/12月 第 3 個週五 09:30 ET；遇休市提前至前一營業日)
    def third_fri(year, month):
        d1 = date(year, month, 1)
        f1 = d1 + timedelta(days=(4 - d1.weekday()) % 7)
        d_settle = f1 + timedelta(weeks=2)
        y_e = d_settle.year
        a, b, c = y_e % 19, y_e // 100, y_e % 100
        dd, e = b // 4, b % 4
        f = (b + 8) // 25
        g = (b - f + 1) // 3
        h = (19 * a + b - dd - g + 15) % 30
        i_e, k = c // 4, c % 4
        l = (32 + 2 * e + 2 * i_e - h - k) % 7
        m_e = (a + 11 * h + 22 * l) // 451
        em, ed = (h + l - 7 * m_e + 114) // 31, ((h + l - 7 * m_e + 114) % 31) + 1
        good_friday = date(y_e, em, ed) - timedelta(days=2)
        while d_settle.weekday() >= 5 or (d_settle.month == 6 and d_settle.day == 19) or d_settle == good_friday:
            d_settle -= timedelta(days=1)
        return d_settle
        
    q_months = [3, 6, 9, 12]
    q_codes = {3: 'H', 6: 'M', 9: 'U', 12: 'Z'}
    us_y, us_m = today_us.year, today_us.month
    us_settlement = None
    us_cur_q = None
    us_next_q = None
    
    for i, qm in enumerate(q_months):
        if qm >= us_m:
            tf = third_fri(us_y, qm)
            if today_us < tf or (today_us == tf and now_us.strftime('%H:%M') < '09:30'):
                us_settlement = tf
                us_cur_q = qm
                us_next_q = q_months[(i + 1) % 4]
                break
    if us_settlement is None:
        us_settlement = third_fri(us_y + 1, 3)
        us_cur_q = 3
        us_next_q = 6
        
    us_days_left = (us_settlement - today_us).days
    roll_week_start = us_settlement - timedelta(days=8)
    watch_start = us_settlement - timedelta(days=14)
    cur_code_str = f"NQ{q_codes[us_cur_q]}{str(us_settlement.year)[-1]}"
    next_code_str = f"NQ{q_codes[us_next_q]}{str(us_settlement.year + (1 if us_next_q==3 else 0))[-1]}"
    
    weekday_names = ['週一', '週二', '週三', '週四', '週五', '週六', '週日']
    settle_wd_str = weekday_names[us_settlement.weekday()]
    prev_trade_day = us_settlement - timedelta(days=1)
    while prev_trade_day.weekday() >= 5:
        prev_trade_day -= timedelta(days=1)
    prev_wd_str = weekday_names[prev_trade_day.weekday()]

    if today_us < watch_start:
        us_badge = "⚪ 常規持有"
        us_class = "neutral"
        us_phase = "hold"
        days_to_watch = (watch_start - today_us).days
        us_action = f"距觀察期還有 {days_to_watch} 天，近月合約深度最佳，安心持有。"
    elif today_us < roll_week_start:
        us_badge = "📋 開始觀察"
        us_class = "warning"
        us_phase = "watch"
        days_to_roll = (roll_week_start - today_us).days
        us_action = f"距自訂轉倉觀察窗 (結算前 8 日曆天起) 還有 {days_to_roll} 天，可開始留意跨季價差。"
    elif us_days_left <= 1:
        us_badge = f"🚨 {settle_wd_str}開盤結算 · {prev_wd_str}必轉"
        us_class = "bear"
        us_phase = "deadline"
        us_action = f"⚠️ 警告：NQ/MNQ 於結算日 ({us_settlement.strftime('%Y-%m-%d')} {settle_wd_str}) 09:30 ET 美股開盤即停止交易結算！請務必於前一交易日 ({prev_wd_str}) 收盤前完成價差單轉倉！"
    else:
        us_badge = "🎯 轉倉觀察窗 (結算前8日曆天)"
        us_class = "bull"
        us_phase = "go"
        us_action = "已進入自訂轉倉觀察窗 (結算前 8 日曆天起，非 CME 官方固定日)，請核對近遠月實際成交量並以【Calendar Spread】掛 Mid-Price 換約！"

    return {
        'tw': {
            'market': '台指期 (TX / MTX / TMF)',
            'timezone': 'Asia/Taipei',
            'asof_date': today_tw.strftime('%Y-%m-%d'),
            'contract_info': f'當月 {tw_cur_code} ➔ 次月 {tw_next_code}',
            'settlement_date': tw_settlement.strftime('%Y-%m-%d'),
            'days_left': tw_days_left,
            'badge': tw_badge,
            'status_class': tw_class,
            'phase': tw_phase,
            'action': tw_action,
            'rule_tip': '💡 判定準則（日曆提醒，非即時期貨報價）：若遠月價格 < 近月/現貨（逆價差），對多頭轉倉有利。'
        },
        'us': {
            'market': '那指期 (NQ / MNQ)',
            'timezone': 'America/New_York',
            'asof_date': today_us.strftime('%Y-%m-%d'),
            'contract_info': f'當季 {cur_code_str} ➔ 次季 {next_code_str}',
            'settlement_date': us_settlement.strftime('%Y-%m-%d'),
            'roll_start': roll_week_start.strftime('%Y-%m-%d'),
            'watch_start': watch_start.strftime('%Y-%m-%d'),
            'days_left': us_days_left,
            'badge': us_badge,
            'status_class': us_class,
            'phase': us_phase,
            'action': us_action,
            'rule_tip': '💡 判定準則（日曆提醒，非即時 CME 量能）：以 Spread 限價單掛在買賣中間價（Mid-Price），核對年化隱含融資成本。'
        }
    }

@app.route('/api/rollover')
def get_rollover():
    return jsonify(compute_rollover_radar())

# ========================================================
# 啟動
# ========================================================
import socket

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

import sys
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    local_ip = get_local_ip()
    
    print("🚀 伺服器啟動，開始背景預熱資料...")
    warmup_thread = threading.Thread(target=refresh_cache)
    warmup_thread.daemon = True
    warmup_thread.start()
    
    bg_thread = threading.Thread(target=background_refresh)
    bg_thread.daemon = True
    bg_thread.start()
    _bg_thread_started = True

    print("\n" + "="*55)
    print(" 🚀 護城河 Web 伺服器啟動成功！ 🚀")
    print("="*55)
    print(f" 💻 電腦本機請用此網址: http://127.0.0.1:{port}")
    print(f" 📱 手機連線請用此網址: http://{local_ip}:{port}")
    print(" (確保手機與電腦連線至同一個 Wi-Fi)")
    print("="*55 + "\n")
    app.run(host='0.0.0.0', port=port, debug=False)
