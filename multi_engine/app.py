"""Flask backend & orchestrator for the Multi-Engine SV25_db15 + Original CTA Dashboard."""

from __future__ import annotations

import json
import logging
import os
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import requests
from flask import Flask, jsonify, render_template, request
from flask_cors import CORS

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

DASHBOARD_DIR = Path(__file__).resolve().parent
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

from engines.active_screener import compute_tw_screener, compute_us_screener
from engines.cta_engine import compute_cta_dashboard
from engines.ibit_satellite import compute_ibit_satellite_dashboard
from engines.rollover_radar import compute_all_rollovers
from engines.sc_engine import compute_sc_dashboard
from engines.semivol_engine import build_shadow_core_returns, compute_semivol_dashboard

TZ_TAIPEI = timezone(timedelta(hours=8))

log = logging.getLogger("werkzeug")
log.setLevel(logging.ERROR)

app = Flask(
    __name__,
    template_folder=str(DASHBOARD_DIR / "templates"),
    static_folder=str(DASHBOARD_DIR / "static"),
)
CORS(app)
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

_cache_lock = threading.Lock()
_bg_lock = threading.Lock()
_bg_pid: Optional[int] = None
_cache = {
    "payload": None,
    "last_updated": None,
    "is_updating": False,
    "last_error": None,
    "last_error_at": 0.0,
    "snapshot_error": None,
    "last_snapshot_try": 0.0,
    "source": None,
    "last_trigger": 0.0,
}
CACHE_TTL_SECONDS = 1800  # 30 minutes
REFRESH_COOLDOWN_SECONDS = 25
REMOTE_SNAPSHOT_URL = os.environ.get(
    "REMOTE_SNAPSHOT_URL",
    "https://brian85812.github.io/Investment/api_multi_engine.json",
).strip()
LAST_PAYLOAD_PATH = DASHBOARD_DIR / "cache" / "last_payload.json"
DIST_PAYLOAD_PATH = DASHBOARD_DIR / "dist" / "api_multi_engine.json"
LAST_HEALTH_PATH = DASHBOARD_DIR / "cache" / "last_health_report.json"
DIST_HEALTH_PATH = DASHBOARD_DIR / "dist" / "health_report.json"


def _load_cached_health_report() -> Optional[dict]:
    for p in (LAST_HEALTH_PATH, DIST_HEALTH_PATH):
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
    return None


def _save_last_payload(payload: dict) -> None:
    try:
        LAST_PAYLOAD_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = LAST_PAYLOAD_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, LAST_PAYLOAD_PATH)
    except Exception:
        pass


def _seed_initial_cache() -> Optional[dict]:
    """Load the newest existing cached JSON snapshot at startup so initial page loads never wait or 503."""
    candidates = [p for p in (LAST_PAYLOAD_PATH, DIST_PAYLOAD_PATH) if p.exists()]
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for p in candidates:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("scheme_c") and data.get("cta") and data.get("semivol"):
                with _cache_lock:
                    if _cache["payload"] is None:
                        _cache["payload"] = data
                        _cache["source"] = "local_cache"
                return data
        except Exception:
            continue
    return None


def _fetch_remote_snapshot(timeout: int = 6) -> Optional[dict]:
    """Bootstrap payload quickly from the verified GitHub Pages JSON snapshot on cold boot."""
    if not REMOTE_SNAPSHOT_URL:
        return None
    with _cache_lock:
        _cache["last_snapshot_try"] = time.time()
    try:
        resp = requests.get(
            REMOTE_SNAPSHOT_URL,
            timeout=timeout,
            headers={"User-Agent": "MultiEngineDashboard/1.0"},
        )
        if resp.status_code != 200:
            with _cache_lock:
                _cache["snapshot_error"] = f"HTTP {resp.status_code}"
            return None
        data = resp.json()
        if isinstance(data, dict) and data.get("scheme_c") and data.get("cta") and data.get("semivol"):
            with _cache_lock:
                if _cache["payload"] is None:
                    _cache["payload"] = data
                    _cache["source"] = "github_pages_snapshot"
                    _cache["last_error"] = None
                    _cache["last_error_at"] = 0.0
                _cache["snapshot_error"] = None
            _save_last_payload(data)
            return data
        with _cache_lock:
            _cache["snapshot_error"] = "Invalid snapshot schema"
    except Exception as exc:
        with _cache_lock:
            _cache["snapshot_error"] = str(exc)
        return None
    return None


_seed_initial_cache()


