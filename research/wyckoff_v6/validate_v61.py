#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Wyckoff v6.1 Robustness, Plateau, Soft-Regime & Stress-Test Validation."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from research.wyckoff_v6.backtest import deflated_sharpe_ratio, simulate_portfolio, summarize_trades
from research.wyckoff_v6.data_loader import load_panel
from research.wyckoff_v6.fsm import run_fsm_and_signals
from research.wyckoff_v6.indicators import compute_indicators

OUT_JSON = REPO_ROOT / "research" / "wyckoff_v61_validation.json"
REPORT_MD = REPO_ROOT / "research" / "wyckoff_v6_backtest_report.md"


def _annual_series(arr: np.ndarray, dates: np.ndarray) -> dict[str, float]:
    out: dict[str, float] = {}
    years = sorted({str(d)[:4] for d in dates})
    for y in years:
        idx = np.where(np.array([str(d).startswith(y) for d in dates]))[0]
        if len(idx) >= 2:
            i0 = max(0, idx[0] - 1)
            out[y] = round(float((arr[idx[-1]] / arr[i0] - 1.0) * 100.0), 2)
    return out


def _drop_top_k_stats(rets: list[float], pnls: list[float], k: int = 5) -> dict[str, Any]:
    if len(rets) <= k:
        return {}
    order = np.argsort(rets)  # ascending
    keep = order[:-k]
    r_all = np.array(rets, dtype=np.float64)
    r_drop = r_all[keep]
    top_rets = [round(float(r_all[i] * 100.0), 2) for i in order[-k:][::-1]]
    p_all = np.array(pnls, dtype=np.float64)
    p_drop_sum = float(p_all[keep].sum())
    p_all_sum = float(p_all.sum())
    return {
        "orig": summarize_trades(r_all),
        "drop_top5": summarize_trades(r_drop),
        "top5_trade_rets_pct": top_rets,
        "orig_total_pnl_rmb": round(p_all_sum, 0),
        "drop_top5_total_pnl_rmb": round(p_drop_sum, 0),
        "top5_pnl_share_pct": round(float((p_all_sum - p_drop_sum) / max(abs(p_all_sum), 1.0) * 100.0), 1),
    }


def run_nested_walk_forward(
    panel: Any,
    ind: dict[str, Any],
    sig: dict[str, Any],
    signal_mask: np.ndarray,
    col_mask: np.ndarray,
    folds: list[tuple[str, str]],
    *,
    hold_candidates: tuple[int, ...] = (8, 10, 12, 15, 20),
    regime_scale: float = 0.5,
    slippage_bps: float = 10.0,
    breakeven_buf: float = 1.004,
    entry_mode: str = "moo",
    max_pos: int = 5,
) -> dict[str, Any]:
    """Strict nested Walk-Forward: select best hold strictly on IS prefix, freeze for OOS fold (FIX-09)."""
    dates = panel.dates
    fold_out: list[dict[str, Any]] = []
    oos_rets_all: list[np.ndarray] = []
    for sd, ed in folds:
        is_end_idx = int(np.searchsorted(dates, sd)) - 1
        if is_end_idx < 10:
            continue
        is_end = str(dates[is_end_idx])
        best_h = hold_candidates[0]
        best_sh = -1e9
        is_scores: dict[str, float] = {}
        for h in hold_candidates:
            r_is = simulate_portfolio(
                panel, ind, sig, signal_mask, col_mask,
                start_date=str(dates[0]), end_date=is_end, max_pos=max_pos,
                exit_mode="fixed_1r", slippage_bps=slippage_bps,
                hold_days_int=h, regime_scale_below_ma60=regime_scale,
                breakeven_buf=breakeven_buf, entry_mode=entry_mode,
            )
            sh = float(r_is["metrics"].get("sharpe", 0.0))
            is_scores[f"{h}d"] = sh
            if sh > best_sh:
                best_sh = sh
                best_h = h
        r_oos = simulate_portfolio(
            panel, ind, sig, signal_mask, col_mask,
            start_date=sd, end_date=ed, max_pos=max_pos,
            exit_mode="fixed_1r", slippage_bps=slippage_bps,
            hold_days_int=best_h, regime_scale_below_ma60=regime_scale,
            breakeven_buf=breakeven_buf, entry_mode=entry_mode,
        )
        si = int(np.searchsorted(dates, sd))
        ei = int(np.searchsorted(dates, ed, side="right") - 1)
        if ei > si:
            nv = r_oos["nav"][si : ei + 1]
            oos_rets_all.append(nv[1:] / nv[:-1] - 1.0)
        fold_out.append({
            "start": sd,
            "end": ed,
            "is_end": is_end,
            "selected_hold": int(best_h),
            "is_sharpe_by_hold": is_scores,
            "oos_metrics": r_oos["metrics"],
        })
    stitched = np.concatenate(oos_rets_all) if oos_rets_all else np.array([], dtype=np.float64)
    return {
        "entry_mode": entry_mode,
        "hold_candidates": list(hold_candidates),
        "folds": fold_out,
        "dsr": deflated_sharpe_ratio(stitched, n_trials=len(hold_candidates)),
    }


