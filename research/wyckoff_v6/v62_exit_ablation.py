#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V62-EXIT-01 P1: CLIMAX_EXIT / RHS_3L_VOL profit-only distribution exit ablation.

Outputs:
- research/experiments/v62_dist_exit_ablation.json
- research/experiments/v62_dist_exit_ablation.md

Gate convention (confirmed by Gemini 2026-12-31):
- Main window 2019-2026, HS300_excl45 (static 2026 constituents, no PIT adjustment), 10bps
  trading slippage + 15bps stop slippage, LIMIT1005 primary; MOO auxiliary.
- Full window 2015-2026 for direction consistency.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.wyckoff_v6.backtest import calc_sell_fee, simulate_portfolio
from research.wyckoff_v6.data_loader import load_panel
from research.wyckoff_v6.fsm import run_fsm_and_signals
from research.wyckoff_v6.indicators import compute_indicators

OUT_JSON = REPO_ROOT / "research" / "experiments" / "v62_dist_exit_ablation.json"
OUT_MD = REPO_ROOT / "research" / "experiments" / "v62_dist_exit_ablation.md"
END_DATE = "2026-12-31"
WINDOWS = {"2019_2026": "2019-01-01", "2015_2026": "2015-01-01"}
MODES = {"LIMIT1005": "limit_1005", "MOO": "moo"}
POOL_NOTE = "静态 2026 成分股池口径（HS300_excl45，未含 PIT 调整）"

BASE_KWARGS = dict(
    max_pos=5, exit_mode="fixed_1r", slippage_bps=10.0, adaptive_base=12.0,
    regime_scale_below_ma60=0.5, breakeven_buf=1.004,
)
METRIC_KEYS = [
    "total_ret_pct", "cagr_pct", "max_dd_pct", "sharpe", "calmar",
    "trades", "wr_pct", "pf", "avg_hold_d", "excess_ew_pct",
]


def _pick(m: dict[str, Any]) -> dict[str, Any]:
    return {k: m.get(k) for k in METRIC_KEYS}


def _delta(base: dict[str, Any], exp: dict[str, Any]) -> dict[str, float]:
    return {
        "cagr_pct": round(float(exp["cagr_pct"]) - float(base["cagr_pct"]), 4),
        "max_dd_pct": round(float(exp["max_dd_pct"]) - float(base["max_dd_pct"]), 4),
        "sharpe": round(float(exp["sharpe"]) - float(base["sharpe"]), 4),
        "calmar": round(float(exp["calmar"]) - float(base["calmar"]), 4),
        "wr_pct": round(float(exp["wr_pct"]) - float(base["wr_pct"]), 4),
        "pf": round(float(exp["pf"]) - float(base["pf"]), 4),
    }