def compute_full_dashboard(refresh_live: bool = True) -> dict:
    """Run all 5 engines and assemble unified dashboard JSON payload."""
    sc_data, r_us_sc, r_tw_sc = compute_sc_dashboard()
    cta_data = compute_cta_dashboard(tnx_yield_pct=(sc_data.get("quotes") or {}).get("TNX"))
    us_screen, r_us_act = compute_us_screener(refresh_live=refresh_live)
    tw_screen, r_tw_act = compute_tw_screener(refresh_live=refresh_live)
    ibit_data = compute_ibit_satellite_dashboard()

    r_dual = build_shadow_core_returns(
        us_sc_ret_series=r_us_sc,
        tw_sc_ret_series=r_tw_sc,
        us_active_ret_series=r_us_act,
        tw_active_ret_series=r_tw_act,
        us_weight=0.60,
        w_sc=0.80,
        w_act_us=0.65,
        w_act_tw=0.45,
    )
    semivol_data = compute_semivol_dashboard(
        r_dual,
        dv_tgt=0.25,
        min_scale=0.25,
        deadband=0.15,
        emerg_daily_drop=0.25,
    )
    rollovers = compute_all_rollovers()

    scale_sv = float(semivol_data["active_scale"])
    for key in ("us", "tw"):
        card = sc_data[key]
        card["sv_scale"] = scale_sv
        card["final_target_lev"] = round(card["sc_80_target"] * scale_sv, 4)
        card["final_yesterday_lev"] = round(card["sc_80_yesterday"] * scale_sv, 4)

    # Separate real new/urgent actions from ongoing background status notes
    action_items = []
    status_notes = []
    if sc_data["us"].get("signal_changed_today"):
        action_items.append(f"美股 SC 變動 ({sc_data['us']['raw_sc_yesterday']:.2f}x ➔ {sc_data['us']['raw_sc_target']:.2f}x)")
    if sc_data["tw"].get("signal_changed_today"):
        action_items.append(f"台股 SC 變動 ({sc_data['tw']['raw_sc_yesterday']:.2f}x ➔ {sc_data['tw']['raw_sc_target']:.2f}x)")
    if semivol_data.get("emerg_triggered_on_latest_bar"):
        action_items.append(f"🚨 SV25 平日急煞觸發 (降幅≥25%) ➔ {scale_sv * 100:.0f}%")
    elif semivol_data.get("triggered_on_latest_bar"):
        action_items.append(f"SV25 煞車觸發 ➔ {scale_sv * 100:.0f}%")
    if cta_data.get("any_action_latest"):
        action_items.append("週五 CTA3 觸發調倉")
    if cta_data.get("vix_boost_changed_today"):
        action_items.append(f"CTA VIX恐慌加碼切換 ({cta_data.get('vix_boost_label', '')})")
    elif cta_data.get("vix_boost_active"):
        status_notes.append(f"CTA VIX恐慌加碼啟動中 (×{cta_data.get('vix_boost_mult', 1.75):.2f})")
    if ibit_data.get("triggered_on_latest_friday"):
        if ibit_data.get("active_signal_on"):
            action_items.append("🛰️ 週五 IBIT 5% 衛星翻多 (BTC > 50MA)：下週一買進 5% IBIT")
        else:
            action_items.append("🛰️ 週五 IBIT 5% 衛星翻空 (BTC ≤ 50MA)：下週一清倉 IBIT 轉短債")
    if us_screen.get("is_rebalance_window"):
        us_tag = " [恐慌 M70/V30]" if us_screen.get("regime_is_stress") else ""
        action_items.append(f"美股主動月調窗{us_tag} (餘 {us_screen['days_to_rebalance']} 天)")
    if tw_screen.get("is_rebalance_window"):
        tw_tag = " [熊市 P/B]" if tw_screen.get("regime_is_stress") else ""
        action_items.append(f"台股主動季調窗{tw_tag} (餘 {tw_screen['days_to_rebalance']} 天)")
    for rv in rollovers:
        if rv.get("phase") in ("go", "deadline"):
            pair_lbl = rv.get("ibkr_pair") or rv.get("contract_pair") or ""
            action_items.append(f"{rv['symbol']} {rv['badge']}" + (f"（{pair_lbl}）" if pair_lbl else ""))

    degraded_warnings = []
    if semivol_data.get("degraded_fallback"):
        degraded_warnings.append(
            f"SV25 主動股日報酬降級為大盤代理 ({'/'.join(semivol_data['degraded_fallback'])})"
        )
    if (sc_data["quotes"] or {}).get("_fallback_keys"):
        degraded_warnings.append(
            f"部分期貨/匯率報價改用預設舊價 ({', '.join(sc_data['quotes']['_fallback_keys'])})，請稍後重刷再下單"
        )
    if us_screen.get("val_stale_warning"):
        degraded_warnings.append(
            f"美股 SEC EV/Sales 底稿已逾 110 天 ({us_screen.get('val_base_date')})，請執行季更新"
        )
    if cta_data.get("vix_degraded"):
        degraded_warnings.append("CTA ^VIX 抓取異常，暫維持 ×1.00 常態倍率")
    if ibit_data.get("degraded"):
        degraded_warnings.append("IBIT 5% 衛星 BTC-USD 資料抓取異常，暫維持空手判定")
    for dw in degraded_warnings:
        action_items.insert(0, f"⚠️ {dw}")

    now_tp = datetime.now(TZ_TAIPEI)
    us_dt = sc_data["us"].get("date") or cta_data.get("asof_date")
    tw_dt = sc_data["tw"].get("date") or us_dt

    payload = {
        "schema_version": 1,
        "strategy_version": "v2026.12-U10 (U65/45 核心 + 5% IBIT 50MA永不補血衛星 + SV25平日急煞25% + 黃金CTA3 + RankTilt)",
        "generated_at": now_tp.strftime("%Y-%m-%d %H:%M:%S UTC+8"),
        "asof": {"us": us_dt, "tw": tw_dt},
        "global_status": {
            "has_action": len(action_items) > 0,
            "headline": "今日有調倉／到期提醒" if action_items else "今日系統穩定・免調倉動作",
            "items": action_items,
            "status_notes": status_notes,
            "degraded_warnings": degraded_warnings,
            "is_stale": bool(sc_data["us"].get("is_stale") or sc_data["tw"].get("is_stale")),
        },
        "system_params": {
            "us_share": 0.60,
            "tw_share": 0.40,
            "us_active_weight": 0.65,
            "us_futures_cash_weight": 0.35,
            "tw_active_weight": 0.45,
            "tw_futures_cash_weight": 0.55,
            "active_weight": 0.65,
            "futures_cash_weight": 0.35,
            "sc_weight": 0.80,
            "sv_target_dv": 0.25,
            "sv_deadband": 0.15,
            "sv_emerg_daily_drop": 0.25,
            "active_weight_mode": "rank_tilt_130_070",
            "active_lazy_keep_band": 0.03,
            "cross_rebal_band": 0.08,
            "cta_vol_tgt": 0.03,
            "cta_max_w": 0.15,
            "cta_ief_max_w": 0.25,
            "cta_vix_boost_thr": 20.0,
            "cta_vix_boost_mult": 1.75,
            "cta_deadband": 0.05,
            "ibit_satellite_target": 0.05,
            "ibit_satellite_trim_cap": 0.08,
            "ibit_ma_window": 50,
            "ibit_never_refill": True,
        },
        "scheme_c": {"us": sc_data["us"], "tw": sc_data["tw"]},
        "quotes": sc_data["quotes"],
        "semivol": semivol_data,
        "cta": cta_data,
        "ibit_satellite": ibit_data,
        "screener": {"us": us_screen, "tw": tw_screen},
        "rollovers": rollovers,
        "health_report": _load_cached_health_report(),
    }

    health_stale = (
        payload["health_report"] is None
        or not LAST_HEALTH_PATH.exists()
        or (time.time() - LAST_HEALTH_PATH.stat().st_mtime) > 43200
    )
    if health_stale and os.environ.get("SKIP_AUTO_HEALTH_CHECK") != "1":
        try:
            from health_check import run_health_check
            payload["health_report"] = run_health_check(mode="dry-run", dashboard_payload=payload)
        except Exception as exc:
            print(f"⚠️ 體制哨兵自動巡檢略過: {exc}")

    return payload


