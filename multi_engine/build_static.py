"""Static site builder and tiered Telegram notifier for Multi-Engine SV25_db15 + CTA."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

DASHBOARD_DIR = Path(__file__).resolve().parent
DIST_DIR = DASHBOARD_DIR / "dist"
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

def _is_placeholder_secret(val: str) -> bool:
    v = (val or "").strip()
    if not v or not v.isascii():
        return True
    low = v.lower()
    return any(tok in low for tok in ("placeholder", "your_", "example", "你的_"))


def _load_local_env() -> int:
    """Zero-dependency .env loader so --notify-only runs on bare Python stdlib."""
    p = DASHBOARD_DIR / ".env"
    if not p.exists():
        fb = DASHBOARD_DIR / ".env.txt"
        if fb.exists():
            p = fb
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


_load_local_env()


def write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def format_telegram_summary(payload: dict) -> str:
    """Concise 3-second action-first Chinese summary (actions first, compact status below)."""
    asof = payload.get("asof") or {}
    sc = payload.get("scheme_c") or {}
    us_sc = sc.get("us") or {}
    tw_sc = sc.get("tw") or {}
    sv = payload.get("semivol") or {}
    cta = payload.get("cta") or {}
    gs = payload.get("global_status") or {}

    sv_pct = round(float(sv.get("active_scale", 1.0)) * 100)
    sv_emerg_tag = " 🚨平日急煞" if sv.get("emerg_triggered_on_latest_bar") else ""
    items = gs.get("items") or []
    has_act = bool(gs.get("has_action") or items)
    header = (
        f"🚨 多引擎戰情｜今日有動作 (美 {asof.get('us', '--')} / 台 {asof.get('tw', '--')})"
        if has_act
        else f"✅ 多引擎戰情｜今日免操作 (美 {asof.get('us', '--')} / 台 {asof.get('tw', '--')})"
    )
    lines = [header]

    if items:
        lines.append("")
        lines.append("▶ 今日動作：")
        for item in items:
            lines.append(f"  • {item}")

    lines.append("")
    lines.append(
        f"• 大盤：MNQ {us_sc.get('final_target_lev', '--')}x (裸{us_sc.get('raw_sc_target', '--')}x)"
        f"｜TMF {tw_sc.get('final_target_lev', '--')}x (裸{tw_sc.get('raw_sc_target', '--')}x)"
        f"｜SV25_db15 {sv_pct}%{sv_emerg_tag}"
    )

    leg_parts = []
    for leg in cta.get("legs") or []:
        w_pct = float(leg.get("active_total_weight", 0.0)) * 100.0
        inv_tag = "(反向)" if leg.get("direction_invert") else ""
        leg_parts.append(f"{leg.get('futures_symbol')} {w_pct:+.1f}%{inv_tag}")
    if cta.get("vix_boost_active"):
        vix_short = f"VIX×{float(cta.get('vix_boost_mult', 1.75)):.2f}"
    else:
        vix_short = "×1.00"
    if leg_parts:
        lines.append(f"• CTA ({vix_short})：{'｜'.join(leg_parts)}")

    ibit = payload.get("ibit_satellite")
    if isinstance(ibit, dict):
        btc_c = ibit.get("btc_close")
        btc_ma = ibit.get("btc_sma50")
        dist = ibit.get("dist_to_50ma_pct")
        btc_str = f"${btc_c:,.0f}" if isinstance(btc_c, (int, float)) else "--"
        ma_str = f"${btc_ma:,.0f}" if isinstance(btc_ma, (int, float)) else "--"
        dist_str = f"{dist:+.1f}%" if isinstance(dist, (int, float)) else "--"
        lines.append(
            f"• IBIT 50MA (永不補血)：{ibit.get('status_label', '--')}（BTC {btc_str} vs {ma_str}, {dist_str}）"
        )

    rep = payload.get("health_report")
    if isinstance(rep, dict):
        st_raw = str(rep.get("overall_status", "unknown"))
        icon = {"green": "🟢", "yellow": "🟡", "red": "🔴"}.get(st_raw, "⚪")
        hy_bps = (rep.get("hy_oas") or {}).get("latest_bps")
        hy_txt = f"HY OAS {hy_bps}bps" if hy_bps is not None else "HY OAS --"
        red_items = rep.get("red_items") or []
        red_txt = f"｜紅線：{', '.join(str(x) for x in red_items)}" if red_items else ""
        lines.append(f"• 哨兵：{icon} {hy_txt}{red_txt}")

    return "\n".join(lines)


def send_telegram_if_configured(payload: dict, state_path: Path) -> dict:
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    if not token or not chat_id:
        return {"ok": True, "skipped": True, "reason": "TG_BOT_TOKEN or TG_CHAT_ID not set"}

    msg = format_telegram_summary(payload)
    sig_obj = {
        "asof": payload.get("asof"),
        "us_final": ((payload.get("scheme_c") or {}).get("us") or {}).get("final_target_lev"),
        "tw_final": ((payload.get("scheme_c") or {}).get("tw") or {}).get("final_target_lev"),
        "sv_scale": (payload.get("semivol") or {}).get("active_scale"),
        "cta": [
            (x.get("signal_ticker"), x.get("active_total_weight"))
            for x in ((payload.get("cta") or {}).get("legs") or [])
        ],
        "ibit_on": (payload.get("ibit_satellite") or {}).get("active_signal_on"),
        "items": (payload.get("global_status") or {}).get("items") or [],
    }
    sig_hash = hashlib.sha256(json.dumps(sig_obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    if state_path.exists():
        try:
            old = json.loads(state_path.read_text(encoding="utf-8"))
            if old.get("sig_hash") == sig_hash:
                return {"ok": True, "dedup_skipped": True, "delivered": False}
        except Exception:
            pass

    body = json.dumps({
        "chat_id": chat_id,
        "text": msg,
        "disable_web_page_preview": True,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        if res.get("ok"):
            write_json_atomic(state_path, {"sig_hash": sig_hash, "sent_at": payload.get("generated_at")})
            return {"ok": True, "delivered": True}
        return {"ok": False, "error": res}
    except urllib.error.URLError as exc:
        return {"ok": False, "error": str(exc)}


def build_static(notify: bool = False) -> dict:
    from app import compute_full_dashboard

    payload = compute_full_dashboard(refresh_live=True)
    # Also attach latest health_report; run dry-run sentinel automatically when missing
    for hp in (DASHBOARD_DIR / "cache" / "last_health_report.json", DIST_DIR / "health_report.json"):
        if hp.exists():
            try:
                payload["health_report"] = json.loads(hp.read_text(encoding="utf-8"))
                break
            except Exception:
                pass
    if payload.get("health_report") is None:
        try:
            from health_check import run_health_check
            payload["health_report"] = run_health_check(mode="dry-run", dashboard_payload=payload)
        except Exception as exc:
            print(f"⚠️ 體制哨兵建置期略過: {exc}")
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    json_path = DIST_DIR / "api_multi_engine.json"
    write_json_atomic(json_path, payload)
    print(f"✅ 已輸出靜態資料: {json_path}")

    static_src = DASHBOARD_DIR / "static"
    static_dst = DIST_DIR / "static"
    shutil.copytree(static_src, static_dst, dirs_exist_ok=True)
    print(f"✅ 已複製靜態資源: {static_dst}")

    html_src = (DASHBOARD_DIR / "templates" / "index.html").read_text(encoding="utf-8")
    html_out = html_src.replace('href="/static/', 'href="./static/').replace('src="/static/', 'src="./static/')
    tmp_html = DIST_DIR / "index.html.tmp"
    tmp_html.write_text(html_out, encoding="utf-8")
    os.replace(tmp_html, DIST_DIR / "index.html")
    (DIST_DIR / ".nojekyll").write_text("", encoding="utf-8")
    print(f"✅ 已輸出靜態網頁: {DIST_DIR / 'index.html'}")

    if notify:
        res = send_telegram_if_configured(payload, DIST_DIR / "notify_state.json")
        print(f"📣 Telegram 通知狀態: {res}")
    return payload


def notify_from_dist() -> dict:
    json_path = DIST_DIR / "api_multi_engine.json"
    if not json_path.exists():
        raise FileNotFoundError(f"Missing {json_path}; run --build-only first")
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    res = send_telegram_if_configured(payload, DIST_DIR / "notify_state.json")
    print(f"📣 Telegram 通知狀態: {res}")
    return res


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build static Multi-Engine dashboard & send Telegram alert")
    parser.add_argument("--build-only", action="store_true", help="Build dist/ without sending Telegram")
    parser.add_argument("--notify-only", action="store_true", help="Send Telegram from existing dist/ JSON")
    args = parser.parse_args()

    if args.notify_only:
        notify_from_dist()
    elif args.build_only:
        build_static(notify=False)
    else:
        build_static(notify=True)
