"""Multi-Engine Automated Periodic Sentinel & Health Check.

Reuses `web_dashboard/regime_health_check.py` via isolated importlib load for
SC Regime Alarms (② Whipsaw, ③ US ^IRX Rates, ④ Volatility), Layer 4 Redlines,
and TSMC weight, and adds:
1. US High-Yield Credit Spread (FRED `BAMLH0A0HYM2` HY OAS) gray-rhino monitor
2. Weekly Friday (CTA + SV25_db15), Month-End (US Screener + monthly futures),
   Quarter-End (TW Screener + MNQ rollover + 4-pool + T-Bills),
   Semi-Annual (1/7月 60/40 ±10% + Profit Ratchet check), and
   Annual (1月 Direct T-Bills Haircut + TW Overseas Tax + 2029-2030 Re-Audit) reminders
3. Silent-sentinel notification gate with SHA256 dedup & Telegram HTML/text push.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import importlib.util
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import date as date_cls, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd
import requests

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

DASHBOARD_DIR = Path(__file__).resolve().parent
STOCK_ROOT = DASHBOARD_DIR.parent.parent


def _resolve_web_dashboard_dir() -> Path:
    parent = DASHBOARD_DIR.parent
    if ((parent / "sc_legacy_app.py").exists() or (parent / "app.py").exists()) and (parent / "regime_health_check.py").exists():
        return parent
    return STOCK_ROOT / "web_dashboard"


WEB_DASHBOARD_DIR = _resolve_web_dashboard_dir()
CACHE_DIR = DASHBOARD_DIR / "cache"
DIST_DIR = DASHBOARD_DIR / "dist"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
DIST_DIR.mkdir(parents=True, exist_ok=True)

LAST_HEALTH_CACHE = CACHE_DIR / "last_health_report.json"
DIST_HEALTH_JSON = DIST_DIR / "health_report.json"
HY_OAS_CACHE = CACHE_DIR / "hy_oas.csv"
NOTIFY_STATE_PATH = DIST_DIR / "health_notify_state.json"

TZ_TAIPEI = timezone(timedelta(hours=8))
FRED_HY_OAS_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLH0A0HYM2&cosd=2025-01-01"


def _is_placeholder_secret(val: str) -> bool:
    """Return True if secret value is empty, non-ASCII, or still template placeholder text."""
    v = (val or "").strip()
    if not v or not v.isascii():
        return True
    low = v.lower()
    return any(tok in low for tok in ("placeholder", "your_", "example", "你的_"))


def load_local_env(env_path: Optional[Path] = None) -> int:
    """Zero-dependency .env loader (never overwrites already-set OS/CI env vars)."""
    if env_path is not None:
        p = env_path
    else:
        p = DASHBOARD_DIR / ".env"
        if not p.exists():
            fallback = DASHBOARD_DIR / ".env.txt"
            if fallback.exists():
                p = fallback
                print(f"ℹ️ 偵測到 {fallback.name}，自動載入（建議改名為 .env 或執行 setup_telegram.bat）")
    if not p.exists():
        return 0
    loaded = 0
    for raw_line in p.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        if key and not _is_placeholder_secret(val):
            os.environ.setdefault(key, val)
            loaded += 1
    return loaded


load_local_env()

_SC_HC_MOD = None


def _load_sc_hc_module():
    global _SC_HC_MOD
    if _SC_HC_MOD is not None:
        return _SC_HC_MOD
    hc_path = WEB_DASHBOARD_DIR / "regime_health_check.py"
    if not hc_path.exists():
        return None
    wd_str = str(WEB_DASHBOARD_DIR)
    if wd_str not in sys.path:
        sys.path.insert(0, wd_str)
    spec = importlib.util.spec_from_file_location("sc_regime_hc", str(hc_path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sc_regime_hc"] = mod
    spec.loader.exec_module(mod)
    _SC_HC_MOD = mod
    return mod


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def fetch_hy_oas(cache_ttl_sec: int = 3600 * 12) -> Optional[pd.Series]:
    """Fetch US High-Yield Option-Adjusted Spread (FRED BAMLH0A0HYM2, in %)."""
    csv_text = None
    if HY_OAS_CACHE.exists() and (time.time() - HY_OAS_CACHE.stat().st_mtime) < cache_ttl_sec:
        try:
            csv_text = HY_OAS_CACHE.read_text(encoding="utf-8")
        except Exception:
            csv_text = None

    if csv_text is None:
        try:
            resp = requests.get(FRED_HY_OAS_URL, timeout=20)
            if resp.status_code == 200 and len(resp.text) > 50:
                csv_text = resp.text
                HY_OAS_CACHE.write_text(csv_text, encoding="utf-8")
        except Exception:
            if HY_OAS_CACHE.exists():
                try:
                    csv_text = HY_OAS_CACHE.read_text(encoding="utf-8")
                except Exception:
                    csv_text = None

    if not csv_text:
        return None

    try:
        from io import StringIO
        df = pd.read_csv(StringIO(csv_text))
        if df.shape[1] < 2:
            return None
        dt_col, val_col = df.columns[0], df.columns[1]
        df[dt_col] = pd.to_datetime(df[dt_col], errors="coerce")
        df[val_col] = pd.to_numeric(df[val_col], errors="coerce")
        df = df.dropna(subset=[dt_col, val_col]).sort_values(dt_col)
        if df.empty:
            return None
        ser = df.set_index(dt_col)[val_col].astype(float)
        return ser[~ser.index.duplicated(keep="last")]
    except Exception:
        return None


def evaluate_hy_oas(oas_series: Optional[pd.Series]) -> dict:
    """Evaluate credit-stress regime (<4.00% green, 4.00-4.99% yellow, >=5.00% red)."""
    if oas_series is None or len(oas_series) == 0:
        return {
            "status": "unknown",
            "latest_pct": None,
            "latest_bps": None,
            "date": None,
            "label": "⚪ HY OAS 資料暫缺（僅禁止借貸加碼原則照舊）",
        }
    val = float(oas_series.iloc[-1])
    bps = round(val * 100.0)
    dt_str = str(oas_series.index[-1].date())
    prev_val = float(oas_series.iloc[-22]) if len(oas_series) >= 22 else float(oas_series.iloc[0])
    chg_1m_bps = round((val - prev_val) * 100.0)

    if val >= 5.00:
        st = "red"
        lbl = f"🔴 信貸緊縮紅燈 (違約利差 {val:.2f}% ≥ 5.0% 紅線)｜嚴禁借貸加碼或私自提槓桿"
    elif val >= 4.00:
        st = "yellow"
        lbl = f"🟡 信貸偏緊警戒 (違約利差 {val:.2f}%｜紅線 5.0%)｜維持系統規則，禁借貸加碼"
    else:
        st = "green"
        lbl = f"🟢 信貸環境正常 (違約利差 {val:.2f}%｜距紅線 5.0% 尚餘 +{5.0 - val:.2f}%)"

    return {
        "status": st,
        "latest_pct": round(val, 2),
        "latest_bps": int(bps),
        "chg_1m_bps": int(chg_1m_bps),
        "date": dt_str,
        "label": lbl,
    }


def evaluate_periodic_calendar(dashboard_payload: Optional[dict], as_of_date: date_cls) -> dict:
    """Collect active periodic triggers and upcoming reminders across Weekly/Monthly/Quarterly/Semi/Annual."""
    reminders: List[dict] = []
    has_periodic_action = False

    sc = (dashboard_payload or {}).get("scheme_c") or {}
    sv = (dashboard_payload or {}).get("semivol") or {}
    cta = (dashboard_payload or {}).get("cta") or {}
    scr = (dashboard_payload or {}).get("screener") or {}
    rollovers = (dashboard_payload or {}).get("rollovers") or []

    # 1. Daily SC shifts
    for mkt_k, mkt_lbl in (("us", "美股 MNQ"), ("tw", "台股 TMF")):
        card = sc.get(mkt_k) or {}
        if card.get("signal_changed_today"):
            has_periodic_action = True
            reminders.append({
                "tier": "daily",
                "urgent": True,
                "text": f"⚡ {mkt_lbl} SC 變階 ({card.get('raw_sc_yesterday')}x ➔ {card.get('raw_sc_target')}x，最終 {card.get('final_target_lev')}x)",
            })

    # 2. Weekly Friday CTA3 + SV25_db15 (+ Weekday Emergency Down-Brake 25%)
    if sv.get("triggered_on_latest_bar"):
        has_periodic_action = True
        sv_pct = round(float(sv.get("active_scale", 1.0)) * 100)
        if sv.get("emerg_triggered_on_latest_bar"):
            sv_txt = f"🚨 SV25 平日急煞觸發 (降幅≥25%) ➔ 核心倍率 {sv_pct}%"
        else:
            sv_txt = f"⚡ SV25_db15 週五觸發調倉 ➔ 核心倍率 {sv_pct}%"
        reminders.append({
            "tier": "weekly",
            "urgent": True,
            "text": sv_txt,
        })
    if cta.get("any_action_latest"):
        has_periodic_action = True
        reminders.append({
            "tier": "weekly",
            "urgent": True,
            "text": "🧭 週五黃金 CTA3 (含VIX>20×1.75) 觸發調倉（請看儀表盤 1OZ / 10Y / MCL 目標口數）",
        })

    # 2b. Weekly Friday IBIT 5% Satellite (BTC > 50MA)
    ibit = (dashboard_payload or {}).get("ibit_satellite") or {}
    if ibit.get("triggered_on_latest_friday"):
        has_periodic_action = True
        ib_dir = "翻多買進 5% IBIT" if ibit.get("active_signal_on") else "翻空清倉 IBIT 轉短債"
        reminders.append({
            "tier": "weekly",
            "urgent": True,
            "text": f"🛰️ 週五 IBIT 5% 衛星觸發 BTC 50MA 切換 ➔ {ib_dir}（永不補血・>8% 收割）",
        })

    # 3. Month-End US Screener + Monthly Futures Rollovers
    us_scr = scr.get("us") or {}
    if us_scr.get("is_rebalance_window"):
        has_periodic_action = True
        top10_us = ", ".join((us_scr.get("default_top10") or [])[:10])
        reminders.append({
            "tier": "monthly",
            "urgent": True,
            "text": f"🇺🇸 美股月底換股窗（距 {us_scr.get('next_rebalance_date')} 餘 {us_scr.get('days_to_rebalance')} 天）Top10: {top10_us}",
        })

    # 4. Quarter-End TW Screener + 4-Pool + T-Bills
    tw_scr = scr.get("tw") or {}
    if tw_scr.get("is_rebalance_window"):
        has_periodic_action = True
        top10_tw = ", ".join((tw_scr.get("default_top10") or [])[:10])
        reminders.append({
            "tier": "quarterly",
            "urgent": True,
            "text": f"🇹🇼 台股季末換股（餘 {tw_scr.get('days_to_rebalance')} 天）＋ 四池檢核 (美65/35・台45/55｜跨國 60/40 ±8%) ＋ 續買 1~3M T-Bills｜Top10: {top10_tw}",
        })

    # 5. Futures Rollover Radar (<= 8 days go/deadline)
    for rv in rollovers:
        if rv.get("phase") in ("go", "deadline"):
            has_periodic_action = True
            reminders.append({
                "tier": "rollover",
                "urgent": rv.get("phase") == "deadline",
                "text": f"📆 {rv.get('symbol')} {rv.get('badge')}（{rv.get('ibkr_pair') or rv.get('contract_pair')}，截止 {rv.get('deadline_date')}）",
            })

    # 6. Semi-Annual (Jan / Jul 1..7) & Annual (Jan 1..7)
    is_jan_window = as_of_date.month == 1 and as_of_date.day <= 7
    is_jul_window = as_of_date.month == 7 and as_of_date.day <= 7
    if is_jan_window or is_jul_window:
        reminders.append({
            "tier": "semiannual",
            "urgent": False,
            "text": "⚖️ 半年跨市場總校準窗（1/7 月初）：檢查美台 60/40 (±8% 帶是否突破 52%~68%) 及池內 美65/35・台45/55 ＋ 評估「固定 80/20 或創高 15% 鎖利」",
        })
    if is_jan_window:
        reminders.append({
            "tier": "annual",
            "urgent": False,
            "text": "📅 年度 1 月檢核：確認 IBKR Direct T-Bills 1% Haircut 規則未變 ＋ 核對台灣海外所得（100萬申報/750萬免稅額）＋ 下次 3~5 年高原重審預定 2029–2030",
        })

    return {
        "has_periodic_action": has_periodic_action,
        "is_semiannual_window": bool(is_jan_window or is_jul_window),
        "is_annual_window": bool(is_jan_window),
        "reminders": reminders,
        "next_re_audit_window": "2029–2030",
    }


def run_sc_regime_checks(as_of_date: date_cls) -> dict:
    """Run SC's exact 1~5a regime checks cleanly; degrade gracefully if offline."""
    sc_hc = _load_sc_hc_module()
    if sc_hc is None:
        return {"available": False, "error": "web_dashboard/regime_health_check.py not found"}
    try:
        us_close = sc_hc.fetch_close_series("QQQ", period="10y", allow_zero=False)
        tw_close = sc_hc.fetch_close_series("IR0001", period="10y", allow_zero=False)
        irx_pct_s = sc_hc.fetch_close_series("^IRX", period="10y", allow_zero=True)
        tsmc_info = sc_hc.fetch_tsmc_weight()
        rep = sc_hc.evaluate_all(us_close, tw_close, irx_pct_s, tsmc_info, as_of_date=as_of_date)
        rep["available"] = True
        return rep
    except Exception as exc:
        return {"available": False, "error": str(exc)}