def main() -> int:
    t0 = time.time()
    panel = load_panel("2015-01-01")
    ind = compute_indicators(panel)
    sig = run_fsm_and_signals(panel, ind)

    v5_mask = sig["M0a_V5"]
    v5_dv = v5_mask & sig["veto_clean"]
    v5_dv_rs = v5_dv & sig["rs_leader"]

    # Exclude sh601377 mask
    idx_601377 = panel.codes.index("sh601377") if "sh601377" in panel.codes else -1
    mask_excl45_clean = panel.mask_hs300_excl45.copy()
    if idx_601377 >= 0:
        mask_excl45_clean[idx_601377] = False

    # 1. Horizon Plateau Check on V5 + DistVeto (HS300_excl45, max_pos=5)
    plateau: list[dict[str, Any]] = []
    for label, h_int, a_base in [
        ("5d", 5, None),
        ("7d", 7, None),
        ("10d", 10, None),
        ("12d", 12, None),
        ("15d", 15, None),
        ("20d", 20, None),
        ("30d", 30, None),
        ("adaptive_12", None, 12.0),
    ]:
        r0 = simulate_portfolio(
            panel, ind, sig, v5_dv, panel.mask_hs300_excl45,
            start_date="2015-01-01", max_pos=5, exit_mode="fixed_1r",
            slippage_bps=0.0, hold_days_int=h_int, adaptive_base=a_base,
        )
        r10 = simulate_portfolio(
            panel, ind, sig, v5_dv, panel.mask_hs300_excl45,
            start_date="2015-01-01", max_pos=5, exit_mode="fixed_1r",
            slippage_bps=10.0, hold_days_int=h_int, adaptive_base=a_base,
        )
        plateau.append({
            "horizon": label,
            "s0": r0["metrics"],
            "s10": r10["metrics"],
            "s10_15_22": r10["sub"].get("2015_2022", {}),
            "s10_23_26": r10["sub"].get("2023_2026", {}),
        })

    # 2. Soft Regime Scaling & Combinations (10bps realistic + 0bps reference)
    configs = [
        # (name, mask, h_int, soft_scale, max_pos, half2r)
        ("V5_baseline_f20_p5",          v5_mask,  20, 1.0, 5, False),
        ("V61_DistVeto_f10_p5",         v5_dv,    10, 1.0, 5, False),
        ("V61_DistVeto_f10_soft05_p5",  v5_dv,    10, 0.5, 5, False),
        ("V61_DistVeto_f10_soft05_RS",  v5_dv_rs, 10, 0.5, 5, False),
        ("V61_DistVeto_f12_soft05_p5",  v5_dv,    12, 0.5, 5, False),
        ("V61_DistVeto_f10_soft05_p2",  v5_dv,    10, 0.5, 2, False),
        ("V61_DistVeto_f10_half2r_p5",  v5_dv,    10, 1.0, 5, True),
        ("V61_DistVeto_f20_soft05_p5",  v5_dv,    20, 0.5, 5, False),
    ]
    universe_results: dict[str, dict[str, Any]] = {}
    for uname, umask in [
        ("HS300_excl45", panel.mask_hs300_excl45),
        ("HS300_300", panel.mask_hs300),
        ("Pool45", panel.mask_pool45),
    ]:
        u_out: dict[str, Any] = {}
        for name, msk, hi, sc, mp, h2r in configs:
            r10 = simulate_portfolio(
                panel, ind, sig, msk, umask,
                start_date="2015-01-01", max_pos=mp, exit_mode="fixed_1r",
                slippage_bps=10.0, hold_days_int=hi,
                regime_scale_below_ma60=sc, fixed_1r_half2r=h2r,
                breakeven_buf=1.003,
            )
            r0 = simulate_portfolio(
                panel, ind, sig, msk, umask,
                start_date="2015-01-01", max_pos=mp, exit_mode="fixed_1r",
                slippage_bps=0.0, hold_days_int=hi,
                regime_scale_below_ma60=sc, fixed_1r_half2r=h2r,
                breakeven_buf=1.003,
            )
            u_out[name] = {
                "s10": r10["metrics"],
                "s0": r0["metrics"],
                "s10_15_22": r10["sub"].get("2015_2022", {}),
                "s10_23_26": r10["sub"].get("2023_2026", {}),
            }
        universe_results[uname] = u_out

    # 3. Walk-Forward 2019-2026 (4 x 2y folds) + 12-year calendar returns on HS300_excl45 (10bps)
    folds = [
        ("2019-01-01", "2020-12-31"),
        ("2021-01-01", "2022-12-31"),
        ("2023-01-01", "2024-12-31"),
        ("2025-01-01", "2026-12-31"),
    ]
    wf_targets = [
        ("V5_baseline_f20_p5",         v5_mask,  20, 1.0, 5, False),
        ("V61_DistVeto_f10_p5",        v5_dv,    10, 1.0, 5, False),
        ("V61_DistVeto_f10_soft05_p5", v5_dv,    10, 0.5, 5, False),
        ("V61_DistVeto_f10_soft05_RS", v5_dv_rs, 10, 0.5, 5, False),
        ("V61_DistVeto_f12_soft05_p5", v5_dv,    12, 0.5, 5, False),
        ("V61_DistVeto_f10_half2r_p5", v5_dv,    10, 1.0, 5, True),
        ("V61_DistVeto_f20_soft05_p5", v5_dv,    20, 0.5, 5, False),
    ]
    wf_results: dict[str, Any] = {}
    for name, msk, hi, sc, mp, h2r in wf_targets:
        f_list = []
        for sd, ed in folds:
            rr = simulate_portfolio(
                panel, ind, sig, msk, panel.mask_hs300_excl45,
                start_date=sd, end_date=ed, max_pos=mp, exit_mode="fixed_1r",
                slippage_bps=10.0, hold_days_int=hi,
                regime_scale_below_ma60=sc, fixed_1r_half2r=h2r, breakeven_buf=1.003,
            )
            f_list.append(rr["metrics"])
        rs = simulate_portfolio(
            panel, ind, sig, msk, panel.mask_hs300_excl45,
            start_date="2019-01-01", end_date="2026-12-31", max_pos=mp, exit_mode="fixed_1r",
            slippage_bps=10.0, hold_days_int=hi,
            regime_scale_below_ma60=sc, fixed_1r_half2r=h2r, breakeven_buf=1.003,
        )
        wf_results[name] = {"folds": f_list, "stitched_19_26": rs["metrics"]}

    # Calendar year benchmarks
    hs300_ann = _annual_series(panel.b_close, panel.dates)
    ew_nav = np.cumprod(1.0 + np.where(np.arange(len(panel.ew_excl45_ret)) == 0, 0.0, panel.ew_excl45_ret))
    ew_ann = _annual_series(ew_nav, panel.dates)

    # 4. Stress Tests on V61_DistVeto_f10_p5 & V61_DistVeto_f10_soft05_p5 (HS300_excl45)
    stress: dict[str, Any] = {}
    for label, msk, hi, sc in [
        ("V61_DistVeto_f10_p5", v5_dv, 10, 1.0),
        ("V61_DistVeto_f10_soft05_p5", v5_dv, 10, 0.5),
        ("V61_DistVeto_f10_soft05_RS", v5_dv_rs, 10, 0.5),
    ]:
        base10 = simulate_portfolio(
            panel, ind, sig, msk, panel.mask_hs300_excl45,
            start_date="2015-01-01", max_pos=5, exit_mode="fixed_1r",
            slippage_bps=10.0, hold_days_int=hi, regime_scale_below_ma60=sc, breakeven_buf=1.003,
        )
        no_601377 = simulate_portfolio(
            panel, ind, sig, msk, mask_excl45_clean,
            start_date="2015-01-01", max_pos=5, exit_mode="fixed_1r",
            slippage_bps=10.0, hold_days_int=hi, regime_scale_below_ma60=sc, breakeven_buf=1.003,
        )
        slip20 = simulate_portfolio(
            panel, ind, sig, msk, panel.mask_hs300_excl45,
            start_date="2015-01-01", max_pos=5, exit_mode="fixed_1r",
            slippage_bps=20.0, hold_days_int=hi, regime_scale_below_ma60=sc, breakeven_buf=1.003,
        )
        stress[label] = {
            "base_10bps": base10["metrics"],
            "excl_sh601377_10bps": no_601377["metrics"],
            "slip_20bps": slip20["metrics"],
            "drop_top5_trades": _drop_top_k_stats(base10["closed_rets"], base10["closed_pnls"], k=5),
        }

    # 5. Exact Production Spec comparison (MOO vs limit_1005), Hold Sensitivity, Multi-Start & Nested WF (FIX-09)
    prod_exact_moo = simulate_portfolio(
        panel, ind, sig, v5_dv_rs, panel.mask_hs300_excl45,
        start_date="2015-01-01", max_pos=5, exit_mode="fixed_1r",
        slippage_bps=10.0, adaptive_base=12.0, regime_scale_below_ma60=0.5,
        breakeven_buf=1.004, entry_mode="moo",
    )
    prod_exact_lim = simulate_portfolio(
        panel, ind, sig, v5_dv_rs, panel.mask_hs300_excl45,
        start_date="2015-01-01", max_pos=5, exit_mode="fixed_1r",
        slippage_bps=10.0, adaptive_base=12.0, regime_scale_below_ma60=0.5,
        breakeven_buf=1.004, entry_mode="limit_1005",
    )
    prod_exact_moo_19_26 = simulate_portfolio(
        panel, ind, sig, v5_dv_rs, panel.mask_hs300_excl45,
        start_date="2019-01-01", end_date="2026-12-31", max_pos=5, exit_mode="fixed_1r",
        slippage_bps=10.0, adaptive_base=12.0, regime_scale_below_ma60=0.5,
        breakeven_buf=1.004, entry_mode="moo",
    )
    prod_exact_lim_19_26 = simulate_portfolio(
        panel, ind, sig, v5_dv_rs, panel.mask_hs300_excl45,
        start_date="2019-01-01", end_date="2026-12-31", max_pos=5, exit_mode="fixed_1r",
        slippage_bps=10.0, adaptive_base=12.0, regime_scale_below_ma60=0.5,
        breakeven_buf=1.004, entry_mode="limit_1005",
    )
    hold_sensitivity: list[dict[str, Any]] = []
    for label, h_int, a_base in [
        ("8d", 8, None), ("9d", 9, None), ("10d", 10, None), ("11d", 11, None),
        ("12d", 12, None), ("13d", 13, None), ("14d", 14, None), ("adaptive_12", None, 12.0),
    ]:
        rr = simulate_portfolio(
            panel, ind, sig, v5_dv_rs, panel.mask_hs300_excl45,
            start_date="2015-01-01", max_pos=5, exit_mode="fixed_1r",
            slippage_bps=10.0, hold_days_int=h_int, adaptive_base=a_base,
            regime_scale_below_ma60=0.5, breakeven_buf=1.004, entry_mode="moo",
        )
        hold_sensitivity.append({"horizon": label, "s10": rr["metrics"]})

    multi_start: list[dict[str, Any]] = []
    base_start_idx = int(np.searchsorted(panel.dates, "2015-01-01"))
    for offset in range(5):
        s_idx = min(base_start_idx + offset, len(panel.dates) - 10)
        sd_off = str(panel.dates[s_idx])
        rr = simulate_portfolio(
            panel, ind, sig, v5_dv_rs, panel.mask_hs300_excl45,
            start_date=sd_off, max_pos=5, exit_mode="fixed_1r",
            slippage_bps=10.0, adaptive_base=12.0, regime_scale_below_ma60=0.5,
            breakeven_buf=1.004, entry_mode="moo",
        )
        multi_start.append({"offset": offset, "start_date": sd_off, "metrics": rr["metrics"]})

    nested_wf = run_nested_walk_forward(
        panel, ind, sig, v5_dv_rs, panel.mask_hs300_excl45, folds,
        hold_candidates=(8, 10, 12, 15, 20), regime_scale=0.5,
        slippage_bps=10.0, breakeven_buf=1.004, entry_mode="moo",
    )

    payload = {
        "generated_at": str(panel.dates[-1]),
        "elapsed_sec": round(time.time() - t0, 1),
        "pit_mode": bool(getattr(panel, "pit_mode", False)),
        "plateau": plateau,
        "universe_results": universe_results,
        "walk_forward_10bps": wf_results,
        "calendar_benchmarks": {"hs300": hs300_ann, "ew_excl45": ew_ann},
        "stress_tests": stress,
        "prod_exact": {
            "V6_PROD_EXACT_MOO": prod_exact_moo["metrics"],
            "V6_PROD_EXACT_LIMIT1005": prod_exact_lim["metrics"],
            "V6_PROD_EXACT_MOO_19_26": prod_exact_moo_19_26["metrics"],
            "V6_PROD_EXACT_LIMIT1005_19_26": prod_exact_lim_19_26["metrics"],
        },
        "hold_sensitivity_8_14": hold_sensitivity,
        "multi_start_stability": multi_start,
        "nested_walk_forward": nested_wf,
    }
    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # Append / Replace Section 6 in wyckoff_v6_backtest_report.md
    md_lines: list[str] = []
    md_lines.append("## 6. v6.1 稳健性压力测试、年度拆解与实盘晋升评估")
    md_lines.append("")
    md_lines.append("> **本节口径**：全部核心对比采用**双边 10bps 滑点 + 万 3 最低 ¥5 佣金 + 卖出万 5 印花税 + T+1 + 一字涨跌停锁死 + 真实价格最小手取整**（`breakeven_buf=1.003`）。主验收场仍为 `HS300_excl45`（291 只）。")
    md_lines.append("")

    # 6.1 Horizon Plateau
    md_lines.append("### 6.1 持有周期高原检验（`V5 + DistVeto`，`HS300_excl45`，`max_pos=5`）")
    md_lines.append("| 持有周期 | 0bps CAGR/DD/Sh | 10bps CAGR | 10bps MaxDD | 10bps Sh | 10bps Cal | 笔数 | WR | PF | 均持仓日 | 仓位% | 15–22→23–26 (10bps) |")
    md_lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for p in plateau:
        m0, m10, s1, s2 = p["s0"], p["s10"], p["s10_15_22"], p["s10_23_26"]
        md_lines.append(
            f"| `{p['horizon']}` | {m0['cagr_pct']:+.1f}%/{m0['max_dd_pct']:.1f}%/{m0['sharpe']:.2f} | "
            f"{m10['cagr_pct']:+.2f}% | {m10['max_dd_pct']:.1f}% | {m10['sharpe']:.2f} | {m10['calmar']:.2f} | "
            f"{m10['trades']} | {m10['wr_pct']:.1f}% | {m10['pf']:.2f} | {m10['avg_hold_d']:.1f} | {m10['exposure_pct']:.1f}% | "
            f"{s1.get('cagr_pct',0):+.1f}% → {s2.get('cagr_pct',0):+.1f}% |"
        )
    md_lines.append("")

    # 6.2 Multi-universe comparison (10bps)
    for uname in ["HS300_excl45", "HS300_300", "Pool45"]:
        md_lines.append(f"### 6.2 多股票池组合对比（`{uname}`，`10bps` 滑点，2015–2026）")
        md_lines.append("| 方案 | 0bps CAGR | 10bps CAGR | 超额 HS300 | 超额等权 | MaxDD | Sharpe | Calmar | 笔数 | WR | PF | 仓位% | 15–22→23–26 |")
        md_lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
        for name, d in universe_results[uname].items():
            m0, m10, s1, s2 = d["s0"], d["s10"], d["s10_15_22"], d["s10_23_26"]
            md_lines.append(
                f"| `{name}` | {m0['cagr_pct']:+.2f}% | {m10['cagr_pct']:+.2f}% | {m10['excess_hs300_pct']:+.2f}% | "
                f"{m10['excess_ew_pct']:+.2f}% | {m10['max_dd_pct']:.1f}% | {m10['sharpe']:.2f} | {m10['calmar']:.2f} | "
                f"{m10['trades']} | {m10['wr_pct']:.1f}% | {m10['pf']:.2f} | {m10['exposure_pct']:.1f}% | "
                f"{s1.get('cagr_pct',0):+.1f}% → {s2.get('cagr_pct',0):+.1f}% |"
            )
        md_lines.append("")

    # 6.3 Walk-Forward 2019-2026 (10bps)
    md_lines.append("### 6.3 Walk-Forward 样本外（`HS300_excl45`，`10bps` 滑点，2019–2026）")
    md_lines.append("| 方案 | 19–20 | 21–22 | 23–24 | 25–26 | 连续 19–26 CAGR | 超额 HS300 | 超额等权 | MaxDD | Sharpe | 笔数 | PF |")
    md_lines.append("|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for name, d in wf_results.items():
        fcs = [f"{f['cagr_pct']:+.1f}%/{f['max_dd_pct']:.0f}%" for f in d["folds"]]
        st = d["stitched_19_26"]
        md_lines.append(
            f"| `{name}` | {fcs[0]} | {fcs[1]} | {fcs[2]} | {fcs[3]} | "
            f"{st['cagr_pct']:+.2f}% | {st['excess_hs300_pct']:+.2f}% | {st['excess_ew_pct']:+.2f}% | "
            f"{st['max_dd_pct']:.1f}% | {st['sharpe']:.2f} | {st['trades']} | {st['pf']:.2f} |"
        )
    md_lines.append("")

    # 6.4 Calendar year table (2015-2026)
    years = sorted(hs300_ann.keys())
    md_lines.append("### 6.4 逐年收益拆解（`HS300_excl45`，`10bps` 滑点，2015–2026）")
    cal_keys = ["V5_baseline_f20_p5", "V61_DistVeto_f10_p5", "V61_DistVeto_f10_soft05_p5", "V61_DistVeto_f10_soft05_RS"]
    md_lines.append("| 年份 | HS300 | 等权池 | `V5_f20` | `V61_f10` | `V61_f10_soft05` | `V61_f10_soft05_RS` |")
    md_lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for y in years:
        vals = [universe_results["HS300_excl45"][ck]["s10"]["annual_pct"].get(y, 0.0) for ck in cal_keys]
        md_lines.append(
            f"| `{y}` | {hs300_ann.get(y,0):+.1f}% | {ew_ann.get(y,0):+.1f}% | "
            + " | ".join(f"{v:+.1f}%" for v in vals)
            + " |"
        )
    md_lines.append("")

    # 6.5 Stress Tests
    md_lines.append("### 6.5 压力测试（排除 `sh601377` / 剔除前 5 大盈利笔 / `20bps` 高滑点）")
    md_lines.append("| 方案 | 基准 10bps | 剔除 `sh601377` (10bps) | 20bps 高滑点 | 剔除前 5 大盈利笔（PF / 均值% / 前5占比） |")
    md_lines.append("|---|---|---|---|---|")
    for label, st in stress.items():
        b, n6, s20, d5 = st["base_10bps"], st["excl_sh601377_10bps"], st["slip_20bps"], st["drop_top5_trades"]
        d5_txt = (
            f"PF {d5['orig']['pf']}→**{d5['drop_top5']['pf']}** / "
            f"{d5['orig']['mean']:+.2f}%→**{d5['drop_top5']['mean']:+.2f}%** / "
            f"前5占总盈 {d5['top5_pnl_share_pct']:.1f}% (`{d5['top5_trade_rets_pct']}`)"
        )
        md_lines.append(
            f"| `{label}` | {b['cagr_pct']:+.2f}%/{b['max_dd_pct']:.1f}%/Sh {b['sharpe']:.2f} | "
            f"{n6['cagr_pct']:+.2f}%/{n6['max_dd_pct']:.1f}%/Sh {n6['sharpe']:.2f} | "
            f"{s20['cagr_pct']:+.2f}%/{s20['max_dd_pct']:.1f}%/Sh {s20['sharpe']:.2f} | {d5_txt} |"
        )
    md_lines.append("")
    # 6.6 Exact Production Spec (V6_PROD_EXACT), Hold Sensitivity, Multi-Start & Nested WF / DSR
    md_lines.append("### 6.6 精确生产规格（`V6_PROD_EXACT`）、逐日周期敏感性与严格嵌套 Walk-Forward / DSR")
    md_lines.append("| 精确生产规格 | 区间 | CAGR | 超额 HS300 | 超额等权 | MaxDD | Sharpe | Calmar | 笔数 | WR | PF | 仓位% |")
    md_lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for k_name, span_lbl in [
        ("V6_PROD_EXACT_MOO", "2015–2026"),
        ("V6_PROD_EXACT_LIMIT1005", "2015–2026"),
        ("V6_PROD_EXACT_MOO_19_26", "2019–2026"),
        ("V6_PROD_EXACT_LIMIT1005_19_26", "2019–2026"),
    ]:
        pm = payload["prod_exact"][k_name]
        md_lines.append(
            f"| `{k_name}` | {span_lbl} | {pm['cagr_pct']:+.2f}% | {pm['excess_hs300_pct']:+.2f}% | "
            f"{pm['excess_ew_pct']:+.2f}% | {pm['max_dd_pct']:.1f}% | {pm['sharpe']:.2f} | {pm['calmar']:.2f} | "
            f"{pm['trades']} | {pm['wr_pct']:.1f}% | {pm['pf']:.2f} | {pm['exposure_pct']:.1f}% |"
        )
    md_lines.append("")

    md_lines.append("**逐日持有周期敏感性（`V5 + DistVeto + RS + soft05 + MOO`，`10bps`，`breakeven_buf=1.004`）**")
    md_lines.append("| 周期 | CAGR | 超额等权 | MaxDD | Sharpe | 笔数 | WR | PF | 均持仓日 |")
    md_lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for hs in hold_sensitivity:
        hm = hs["s10"]
        md_lines.append(
            f"| `{hs['horizon']}` | {hm['cagr_pct']:+.2f}% | {hm['excess_ew_pct']:+.2f}% | {hm['max_dd_pct']:.1f}% | "
            f"{hm['sharpe']:.2f} | {hm['trades']} | {hm['wr_pct']:.1f}% | {hm['pf']:.2f} | {hm['avg_hold_d']:.1f} |"
        )
    md_lines.append("")

    ms_cagrs = [x["metrics"]["cagr_pct"] for x in multi_start]
    ms_shs = [x["metrics"]["sharpe"] for x in multi_start]
    md_lines.append(
        f"**多起始日槽位稳定性（offset 0..4）**：CAGR 区间 `{min(ms_cagrs):+.2f}% ~ {max(ms_cagrs):+.2f}%`，"
        f"Sharpe 区间 `{min(ms_shs):.2f} ~ {max(ms_shs):.2f}`。"
    )
    fold_desc = " / ".join(
        f"{f['start'][:4]}-{f['end'][:4]} 选 `{f['selected_hold']}d` (OOS {f['oos_metrics']['cagr_pct']:+.1f}%/Sh {f['oos_metrics']['sharpe']:.2f})"
        for f in nested_wf["folds"]
    )
    dsr_m = nested_wf["dsr"]
    md_lines.append(
        f"**严格嵌套 Walk-Forward（候选 {nested_wf['hold_candidates']}）**：{fold_desc}；"
        f"拼接 OOS **DSR = `{dsr_m['dsr_prob']:.4f}`**（年化 SR `{dsr_m['sr_ann']:.2f}` vs 门槛 SR₀ `{dsr_m['sr0_ann']:.2f}`，`n_trials={int(dsr_m['n_trials'])}`，`n_obs={int(dsr_m['n_obs'])}`）。"
    )
    md_lines.append("")

    if not getattr(panel, "pit_mode", False):
        md_lines.append("> **幸存者偏差提示（FIX-08）**：当前未检测到 `hs300_pit_membership.csv`，本次运行使用静态成分股掩码，结果含幸存者偏差，请同步参考相对等权池超额收益。")
        md_lines.append("")
    md_lines.append(f"---\n*v6.1 稳健性校验耗时 {time.time()-t0:.1f}s；研究参考，不构成投资建议。*")

    existing = REPORT_MD.read_text(encoding="utf-8")
    marker = "## 6. v6.1 稳健性压力测试"
    if marker in existing:
        existing = existing[: existing.index(marker)].rstrip() + "\n\n"
    else:
        # Remove old trailing footer separator if present
        if "\n---\n*耗时" in existing:
            existing = existing[: existing.index("\n---\n*耗时")].rstrip() + "\n\n"
        else:
            existing = existing.rstrip() + "\n\n"
    REPORT_MD.write_text(existing + "\n".join(md_lines) + "\n", encoding="utf-8")

    print(f"[DONE] Saved {OUT_JSON} and updated {REPORT_MD} ({time.time()-t0:.1f}s)", flush=True)
    # Print concise summary
    print("=== PLATEAU (10bps, HS300_excl45) ===")
    for p in plateau:
        m = p["s10"]
        print(f"  {p['horizon']:12s}: CAGR={m['cagr_pct']:+6.2f}% DD={m['max_dd_pct']:6.1f}% Sh={m['sharpe']:.2f} Cal={m['calmar']:.2f} PF={m['pf']:.2f} n={m['trades']:4d}")
    print("=== HS300_excl45 (10bps) ===")
    for name, d in universe_results["HS300_excl45"].items():
        m = d["s10"]
        print(f"  {name:26s}: CAGR={m['cagr_pct']:+6.2f}% ExEW={m['excess_ew_pct']:+6.2f}% DD={m['max_dd_pct']:6.1f}% Sh={m['sharpe']:.2f} Cal={m['calmar']:.2f} PF={m['pf']:.2f} exp={m['exposure_pct']:4.1f}%")
    print("=== STRESS (HS300_excl45) ===")
    for label, st in stress.items():
        print(f"  {label}: base10={st['base_10bps']['cagr_pct']:+.2f}% excl601377={st['excl_sh601377_10bps']['cagr_pct']:+.2f}% slip20={st['slip_20bps']['cagr_pct']:+.2f}% drop5_PF={st['drop_top5_trades']['drop_top5']['pf']}")
    print(f"=== V6_PROD_EXACT (pit_mode={payload['pit_mode']}) ===")
    for k_name, pm in payload["prod_exact"].items():
        print(f"  {k_name:29s}: CAGR={pm['cagr_pct']:+6.2f}% ExEW={pm['excess_ew_pct']:+6.2f}% DD={pm['max_dd_pct']:6.1f}% Sh={pm['sharpe']:.2f} PF={pm['pf']:.2f} n={pm['trades']}")
    print(f"=== NESTED WF DSR ===")
    print(f"  folds={[(f['start'][:4]+'-'+f['end'][:4], f['selected_hold'], f['oos_metrics']['cagr_pct'], f['oos_metrics']['sharpe']) for f in nested_wf['folds']]}")
    print(f"  DSR={nested_wf['dsr']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