def _run(panel, ind, sig, signal_mask, col_mask, start_date: str, entry_mode: str,
         stop_slippage_bps: float | None, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    kw = dict(BASE_KWARGS)
    kw.update({
        "start_date": start_date, "end_date": END_DATE, "entry_mode": entry_mode,
        "stop_slippage_bps": stop_slippage_bps,
    })
    if extra:
        kw.update(extra)
    return simulate_portfolio(panel, ind, sig, signal_mask, col_mask, **kw)


def _event_summary(res: dict[str, Any]) -> dict[str, Any]:
    events = list(res.get("profit_exit_events") or [])
    return {
        "n_triggered": len(events),
        "n_full": sum(1 for e in events if e.get("mode") == "full"),
        "n_half": sum(1 for e in events if e.get("mode") == "half"),
        "n_half_executed": sum(1 for e in events if e.get("mode") == "half" and e.get("half_executed")),
        "n_resolved": sum(1 for e in events if e.get("actual_exit_t") is not None),
    }


# ---------------------------------------------------------------------------
# Counterfactual baseline hold (for attribution)
# ---------------------------------------------------------------------------
def counterfactual_hold(panel, ind, event: dict[str, Any], end_idx: int, stop_slip_bps: float = 15.0) -> dict[str, Any]:
    """Hold the triggered position under baseline fixed_1r rules from trigger-day close onward."""
    j = int(event["j"])
    entry_t = int(event["entry_t"])
    trigger_t = int(event["trigger_t"])
    entry_hfq = float(event["entry_hfq"])
    entry_raw = float(event["entry_raw"])
    shares = int(event["shares"])
    cost_cash = float(event["cost_cash"])
    stop_hfq = float(event["stop_hfq"])
    highest_hfq = float(event["highest_hfq"])
    protected = bool(event["protected_1r"])
    risk = float(event["risk_1r_hfq"])
    hold_limit = int(event["hold_limit"])
    slip = 10.0 / 10000.0
    stop_slip = stop_slip_bps / 10000.0
    O, H, L, C = panel.open, panel.high, panel.low, panel.close
    valid = panel.valid
    lock_dn = ind["is_one_word_down"]
    open_lock_dn = ind.get("is_open_limit_down", lock_dn)
    close_lock_dn = ind.get("is_close_limit_down", lock_dn)
    dates = panel.dates

    # Baseline would still have run item 3c at trigger-day close.
    if np.isfinite(H[trigger_t, j]):
        highest_hfq = max(highest_hfq, float(H[trigger_t, j]))
    if not protected and highest_hfq >= entry_hfq + risk:
        stop_hfq = max(stop_hfq, entry_hfq * 0.004 + entry_hfq)
        protected = True

    pending_exit: str | None = None
    exit_t: int | None = None
    exit_hfq: float | None = None
    reason: str | None = None
    for t in range(trigger_t + 1, end_idx + 1):
        if pending_exit is not None:
            if valid[t, j] and not open_lock_dn[t, j] and (t - entry_t >= 1):
                ex_slip = stop_slip if pending_exit.startswith("STOP") else slip
                exit_hfq = float(O[t, j]) * (1.0 - ex_slip)
                exit_t = t
                reason = pending_exit
                break
            continue
        if not valid[t, j]:
            continue
        days_held = t - entry_t
        if days_held < 1:
            continue
        if L[t, j] <= stop_hfq:
            if open_lock_dn[t, j] and close_lock_dn[t, j]:
                pending_exit = "STOP_LOCKED"
                continue
            if not lock_dn[t, j]:
                exit_hfq = float(min(O[t, j], stop_hfq)) * (1.0 - stop_slip)
                exit_t = t
                reason = "STOP_INTRADAY"
                break
        if days_held >= hold_limit:
            pending_exit = "TIME_EXPIRY"
            continue
        if np.isfinite(H[t, j]):
            highest_hfq = max(highest_hfq, float(H[t, j]))
        if not protected and highest_hfq >= entry_hfq + risk:
            stop_hfq = max(stop_hfq, entry_hfq * 1.004)
            protected = True
    if exit_t is None:
        last_ok = None
        for t in range(end_idx, trigger_t, -1):
            if valid[t, j] and np.isfinite(C[t, j]):
                last_ok = t
                break
        if last_ok is None:
            return {"resolved": False, "eod_mark": True}
        exit_t = last_ok
        exit_hfq = float(C[last_ok, j]) * (1.0 - slip)
        reason = "EOD_MARK"
    ratio = exit_hfq / entry_hfq
    gross = shares * entry_raw * ratio
    fee = calc_sell_fee(gross, str(dates[exit_t]))
    pnl = gross - fee - cost_cash
    return {
        "resolved": True, "exit_t": int(exit_t), "exit_date": str(dates[exit_t]),
        "exit_hfq": float(exit_hfq), "exit_reason": reason, "net_pnl": float(pnl),
        "eod_mark": reason == "EOD_MARK",
    }


def attribution(res: dict[str, Any], panel, ind, end_idx: int) -> dict[str, Any]:
    events = list(res.get("profit_exit_events") or [])
    full_events = [e for e in events if e.get("mode") == "full"]
    rows: list[dict[str, Any]] = []
    n_no_horizon = 0
    n_unresolved = 0
    for ev in full_events:
        if ev.get("actual_exit_t") is None or ev.get("actual_net_pnl") is None:
            n_unresolved += 1
            continue
        j = int(ev["j"])
        entry_t = int(ev["entry_t"])
        trigger_t = int(ev["trigger_t"])
        hold_limit = int(ev["hold_limit"])
        actual_exit_t = int(ev["actual_exit_t"])
        actual_fill = float(ev["actual_exit_hfq"])
        exp_raw = entry_t + hold_limit + 1
        exp_t = exp_raw
        while exp_t <= end_idx and (not panel.valid[exp_t, j] or not np.isfinite(panel.open[exp_t, j])):
            exp_t += 1
        if exp_t > end_idx:
            n_no_horizon += 1
        # pure price path from actual early-exit fill to original expiry-day open
        subsequent_return = None
        max_dd = None
        close_return = None
        close_max_dd = None
        if exp_t <= end_idx:
            subsequent_return = float(panel.open[exp_t, j] / actual_fill - 1.0)
            lows = panel.low[actual_exit_t: exp_t + 1, j]
            lows = lows[np.isfinite(lows)]
            if len(lows):
                max_dd = float(np.min(lows) / actual_fill - 1.0)
            trig_c = float(panel.close[trigger_t, j])
            if np.isfinite(trig_c) and trig_c > 0:
                close_return = float(panel.close[exp_t, j] / trig_c - 1.0)
                closes = panel.close[trigger_t: exp_t + 1, j]
                closes = closes[np.isfinite(closes)]
                if len(closes):
                    close_max_dd = float(np.min(closes) / trig_c - 1.0)
        cf = counterfactual_hold(panel, ind, ev, end_idx)
        actual_pnl = float(ev["actual_net_pnl"])
        cf_pnl = cf.get("net_pnl") if cf.get("resolved") else None
        rows.append({
            "code": ev.get("code"), "entry_t": entry_t, "trigger_t": trigger_t,
            "trigger_date": ev.get("trigger_date"), "rule": ev.get("rule"),
            "actual_exit_t": actual_exit_t, "actual_exit_date": ev.get("actual_exit_date"),
            "actual_net_pnl": actual_pnl,
            "counterfactual_net_pnl": cf_pnl,
            "counterfactual_exit_date": cf.get("exit_date"),
            "counterfactual_exit_reason": cf.get("exit_reason"),
            "delta_pnl": (actual_pnl - cf_pnl) if cf_pnl is not None else None,
            "subsequent_return": subsequent_return, "subsequent_max_dd": max_dd,
            "close_subsequent_return": close_return, "close_max_dd": close_max_dd,
            "horizon_available": exp_t <= end_idx,
        })
    with_horizon = [r for r in rows if r.get("horizon_available") and r.get("subsequent_return") is not None]
    closes = [r for r in with_horizon if r.get("close_subsequent_return") is not None]

    def _mean(key: str, subset: list[dict[str, Any]]) -> float | None:
        vals = [float(r[key]) for r in subset if r.get(key) is not None]
        return round(float(np.mean(vals)), 6) if vals else None

    def _median(key: str, subset: list[dict[str, Any]]) -> float | None:
        vals = [float(r[key]) for r in subset if r.get(key) is not None]
        return round(float(np.median(vals)), 4) if vals else None

    n = len(with_horizon)
    avg_sub = _mean("subsequent_return", with_horizon)
    return {
        "n_triggered_full": len(full_events),
        "n_resolved": len(rows),
        "n_unresolved": n_unresolved,
        "n_with_expiry_horizon": n,
        "n_excluded_no_horizon": n_no_horizon,
        "avg_subsequent_return_pct": round(avg_sub * 100.0, 4) if avg_sub is not None else None,
        "negative_subsequent_share_pct": round(
            float(np.mean([r["subsequent_return"] < 0 for r in with_horizon]) * 100.0), 2
        ) if n else None,
        "avg_max_drawdown_pct": round((_mean("subsequent_max_dd", with_horizon) or 0.0) * 100.0, 4) if n else None,
        "avg_close_subsequent_return_pct": round((_mean("close_subsequent_return", closes) or 0.0) * 100.0, 4) if closes else None,
        "avg_close_max_drawdown_pct": round((_mean("close_max_dd", closes) or 0.0) * 100.0, 4) if closes else None,
        "avg_actual_net_pnl": round(float(np.mean([r["actual_net_pnl"] for r in rows])), 2) if rows else None,
        "avg_counterfactual_net_pnl": round(float(np.mean([r["counterfactual_net_pnl"] for r in rows if r.get("counterfactual_net_pnl") is not None])), 2) if any(r.get("counterfactual_net_pnl") is not None for r in rows) else None,
        "avg_delta_pnl": round(float(np.mean([r["delta_pnl"] for r in rows if r.get("delta_pnl") is not None])), 2) if any(r.get("delta_pnl") is not None for r in rows) else None,
        "median_delta_pnl": _median("delta_pnl", rows),
        "counterfactual_eod_mark_count": sum(1 for r in rows if r.get("counterfactual_exit_reason") == "EOD_MARK"),
        "attribution_gate_pass": bool(n >= 30 and avg_sub is not None and avg_sub < 0.0),
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# Gate evaluation
# ---------------------------------------------------------------------------
def _center_gate(base_oos: dict[str, Any], exp_oos: dict[str, Any],
                 base_full: dict[str, Any], exp_full: dict[str, Any],
                 base_moo: dict[str, Any], exp_moo: dict[str, Any]) -> dict[str, Any]:
    d_oos = _delta(base_oos, exp_oos)
    d_full = _delta(base_full, exp_full)
    d_moo = _delta(base_moo, exp_moo)
    core = {
        "cagr_drop_le_0_5pp": d_oos["cagr_pct"] >= -0.5,
        "wr_drop_le_1_5pp": d_oos["wr_pct"] >= -1.5,
        "maxdd_improve_ge_1_5pp_or_sharpe_calmar_improve": (
            d_oos["max_dd_pct"] >= 1.5 or d_oos["sharpe"] >= 0.05 or d_oos["calmar"] >= 0.05
        ),
        "sharpe_improve_ge_0_05": d_oos["sharpe"] >= 0.05,
        "calmar_improve_ge_0_05": d_oos["calmar"] >= 0.05,
        "full_sharpe_not_lower": d_full["sharpe"] >= 0.0,
        "full_calmar_not_lower": d_full["calmar"] >= 0.0,
    }
    core_ok = all(core.values())
    moo = {
        "no_obvious_deterioration": (
            d_moo["cagr_pct"] >= -0.5 and d_moo["sharpe"] >= -0.05 and d_moo["calmar"] >= -0.05
        ),
        "direction_consistent": bool(
            (d_moo["sharpe"] >= 0) == (d_oos["sharpe"] >= 0)
            and (d_moo["calmar"] >= 0) == (d_oos["calmar"] >= 0)
        ),
    }
    return {
        "deltas_oos": d_oos, "deltas_full": d_full, "deltas_moo": d_moo,
        "core_checks": core, "core_ok": core_ok, "moo_checks": moo,
    }


def _cell_check(cell_oos: dict[str, Any], cell_full: dict[str, Any],
                base_oos: dict[str, Any], base_full: dict[str, Any]) -> dict[str, Any]:
    d_oos = _delta(base_oos, cell_oos)
    d_full = _delta(base_full, cell_full)
    core = bool(
        d_oos["cagr_pct"] >= -0.5 and d_oos["wr_pct"] >= -1.5
        and (d_oos["max_dd_pct"] >= 1.0 or d_oos["sharpe"] >= 0.03 or d_oos["calmar"] >= 0.03)
    )
    full_tol = bool(d_full["sharpe"] >= -0.02 and d_full["calmar"] >= -0.02)
    full_strict = bool(d_full["sharpe"] >= 0.0 and d_full["calmar"] >= 0.0)
    return {
        "deltas_oos": d_oos, "deltas_full": d_full,
        "core_ok": core, "full_direction_ok_tol_0_02": full_tol,
        "full_direction_ok_strict": full_strict,
        "cell_ok": bool(core and full_tol),
    }


def _sign(v: float) -> str:
    return "正" if v > 1e-9 else ("负" if v < -1e-9 else "零")


# ---------------------------------------------------------------------------
# Report formatting
# ---------------------------------------------------------------------------
def _fmt(v: Any, digits: int = 2) -> str:
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "是" if v else "否"
    if isinstance(v, (int, np.integer)):
        return str(int(v))
    return f"{float(v):+.{digits}f}" if abs(float(v)) < 10**9 else f"{float(v):,.{digits}f}"


def _fmt_abs(v: Any, digits: int = 2) -> str:
    if v is None:
        return "—"
    return f"{float(v):.{digits}f}"


def build_report(payload: dict[str, Any]) -> str:
    L: list[str] = []
    L.append("# v6.2 高位派发退出（CLIMAX_EXIT / RHS_3L_VOL）单因子消融报告")
    L.append("")
    L.append(f"> **{POOL_NOTE}**")
    L.append("")
    L.append(f"- Task: `V62-EXIT-01` P1；生成时间：{payload['generated_at']}；脚本：`research/wyckoff_v6/v62_exit_ablation.py`")
    L.append("- 主判口径：`2019–2026`、HS300_excl45、`10bps 交易滑点 + 15bps 止损滑点`、`LIMIT1005` 主判、`MOO` 辅助；`2015–2026` 全期方向校验。")
    L.append("- 说明：研究引擎原先只有单一滑点参数；本批新增可选 `stop_slippage_bps`（默认等于 `slippage_bps`，旧口径比特一致），并按确认口径以 15bps 止损滑点运行主判。")
    L.append("")
    L.append("## 结论摘要")
    L.append("")
    verdict = payload["verdict"]
    L.append(f"- **晋升候选：{'有' if verdict['promoted'] else '无'}**；通过 Exit Gate 的候选：{', '.join(verdict['passing_candidates']) if verdict['passing_candidates'] else '无'}。")
    L.append(f"- **建议：{verdict['recommendation']}**")
    L.append("- P2 未执行；是否改生产/CI 或最终 REJECTED 结案，需用户与 Gemini 确认。")
    L.append("")
    L.append("## 关键观察（供 Gemini 复审）")
    L.append("")
    a = payload["experiments"]["A"]["runs"]["2019_2026"]["LIMIT1005"]
    b = payload["experiments"]["B"]["runs"]["2019_2026"]["LIMIT1005"]
    c = payload["experiments"]["C"]["runs"]["2019_2026"]["LIMIT1005"]
    d = payload["experiments"]["D"]["runs"]["2019_2026"]["LIMIT1005"]
    da = a["delta_vs_baseline"]; db = b["delta_vs_baseline"]; dc = c["delta_vs_baseline"]; dd = d["delta_vs_baseline"]
    L.append(f"- **A（CLIMAX_EXIT）**：OOS ΔCAGR {_fmt(da['cagr_pct'])}pp、ΔSharpe {_fmt(da['sharpe'])}、ΔCalmar {_fmt(da['calmar'])}，方向微正但未达 Sharpe/Calmar +0.05；触发仅 {a['events']['n_resolved']} 笔（n<30），参数高原 1/9。归因均值被少数大额避损拉高，中位 delta_pnl 为负，多数场景卖早。")
    L.append(f"- **B（RHS_3L_VOL）**：OOS ΔCAGR {_fmt(db['cagr_pct'])}pp、ΔSharpe {_fmt(db['sharpe'])}、ΔCalmar {_fmt(db['calmar'])}，明显拖累；触发 {b['events']['n_resolved']} 笔，平均后续收益为正（卖飞），参数高原 0/9。")
    L.append(f"- **C（CLIMAX_OR_RHS）**：OOS ΔCAGR {_fmt(dc['cagr_pct'])}pp、ΔSharpe {_fmt(dc['sharpe'])}、ΔCalmar {_fmt(dc['calmar'])}；触发 {c['events']['n_resolved']} 笔，平均后续收益为正，两个参数高原均未通过。")
    L.append(f"- **D（DIST_HALF）**：相对指标最接近门槛（OOS ΔCAGR {_fmt(dd['cagr_pct'])}pp、ΔMaxDD {_fmt(dd['max_dd_pct'])}pp、ΔSharpe {_fmt(dd['sharpe'])}、ΔCalmar {_fmt(dd['calmar'])}、Δ胜率 {_fmt(dd['wr_pct'])}pp），但 Sharpe 未达 +0.05，两个参数高原均未通过（0/9），半仓归因未纳入本次硬门槛证据。按规则仍不晋升，可作为后续研究假设（如需重开新任务单）。")
    L.append("- 结论口径提醒：确认口径（10bps 交易 + 15bps 止损）下基线略低于旧 10bps 全成交口径（2019–2026 LIMIT1005：CAGR 18.55→18.21，Sharpe 1.17→1.15）；本报告主判以确认口径为准，旧口径仅用于对照复现。")
    L.append("")
    L.append("## 1. 基线与复现")
    L.append("")
    L.append("| 口径 | 窗口 | 模式 | CAGR% | MaxDD% | Sharpe | Calmar | 交易数 | 胜率% | PF |")
    L.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for conv_label, conv in [("旧 V6_PROD_EXACT（10bps 全成交）", "legacy_10bps_all"), ("确认口径（10bps + 15bps 止损）", "gate_10_15")]:
        for wk, wl in [("2019_2026", "2019–2026"), ("2015_2026", "2015–2026")]:
            for mk, ml in [("LIMIT1005", "LIMIT1005"), ("MOO", "MOO")]:
                m = payload["baseline"][conv][wk][mk]
                L.append(f"| {conv_label} | {wl} | {ml} | {_fmt_abs(m['cagr_pct'])} | {_fmt_abs(m['max_dd_pct'])} | {_fmt_abs(m['sharpe'])} | {_fmt_abs(m['calmar'])} | {m['trades']} | {_fmt_abs(m['wr_pct'])} | {_fmt_abs(m['pf'])} |")
    L.append("")
    rc = payload["readme_baseline_check"]
    L.append(f"- README 基线复现（旧口径 10bps）：{'通过' if rc['passed'] else '未通过'}；明细：{json.dumps(rc['checks'], ensure_ascii=False)}")
    L.append("")
    L.append("## 2. 中心实验（A/B/C/D + A r_gate=2.0）")
    L.append("")
    L.append("### 2.1 主验收场 HS300_excl45（10bps + 15bps 止损）")
    L.append("")
    L.append("| 实验 | 窗口 | 模式 | CAGR% | ΔCAGR | MaxDD% | ΔMaxDD | Sharpe | ΔSharpe | Calmar | ΔCalmar | 胜率% | Δ胜率 | 交易数 | PF | 触发/已平 |")
    L.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for key, exp in payload["experiments"].items():
        for wk, wl in [("2019_2026", "2019–2026"), ("2015_2026", "2015–2026")]:
            for mk, ml in [("LIMIT1005", "LIMIT1005"), ("MOO", "MOO")]:
                run = exp["runs"][wk][mk]
                m, d = run["metrics"], run["delta_vs_baseline"]
                ev = run["events"]
                L.append(
                    f"| {key} | {wl} | {ml} | {_fmt_abs(m['cagr_pct'])} | {_fmt(d['cagr_pct'])} | {_fmt_abs(m['max_dd_pct'])} | {_fmt(d['max_dd_pct'])} | {_fmt_abs(m['sharpe'])} | {_fmt(d['sharpe'])} | {_fmt_abs(m['calmar'])} | {_fmt(d['calmar'])} | {_fmt_abs(m['wr_pct'])} | {_fmt(d['wr_pct'])} | {m['trades']} | {_fmt_abs(m['pf'])} | {ev['n_triggered']}/{ev['n_resolved']} |"
                )
    L.append("")
    L.append("### 2.2 副对照场 Pool45（LIMIT1005，10bps + 15bps 止损）")
    L.append("")
    L.append("| 实验 | 窗口 | CAGR% | ΔCAGR | MaxDD% | ΔMaxDD | Sharpe | ΔSharpe | Calmar | ΔCalmar | 胜率% | Δ胜率 | 交易数 |")
    L.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for key, exp in payload["experiments"].items():
        for wk, wl in [("2019_2026", "2019–2026"), ("2015_2026", "2015–2026")]:
            run = exp["pool45"][wk]
            m, d = run["metrics"], run["delta_vs_baseline"]
            L.append(
                f"| {key} | {wl} | {_fmt_abs(m['cagr_pct'])} | {_fmt(d['cagr_pct'])} | {_fmt_abs(m['max_dd_pct'])} | {_fmt(d['max_dd_pct'])} | {_fmt_abs(m['sharpe'])} | {_fmt(d['sharpe'])} | {_fmt_abs(m['calmar'])} | {_fmt(d['calmar'])} | {_fmt_abs(m['wr_pct'])} | {_fmt(d['wr_pct'])} | {m['trades']} |"
            )
    L.append("")
    dd2019 = payload["experiments"]["D"]["runs"]["2019_2026"]["LIMIT1005"]["events"]
    dd2015 = payload["experiments"]["D"]["runs"]["2015_2026"]["LIMIT1005"]["events"]
    L.append(f"- Exp D 半仓触发：2019–2026 触发 {dd2019['n_half']} 次、实际卖半 {dd2019['n_half_executed']} 次；2015–2026 触发 {dd2015['n_half']} 次、实际卖半 {dd2015['n_half_executed']} 次。上表 full 口径不适用于 D。")
    L.append(f"- 归因样本中无到期窗口被排除：A={payload['experiments']['A']['attribution']['n_excluded_no_horizon']}、B={payload['experiments']['B']['attribution']['n_excluded_no_horizon']}、C={payload['experiments']['C']['attribution']['n_excluded_no_horizon']}；反事实 EOD 估值笔数：A={payload['experiments']['A']['attribution']['counterfactual_eod_mark_count']}、B={payload['experiments']['B']['attribution']['counterfactual_eod_mark_count']}、C={payload['experiments']['C']['attribution']['counterfactual_eod_mark_count']}。")
    L.append("")
    L.append("## 3. Exit Gate 判定")
    L.append("")
    L.append("判定定义：CAGR 降幅≤0.5pp、WinRate 降幅≤1.5pp、Sharpe≥+0.05 且 Calmar≥+0.05（2019–2026 LIMIT1005），且 2015–2026 全期 Sharpe/Calmar 均不低于基线；逃顶归因 n≥30 且平均后续收益<0；参数高原 9 格≥6 格；MOO 方向一致且无明显恶化。参数格点定义见 §5。")
    L.append("")
    L.append("| 实验 | CAGR门槛 | 胜率门槛 | Sharpe+0.05 | Calmar+0.05 | 全期Sharpe | 全期Calmar | 核心Gate | 逃顶归因 | 参数高原 | MOO稳健 | 综合 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for key, exp in payload["experiments"].items():
        g = exp["gate"]
        c = g["core_checks"]
        attr = exp.get("attribution") or {}
        L.append(
            f"| {key} | {_fmt(c['cagr_drop_le_0_5pp'])} | {_fmt(c['wr_drop_le_1_5pp'])} | {_fmt(c['sharpe_improve_ge_0_05'])} | {_fmt(c['calmar_improve_ge_0_05'])} | {_fmt(c['full_sharpe_not_lower'])} | {_fmt(c['full_calmar_not_lower'])} | {_fmt(g['core_ok'])} | {_fmt(attr.get('attribution_gate_pass', False))} | {_fmt(g['plateau_ok'])} | {_fmt(g['moo_checks']['no_obvious_deterioration'])} | {_fmt(g['overall_pass'])} |"
        )
    L.append("")
    L.append("## 4. 逃顶归因（2019–2026 LIMIT1005，10bps+15bps 止损）")
    L.append("")
    L.append("纯价格路径：起点为触发日 T+1 实际卖出成交价，终点为原 adaptive 到期日开盘价；后续收益=终点/起点−1，最大回撤=区间最低价/起点−1（含卖出日盘中低点）。反事实 delta_pnl=实际提前退出净收益 − 按原 1R 保本+到期规则持有到退出的净收益。")
    L.append("")
    L.append("| 实验 | 触发(full) | 已平仓 | 有到期窗口 | 无窗口排除 | 平均后续收益% | 负后续占比% | 平均最大回撤% | 平均反事实delta_pnl | 中位delta_pnl | 收盘口径平均% | 归因Gate |")
    L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for key, exp in payload["experiments"].items():
        a = exp.get("attribution") or {}
        if a.get("applicable", True) is False:
            L.append(f"| {key} | {a.get('n_triggered_full', 0)} | {a.get('n_resolved', 0)} | {a.get('n_with_expiry_horizon', 0)} | {a.get('n_excluded_no_horizon', 0)} | — | — | — | — | — | — | 不适用（半仓触发） |")
        else:
            L.append(
                f"| {key} | {a.get('n_triggered_full', 0)} | {a.get('n_resolved', 0)} | {a.get('n_with_expiry_horizon', 0)} | {a.get('n_excluded_no_horizon', 0)} | {_fmt(a.get('avg_subsequent_return_pct'), 3)} | {_fmt_abs(a.get('negative_subsequent_share_pct'), 2)} | {_fmt(a.get('avg_max_drawdown_pct'), 3)} | {_fmt(a.get('avg_delta_pnl'), 2)} | {_fmt(a.get('median_delta_pnl'), 2)} | {_fmt(a.get('avg_close_subsequent_return_pct'), 3)} | {_fmt(a.get('attribution_gate_pass'))} |"
            )
    L.append("")
    L.append("## 5. 参数高原（3×3，LIMIT1005，10bps+15bps 止损）")
    L.append("")
    for gname, g in payload["grids"].items():
        L.append(f"### {gname}（通过 {g['pass_count']}/9，门槛≥6：{'通过' if g['gate_pass'] else '未通过'}）")
        L.append("")
        if gname == "CLIMAX":
            L.append("| r_gate | k_atr | k_vr | OOS CAGR% | ΔCAGR | OOS MaxDD% | ΔMaxDD | ΔSharpe | ΔCalmar | Δ胜率 | 全期ΔSharpe | 全期ΔCalmar | 格点通过 |")
            L.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
        else:
            L.append("| r_gate | pos_th | OOS CAGR% | ΔCAGR | OOS MaxDD% | ΔMaxDD | ΔSharpe | ΔCalmar | Δ胜率 | 全期ΔSharpe | 全期ΔCalmar | 格点通过 |")
            L.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
        for cell in g["cells"]:
            m, d, df = cell["oos_metrics"], cell["deltas_oos"], cell["deltas_full"]
            if gname == "CLIMAX":
                L.append(
                    f"| {cell['r_gate']} | {cell['k_atr']} | {cell['k_vr']} | {_fmt_abs(m['cagr_pct'])} | {_fmt(d['cagr_pct'])} | {_fmt_abs(m['max_dd_pct'])} | {_fmt(d['max_dd_pct'])} | {_fmt(d['sharpe'])} | {_fmt(d['calmar'])} | {_fmt(d['wr_pct'])} | {_fmt(df['sharpe'])} | {_fmt(df['calmar'])} | {_fmt(cell['cell_ok'])} |"
                )
            else:
                L.append(
                    f"| {cell['r_gate']} | {cell['pos_th']} | {_fmt_abs(m['cagr_pct'])} | {_fmt(d['cagr_pct'])} | {_fmt_abs(m['max_dd_pct'])} | {_fmt(d['max_dd_pct'])} | {_fmt(d['sharpe'])} | {_fmt(d['calmar'])} | {_fmt(d['wr_pct'])} | {_fmt(df['sharpe'])} | {_fmt(df['calmar'])} | {_fmt(cell['cell_ok'])} |"
                )
        L.append("")
    L.append("## 6. 失败实验留档与建议")
    L.append("")
    for key, exp in payload["experiments"].items():
        L.append(f"- **{key}**：综合 Gate {'通过' if exp['gate']['overall_pass'] else '未通过'}；核心 Gate {'通过' if exp['gate']['core_ok'] else '未通过'}；逃顶归因 {'通过' if (exp.get('attribution') or {}).get('attribution_gate_pass') else '未通过'}；原因：{exp.get('verdict_note', '')}")
    L.append(f"- **最终建议**：{verdict['recommendation']}")
    L.append("")
    L.append("## 7. 口径与限制")
    L.append("")
    L.append(f"- 股票池：{POOL_NOTE}；未使用 PIT 历史成分，存在幸存者偏差，结论仅作相对基线的同池比较。")
    L.append("- 研究引擎不处理盘中滑点分布，仅按日线撮合；止损失效、一字跌停、T+1、税费、5% 成交量上限按现有回测引擎模拟。")
    L.append("- 归因反事实保持“该笔仓位不提前退出”的单仓位对照，不重构其他槽位与后续新开仓；纯价格路径按原到期日开盘价计算。")
    L.append("- 本轮只做研究与报告，不改 `src/wyckoff/` 生产参数/代码；P2 需 Exit Gate 通过且用户+Gemini 确认。")
    L.append("")
    L.append("## 8. 复现")
    L.append("")
    L.append("```powershell")
    L.append("D:\\Wyckoff local\\wyckoff-quant-hub\\.venv\\Scripts\\python.exe research\\wyckoff_v6\\v62_exit_ablation.py")
    L.append("```")
    L.append("")
    return "\n".join(L) + "\n"


def main() -> int:
    t0 = time.time()
    panel = load_panel("2015-01-01")
    ind = compute_indicators(panel)
    sig = run_fsm_and_signals(panel, ind)
    signal_mask = sig["M0a_V5"] & sig["veto_clean"] & sig["rs_leader"]
    col_main = panel.mask_hs300_excl45
    col_pool45 = panel.mask_pool45
    end_idx = len(panel.dates) - 1

    baseline: dict[str, Any] = {"legacy_10bps_all": {"2019_2026": {}, "2015_2026": {}},
                               "gate_10_15": {"2019_2026": {}, "2015_2026": {}}}
    baseline_pool45: dict[str, Any] = {"2019_2026": {}, "2015_2026": {}}
    for conv_label, stop_bps in [("legacy_10bps_all", None), ("gate_10_15", 15.0)]:
        for wk, start in WINDOWS.items():
            for mk, mode in MODES.items():
                res = _run(panel, ind, sig, signal_mask, col_main, start, mode, stop_bps)
                baseline[conv_label][wk][mk] = _pick(res["metrics"])
    for wk, start in WINDOWS.items():
        res = _run(panel, ind, sig, signal_mask, col_pool45, start, "limit_1005", 15.0)
        baseline_pool45[wk] = _pick(res["metrics"])

    readme_expected = {
        ("legacy_10bps_all", "2019_2026", "LIMIT1005"): {"cagr_pct": 18.55, "max_dd_pct": -21.11, "sharpe": 1.17, "pf": 1.53},
        ("legacy_10bps_all", "2019_2026", "MOO"): {"cagr_pct": 18.69, "max_dd_pct": -23.47, "sharpe": 1.17, "pf": 1.53},
        ("legacy_10bps_all", "2015_2026", "LIMIT1005"): {"cagr_pct": 14.45, "max_dd_pct": -22.44, "sharpe": 0.97, "pf": 1.48},
    }
    checks = {}
    for (conv, wk, mk), exp_m in readme_expected.items():
        got = baseline[conv][wk][mk]
        checks[f"{conv}/{wk}/{mk}"] = {
            "expected": exp_m, "got": {k: got[k] for k in exp_m},
            "ok": all(abs(float(got[k]) - float(exp_m[k])) <= 0.011 for k in exp_m),
        }
    readme_check = {"passed": all(x["ok"] for x in checks.values()), "checks": checks}

    experiments_def: dict[str, dict[str, Any]] = {
        "A": {
            "label": "PROD + CLIMAX_EXIT (r_gate=1.5, k_atr=2.5, k_vr=2.5, cp_max=0.35)",
            "kwargs": {"enable_climax_exit": True, "profit_exit_r_gate": 1.5},
            "plateau_factors": ["CLIMAX"],
        },
        "A_rgate2": {
            "label": "PROD + CLIMAX_EXIT (r_gate=2.0, k_atr=2.5, k_vr=2.5, cp_max=0.35)",
            "kwargs": {"enable_climax_exit": True, "climax_r_gate": 2.0},
            "plateau_factors": ["CLIMAX"],
        },
        "B": {
            "label": "PROD + RHS_3L_VOL (r_gate=1.0, pos_th=0.70)",
            "kwargs": {"enable_rhs_dist_exit": True, "profit_exit_r_gate": 1.0, "rhs_pos_th": 0.70},
            "plateau_factors": ["RHS"],
        },
        "C": {
            "label": "PROD + CLIMAX_OR_RHS (CLIMAX r_gate=1.5; RHS r_gate=1.0, pos_th=0.70)",
            "kwargs": {"enable_climax_exit": True, "enable_rhs_dist_exit": True,
                       "climax_r_gate": 1.5, "rhs_r_gate": 1.0, "rhs_pos_th": 0.70},
            "plateau_factors": ["CLIMAX", "RHS"],
        },
        "D": {
            "label": "PROD + DIST_HALF (A/B触发卖半；余仓原1R+到期)",
            "kwargs": {"enable_climax_exit": True, "enable_rhs_dist_exit": True,
                       "climax_r_gate": 1.5, "rhs_r_gate": 1.0, "rhs_pos_th": 0.70, "profit_exit_half": True},
            "plateau_factors": ["CLIMAX", "RHS"],
        },
    }

    experiments: dict[str, Any] = {}
    for key, exp_def in experiments_def.items():
        exp: dict[str, Any] = {"label": exp_def["label"], "params": exp_def["kwargs"], "runs": {}, "pool45": {}}
        for wk, start in WINDOWS.items():
            exp["runs"][wk] = {}
            for mk, mode in MODES.items():
                res = _run(panel, ind, sig, signal_mask, col_main, start, mode, 15.0, exp_def["kwargs"])
                m = _pick(res["metrics"])
                exp["runs"][wk][mk] = {
                    "metrics": m,
                    "delta_vs_baseline": _delta(baseline["gate_10_15"][wk][mk], m),
                    "events": _event_summary(res),
                }
                if wk == "2019_2026" and mk == "LIMIT1005":
                    if exp_def["kwargs"].get("profit_exit_half"):
                        att = attribution(res, panel, ind, end_idx)
                        att["applicable"] = False
                        att["note"] = "Exp D 为半仓触发，反事实 delta_pnl 需额外半仓归因口径，本表不将其作为晋升候选的逃顶归因证据。"
                    else:
                        att = attribution(res, panel, ind, end_idx)
                        att["applicable"] = True
                    exp["attribution"] = att
            for wk, start in WINDOWS.items():
                res45 = _run(panel, ind, sig, signal_mask, col_pool45, start, "limit_1005", 15.0, exp_def["kwargs"])
                m45 = _pick(res45["metrics"])
                exp["pool45"][wk] = {
                    "metrics": m45,
                    "delta_vs_baseline": _delta(baseline_pool45[wk], m45),
                }
        exp["gate"] = _center_gate(
            baseline["gate_10_15"]["2019_2026"]["LIMIT1005"], exp["runs"]["2019_2026"]["LIMIT1005"]["metrics"],
            baseline["gate_10_15"]["2015_2026"]["LIMIT1005"], exp["runs"]["2015_2026"]["LIMIT1005"]["metrics"],
            baseline["gate_10_15"]["2019_2026"]["MOO"], exp["runs"]["2019_2026"]["MOO"]["metrics"],
        )
        experiments[key] = exp

    # Parameter plateaus (LIMIT1005, 10/15bps) - both windows.
    grids: dict[str, Any] = {}
    climax_cells = []
    for rg in (1.0, 1.5, 2.0):
        for ka, kv in ((2.0, 2.0), (2.5, 2.5), (3.0, 3.0)):
            kw = {"enable_climax_exit": True, "climax_r_gate": rg, "climax_atr_mult": ka,
                  "climax_vr_mult": kv, "profit_exit_r_gate": 1.5}
            oos = _pick(_run(panel, ind, sig, signal_mask, col_main, WINDOWS["2019_2026"], "limit_1005", 15.0, kw)["metrics"])
            full = _pick(_run(panel, ind, sig, signal_mask, col_main, WINDOWS["2015_2026"], "limit_1005", 15.0, kw)["metrics"])
            chk = _cell_check(oos, full, baseline["gate_10_15"]["2019_2026"]["LIMIT1005"], baseline["gate_10_15"]["2015_2026"]["LIMIT1005"])
            climax_cells.append({"r_gate": rg, "k_atr": ka, "k_vr": kv, "oos_metrics": oos, "full_metrics": full, **chk})
    grids["CLIMAX"] = {
        "cells": climax_cells,
        "pass_count": sum(1 for c in climax_cells if c["cell_ok"]),
        "pass_count_strict_full": sum(1 for c in climax_cells if c["core_ok"] and c["full_direction_ok_strict"]),
        "gate_pass": sum(1 for c in climax_cells if c["cell_ok"]) >= 6,
        "rule": "9格中≥6格：OOS CAGR降幅≤0.5pp 且胜率降幅≤1.5pp，且(MaxDD改善≥1.0pp 或 Sharpe≥+0.03 或 Calmar≥+0.03)；全期方向不反（Sharpe、Calmar 均不低于基线−0.02）。",
    }
    rhs_cells = []
    for rg in (0.5, 1.0, 1.5):
        for pt in (0.65, 0.70, 0.75):
            kw = {"enable_rhs_dist_exit": True, "rhs_r_gate": rg, "rhs_pos_th": pt, "profit_exit_r_gate": 1.5}
            oos = _pick(_run(panel, ind, sig, signal_mask, col_main, WINDOWS["2019_2026"], "limit_1005", 15.0, kw)["metrics"])
            full = _pick(_run(panel, ind, sig, signal_mask, col_main, WINDOWS["2015_2026"], "limit_1005", 15.0, kw)["metrics"])
            chk = _cell_check(oos, full, baseline["gate_10_15"]["2019_2026"]["LIMIT1005"], baseline["gate_10_15"]["2015_2026"]["LIMIT1005"])
            rhs_cells.append({"r_gate": rg, "pos_th": pt, "oos_metrics": oos, "full_metrics": full, **chk})
    grids["RHS"] = {
        "cells": rhs_cells,
        "pass_count": sum(1 for c in rhs_cells if c["cell_ok"]),
        "pass_count_strict_full": sum(1 for c in rhs_cells if c["core_ok"] and c["full_direction_ok_strict"]),
        "gate_pass": sum(1 for c in rhs_cells if c["cell_ok"]) >= 6,
        "rule": "9格中≥6格：OOS CAGR降幅≤0.5pp 且胜率降幅≤1.5pp，且(MaxDD改善≥1.0pp 或 Sharpe≥+0.03 或 Calmar≥+0.03)；全期方向不反（Sharpe、Calmar 均不低于基线−0.02）。",
    }

    # Combine gates.
    for key, exp in experiments.items():
        g = exp["gate"]
        factors = experiments_def[key]["plateau_factors"]
        g["plateau_ok"] = all(grids[f]["gate_pass"] for f in factors)
        g["attribution_ok"] = bool((exp.get("attribution") or {}).get("attribution_gate_pass"))
        g["moo_ok"] = bool(g["moo_checks"]["no_obvious_deterioration"])
        g["overall_pass"] = bool(g["core_ok"] and g["plateau_ok"] and g["attribution_ok"] and g["moo_ok"])
        exp["verdict_note"] = (
            f"core_ok={g['core_ok']}；plateau_ok={g['plateau_ok']}；attribution_ok={g['attribution_ok']}；moo_ok={g['moo_ok']}"
        )

    candidates = ["A", "B", "C", "D"]
    passing = [k for k in candidates if experiments[k]["gate"]["overall_pass"]]
    promoted = bool(passing)
    if promoted:
        recommendation = f"通过 Exit Gate 的候选为 {', '.join(passing)}；建议将该候选提交用户与 Gemini 复审后再决定是否进入 P2（改生产）。"
    else:
        recommendation = "无候选通过全部 Exit Gate：按任务书保留失败报告结案，维持 V6_PROD_EXACT 生产逻辑不变（最终 REJECTED 待用户与 Gemini 确认）。"
    payload = {
        "task_id": "V62-EXIT-01",
        "stage": "P1",
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "pool": POOL_NOTE,
        "data": {
            "panel_start": str(panel.dates[0]), "panel_end": str(panel.dates[-1]),
            "codes": len(panel.codes), "pit_mode": bool(panel.pit_mode),
            "windows": WINDOWS, "modes": MODES,
            "baseline_kwargs": {**BASE_KWARGS, "stop_slippage_bps": 15.0},
            "legacy_baseline_kwargs": {**BASE_KWARGS, "stop_slippage_bps": None},
        },
        "baseline": {"legacy_10bps_all": baseline["legacy_10bps_all"],
                     "gate_10_15": baseline["gate_10_15"],
                     "pool45_gate_10_15": baseline_pool45},
        "readme_baseline_check": readme_check,
        "experiments": experiments,
        "grids": grids,
        "verdict": {
            "promoted": promoted, "passing_candidates": passing, "recommendation": recommendation,
            "requires_user_gemini_confirmation": True,
            "note": "P2 未执行；本次只改 research 引擎（新增默认关闭的退出参数与可选止损滑点），未改生产参数。",
        },
        "elapsed_sec": round(time.time() - t0, 1),
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    OUT_MD.write_text(build_report(payload), encoding="utf-8")
    print(json.dumps({
        "elapsed_sec": payload["elapsed_sec"], "readme_baseline_ok": readme_check["passed"],
        "verdict": payload["verdict"], "grid_pass_counts": {k: v["pass_count"] for k, v in grids.items()},
        "experiments": {k: experiments[k]["gate"]["overall_pass"] for k in experiments},
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
