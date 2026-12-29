#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""美国流动性与信用风险每日监控（100% 免费官方源：FRED IPv4 + 财政部 Fiscal Data + 纽约联储 Markets API）。

相比原 Excel 监控表的核心优化：
1. 动态相对走廊阈值（不再写死某月 3.90%/4.00%）：以 SOFR - IORB (bp) 与 SRF 动用余额判断松紧。
2. 每日自动计算 Fed 净流动性 = WALCL - TGA - ON RRP（万亿美元）及周/月变动。
3. 财政部 DTS API 直接拉取**每日** TGA 收盘余额（不再苦等每周四 H.4.1）。
4. 自动补齐原表“待补充”的 Moody's Baa−10Y 利差（BAA10Y），并以免费日频代理显式标注两项彭博付费指标：
   - CCC & Lower OAS（代理 CMBS BBB-OAS 边缘信用）
   - SOFR-EFFR + STLFSI4（代理 FRA-OIS 银行间压力）
5. 五段式传导链自动定级（正常 ok / 预警 warn / 警报 alert）+ 180 日对齐历史序列。
"""
from __future__ import annotations

import json
import subprocess
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from src.common.tz import sh_timestamp, sh_today, sh_today_str

OUT_DIR = REPO_ROOT / "data" / "liquidity"
US_DIR = OUT_DIR / "us"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0"

FRED_SERIES = [
    "WALCL", "WTREGEN", "WRESBAL", "RRPONTSYD", "RPONTSYD",
    "DFEDTARU", "DFEDTARL", "IORB", "SOFR", "EFFR", "TGCRRATE",
    "RIFSPPNA2P2D30NB", "RIFSPPNAAD30NB", "RIFSPPAAAD30NB", "DGS1MO", "DGS3MO",
    "BAMLC0A0CM", "BAMLC0A4CBBB", "BAA10Y", "BAMLH0A0HYM2", "BAMLH0A3HYC",
    "DGS10", "DGS2", "T10Y2Y", "STLFSI4", "NFCI", "VIXCLS",
]


def _fetch_fred_csv(sid: str, cosd: str) -> list[tuple[str, float]]:
    """Fetch FRED CSV forcing IPv4 via curl without spoofed UA (Akamai resets HTTP/2 streams on fake Chrome UA)."""
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={cosd}"
    txt = ""
    try:
        p = subprocess.run(
            ["curl", "-4", "--http1.1", "--retry", "2", "--retry-delay", "1", "-sS", "-m", "15", url],
            capture_output=True, text=True, timeout=25,
        )
        if p.returncode == 0 and p.stdout:
            txt = p.stdout
    except Exception:
        pass
    if not txt:
        with urllib.request.urlopen(url, timeout=15) as r:
            txt = r.read().decode("utf-8", "ignore")
    lines = [x.strip() for x in txt.splitlines() if x.strip()]
    if not lines or not lines[0].lower().startswith(("observation_date,", "date,")):
        return []
    out: list[tuple[str, float]] = []
    for ln in lines[1:]:
        parts = ln.split(",", 1)
        if len(parts) != 2 or parts[1] in ("", "."):
            continue
        try:
            out.append((parts[0][:10], float(parts[1])))
        except ValueError:
            continue
    return out


def _fetch_json(url: str, timeout: int = 12) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def _latest(series: list[tuple[str, float]]) -> tuple[str | None, float | None]:
    if not series:
        return None, None
    return series[-1][0], series[-1][1]


def _delta(series: list[tuple[str, float]], steps: int = 1) -> float | None:
    if len(series) <= steps:
        return None
    return series[-1][1] - series[-1 - steps][1]


def _lookup_le(series_map: dict[str, float], sorted_dates: list[str], dt: str) -> float | None:
    """Return latest value with date <= dt."""
    val = None
    for d in sorted_dates:
        if d <= dt:
            val = series_map[d]
        else:
            break
    return val


def classify_corridor(sofr: float | None, iorb: float | None, srf_rate: float | None, srf_bal_b: float | None) -> str:
    """Dynamic corridor status: SOFR vs IORB and SRF activation."""
    if sofr is None or iorb is None:
        return "na"
    diff_bp = (sofr - iorb) * 100.0
    srf_gap_bp = ((srf_rate - iorb) * 100.0) if srf_rate is not None else 10.0
    if (srf_bal_b is not None and srf_bal_b >= 50.0) or diff_bp >= srf_gap_bp:
        return "alert"
    if (srf_bal_b is not None and srf_bal_b > 0.0) or diff_bp > 0.0:
        return "warn"
    return "ok"


def _status_high_bad(val: float | None, warn_th: float, alert_th: float) -> str:
    if val is None:
        return "na"
    if val >= alert_th:
        return "alert"
    if val >= warn_th:
        return "warn"
    return "ok"


def _status_low_bad(val: float | None, warn_th: float, alert_th: float) -> str:
    if val is None:
        return "na"
    if val <= alert_th:
        return "alert"
    if val <= warn_th:
        return "warn"
    return "ok"


def _worst(statuses: list[str]) -> str:
    valid = [s for s in statuses if s in ("ok", "warn", "alert")]
    if not valid:
        return "na"
    if "alert" in valid:
        return "alert"
    if "warn" in valid:
        return "warn"
    return "ok"


def run() -> dict[str, Any]:
    US_DIR.mkdir(parents=True, exist_ok=True)
    today_s = sh_today_str()
    cosd = (sh_today() - timedelta(days=400)).isoformat()
    health: dict[str, str] = {}

    fred: dict[str, list[tuple[str, float]]] = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {sid: ex.submit(_fetch_fred_csv, sid, cosd) for sid in FRED_SERIES}
        for sid, fut in futs.items():
            try:
                rows = fut.result()
                fred[sid] = rows
                health[f"fred_{sid}"] = "ok" if rows else "empty"
            except Exception as e:
                fred[sid] = []
                health[f"fred_{sid}"] = f"err:{type(e).__name__}"

    # US Treasury daily TGA Closing Balance (millions USD -> trillions)
    tga_daily: list[tuple[str, float]] = []
    try:
        url = (
            "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/dts/"
            "operating_cash_balance?filter=account_type:eq:Treasury%20General%20Account%20(TGA)%20Closing%20Balance"
            "&sort=-record_date&page[size]=45"
        )
        d = _fetch_json(url)
        rows = []
        for x in d.get("data", []):
            dt = str(x.get("record_date", ""))[:10]
            raw = x.get("open_today_bal")
            if raw in (None, "null", ""):
                raw = x.get("close_today_bal")
            if raw in (None, "null", ""):
                continue
            try:
                rows.append((dt, float(raw) / 1e6))  # millions -> trillions
            except ValueError:
                continue
        tga_daily = sorted(set(rows))
        health["treasury_tga_daily"] = "ok" if tga_daily else "empty"
    except Exception as e:
        health["treasury_tga_daily"] = f"err:{type(e).__name__}"

    # NY Fed Markets API (SOFR, SRF Repo, ON RRP)
    ny_sofr_d = ny_sofr_v = None
    ny_srf_d = ny_srf_b = ny_srf_rate = None
    ny_rrp_d = ny_rrp_b = ny_rrp_rate = None
    try:
        d = _fetch_json("https://markets.newyorkfed.org/api/rates/secured/sofr/last/10.json")
        rr = d.get("refRates") or []
        if rr:
            ny_sofr_d = rr[0].get("effectiveDate")
            ny_sofr_v = float(rr[0]["percentRate"])
        health["nyfed_sofr"] = "ok" if ny_sofr_v is not None else "empty"
    except Exception as e:
        health["nyfed_sofr"] = f"err:{type(e).__name__}"

    try:
        d = _fetch_json("https://markets.newyorkfed.org/api/rp/repo/all/results/last/10.json")
        ops = (d.get("repo") or {}).get("operations") or []
        # Pick most recent Repo operation
        for op in ops:
            if op.get("operationType") == "Repo":
                ny_srf_d = op.get("operationDate")
                ny_srf_b = float(op.get("totalAmtAccepted", 0) or 0) / 1e9  # dollars -> billions
                det = op.get("details") or []
                if det and det[0].get("percentOfferingRate") is not None:
                    ny_srf_rate = float(det[0]["percentOfferingRate"])
                break
        health["nyfed_srf"] = "ok" if ny_srf_d else "empty"
    except Exception as e:
        health["nyfed_srf"] = f"err:{type(e).__name__}"

    try:
        d = _fetch_json("https://markets.newyorkfed.org/api/rp/reverserepo/all/results/last/10.json")
        ops = (d.get("repo") or {}).get("operations") or []
        for op in ops:
            if op.get("operationType") == "Reverse Repo":
                ny_rrp_d = op.get("operationDate")
                ny_rrp_b = float(op.get("totalAmtAccepted", 0) or 0) / 1e9
                det = op.get("details") or []
                if det and det[0].get("percentAwardRate") is not None:
                    ny_rrp_rate = float(det[0]["percentAwardRate"])
                break
        health["nyfed_rrp"] = "ok" if ny_rrp_d else "empty"
    except Exception as e:
        health["nyfed_rrp"] = f"err:{type(e).__name__}"

    # Extract core values
    walcl_d, walcl_m = _latest(fred["WALCL"])
    walcl_t = walcl_m / 1e6 if walcl_m is not None else None
    res_d, res_m = _latest(fred["WRESBAL"])
    res_t = res_m / 1e6 if res_m is not None else None
    res_wow_b = (_delta(fred["WRESBAL"], 1) / 1e3) if _delta(fred["WRESBAL"], 1) is not None else None

    wt_d, wt_m = _latest(fred["WTREGEN"])
    wt_t = wt_m / 1e6 if wt_m is not None else None
    wt_wow_b = (_delta(fred["WTREGEN"], 1) / 1e3) if _delta(fred["WTREGEN"], 1) is not None else None
    wt_mom_b = (_delta(fred["WTREGEN"], 4) / 1e3) if _delta(fred["WTREGEN"], 4) is not None else None
    # Prefer daily Treasury TGA if fresher
    tga_d_daily, tga_t_daily = _latest(tga_daily)
    if tga_t_daily is not None and (wt_d is None or (tga_d_daily and tga_d_daily >= wt_d)):
        tga_d, tga_t, tga_src = tga_d_daily, tga_t_daily, "财政部DTS(日频)"
        tga_chg_txt = f"周变动 {wt_wow_b:+.0f}B" if wt_wow_b is not None else ""
    else:
        tga_d, tga_t, tga_src = wt_d, wt_t, "FRED WTREGEN(周频H.4.1)"
        tga_chg_txt = f"周变动 {wt_wow_b:+.0f}B" if wt_wow_b is not None else ""

    f_rrp_d, f_rrp_b = _latest(fred["RRPONTSYD"])
    if ny_rrp_b is not None and (f_rrp_d is None or (ny_rrp_d and ny_rrp_d >= f_rrp_d)):
        rrp_d, rrp_b, rrp_src = ny_rrp_d, ny_rrp_b, "NY Fed(日频)"
    else:
        rrp_d, rrp_b, rrp_src = f_rrp_d, f_rrp_b, "FRED RRPONTSYD"
    rrp_t = rrp_b / 1e3 if rrp_b is not None else None

    f_srf_d, f_srf_b = _latest(fred["RPONTSYD"])
    if ny_srf_b is not None and (f_srf_d is None or (ny_srf_d and ny_srf_d >= f_srf_d)):
        srf_bal_d, srf_bal_b, srf_src = ny_srf_d, ny_srf_b, "NY Fed Repo"
    else:
        srf_bal_d, srf_bal_b, srf_src = f_srf_d, f_srf_b, "FRED RPONTSYD"

    ffru_d, ffru = _latest(fred["DFEDTARU"])
    ffrl_d, ffrl = _latest(fred["DFEDTARL"])
    iorb_d, iorb = _latest(fred["IORB"])
    f_sofr_d, f_sofr = _latest(fred["SOFR"])
    if ny_sofr_v is not None and (f_sofr_d is None or (ny_sofr_d and ny_sofr_d >= f_sofr_d)):
        sofr_d, sofr, sofr_src = ny_sofr_d, ny_sofr_v, "NY Fed(日频)"
    else:
        sofr_d, sofr, sofr_src = f_sofr_d, f_sofr, "FRED SOFR"
    effr_d, effr = _latest(fred["EFFR"])
    srf_rate = ny_srf_rate if ny_srf_rate is not None else ffru
    sofr_iorb_bp = (sofr - iorb) * 100.0 if (sofr is not None and iorb is not None) else None
    sofr_effr_bp = (sofr - effr) * 100.0 if (sofr is not None and effr is not None) else None

    # Fed Net Liquidity = WALCL - TGA - ON RRP
    net_liq_t = (walcl_t - tga_t - rrp_t) if (walcl_t is not None and tga_t is not None and rrp_t is not None) else None

    # Build aligned ~180-day history (anchored on SOFR dates)
    walcl_m_map = {d: v / 1e6 for d, v in fred["WALCL"]}
    wt_m_map = {d: v / 1e6 for d, v in fred["WTREGEN"]}
    res_m_map = {d: v / 1e6 for d, v in fred["WRESBAL"]}
    rrp_m_map = {d: v / 1e3 for d, v in fred["RRPONTSYD"]}
    iorb_map = dict(fred["IORB"])
    ig_map = dict(fred["BAMLC0A0CM"])
    bbb_map = dict(fred["BAMLC0A4CBBB"])
    hy_map = dict(fred["BAMLH0A0HYM2"])
    ccc_map = dict(fred["BAMLH0A3HYC"])
    y10_map = dict(fred["DGS10"])
    w_dates, wt_dates, r_dates, rrp_dates = sorted(walcl_m_map), sorted(wt_m_map), sorted(res_m_map), sorted(rrp_m_map)
    i_dates = sorted(iorb_map)

    history: list[dict[str, Any]] = []
    for d, sv in fred["SOFR"][-180:]:
        wv = _lookup_le(walcl_m_map, w_dates, d)
        tv = _lookup_le(wt_m_map, wt_dates, d)
        rv = _lookup_le(res_m_map, r_dates, d)
        rrpv = _lookup_le(rrp_m_map, rrp_dates, d)
        iv = _lookup_le(iorb_map, i_dates, d)
        nl = (wv - tv - rrpv) if (wv is not None and tv is not None and rrpv is not None) else None
        history.append({
            "date": d,
            "net_liq_t": round(nl, 3) if nl is not None else None,
            "reserves_t": round(rv, 3) if rv is not None else None,
            "tga_t": round(tv, 3) if tv is not None else None,
            "rrp_t": round(rrpv, 3) if rrpv is not None else None,
            "sofr_iorb_bp": round((sv - iv) * 100.0, 1) if iv is not None else None,
            "ig_oas": ig_map.get(d),
            "bbb_oas": bbb_map.get(d),
            "hy_oas": hy_map.get(d),
            "ccc_oas": ccc_map.get(d),
            "us10y": y10_map.get(d),
        })
    net_liq_wow_b = None
    if len(history) > 5 and history[-1]["net_liq_t"] is not None and history[-6]["net_liq_t"] is not None:
        net_liq_wow_b = (history[-1]["net_liq_t"] - history[-6]["net_liq_t"]) * 1000.0

    # Commercial paper spreads (30D)
    a2p2_d, a2p2_r = _latest(fred["RIFSPPNA2P2D30NB"])
    aa_cp_d, aa_cp_r = _latest(fred["RIFSPPNAAD30NB"])
    abcp_d, abcp_r = _latest(fred["RIFSPPAAAD30NB"])
    a2p2_sp = (a2p2_r - aa_cp_r) if (a2p2_r is not None and aa_cp_r is not None) else None
    abcp_sp = (abcp_r - effr) if (abcp_r is not None and effr is not None) else None

    # Credit spreads & macro stress
    ig_d, ig = _latest(fred["BAMLC0A0CM"])
    bbb_d, bbb = _latest(fred["BAMLC0A4CBBB"])
    baa_d, baa = _latest(fred["BAA10Y"])
    hy_d, hy = _latest(fred["BAMLH0A0HYM2"])
    ccc_d, ccc = _latest(fred["BAMLH0A3HYC"])
    y10_d, y10 = _latest(fred["DGS10"])
    y2_d, y2 = _latest(fred["DGS2"])
    t102_d, t102 = _latest(fred["T10Y2Y"])
    stlf_d, stlf = _latest(fred["STLFSI4"])
    nfci_d, nfci = _latest(fred["NFCI"])
    vix_d, vix = _latest(fred["VIXCLS"])

    # Status per indicator
    st_tga = "alert" if (wt_mom_b is not None and wt_mom_b > 400 and (res_wow_b or 0) < 0) else (
        "warn" if (wt_wow_b is not None and wt_wow_b > 150) else ("ok" if tga_t is not None else "na")
    )
    st_res = _status_low_bad(res_t, 2.8, 2.5)
    st_rrp = _status_high_bad(rrp_t, 0.5, 1.0)
    st_srf_bal = "alert" if (srf_bal_b is not None and srf_bal_b > 50) else (
        "warn" if (srf_bal_b is not None and srf_bal_b > 0) else ("ok" if srf_bal_b is not None else "na")
    )
    st_sofr = classify_corridor(sofr, iorb, srf_rate, srf_bal_b)
    st_a2p2 = _status_high_bad(a2p2_sp, 0.5, 1.0)
    st_abcp = _status_high_bad(abcp_sp, 0.6, 1.2)
    st_ig = _status_high_bad(ig, 1.8, 2.5)
    st_bbb = _status_high_bad(bbb, 2.2, 3.2)
    st_baa = _status_high_bad(baa, 3.0, 4.0)
    st_hy = _status_high_bad(hy, 6.0, 8.0)
    st_ccc = _status_high_bad(ccc, 10.0, 14.0)
    if (sofr_effr_bp is not None and sofr_effr_bp > 30) or (stlf is not None and stlf > 1.0):
        st_bank = "alert"
    elif (sofr_effr_bp is not None and sofr_effr_bp > 15) or (stlf is not None and stlf > 0.5):
        st_bank = "warn"
    elif sofr_effr_bp is not None or stlf is not None:
        st_bank = "ok"
    else:
        st_bank = "na"

    stages = [
        {"id": 1, "name": "底层资金池", "status": _worst([st_tga, st_res, st_rrp])},
        {"id": 2, "name": "隔夜走廊", "status": _worst([st_sofr, st_srf_bal])},
        {"id": 3, "name": "商票短端", "status": _worst([st_a2p2, st_abcp])},
        {"id": 4, "name": "信用定价", "status": _worst([st_ig, st_bbb, st_baa, st_hy, st_ccc])},
        {"id": 5, "name": "银行间压力", "status": st_bank},
    ]
    overall = _worst([s["status"] for s in stages])
    overall_map = {"ok": "常态宽松/安全", "warn": "边际偏紧/潜伏预警", "alert": "危机级警报", "na": "数据不足"}
    warn_stages = [s["name"] for s in stages if s["status"] in ("warn", "alert")]
    summary = (
        f"Fed 净流动性 {net_liq_t:.2f}T（周变动 {net_liq_wow_b:+.0f}B）｜准备金 {res_t:.2f}T｜TGA {tga_t:.2f}T｜ON RRP {rrp_b:.1f}B。"
        if (net_liq_t is not None and net_liq_wow_b is not None and res_t is not None and tga_t is not None and rrp_b is not None)
        else "底层流动性部分指标待刷新。"
    )
    if sofr_iorb_bp is not None:
        summary += f" SOFR 相对 IORB {sofr_iorb_bp:+.0f}bp（SRF 余额 {srf_bal_b or 0:.1f}B）。"
    if warn_stages:
        summary += f" 关注预警环节：{'、'.join(warn_stages)}。"
    else:
        summary += " 五段传导链均在正常区间。"

    indicators = [
        {"stage": 1, "code": "NET_LIQ", "name": "Fed 净流动性", "value": f"{net_liq_t:.3f} 万亿$" if net_liq_t is not None else "-", "change": f"周 {net_liq_wow_b:+.0f}B" if net_liq_wow_b is not None else "-", "status": st_res, "threshold": "WALCL − TGA − ON RRP", "date": walcl_d or "-", "source": "FRED 计算"},
        {"stage": 1, "code": "TGA", "name": "TGA 财政部一般账户", "value": f"{tga_t:.3f} 万亿$" if tga_t is not None else "-", "change": tga_chg_txt or "-", "status": st_tga, "threshold": "正常 0.5-0.9T；周增>150B 预警", "date": tga_d or "-", "source": tga_src},
        {"stage": 1, "code": "RESERVES", "name": "银行准备金余额", "value": f"{res_t:.3f} 万亿$" if res_t is not None else "-", "change": f"周 {res_wow_b:+.0f}B" if res_wow_b is not None else "-", "status": st_res, "threshold": "正常≥2.8T；<2.8T 预警；<2.5T 警报", "date": res_d or "-", "source": "FRED WRESBAL(H.4.1)"},
        {"stage": 1, "code": "ON_RRP", "name": "ON RRP 隔夜逆回购", "value": f"{rrp_b:.1f} B$" if rrp_b is not None else "-", "change": f"{rrp_t:.3f}T" if rrp_t is not None else "-", "status": st_rrp, "threshold": "低位0-0.3T；>0.5T 避险预警", "date": rrp_d or "-", "source": rrp_src},
        {"stage": 2, "code": "SRF_BAL", "name": "SRF 常备回购余额", "value": f"{srf_bal_b:.1f} B$" if srf_bal_b is not None else "-", "change": f"操作利率 {srf_rate:.2f}%" if srf_rate is not None else "-", "status": st_srf_bal, "threshold": "正常=0；>0 预警；>50B 警报", "date": srf_bal_d or "-", "source": srf_src},
        {"stage": 2, "code": "CORRIDOR", "name": "利率走廊 (FFR/IORB)", "value": f"{ffrl:.2f}-{ffru:.2f}% / {iorb:.2f}%" if (ffrl is not None and ffru is not None and iorb is not None) else "-", "change": f"EFFR {effr:.2f}%" if effr is not None else "-", "status": "ok" if iorb is not None else "na", "threshold": "动态走廊锚（替代写死数值）", "date": iorb_d or "-", "source": "FRED DFEDTAR/IORB"},
        {"stage": 2, "code": "SOFR", "name": "SOFR − IORB 利差", "value": f"{sofr:.2f}% ({sofr_iorb_bp:+.0f}bp)" if (sofr is not None and sofr_iorb_bp is not None) else "-", "change": f"日Δ {_delta(fred['SOFR'], 1)*100:+.0f}bp" if _delta(fred["SOFR"], 1) is not None else "-", "status": st_sofr, "threshold": "≤0bp 正常；>0bp 一级预警；触及SRF 二级警报", "date": sofr_d or "-", "source": sofr_src},
        {"stage": 3, "code": "A2P2_CP", "name": "30D A2/P2 商票利差", "value": f"{a2p2_sp:+.2f}%" if a2p2_sp is not None else "-", "change": f"利率 {a2p2_r:.2f}% vs AA {aa_cp_r:.2f}%" if (a2p2_r is not None and aa_cp_r is not None) else "-", "status": st_a2p2, "threshold": "≤0.30% 正常；>0.50% 预警；>1.00% 警报", "date": a2p2_d or "-", "source": "FRED A2P2−AA CP"},
        {"stage": 3, "code": "ABCP_30D", "name": "30D ABCP 利差 (AACPI)", "value": f"{abcp_sp:+.2f}%" if abcp_sp is not None else "-", "change": f"利率 {abcp_r:.2f}% vs EFFR" if abcp_r is not None else "-", "status": st_abcp, "threshold": "≤0.50% 正常；>0.60% 预警；>1.20% 警报", "date": abcp_d or "-", "source": "FRED ABCP−EFFR"},
        {"stage": 4, "code": "IG_OAS", "name": "IG OAS 投资级利差", "value": f"{ig:.2f}%" if ig is not None else "-", "change": f"日Δ {_delta(fred['BAMLC0A0CM'], 1)*100:+.0f}bp" if _delta(fred["BAMLC0A0CM"], 1) is not None else "-", "status": st_ig, "threshold": "1.0-1.6% 正常；>1.8% 预警；>2.5% 警报", "date": ig_d or "-", "source": "FRED BAMLC0A0CM"},
        {"stage": 4, "code": "BBB_OAS", "name": "BBB OAS 投资级最低档", "value": f"{bbb:.2f}%" if bbb is not None else "-", "change": f"日Δ {_delta(fred['BAMLC0A4CBBB'], 1)*100:+.0f}bp" if _delta(fred["BAMLC0A4CBBB"], 1) is not None else "-", "status": st_bbb, "threshold": "<2.2% 正常；>2.2% 预警；>3.2% 警报", "date": bbb_d or "-", "source": "FRED BAMLC0A4CBBB"},
        {"stage": 4, "code": "BAA10Y", "name": "Moody's Baa−10Y（已补齐）", "value": f"{baa:.2f}%" if baa is not None else "-", "change": f"日Δ {_delta(fred['BAA10Y'], 1)*100:+.0f}bp" if _delta(fred["BAA10Y"], 1) is not None else "-", "status": st_baa, "threshold": "1.5-2.5% 正常；>3.0% 预警；>4.0% 警报", "date": baa_d or "-", "source": "FRED BAA10Y"},
        {"stage": 4, "code": "HY_OAS", "name": "HY OAS 高收益债利差", "value": f"{hy:.2f}%" if hy is not None else "-", "change": f"日Δ {_delta(fred['BAMLH0A0HYM2'], 1)*100:+.0f}bp" if _delta(fred["BAMLH0A0HYM2"], 1) is not None else "-", "status": st_hy, "threshold": "3.0-5.0% 正常；>6.0% 预警；>8.0% 警报", "date": hy_d or "-", "source": "FRED BAMLH0A0HYM2"},
        {"stage": 4, "code": "CCC_OAS", "name": "CCC OAS [代理 CMBS BBB]", "value": f"{ccc:.2f}%" if ccc is not None else "-", "change": f"日Δ {_delta(fred['BAMLH0A3HYC'], 1)*100:+.0f}bp" if _delta(fred["BAMLH0A3HYC"], 1) is not None else "-", "status": st_ccc, "threshold": "<10% 正常；≥10% 预警；≥14% 警报", "date": ccc_d or "-", "source": "FRED BAMLH0A3HYC(免费代理)"},
        {"stage": 5, "code": "BANK_STRESS", "name": "SOFR−EFFR & STLFSI4 [代理 FRA-OIS]", "value": f"{sofr_effr_bp:+.0f}bp / {stlf:+.2f}" if (sofr_effr_bp is not None and stlf is not None) else "-", "change": f"NFCI {nfci:+.2f}" if nfci is not None else "-", "status": st_bank, "threshold": "≤10bp且<0正常；>15bp或>0.5预警", "date": stlf_d or sofr_d or "-", "source": "FRED(免费代理)"},
        {"stage": 5, "code": "US_CURVE", "name": "美债 10Y / 10Y−2Y / VIX", "value": f"{y10:.2f}% / {t102:+.2f}%" if (y10 is not None and t102 is not None) else "-", "change": f"VIX {vix:.1f}" if vix is not None else "-", "status": _status_high_bad(vix, 25.0, 35.0), "threshold": "VIX<25 正常；>25 预警；>35 警报", "date": y10_d or "-", "source": "FRED DGS10/T10Y2Y/VIX"},
    ]

    payload = {
        "date": today_s,
        "data_date": sofr_d or tga_d or y10_d,
        "generated_at": sh_timestamp(),
        "overall_status": overall,
        "overall_label": overall_map[overall],
        "summary": summary,
        "key": {
            "net_liq_t": round(net_liq_t, 3) if net_liq_t is not None else None,
            "net_liq_wow_b": round(net_liq_wow_b, 1) if net_liq_wow_b is not None else None,
            "reserves_t": round(res_t, 3) if res_t is not None else None,
            "tga_t": round(tga_t, 3) if tga_t is not None else None,
            "rrp_b": round(rrp_b, 1) if rrp_b is not None else None,
            "srf_b": round(srf_bal_b, 1) if srf_bal_b is not None else None,
            "sofr": sofr,
            "iorb": iorb,
            "sofr_iorb_bp": round(sofr_iorb_bp, 1) if sofr_iorb_bp is not None else None,
            "ig_oas": ig,
            "bbb_oas": bbb,
            "baa10y": baa,
            "hy_oas": hy,
            "ccc_oas": ccc,
            "us10y": y10,
            "us2y": y2,
            "t10y2y": t102,
            "vix": vix,
            "stlfsi4": stlf,
            "nfci": nfci,
        },
        "stages": stages,
        "indicators": indicators,
        "data_health": health,
    }

    with open(US_DIR / f"{today_s}.json", "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    with open(US_DIR / "latest.json", "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    with open(OUT_DIR / "us_history.json", "w", encoding="utf-8") as fp:
        json.dump(history, fp, ensure_ascii=False)

    print(
        f"[us_liquidity] {today_s} (data={payload['data_date']}) | {overall_map[overall]} | "
        f"NetLiq={payload['key']['net_liq_t']}T | SOFR-IORB={payload['key']['sofr_iorb_bp']}bp | "
        f"HY={hy}% | Baa10Y={baa}% | VIX={vix}"
    )
    return payload


if __name__ == "__main__":
    run()
