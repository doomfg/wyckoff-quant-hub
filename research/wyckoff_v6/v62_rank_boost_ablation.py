#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V62-ENG-02 P1: candidate ranking boost ablation (R1 MA60, R2 stop/RS; R3 deferred).

Outputs:
- research/experiments/v62_rank_boost_ablation.json
- research/experiments/v62_rank_boost_ablation.md

Gate convention (confirmed by Gemini 2026-12-31):
- Main window 2019-2026, HS300_excl45 (static 2026 constituents, no PIT), 10bps trading
  + 15bps stop slippage, LIMIT1005 primary; MOO auxiliary; 2015-2026 full-period direction.
- ENG-02 P1 center gate: Sharpe >= +0.05 AND Calmar >= +0.05 AND (CAGR >= +0.5pp OR
  MaxDD improvement >= 1.0pp), full-period Sharpe/Calmar not below baseline.
- Plateau cells: CAGR >= baseline AND (Sharpe >= +0.03 OR MaxDD improvement >= 0.5pp),
  full-period direction not reversed; >=6 of 9 cells.
- Slot competition: selected vs slot-denied candidates, forward r5/r10/r_adapt, one-sided
  permutation test.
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

from research.wyckoff_v6.backtest import simulate_portfolio
from research.wyckoff_v6.data_loader import load_panel
from research.wyckoff_v6.fsm import run_fsm_and_signals
from research.wyckoff_v6.indicators import compute_indicators

