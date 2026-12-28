"""Futures Rollover Calendar Radar for all 5 live contracts: TMF/TX, MNQ, 1OZ, MCL, 10Y."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Dict, List
from zoneinfo import ZoneInfo

from .cta_engine import is_us_market_holiday


MONTH_CODES = {
    1: "F", 2: "G", 3: "H", 4: "J", 5: "K", 6: "M",
    7: "N", 8: "Q", 9: "U", 10: "V", 11: "X", 12: "Z",
}
MONTH_ABBR = {
    1: "JAN", 2: "FEB", 3: "MAR", 4: "APR", 5: "MAY", 6: "JUN",
    7: "JUL", 8: "AUG", 9: "SEP", 10: "OCT", 11: "NOV", 12: "DEC",
}
QUARTER_MONTHS = (3, 6, 9, 12)
MGC_EVEN_MONTHS = (2, 4, 6, 8, 10, 12)


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    d = date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + timedelta(days=offset + 7 * (nth - 1))


def _last_business_day(year: int, month: int) -> date:
    if month == 12:
        d = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        d = date(year, month + 1, 1) - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _is_us_biz_day(d: date) -> bool:
    return d.weekday() < 5 and not is_us_market_holiday(d)


def _last_us_business_day(year: int, month: int) -> date:
    if month == 12:
        d = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        d = date(year, month + 1, 1) - timedelta(days=1)
    while not _is_us_biz_day(d):
        d -= timedelta(days=1)
    return d


def _sub_us_business_days(d: date, n: int) -> date:
    cur = d
    left = n
    while left > 0:
        cur -= timedelta(days=1)
        if _is_us_biz_day(cur):
            left -= 1
    return cur


def _next_ym(year: int, month: int, valid_months) -> tuple[int, int]:
    for m in valid_months:
        if m > month:
            return year, m
    return year + 1, valid_months[0]


def _prev_ym(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _format_code(prefix: str, year: int, month: int) -> str:
    return f"{prefix}{MONTH_CODES[month]}{str(year)[-1]}"


def _format_ibkr(prefix: str, year: int, month: int) -> str:
    return f"{prefix} {MONTH_ABBR[month]}{str(year)[-2:]}"


def _classify_phase(days_left: int, watch_days: int, roll_days: int) -> tuple[str, str, str]:
    if days_left <= 1:
        return "deadline", "bear", f"🚨 倒數 {days_left} 天！立即轉倉"
    if days_left <= roll_days:
        return "go", "bull", f"🎯 轉倉觀察窗 (餘 {days_left} 天)"
    if days_left <= watch_days:
        return "watch", "warning", f"📋 留意遠月價差 (餘 {days_left} 天)"
    return "hold", "neutral", f"⚪ 安心持有 (餘 {days_left} 天)"


def compute_all_rollovers(today_tw: date | None = None, today_us: date | None = None) -> List[dict]:
    """Compute rollover deadlines for TMF/TX, MNQ, 1OZ, MCL, 10Y."""
    if today_tw is None:
        today_tw = datetime.now(ZoneInfo("Asia/Taipei")).date()
    if today_us is None:
        today_us = datetime.now(ZoneInfo("America/New_York")).date()

    cards: List[dict] = []

    # 1. 台指期 TX / TMF (每月第 3 個星期三)
    tw_y, tw_m = today_tw.year, today_tw.month
    tw_exp = _nth_weekday(tw_y, tw_m, weekday=2, nth=3)
    if today_tw > tw_exp:
        tw_y, tw_m = (tw_y + 1, 1) if tw_m == 12 else (tw_y, tw_m + 1)
        tw_exp = _nth_weekday(tw_y, tw_m, weekday=2, nth=3)
    ny, nm = (tw_y + 1, 1) if tw_m == 12 else (tw_y, tw_m + 1)
    tw_left = (tw_exp - today_tw).days
    phase, cls, badge = _classify_phase(tw_left, watch_days=8, roll_days=5)
    tw_front_ibkr = f"{tw_y}{tw_m:02d} ({tw_m}月)"
    tw_next_ibkr = f"{ny}{nm:02d} ({nm}月)"
    cards.append({
        "symbol": "TMF / TX",
        "name": "微台指 / 台指期",
        "market": "TW",
        "asof_date": today_tw.strftime("%Y-%m-%d"),
        "contract_pair": f"{tw_y}{tw_m:02d} ➔ {ny}{nm:02d}",
        "ibkr_front": tw_front_ibkr,
        "ibkr_next": tw_next_ibkr,
        "ibkr_pair": f"{tw_front_ibkr} ➔ {tw_next_ibkr}",
        "deadline_label": "最後結算日 (13:30 收盤)",
        "deadline_date": tw_exp.strftime("%Y-%m-%d"),
        "days_left": tw_left,
        "phase": phase,
        "status_class": cls,
        "badge": badge,
        "note": "每月第3個週三結算，結算前3~5天觀察跨月逆/正價差，用價差單換月。",
    })

    # 2. 那指期 MNQ / NQ (3/6/9/12 第 3 個星期五)
    us_qm = next((m for m in QUARTER_MONTHS if m >= today_us.month), 3)
    us_qy = today_us.year if us_qm >= today_us.month else today_us.year + 1
    nq_exp = _nth_weekday(us_qy, us_qm, weekday=4, nth=3)
    if today_us > nq_exp:
        us_qy, us_qm = _next_ym(us_qy, us_qm, QUARTER_MONTHS)
        nq_exp = _nth_weekday(us_qy, us_qm, weekday=4, nth=3)
    nq_ny, nq_nm = _next_ym(us_qy, us_qm, QUARTER_MONTHS)
    nq_left = (nq_exp - today_us).days
    phase, cls, badge = _classify_phase(nq_left, watch_days=14, roll_days=8)
    mnq_front_ibkr = _format_ibkr("MNQ", us_qy, us_qm)
    mnq_next_ibkr = _format_ibkr("MNQ", nq_ny, nq_nm)
    cards.append({
        "symbol": "MNQ / NQ",
        "name": "微那指 / 那指期",
        "market": "US",
        "asof_date": today_us.strftime("%Y-%m-%d"),
        "contract_pair": f"{_format_code('MNQ', us_qy, us_qm)} ➔ {_format_code('MNQ', nq_ny, nq_nm)}",
        "ibkr_front": mnq_front_ibkr,
        "ibkr_next": mnq_next_ibkr,
        "ibkr_pair": f"{mnq_front_ibkr} ➔ {mnq_next_ibkr}",
        "deadline_label": "結算日 (09:30 ET 開盤)",
        "deadline_date": nq_exp.strftime("%Y-%m-%d"),
        "days_left": nq_left,
        "phase": phase,
        "status_class": cls,
        "badge": badge,
        "note": "季合約（3/6/9/12），務必於結算前週四收盤前用 Calendar Spread 換季。",
    })

    # 3. 1盎司微黃金 1OZ (偶數主力月 Feb/Apr/Jun/Aug/Oct/Dec，現金結算，最後交易日為合約月前一個月倒數第 3 個美股營業日)
    g1oz_y, g1oz_m = today_us.year, next((m for m in MGC_EVEN_MONTHS if m >= today_us.month), 2)
    while True:
        py, pm = _prev_ym(g1oz_y, g1oz_m)
        g1oz_exp = _sub_us_business_days(_last_us_business_day(py, pm), 2)
        if today_us <= g1oz_exp:
            break
        g1oz_y, g1oz_m = _next_ym(g1oz_y, g1oz_m, MGC_EVEN_MONTHS)
    g1oz_ny, g1oz_nm = _next_ym(g1oz_y, g1oz_m, MGC_EVEN_MONTHS)
    g1oz_left = (g1oz_exp - today_us).days
    phase, cls, badge = _classify_phase(g1oz_left, watch_days=12, roll_days=7)
    g1oz_front_ibkr = _format_ibkr("1OZ", g1oz_y, g1oz_m)
    g1oz_next_ibkr = _format_ibkr("1OZ", g1oz_ny, g1oz_nm)
    cards.append({
        "symbol": "1OZ",
        "name": "1盎司微黃金期貨",
        "market": "US",
        "asof_date": today_us.strftime("%Y-%m-%d"),
        "contract_pair": f"{_format_code('1OZ', g1oz_y, g1oz_m)} ➔ {_format_code('1OZ', g1oz_ny, g1oz_nm)}",
        "ibkr_front": g1oz_front_ibkr,
        "ibkr_next": g1oz_next_ibkr,
        "ibkr_pair": f"{g1oz_front_ibkr} ➔ {g1oz_next_ibkr}",
        "deadline_label": "最後交易日 (現金結算)",
        "deadline_date": g1oz_exp.strftime("%Y-%m-%d"),
        "days_left": g1oz_left,
        "phase": phase,
        "status_class": cls,
        "badge": badge,
        "note": "偶數主力月（2/4/6/8/10/12），於合約月前一個月倒數第3個美股營業日現金結算（例：1OZ FEB27 於 1/27 到期），無實物交割風險；提前 3～5 天換月。",
    })

    # 4. 微輕原油 MCL (近月結算為交割月前月 25 日—若非美股營業日則往前順延至最近營業日—再往前第 3 個營業日)
    mcl_y, mcl_m = today_us.year, today_us.month
    while True:
        py, pm = _prev_ym(mcl_y, mcl_m)
        anchor = date(py, pm, 25)
        while not _is_us_biz_day(anchor):
            anchor -= timedelta(days=1)
        mcl_exp = _sub_us_business_days(anchor, 3)
        if today_us <= mcl_exp:
            break
        mcl_y, mcl_m = (mcl_y + 1, 1) if mcl_m == 12 else (mcl_y, mcl_m + 1)
    mcl_ny, mcl_nm = (mcl_y + 1, 1) if mcl_m == 12 else (mcl_y, mcl_m + 1)
    mcl_left = (mcl_exp - today_us).days
    phase, cls, badge = _classify_phase(mcl_left, watch_days=10, roll_days=5)
    mcl_front_ibkr = _format_ibkr("MCL", mcl_y, mcl_m)
    mcl_next_ibkr = _format_ibkr("MCL", mcl_ny, mcl_nm)
    cards.append({
        "symbol": "MCL",
        "name": "微輕原油期貨",
        "market": "US",
        "asof_date": today_us.strftime("%Y-%m-%d"),
        "contract_pair": f"{_format_code('MCL', mcl_y, mcl_m)} ➔ {_format_code('MCL', mcl_ny, mcl_nm)}",
        "ibkr_front": mcl_front_ibkr,
        "ibkr_next": mcl_next_ibkr,
        "ibkr_pair": f"{mcl_front_ibkr} ➔ {mcl_next_ibkr}",
        "deadline_label": "最後交易日 (每月)",
        "deadline_date": mcl_exp.strftime("%Y-%m-%d"),
        "days_left": mcl_left,
        "phase": phase,
        "status_class": cls,
        "badge": badge,
        "note": "原油為每月換約且流動性提前移至次月，建議在到期前 5～7 天即轉倉（實際以 IBKR 到期日為準）。",
    })

    # 5. 微 10 年美債殖利率 10Y (每月現金結算，最後交易日為該月最後美股營業日)
    y10_y, y10_m = today_us.year, today_us.month
    while True:
        y10_exp = _last_us_business_day(y10_y, y10_m)
        if today_us <= y10_exp:
            break
        y10_y, y10_m = (y10_y + 1, 1) if y10_m == 12 else (y10_y, y10_m + 1)
    y10_ny, y10_nm = (y10_y + 1, 1) if y10_m == 12 else (y10_y, y10_m + 1)
    y10_left = (y10_exp - today_us).days
    phase, cls, badge = _classify_phase(y10_left, watch_days=7, roll_days=4)
    y10_front_ibkr = _format_ibkr("10Y", y10_y, y10_m)
    y10_next_ibkr = _format_ibkr("10Y", y10_ny, y10_nm)
    cards.append({
        "symbol": "10Y",
        "name": "微10年美債殖利率期貨",
        "market": "US",
        "asof_date": today_us.strftime("%Y-%m-%d"),
        "contract_pair": f"{_format_code('10Y', y10_y, y10_m)} ➔ {_format_code('10Y', y10_ny, y10_nm)}",
        "ibkr_front": y10_front_ibkr,
        "ibkr_next": y10_next_ibkr,
        "ibkr_pair": f"{y10_front_ibkr} ➔ {y10_next_ibkr}",
        "deadline_label": "最後交易日 (每月現金結算)",
        "deadline_date": y10_exp.strftime("%Y-%m-%d"),
        "days_left": y10_left,
        "phase": phase,
        "status_class": cls,
        "badge": badge,
        "note": "每月合約、現金結算無 FND 風險，提前 3～5 天換月。⚠️ 報價為殖利率，下單方向與美債價格完全相反！",
    })

    return cards