def should_send_alert(report: dict, mode: str = "auto", as_of_date: Optional[date_cls] = None) -> Tuple[bool, str]:
    """Determine whether to push Telegram message (silent when all-green & no periodic trigger)."""
    if as_of_date is None:
        as_of_date = date_cls.fromisoformat(report["as_of_date"])

    if mode == "dry-run":
        return False, "dry_run"
    if mode == "force-notify":
        return True, "manual_force"
    if mode == "auto":
        if report.get("has_red"):
            return True, "red_alarm"
        periodic = report.get("periodic") or {}
        if periodic.get("has_periodic_action"):
            return True, "periodic_action"
        if as_of_date.month in (1, 7) and as_of_date.day <= 7:
            return True, "annual_or_semiannual_report"
        return False, "silent_sentinel_ok"
    raise ValueError(f"Unsupported mode: {mode}")


def format_health_telegram(report: dict) -> str:
    """Format Traditional Chinese health + periodic checklist Telegram alert."""
    esc = lambda v: html.escape(str(v), quote=False)
    asof = esc(report.get("as_of_date", "--"))
    overall_raw = str(report.get("overall_status", "unknown"))
    overall = esc(overall_raw.upper())
    icon = {"green": "🟢", "yellow": "🟡", "red": "🔴"}.get(overall_raw, "⚪")
    hy = report.get("hy_oas") or {}
    sc = report.get("sc_regime") or {}
    periodic = report.get("periodic") or {}

    lines = [
        f"{icon} <b>多引擎體制哨兵＋週期巡檢 ({asof})</b>｜總燈號 <b>{overall}</b>",
    ]

    rems = periodic.get("reminders") or []
    if rems:
        lines.append("")
        lines.append("🔔 <b>本週期應辦／提醒事項</b>：")
        for r in rems:
            lines.append(f"  - {esc(r.get('text', ''))}")
        lines.append("")

    lines.append(f"• 宏觀信貸 (HY OAS)：{esc(hy.get('label', '--'))}")

    if sc.get("available"):
        a4 = sc.get("alarm4") or {}
        a2 = sc.get("alarm2") or {}
        a3 = sc.get("alarm3") or {}
        l4 = sc.get("layer4") or {}
        us_v = esc((a4.get("us") or {}).get("vol_1y_pct"))
        tw_v = esc((a4.get("tw") or {}).get("vol_1y_pct"))
        us_b = esc((a2.get("us") or {}).get("breaks_2y"))
        tw_b = esc((a2.get("tw") or {}).get("breaks_2y"))
        irx_v = esc(a3.get("latest_pct"))
        uw_d = esc((l4.get("redline_b") or {}).get("current_uw_days"))
        lines.append(
            f"• 鬧鐘④ 波動：美 {us_v}% / 台 {tw_v}%（SV25 主動防護中）"
        )
        lines.append(
            f"• 鬧鐘② 破線(2Y)：美 {us_b} / 台 {tw_b} 次｜鬧鐘③ ^IRX：{irx_v}%｜水下 {uw_d} 日"
        )
        if sc.get("red_items"):
            red_str = ", ".join(esc(item) for item in sc["red_items"])
            lines.append(f"🚨 觸發紅線：{red_str}")
    else:
        lines.append(f"• SC 體制檢查：{esc(sc.get('error', '暫無資料'))}")

    if not rems:
        lines.append("• ✅ 本期無待辦或異常，維持紀律即可。")

    return "\n".join(lines)