def refresh_cache(force: bool = False) -> Optional[dict]:
    with _cache_lock:
        if _cache["is_updating"]:
            return _cache["payload"]
        if not force and _cache["payload"] is not None and _cache["last_updated"]:
            if time.time() - _cache["last_updated"] < CACHE_TTL_SECONDS:
                return _cache["payload"]
        _cache["is_updating"] = True

    try:
        payload = compute_full_dashboard(refresh_live=True)
        with _cache_lock:
            _cache["payload"] = payload
            _cache["last_updated"] = time.time()
            _cache["last_error"] = None
            _cache["last_error_at"] = 0.0
            _cache["source"] = "live"
        _save_last_payload(payload)
        return payload
    except Exception as exc:
        with _cache_lock:
            _cache["last_error"] = str(exc)
            _cache["last_error_at"] = time.time()
            need_remote = _cache.get("payload") is None
        print(f"⚠️ 背景計算異常: {exc}")
        if need_remote:
            _fetch_remote_snapshot(timeout=8)
        return _cache.get("payload")
    finally:
        with _cache_lock:
            _cache["is_updating"] = False


def _background_loop():
    while True:
        time.sleep(CACHE_TTL_SECONDS)
        refresh_cache(force=True)


def _bootstrap_and_refresh() -> None:
    with _cache_lock:
        need_snap = _cache["payload"] is None
    if need_snap:
        _fetch_remote_snapshot(timeout=8)
    refresh_cache(force=True)