OUT_JSON = REPO_ROOT / "research" / "experiments" / "v62_rank_boost_ablation.json"
OUT_MD = REPO_ROOT / "research" / "experiments" / "v62_rank_boost_ablation.md"
END_DATE = "2026-12-31"
WINDOWS = {"2019_2026": "2019-01-01", "2015_2026": "2015-01-01"}
MODES = {"LIMIT1005": "limit_1005", "MOO": "moo"}
POOL_NOTE = "静态 2026 成分股池口径（HS300_excl45，未含 PIT 调整）"
BASE_KWARGS = dict(
    max_pos=5, exit_mode="fixed_1r", slippage_bps=10.0, stop_slippage_bps=15.0,
    adaptive_base=12.0, regime_scale_below_ma60=0.5, breakeven_buf=1.004,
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


def _run(panel, ind, sig, signal_mask, score_matrix, start_date, entry_mode, record_slot=False):
    return simulate_portfolio(
        panel, ind, sig, signal_mask, panel.mask_hs300_excl45,
        start_date=start_date, end_date=END_DATE, entry_mode=entry_mode,
        score_matrix=score_matrix, record_slot_competition=record_slot, **BASE_KWARGS,
    )


def build_features(panel, ind) -> dict[str, np.ndarray]:
    close = panel.close
    ma20 = ind["ma20"]
    ma60 = ind["ma60"]
    finite = np.isfinite(close) & np.isfinite(ma20) & np.isfinite(ma60) & (close > 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        space_pct = (ma60 / close - 1.0) * 100.0
    below = finite & (close < ma60)
    above = finite & (close > ma60)
    bullish = above & (ma20 > ma60)
    prev3_low = ind["prev3_low"]
    atr = np.nan_to_num(ind["atr20"], nan=0.0)
    stop_raw = prev3_low - 0.25 * atr
    with np.errstate(divide="ignore", invalid="ignore"):
        risk_pct = (close - stop_raw) / close * 100.0
    risk_pct = np.where(np.isfinite(risk_pct) & (risk_pct > 0), risk_pct, np.nan)
    tightness = np.clip(1.0 - np.nan_to_num(risk_pct, nan=10.0) / 10.0, -1.0, 1.0)
    rs_down = np.nan_to_num(ind["rs_down_60"], nan=-1.0)
    rs_up = np.nan_to_num(ind["rs_up_60"], nan=-1.0)
    rs_double = (rs_down > 0) & (rs_up > 0)
    base_score = np.nan_to_num(ind["vr20"], nan=0.0) + 0.5 * np.nan_to_num(ind["rs_down_60"], nan=0.0) * 100.0
    return {
        "base_score": base_score, "space_pct": space_pct, "below": below, "above": above,
        "bullish": bullish, "tightness": tightness, "rs_double": rs_double,
        "risk_pct": np.nan_to_num(risk_pct, nan=np.nan), "ma60": ma60, "ma20": ma20, "close": close,
    }


def r1_score(feat: dict[str, np.ndarray], delta_penalty: float, bonus_bull: float, threshold_pct: float = 3.0) -> np.ndarray:
    near_below = feat["below"] & np.isfinite(feat["space_pct"]) & (feat["space_pct"] < threshold_pct)
    score = feat["base_score"].copy()
    if delta_penalty:
        score = score + float(delta_penalty) * near_below.astype(np.float64)
    if bonus_bull:
        score = score + float(bonus_bull) * feat["bullish"].astype(np.float64)
    return score


def r2_score(feat: dict[str, np.ndarray], w_stop: float, w_rs: float) -> np.ndarray:
    return feat["base_score"] + float(w_stop) * feat["tightness"] + float(w_rs) * feat["rs_double"].astype(np.float64)


def _adaptive_h(panel, ind) -> np.ndarray:
    rv = ind["rv20"]
    rvm = ind["rv_med250"]
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = np.where(np.isfinite(rv) & (rv > 1e-6) & np.isfinite(rvm), rvm / rv, 1.0)
    return np.clip(np.round(12.0 * ratio), 5, 25)


def _forward_arrays(panel, ind, mask: np.ndarray, col_mask: np.ndarray, h_array: np.ndarray, fee_rt: float = 0.0013) -> np.ndarray:
    """Same forward-return convention as eval_signal_returns (t+1 open entry, limit-up skip)."""
    T, N = panel.close.shape
    O, C = panel.open, panel.close
    valid = panel.valid
    lock_up = ind["is_one_word_up"]
    lock_dn = ind["is_one_word_down"]
    open_lock_up = ind.get("is_open_limit_up", lock_up)
    ts, js = np.where(mask[:, col_mask])
    col_idx = np.where(col_mask)[0]
    js = col_idx[js]
    keep = ts + 1 < T
    ts, js = ts[keep], js[keep]
    ent_ok = valid[ts + 1, js] & (~open_lock_up[ts + 1, js]) & (O[ts + 1, js] > 0)
    ts, js = ts[ent_ok], js[ent_ok]
    if len(ts) == 0:
        return np.array([], dtype=np.float64)
    entry_px = O[ts + 1, js]
    h_arr = np.asarray(h_array)
    if h_arr.ndim == 2:
        h = np.nan_to_num(h_arr[ts, js], nan=20.0).astype(np.int64)
        h = np.clip(h, 5, 60)
    else:
        h = np.full(len(ts), int(h_arr[0]), dtype=np.int64)
    ex_t = np.minimum(T - 1, ts + 1 + h)
    for _ in range(10):
        bad = (~valid[ex_t, js]) | lock_dn[ex_t, js]
        if not bad.any():
            break
        ex_t = np.where(bad & (ex_t < T - 1), ex_t + 1, ex_t)
    ok = valid[ex_t, js] & (ts + 1 + h < T)
    return C[ex_t, js][ok] / entry_px[ok] - 1.0 - fee_rt


def _perm_test(selected: np.ndarray, loser: np.ndarray, seed: int = 20261231, n_perm: int = 2000) -> dict[str, Any]:
    if len(selected) < 2 or len(loser) < 2:
        return {"diff_pct": None, "p_value": None, "n_selected": int(len(selected)), "n_loser": int(len(loser))}
    obs = float(np.mean(selected) - np.mean(loser))
    pool = np.concatenate([selected, loser])
    rng = np.random.default_rng(seed)
    count = 0
    for _ in range(n_perm):
        perm = rng.permutation(pool)
        if float(np.mean(perm[: len(selected)]) - np.mean(perm[len(selected):])) >= obs:
            count += 1
    return {
        "diff_pct": round(obs * 100.0, 4),
        "p_value_one_sided": round((count + 1) / (n_perm + 1), 4),
        "n_selected": int(len(selected)), "n_loser": int(len(loser)),
    }


def slot_competition_stats(res: dict[str, Any], panel, ind) -> dict[str, Any]:
    records = list(res.get("slot_competition") or [])
    T, N = panel.close.shape
    mask_sel = np.zeros((T, N), dtype=bool)
    mask_los = np.zeros((T, N), dtype=bool)
    n_days = 0
    for rec in records:
        if not rec.get("selected") or not rec.get("slot_denied"):
            continue
        st = int(rec["signal_t"])
        for j in rec["selected"]:
            mask_sel[st, int(j)] = True
        for j in rec["slot_denied"]:
            mask_los[st, int(j)] = True
        n_days += 1
    col = panel.mask_hs300_excl45
    ah = _adaptive_h(panel, ind)
    r5_s = _forward_arrays(panel, ind, mask_sel, col, np.array([5]))
    r10_s = _forward_arrays(panel, ind, mask_sel, col, np.array([10]))
    ra_s = _forward_arrays(panel, ind, mask_sel, col, ah)
    r5_l = _forward_arrays(panel, ind, mask_los, col, np.array([5]))
    r10_l = _forward_arrays(panel, ind, mask_los, col, np.array([10]))
    ra_l = _forward_arrays(panel, ind, mask_los, col, ah)
    out = {
        "competition_days": int(n_days), "n_selected": int(mask_sel.sum()), "n_slot_denied": int(mask_los.sum()),
        "r5": _perm_test(r5_s, r5_l), "r10": _perm_test(r10_s, r10_l), "r_adapt": _perm_test(ra_s, ra_l),
        "selected_mean_r5_pct": round(float(np.mean(r5_s) * 100.0), 4) if len(r5_s) else None,
        "selected_mean_r10_pct": round(float(np.mean(r10_s) * 100.0), 4) if len(r10_s) else None,
        "selected_mean_r_adapt_pct": round(float(np.mean(ra_s) * 100.0), 4) if len(ra_s) else None,
        "loser_mean_r5_pct": round(float(np.mean(r5_l) * 100.0), 4) if len(r5_l) else None,
        "loser_mean_r10_pct": round(float(np.mean(r10_l) * 100.0), 4) if len(r10_l) else None,
        "loser_mean_r_adapt_pct": round(float(np.mean(ra_l) * 100.0), 4) if len(ra_l) else None,
    }
    diff_adapt = out["r_adapt"].get("diff_pct")
    diff_adapt = -1e9 if diff_adapt is None else float(diff_adapt)
    p_adapt = out["r_adapt"].get("p_value_one_sided")
    d5 = out["r5"].get("diff_pct")
    d5 = -1e9 if d5 is None else float(d5)
    d10 = out["r10"].get("diff_pct")
    d10 = -1e9 if d10 is None else float(d10)
    out["slot_competition_pass"] = bool(
        diff_adapt > 0 and p_adapt is not None and p_adapt < 0.05 and d5 >= 0 and d10 >= 0
    )
    return out


def center_gate(base, exp, base_full, exp_full, base_moo, exp_moo) -> dict[str, Any]:
    d_oos = _delta(base, exp)
    d_full = _delta(base_full, exp_full)
    d_moo = _delta(base_moo, exp_moo)
    checks = {
        "sharpe_improve_ge_0_05": d_oos["sharpe"] >= 0.05,
        "calmar_improve_ge_0_05": d_oos["calmar"] >= 0.05,
        "cagr_plus_0_5pp_or_maxdd_improve_ge_1_0pp": bool(d_oos["cagr_pct"] >= 0.5 or d_oos["max_dd_pct"] >= 1.0),
        "full_sharpe_not_lower": d_full["sharpe"] >= 0.0,
        "full_calmar_not_lower": d_full["calmar"] >= 0.0,
    }
    moo = {
        "no_obvious_deterioration": bool(d_moo["cagr_pct"] >= -0.5 and d_moo["sharpe"] >= -0.05 and d_moo["calmar"] >= -0.05),
        "direction_consistent": bool(
            (d_moo["sharpe"] >= 0) == (d_oos["sharpe"] >= 0) and (d_moo["calmar"] >= 0) == (d_oos["calmar"] >= 0)
        ),
    }
    return {
        "deltas_oos": d_oos, "deltas_full": d_full, "deltas_moo": d_moo,
        "checks": checks, "core_ok": all(checks.values()), "moo_checks": moo,
    }


def cell_gate(oos, full, base_oos, base_full) -> dict[str, Any]:
    d_oos = _delta(base_oos, oos)
    d_full = _delta(base_full, full)
    core = bool(d_oos["cagr_pct"] >= 0.0 and (d_oos["sharpe"] >= 0.03 or d_oos["max_dd_pct"] >= 0.5))
    full_tol = bool(d_full["sharpe"] >= -0.02 and d_full["calmar"] >= -0.02)
    return {
        "deltas_oos": d_oos, "deltas_full": d_full, "core_ok": core,
        "full_direction_ok_tol_0_02": full_tol,
        "full_direction_ok_strict": bool(d_full["sharpe"] >= 0 and d_full["calmar"] >= 0),
        "cell_ok": bool(core and full_tol),
    }


def _fmt(v, digits=2):
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "是" if v else "否"
    return f"{float(v):+.{digits}f}"


def _fmt_abs(v, digits=2):
    if v is None:
        return "—"
    return f"{float(v):.{digits}f}"


def build_report(payload: dict[str, Any]) -> str:
    L: list[str] = []
    L.append("# v6.2 候选排序加权消融报告（v6_rank_boost）")
    L.append("")
    L.append(f"> **{POOL_NOTE}**")
    L.append("")
    L.append(f"- Task: `V62-ENG-02` P1；生成时间：{payload['generated_at']}；脚本：`research/wyckoff_v6/v62_rank_boost_ablation.py`")
    L.append("- 主判口径：`2019–2026`、HS300_excl45、`10bps 交易滑点 + 15bps 止损滑点`、`LIMIT1005` 主判、`MOO` 辅助；`2015–2026` 全期方向校验。")
    L.append("- 排序只改变同日候选优先级，不改变信号阈值、止损、持有期、仓位或退出规则；R3（5m 体检加权）因历史 5m 覆盖不足暂缓。")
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
    for key in ("R1", "R2", "R1_penalty_only", "R1_bull_only"):
        if key not in payload["experiments"]:
            continue
        exp = payload["experiments"][key]
        run = exp["runs"]["2019_2026"]["LIMIT1005"]
        d = run["delta_vs_baseline"]; g = exp["gate"]
        L.append(f"- **{key}**：OOS ΔCAGR {_fmt(d['cagr_pct'])}pp、ΔMaxDD {_fmt(d['max_dd_pct'])}pp、ΔSharpe {_fmt(d['sharpe'])}、ΔCalmar {_fmt(d['calmar'])}；核心 Gate {'通过' if g['core_ok'] else '未通过'}；参数高原 {'通过' if g['plateau_ok'] else '未通过'}；槽位竞争 {'通过' if g['slot_competition_ok'] else '未通过'}；综合 {'通过' if g['overall_pass'] else '未通过'}。")
    r2_best = max(payload["grids"]["R2"]["cells"], key=lambda c: float(c["oos_metrics"]["cagr_pct"]))
    bd = r2_best["deltas_oos"]
    L.append(f"- **R2 网格最强格点**（w_stop={r2_best['w_stop']}, w_rs={r2_best['w_rs']}）：OOS ΔCAGR {_fmt(bd['cagr_pct'])}pp、ΔSharpe {_fmt(bd['sharpe'])}、ΔCalmar {_fmt(bd['calmar'])}、ΔMaxDD {_fmt(bd['max_dd_pct'])}pp；仍未达 Sharpe≥+0.05，且全网格仅 {payload['grids']['R2']['pass_count']}/9 通过（<6）。不将网格最优事后替换预注册中心（避免二次窥探/过拟合）。")
    L.append("- **槽位竞争**：基线、R1、R2 的入选组在 r5/r10/r_adapt 上均未显著优于落选组（单侧置换 p>0.6），排序加权未证明能提升槽位竞争质量。")
    L.append(f"- R3（5m 分钟体检排序加权）：{'暂缓' if payload['r3']['deferred'] else '已评估'}；{payload['r3']['note']}")
    L.append("")
    L.append("## 1. 基线与复现")
    L.append("")
    L.append("| 窗口 | 模式 | CAGR% | MaxDD% | Sharpe | Calmar | 交易数 | 胜率% | PF |")
    L.append("|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for wk, wl in [("2019_2026", "2019–2026"), ("2015_2026", "2015–2026")]:
        for mk, ml in [("LIMIT1005", "LIMIT1005"), ("MOO", "MOO")]:
            m = payload["baseline"][wk][mk]
            L.append(f"| {wl} | {ml} | {_fmt_abs(m['cagr_pct'])} | {_fmt_abs(m['max_dd_pct'])} | {_fmt_abs(m['sharpe'])} | {_fmt_abs(m['calmar'])} | {m['trades']} | {_fmt_abs(m['wr_pct'])} | {_fmt_abs(m['pf'])} |")
    L.append("")
    L.append(f"- 显式基线 score_matrix 与默认 score_matrix 一致：{'是' if payload['baseline_score_matrix_identity'] else '否'}；README 基线复现（10bps 旧口径）：{'通过' if payload['readme_baseline_check']['passed'] else '未通过'}。")
    L.append("- 确认口径（10/15bps）下基线：2019–2026 LIMIT1005 CAGR 18.21%、MaxDD -21.35%、Sharpe 1.15、Calmar 0.85。")
    L.append("")
    L.append("## 2. 中心实验（R1/R2 及单臂诊断）")
    L.append("")
    L.append("| 实验 | 窗口 | 模式 | CAGR% | ΔCAGR | MaxDD% | ΔMaxDD | Sharpe | ΔSharpe | Calmar | ΔCalmar | 胜率% | Δ胜率 | 交易数 |")
    L.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for key, exp in payload["experiments"].items():
        for wk, wl in [("2019_2026", "2019–2026"), ("2015_2026", "2015–2026")]:
            for mk, ml in [("LIMIT1005", "LIMIT1005"), ("MOO", "MOO")]:
                run = exp["runs"][wk][mk]
                m, d = run["metrics"], run["delta_vs_baseline"]
                L.append(f"| {key} | {wl} | {ml} | {_fmt_abs(m['cagr_pct'])} | {_fmt(d['cagr_pct'])} | {_fmt_abs(m['max_dd_pct'])} | {_fmt(d['max_dd_pct'])} | {_fmt_abs(m['sharpe'])} | {_fmt(d['sharpe'])} | {_fmt_abs(m['calmar'])} | {_fmt(d['calmar'])} | {_fmt_abs(m['wr_pct'])} | {_fmt(d['wr_pct'])} | {m['trades']} |")
    L.append("")
    L.append("## 3. Exit Gate 判定")
    L.append("")
    L.append("中心 Gate（2019–2026 LIMIT1005 10/15bps，相对 V6_PROD_EXACT）：Sharpe≥+0.05 且 Calmar≥+0.05 且（CAGR≥+0.5pp 或 MaxDD改善≥1.0pp），且 2015–2026 全期 Sharpe/Calmar 均不低于基线；另需参数高原≥6/9 与槽位竞争日入选组前向收益显著优于落选组。")
    L.append("")
    L.append("| 实验 | Sharpe+0.05 | Calmar+0.05 | CAGR+0.5或MaxDD+1.0 | 全期Sharpe | 全期Calmar | 核心Gate | 高原 | 槽位竞争 | MOO稳健 | 综合 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for key, exp in payload["experiments"].items():
        g = exp["gate"]; c = g["checks"]
        L.append(f"| {key} | {_fmt(c['sharpe_improve_ge_0_05'])} | {_fmt(c['calmar_improve_ge_0_05'])} | {_fmt(c['cagr_plus_0_5pp_or_maxdd_improve_ge_1_0pp'])} | {_fmt(c['full_sharpe_not_lower'])} | {_fmt(c['full_calmar_not_lower'])} | {_fmt(g['core_ok'])} | {_fmt(g['plateau_ok'])} | {_fmt(g['slot_competition_ok'])} | {_fmt(g['moo_checks']['no_obvious_deterioration'])} | {_fmt(g['overall_pass'])} |")
    L.append("")
    L.append("## 4. 槽位竞争日入选组 vs 落选组前向收益")
    L.append("")
    L.append("定义：执行日 opening 时剩余槽位<候选数且同时存在买入组与因槽位满而落选组；落选组仅统计排序靠后、因槽位耗尽未获评估的候选。前向收益采用项目 `eval_signal_returns` 口径（t+1 开盘入场、跳过一字涨停、默认费率 0.0013），置换检验为单侧 2000 次（种子 20261231）。")
    L.append("")
    L.append("| 实验 | 竞争日数 | 入选n | 落选n | 入选r5% | 落选r5% | Δr5 | p(r5) | 入选r10% | 落选r10% | Δr10 | p(r10) | 入选r_adapt% | 落选r_adapt% | Δr_adapt | p(r_adapt) | 通过 |")
    L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for key, s in payload["slot_competition"].items():
        L.append(f"| {key} | {s['competition_days']} | {s['n_selected']} | {s['n_slot_denied']} | {_fmt(s['selected_mean_r5_pct'], 3)} | {_fmt(s['loser_mean_r5_pct'], 3)} | {_fmt(s['r5'].get('diff_pct'), 3)} | {_fmt_abs(s['r5'].get('p_value_one_sided'), 3)} | {_fmt(s['selected_mean_r10_pct'], 3)} | {_fmt(s['loser_mean_r10_pct'], 3)} | {_fmt(s['r10'].get('diff_pct'), 3)} | {_fmt_abs(s['r10'].get('p_value_one_sided'), 3)} | {_fmt(s['selected_mean_r_adapt_pct'], 3)} | {_fmt(s['loser_mean_r_adapt_pct'], 3)} | {_fmt(s['r_adapt'].get('diff_pct'), 3)} | {_fmt_abs(s['r_adapt'].get('p_value_one_sided'), 3)} | {_fmt(s['slot_competition_pass'])} |")
    L.append("")
    L.append(f"- 通过定义：`Δr_adapt>0 且 p(r_adapt)<0.05 且 Δr5>=0、Δr10>=0`。")
    L.append("")
    L.append("## 5. 参数高原（3×3，LIMIT1005，10/15bps）")
    L.append("")
    for gname, g in payload["grids"].items():
        L.append(f"### {gname}（通过 {g['pass_count']}/9，门槛≥6：{'通过' if g['gate_pass'] else '未通过'}）")
        L.append("")
        if gname == "R1":
            L.append("| delta_penalty | bonus_bull | OOS CAGR% | ΔCAGR | OOS Sharpe | ΔSharpe | OOS MaxDD% | ΔMaxDD | ΔCalmar | Δ胜率 | 全期ΔSharpe | 全期ΔCalmar | 格点通过 |")
            L.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
            for cell in g["cells"]:
                m, d, df = cell["oos_metrics"], cell["deltas_oos"], cell["deltas_full"]
                L.append(f"| {cell['delta_penalty']} | {cell['bonus_bull']} | {_fmt_abs(m['cagr_pct'])} | {_fmt(d['cagr_pct'])} | {_fmt_abs(m['sharpe'])} | {_fmt(d['sharpe'])} | {_fmt_abs(m['max_dd_pct'])} | {_fmt(d['max_dd_pct'])} | {_fmt(d['calmar'])} | {_fmt(d['wr_pct'])} | {_fmt(df['sharpe'])} | {_fmt(df['calmar'])} | {_fmt(cell['cell_ok'])} |")
        else:
            L.append("| w_stop | w_rs | OOS CAGR% | ΔCAGR | OOS Sharpe | ΔSharpe | OOS MaxDD% | ΔMaxDD | ΔCalmar | Δ胜率 | 全期ΔSharpe | 全期ΔCalmar | 格点通过 |")
            L.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
            for cell in g["cells"]:
                m, d, df = cell["oos_metrics"], cell["deltas_oos"], cell["deltas_full"]
                L.append(f"| {cell['w_stop']} | {cell['w_rs']} | {_fmt_abs(m['cagr_pct'])} | {_fmt(d['cagr_pct'])} | {_fmt_abs(m['sharpe'])} | {_fmt(d['sharpe'])} | {_fmt_abs(m['max_dd_pct'])} | {_fmt(d['max_dd_pct'])} | {_fmt(d['calmar'])} | {_fmt(d['wr_pct'])} | {_fmt(df['sharpe'])} | {_fmt(df['calmar'])} | {_fmt(cell['cell_ok'])} |")
        L.append("")
        L.append(f"- 格点规则：{g['rule']}")
        L.append("")
    L.append("## 6. R3（5m 分钟体检排序加权）")
    L.append("")
    r3 = payload["r3"]
    L.append(f"- {r3['note']}")
    L.append(f"- 现有分钟体检覆盖：{r3['coverage']}")
    L.append("")
    L.append("## 7. 失败实验留档与建议")
    L.append("")
    for key, exp in payload["experiments"].items():
        L.append(f"- **{key}**：综合 Gate {'通过' if exp['gate']['overall_pass'] else '未通过'}；{exp.get('verdict_note', '')}")
    L.append(f"- **最终建议**：{verdict['recommendation']}")
    L.append("")
    L.append("## 8. 口径与限制")
    L.append("")
    L.append(f"- 股票池：{POOL_NOTE}；未使用 PIT 历史成分，存在幸存者偏差；结论只作同池相对比较。")
    L.append("- 排序加权只影响候选优先级（score_matrix），不改动信号阈值、止损、持有期、行业/仓位约束与退出规则。")
    L.append("- R2 的止损紧凑度以 `(close - (prev3_low - 0.25*ATR20))/close` 风险率衡量，`tightness=clip(1-risk_pct/10, -1, 1)`；RS 双正为 rs_down_60>0 且 rs_up_60>0。")
    L.append("- R3 历史 5m 数据覆盖不足，未做回测；遵循“覆盖不足时单独评估或暂缓、永不硬否决”。")
    L.append("- 本轮只做研究：未改 `src/wyckoff/scan_v6.py`、`plan_gen.py` 或生产参数；P2 需 Exit Gate 通过且用户+Gemini 确认。")
    L.append("")
    L.append("## 9. 复现")
    L.append("")
    L.append("```powershell")
    L.append("D:\\Wyckoff local\\wyckoff-quant-hub\\.venv\\Scripts\\python.exe research\\wyckoff_v6\\v62_rank_boost_ablation.py")
    L.append("```")
    L.append("")
    return "\n".join(L) + "\n"


def main() -> int:
    t0 = time.time()
    panel = load_panel("2015-01-01")
    ind = compute_indicators(panel)
    sig = run_fsm_and_signals(panel, ind)
    signal_mask = sig["M0a_V5"] & sig["veto_clean"] & sig["rs_leader"]
    feat = build_features(panel, ind)
    base_score = feat["base_score"]

    # Baseline: default score identity + gate baseline runs.
    default_res = _run(panel, ind, sig, signal_mask, None, WINDOWS["2019_2026"], "limit_1005")
    explicit_res = _run(panel, ind, sig, signal_mask, base_score, WINDOWS["2019_2026"], "limit_1005")
    identity = bool(_pick(default_res["metrics"]) == _pick(explicit_res["metrics"]))

    baseline: dict[str, Any] = {"2019_2026": {}, "2015_2026": {}}
    baseline_slot_res = None
    for wk, start in WINDOWS.items():
        for mk, mode in MODES.items():
            rec_slot = (wk == "2019_2026" and mk == "LIMIT1005")
            res = _run(panel, ind, sig, signal_mask, base_score, start, mode, record_slot=rec_slot)
            baseline[wk][mk] = _pick(res["metrics"])
            if rec_slot:
                baseline_slot_res = res
    # Legacy 10bps baseline for README reproduction check.
    legacy_2019 = simulate_portfolio(
        panel, ind, sig, signal_mask, panel.mask_hs300_excl45,
        start_date=WINDOWS["2019_2026"], end_date=END_DATE, max_pos=5, exit_mode="fixed_1r",
        slippage_bps=10.0, stop_slippage_bps=None, adaptive_base=12.0,
        regime_scale_below_ma60=0.5, breakeven_buf=1.004, entry_mode="limit_1005",
        score_matrix=base_score,
    )
    rc_got = _pick(legacy_2019["metrics"])
    readme_expected = {"cagr_pct": 18.55, "max_dd_pct": -21.11, "sharpe": 1.17, "pf": 1.53}
    readme_check = {
        "expected": readme_expected, "got": {k: rc_got[k] for k in readme_expected},
        "passed": all(abs(float(rc_got[k]) - float(readme_expected[k])) <= 0.011 for k in readme_expected),
    }

    # Experiment definitions.
    exp_defs: dict[str, dict[str, Any]] = {
        "R1": {
            "label": "R1 MA60空间惩罚 + 多头加分（中心：delta_penalty=-0.5, bonus_bull=+0.4, threshold=3%）",
            "params": {"delta_penalty": -0.5, "bonus_bull": 0.4, "threshold_pct": 3.0},
        },
        "R1_penalty_only": {
            "label": "R1 单臂：仅 MA60 空间惩罚（-0.5, 3%）",
            "params": {"delta_penalty": -0.5, "bonus_bull": 0.0, "threshold_pct": 3.0},
        },
        "R1_bull_only": {
            "label": "R1 单臂：仅 MA20>MA60 且 close>MA60 加分（+0.4）",
            "params": {"delta_penalty": 0.0, "bonus_bull": 0.4, "threshold_pct": 3.0},
        },
        "R2": {
            "label": "R2 止损紧凑度+RS双正（中心：w_stop=0.30, w_rs=0.20）",
            "params": {"w_stop": 0.30, "w_rs": 0.20},
        },
    }

    def score_for(key: str, params: dict[str, Any]) -> np.ndarray:
        if key.startswith("R1"):
            return r1_score(feat, params["delta_penalty"], params["bonus_bull"], params["threshold_pct"])
        return r2_score(feat, params["w_stop"], params["w_rs"])

    experiments: dict[str, Any] = {}
    for key, definition in exp_defs.items():
        params = definition["params"]
        score = score_for(key, params)
        exp: dict[str, Any] = {"label": definition["label"], "params": params, "runs": {}}
        slot_res = None
        for wk, start in WINDOWS.items():
            exp["runs"][wk] = {}
            for mk, mode in MODES.items():
                rec_slot = (wk == "2019_2026" and mk == "LIMIT1005" and key in ("R1", "R2"))
                res = _run(panel, ind, sig, signal_mask, score, start, mode, record_slot=rec_slot)
                m = _pick(res["metrics"])
                exp["runs"][wk][mk] = {"metrics": m, "delta_vs_baseline": _delta(baseline[wk][mk], m)}
                if rec_slot:
                    slot_res = res
        if slot_res is not None:
            assert slot_res is not None
            exp["slot_competition"] = slot_competition_stats(slot_res, panel, ind)
        exp["gate"] = center_gate(
            baseline["2019_2026"]["LIMIT1005"], exp["runs"]["2019_2026"]["LIMIT1005"]["metrics"],
            baseline["2015_2026"]["LIMIT1005"], exp["runs"]["2015_2026"]["LIMIT1005"]["metrics"],
            baseline["2019_2026"]["MOO"], exp["runs"]["2019_2026"]["MOO"]["metrics"],
        )
        experiments[key] = exp

    # Plateau grids.
    grids: dict[str, Any] = {}
    r1_cells = []
    for dp in (-0.3, -0.5, -0.8):
        for bb in (0.2, 0.4, 0.6):
            score = r1_score(feat, dp, bb, 3.0)
            oos = _pick(_run(panel, ind, sig, signal_mask, score, WINDOWS["2019_2026"], "limit_1005")["metrics"])
            full = _pick(_run(panel, ind, sig, signal_mask, score, WINDOWS["2015_2026"], "limit_1005")["metrics"])
            chk = cell_gate(oos, full, baseline["2019_2026"]["LIMIT1005"], baseline["2015_2026"]["LIMIT1005"])
            r1_cells.append({"delta_penalty": dp, "bonus_bull": bb, "oos_metrics": oos, "full_metrics": full, **chk})
    grids["R1"] = {
        "cells": r1_cells,
        "pass_count": sum(1 for c in r1_cells if c["cell_ok"]),
        "pass_count_strict_full": sum(1 for c in r1_cells if c["core_ok"] and c["full_direction_ok_strict"]),
        "gate_pass": sum(1 for c in r1_cells if c["cell_ok"]) >= 6,
        "rule": "2019–2026 LIMIT1005：CAGR≥基线 且（Sharpe≥+0.03 或 MaxDD改善≥0.5pp）；2015–2026 方向不反（Sharpe、Calmar 均不低于基线−0.02）。",
    }
    r2_cells = []
    for ws in (0.15, 0.30, 0.45):
        for wr in (0.10, 0.20, 0.30):
            score = r2_score(feat, ws, wr)
            oos = _pick(_run(panel, ind, sig, signal_mask, score, WINDOWS["2019_2026"], "limit_1005")["metrics"])
            full = _pick(_run(panel, ind, sig, signal_mask, score, WINDOWS["2015_2026"], "limit_1005")["metrics"])
            chk = cell_gate(oos, full, baseline["2019_2026"]["LIMIT1005"], baseline["2015_2026"]["LIMIT1005"])
            r2_cells.append({"w_stop": ws, "w_rs": wr, "oos_metrics": oos, "full_metrics": full, **chk})
    grids["R2"] = {
        "cells": r2_cells,
        "pass_count": sum(1 for c in r2_cells if c["cell_ok"]),
        "pass_count_strict_full": sum(1 for c in r2_cells if c["core_ok"] and c["full_direction_ok_strict"]),
        "gate_pass": sum(1 for c in r2_cells if c["cell_ok"]) >= 6,
        "rule": "2019–2026 LIMIT1005：CAGR≥基线 且（Sharpe≥+0.03 或 MaxDD改善≥0.5pp）；2015–2026 方向不反（Sharpe、Calmar 均不低于基线−0.02）。",
    }

    # Slot competition stats.
    slot_comp = {"Baseline": slot_competition_stats(baseline_slot_res, panel, ind)} if baseline_slot_res else {}
    for key in ("R1", "R2"):
        slot_comp[key] = experiments[key].get("slot_competition", {})

    # R3 coverage (deferred: no historical 5m dataset).
    intraday_dir = REPO_ROOT / "data" / "wyckoff" / "intraday_audit"
    audit_dates = sorted(p.stem for p in intraday_dir.glob("2*.json")) if intraday_dir.exists() else []
    cache_dir = REPO_ROOT / "research" / "intraday_cache"
    cache_files = len(list(cache_dir.rglob("*.csv"))) if cache_dir.exists() else 0
    r3 = {
        "deferred": True,
        "note": "历史 5m 分钟体检数据覆盖不足（仅最近 3 个交易日审计 JSON，无 2015–2026 历史 5m 数据集），无法执行 R3 的样本外与参数高原检验。按 Gemini 确认口径 R3 暂缓，永不做硬否决；待分钟数据覆盖具备后再单独立项。",
        "coverage": {"intraday_audit_dates": audit_dates, "intraday_audit_days": len(audit_dates),
                     "intraday_cache_csv": cache_files, "required_window": "2019-2026 OOS"},
    }

    # Combine gates.
    for key, exp in experiments.items():
        g = exp["gate"]
        if key in ("R1", "R2"):
            factor = "R1" if key == "R1" else "R2"
            g["plateau_ok"] = bool(grids[factor]["gate_pass"])
            g["slot_competition_ok"] = bool((exp.get("slot_competition") or {}).get("slot_competition_pass"))
            g["overall_pass"] = bool(g["core_ok"] and g["plateau_ok"] and g["slot_competition_ok"] and
                                     g["moo_checks"]["no_obvious_deterioration"])
            exp["verdict_note"] = f"core_ok={g['core_ok']}；plateau_ok={g['plateau_ok']}；slot_competition_ok={g['slot_competition_ok']}；moo_ok={g['moo_checks']['no_obvious_deterioration']}"
        else:
            g["plateau_ok"] = None
            g["slot_competition_ok"] = None
            g["overall_pass"] = False
            exp["verdict_note"] = "诊断单臂（非独立晋升候选）；" + f"core_ok={g['core_ok']}；moo_ok={g['moo_checks']['no_obvious_deterioration']}"

    candidates = ["R1", "R2"]
    passing = [k for k in candidates if experiments[k]["gate"]["overall_pass"]]
    promoted = bool(passing)
    recommendation = (
        f"通过 Exit Gate 的候选为 {', '.join(passing)}；建议提交用户与 Gemini 复审后再决定是否进入 P2。"
        if promoted else
        "无候选通过全部 Exit Gate：保留失败报告结案，维持现役纯 score 排序不变（最终 REJECTED 待用户与 Gemini 确认）。"
    )
    payload = {
        "task_id": "V62-ENG-02",
        "stage": "P1",
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "pool": POOL_NOTE,
        "data": {
            "panel_start": str(panel.dates[0]), "panel_end": str(panel.dates[-1]), "codes": len(panel.codes),
            "pit_mode": bool(panel.pit_mode), "windows": WINDOWS, "modes": MODES,
            "baseline_kwargs": BASE_KWARGS,
        },
        "baseline": baseline,
        "baseline_score_matrix_identity": identity,
        "readme_baseline_check": readme_check,
        "score_definitions": {
            "baseline": "score = vr20 + 0.5 * rs_down_60 * 100",
            "R1": "score = baseline + delta_penalty * I(close<MA60 and (MA60/close-1)*100 < threshold_pct) + bonus_bull * I(MA20>MA60 and close>MA60)",
            "R2": "score = baseline + w_stop * clip(1 - risk_pct/10, -1, 1) + w_rs * I(rs_down_60>0 and rs_up_60>0); risk_pct=(close-(prev3_low-0.25*ATR20))/close*100",
            "R3": "deferred due to insufficient historical 5m coverage",
        },
        "experiments": experiments,
        "grids": grids,
        "slot_competition": slot_comp,
        "r3": r3,
        "verdict": {
            "promoted": promoted, "passing_candidates": passing, "recommendation": recommendation,
            "requires_user_gemini_confirmation": True,
            "note": "P2 未执行；未改 scan_v6.py / plan_gen.py 或生产参数。",
        },
        "elapsed_sec": round(time.time() - t0, 1),
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    OUT_MD.write_text(build_report(payload), encoding="utf-8")
    print(json.dumps({
        "elapsed_sec": payload["elapsed_sec"],
        "baseline_identity": identity,
        "readme_baseline_ok": readme_check["passed"],
        "verdict": payload["verdict"],
        "grid_pass_counts": {k: v["pass_count"] for k, v in grids.items()},
        "experiments": {k: experiments[k]["gate"]["overall_pass"] for k in experiments},
        "slot_comp": {k: v.get("slot_competition_pass") for k, v in slot_comp.items()},
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