def send_telegram_message(text: str, report: dict, mode: str) -> dict:
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    if _is_placeholder_secret(token) or _is_placeholder_secret(chat_id):
        if mode == "force-notify":
            return {"ok": False, "skipped": True, "reason": "TG_BOT_TOKEN 或 TG_CHAT_ID 尚未設定或仍為範本文字"}
        return {"ok": True, "skipped": True, "reason": "TG_BOT_TOKEN or TG_CHAT_ID not set"}

    sig_payload = {
        "as_of": report.get("as_of_date"),
        "overall": report.get("overall_status"),
        "red_items": report.get("red_items"),
        "hy_status": (report.get("hy_oas") or {}).get("status"),
        "reminders": [r.get("text") for r in ((report.get("periodic") or {}).get("reminders") or [])],
    }
    sig_hash = hashlib.sha256(json.dumps(sig_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    if mode != "force-notify" and NOTIFY_STATE_PATH.exists():
        try:
            old = json.loads(NOTIFY_STATE_PATH.read_text(encoding="utf-8"))
            if old.get("sig_hash") == sig_hash:
                return {"ok": True, "dedup_skipped": True, "delivered": False}
        except Exception:
            pass

    body = json.dumps({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, context=ssl.create_default_context(), timeout=15) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        if res.get("ok"):
            _write_json_atomic(NOTIFY_STATE_PATH, {"sig_hash": sig_hash, "sent_at": report.get("generated_at")})
            return {"ok": True, "delivered": True}
        return {"ok": False, "error": res}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        return {"ok": False, "http_status": exc.code, "error": err_body}
    except urllib.error.URLError as exc:
        return {"ok": False, "error": str(exc)}


def run_health_check(mode: str = "auto", as_of_str: Optional[str] = None, dashboard_payload: Optional[dict] = None) -> dict:
    load_local_env()
    as_of_date = date_cls.fromisoformat(as_of_str) if as_of_str else datetime.now(TZ_TAIPEI).date()

    # Load dashboard payload if not passed (compute live if missing)
    if dashboard_payload is None:
        last_p = CACHE_DIR / "last_payload.json"
        dist_p = DIST_DIR / "api_multi_engine.json"
        for p in (last_p, dist_p):
            if p.exists() and (time.time() - p.stat().st_mtime) < 3600 * 6:
                try:
                    dashboard_payload = json.loads(p.read_text(encoding="utf-8"))
                    break
                except Exception:
                    pass
        if dashboard_payload is None:
            from app import compute_full_dashboard
            dashboard_payload = compute_full_dashboard(refresh_live=True)

    oas_series = fetch_hy_oas()
    hy_eval = evaluate_hy_oas(oas_series)
    sc_rep = run_sc_regime_checks(as_of_date)
    periodic = evaluate_periodic_calendar(dashboard_payload, as_of_date)

    red_items: List[str] = []
    yellow_items: List[str] = []

    if hy_eval["status"] == "red":
        red_items.append("HY OAS >= 500bps")
    elif hy_eval["status"] == "yellow":
        yellow_items.append("HY OAS 400–499bps")

    if sc_rep.get("available"):
        red_items.extend(sc_rep.get("red_items") or [])
        yellow_items.extend(sc_rep.get("yellow_items") or [])

    if red_items:
        overall = "red"
    elif yellow_items or periodic.get("has_periodic_action"):
        overall = "yellow"
    else:
        overall = "green"

    report = {
        "as_of_date": as_of_date.isoformat(),
        "generated_at": datetime.now(TZ_TAIPEI).strftime("%Y-%m-%d %H:%M:%S UTC+8"),
        "overall_status": overall,
        "has_red": bool(red_items),
        "has_yellow": bool(yellow_items),
        "red_items": red_items,
        "yellow_items": yellow_items,
        "hy_oas": hy_eval,
        "sc_regime": sc_rep,
        "periodic": periodic,
    }

    do_send, reason = should_send_alert(report, mode=mode, as_of_date=as_of_date)
    report["notify"] = {"should_send": do_send, "reason": reason}

    _write_json_atomic(LAST_HEALTH_CACHE, report)
    _write_json_atomic(DIST_HEALTH_JSON, report)

    preview = format_health_telegram(report)
    print(preview)
    print(f"\n--- 巡檢完成: overall={overall}, notify={do_send} ({reason}) ---")

    if do_send:
        res = send_telegram_message(preview, report, mode=mode)
        print(f"📣 Telegram 推播結果: {res}")

    return report


def _tg_api_get(token: str, method: str) -> dict:
    """Call a read-only Telegram Bot API GET endpoint (never leaks token on error)."""
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", method="GET")
    try:
        with urllib.request.urlopen(req, context=ssl.create_default_context(), timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        return {"ok": False, "http_status": exc.code, "error": err_body}
    except urllib.error.URLError as exc:
        return {"ok": False, "error": str(exc.reason)}


def _extract_latest_chat_id(updates_res: dict) -> Optional[str]:
    """Extract most recent chat.id from Telegram getUpdates response."""
    results = updates_res.get("result") or []
    for upd in reversed(results):
        for key in ("message", "edited_message", "channel_post", "my_chat_member", "callback_query"):
            obj = upd.get(key)
            if not isinstance(obj, dict):
                continue
            chat = obj.get("chat") or (obj.get("message") or {}).get("chat")
            if isinstance(chat, dict) and chat.get("id") is not None:
                return str(chat["id"])
    return None


def interactive_setup_telegram(env_path: Optional[Path] = None) -> bool:
    """Interactive CLI wizard to verify Bot Token, auto-detect Chat ID, and write UTF-8 .env."""
    target_env = env_path if env_path is not None else (DASHBOARD_DIR / ".env")
    print("=" * 60)
    print("🤖 多引擎戰情室 — Telegram 推播一鍵設定精靈")
    print("（因為 GitHub Secrets 無法反向查看，直接從手機 Telegram 拿最快）")
    print("📌 找 Bot Token：Telegram 搜 @BotFather ➔ 輸入 /mybots ➔ 選原本 SC 的 Bot ➔ API Token")
    print("=" * 60)

    bot_username = ""
    token = ""
    while True:
        try:
            raw_tok = input("\n請貼上 TG_BOT_TOKEN（直接按 Enter 取消）: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n⚠️ 已取消設定。")
            return False
        raw_tok = raw_tok.strip("\"'")
        if not raw_tok:
            print("⚠️ 未輸入 Token，取消設定。")
            return False
        me = _tg_api_get(raw_tok, "getMe")
        if me.get("ok") and isinstance(me.get("result"), dict):
            bot_username = me["result"].get("username") or me["result"].get("first_name") or "bot"
            token = raw_tok
            print(f"✅ Bot 驗證成功！已連線：@{bot_username}")
            break
        print(f"❌ Bot Token 驗證失敗：{me}")
        print("請檢查是否貼錯或多貼空白，再試一次。")

    chat_id = ""
    while True:
        try:
            hint_bot = f"@{bot_username}" if bot_username else "你的 Bot"
            raw_cid = input(
                f"\n請輸入 TG_CHAT_ID（直接按 Enter 嘗試自動偵測；或先用手機傳一句 hi 給 {hint_bot}）: "
            ).strip()
        except (EOFError, KeyboardInterrupt):
            print("\n⚠️ 已取消設定。")
            return False
        raw_cid = raw_cid.strip("\"'")
        if raw_cid:
            chat_id = raw_cid
            print(f"✅ 已設定 TG_CHAT_ID = {chat_id}")
            break

        updates = _tg_api_get(token, "getUpdates")
        detected = _extract_latest_chat_id(updates) if updates.get("ok") else None
        if detected:
            chat_id = detected
            print(f"✅ 自動偵測成功！TG_CHAT_ID = {chat_id}")
            break
        print(f"⚠️ 尚未偵測到對話紀錄。請先用手機 Telegram 傳一句「hi」給 {hint_bot}，再按一次 Enter！")

    content = (
        "# Multi-Engine Sentinel Telegram config (auto-generated)\n"
        f"TG_BOT_TOKEN={token}\n"
        f"TG_CHAT_ID={chat_id}\n"
    )
    target_env.write_text(content, encoding="utf-8")
    os.environ["TG_BOT_TOKEN"] = token
    os.environ["TG_CHAT_ID"] = chat_id
    load_local_env(target_env)
    print(f"💾 已寫入設定檔：{target_env}")
    return True


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Multi-Engine Periodic Health & Gray-Rhino Sentinel")
    parser.add_argument("--mode", choices=("auto", "dry-run", "force-notify"), default="auto")
    parser.add_argument("--as-of", dest="as_of", default=None, help="Override date YYYY-MM-DD")
    parser.add_argument("--setup-telegram", action="store_true", help="Run interactive Telegram .env setup wizard and exit")
    parser.add_argument("--interactive-if-missing", action="store_true", help="Prompt interactive setup if TG_BOT_TOKEN or TG_CHAT_ID is missing")
    args = parser.parse_args(argv)

    if args.setup_telegram:
        return 0 if interactive_setup_telegram() else 1

    load_local_env()
    if args.interactive_if_missing:
        tok = os.environ.get("TG_BOT_TOKEN", "").strip()
        cid = os.environ.get("TG_CHAT_ID", "").strip()
        if _is_placeholder_secret(tok) or _is_placeholder_secret(cid):
            print("⚠️ 尚未偵測到有效的本機 .env 或系統環境變數 (TG_BOT_TOKEN / TG_CHAT_ID)，啟動設定精靈...")
            if not interactive_setup_telegram():
                return 1

    run_health_check(mode=args.mode, as_of_str=args.as_of)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