def _kick_warmup_if_needed() -> None:
    with _cache_lock:
        if _cache["payload"] is not None or _cache["is_updating"]:
            return
    t_warm = threading.Thread(target=_bootstrap_and_refresh, daemon=True)
    t_warm.start()


def _ensure_background_started() -> None:
    global _bg_pid
    _kick_warmup_if_needed()
    cur_pid = os.getpid()
    with _bg_lock:
        if _bg_pid != cur_pid:
            t_bg = threading.Thread(target=_background_loop, daemon=True)
            t_bg.start()
            _bg_pid = cur_pid


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/dashboard")
def api_dashboard():
    with _cache_lock:
        payload = _cache.get("payload")
        updating = bool(_cache.get("is_updating"))
        last_upd = _cache.get("last_updated")
        last_err = _cache.get("last_error")
        last_err_at = float(_cache.get("last_error_at") or 0.0)
        snap_err = _cache.get("snapshot_error")
        source = _cache.get("source")
    if payload is None:
        if updating:
            return jsonify({
                "status": "warming",
                "message": "正在初始化五大引擎最新行情...",
                "snapshot_error": snap_err,
            }), 202
        if last_err and (time.time() - last_err_at) < 60:
            return jsonify({
                "status": "error",
                "error": last_err,
                "snapshot_error": snap_err,
            }), 503
        if REMOTE_SNAPSHOT_URL:
            _fetch_remote_snapshot(timeout=6)
            with _cache_lock:
                payload = _cache.get("payload")
                updating = bool(_cache.get("is_updating"))
                last_upd = _cache.get("last_updated")
                last_err = _cache.get("last_error")
                snap_err = _cache.get("snapshot_error")
                source = _cache.get("source")
        _ensure_background_started()
        if payload is None:
            return jsonify({
                "status": "warming",
                "message": "正在初始化五大引擎最新行情...",
                "snapshot_error": snap_err,
            }), 202
    out = dict(payload)
    out["_meta"] = {
        "is_updating": updating,
        "last_updated": last_upd,
        "source": source,
        "last_error": last_err,
        "snapshot_error": snap_err,
    }
    return jsonify(out)


@app.route("/api/refresh", methods=["GET", "POST"])
def api_refresh():
    now_t = time.time()
    with _cache_lock:
        if now_t - _cache.get("last_trigger", 0.0) < REFRESH_COOLDOWN_SECONDS:
            return jsonify({
                "ok": True,
                "throttled": True,
                "payload": _cache.get("payload"),
            })
        _cache["last_trigger"] = now_t
    payload = refresh_cache(force=True)
    if payload is None:
        return jsonify({"ok": False, "error": _cache.get("last_error")}), 500
    return jsonify({"ok": True, "throttled": False, "payload": payload})


@app.route("/health")
def health():
    with _cache_lock:
        payload = _cache.get("payload")
        updating = bool(_cache.get("is_updating"))
        last_err = _cache.get("last_error")
        snap_err = _cache.get("snapshot_error")
    if payload is None:
        if not updating and last_err:
            return jsonify({"status": "error", "error": last_err, "snapshot_error": snap_err}), 503
        _ensure_background_started()
        return jsonify({"status": "warming", "is_updating": True, "snapshot_error": snap_err}), 200
    stale = bool((payload.get("global_status") or {}).get("is_stale"))
    return jsonify({"status": "degraded" if stale else "ok",
        "generated_at": payload.get("generated_at"),
        "asof": payload.get("asof"),
        "sv_scale": (payload.get("semivol") or {}).get("active_scale"),
        "source": _cache.get("source"),
        "last_error": _cache.get("last_error"),
        "snapshot_error": snap_err,
    }), 200


@app.route("/api/health-report")
def api_health_report():
    rep = _load_cached_health_report()
    if rep is None:
        return jsonify({"status": "missing", "message": "尚未執行 health_check.py"}), 404
    return jsonify(rep)


@app.route("/api/health-report/refresh", methods=["POST", "GET"])
def api_health_report_refresh():
    try:
        from health_check import run_health_check
        rep = run_health_check(mode="dry-run", dashboard_payload=_cache.get("payload"))
        with _cache_lock:
            if isinstance(_cache.get("payload"), dict):
                _cache["payload"]["health_report"] = rep
        return jsonify({"ok": True, "report": rep})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


def _get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5050))
    local_ip = _get_local_ip()

    print("🚀 正在預熱多引擎量化戰情資料...")
    _ensure_background_started()

    print("\n" + "=" * 60)
    print(" ⚡ 多引擎戰情室 SV25_db15 + 原版 CTA 啟動成功！")
    print("=" * 60)
    print(f" 💻 電腦瀏覽請點: http://127.0.0.1:{port}")
    print(f" 📱 同 Wi-Fi 手機: http://{local_ip}:{port}")
    print("=" * 60 + "\n")
    app.run(host="0.0.0.0", port=port, debug=False)
