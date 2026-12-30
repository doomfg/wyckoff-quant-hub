#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run full Wyckoff v6 signal & portfolio Walk-Forward experiment suite on clean hfq data."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from research.wyckoff_v6.backtest import eval_signal_returns, random_baseline, simulate_portfolio
from research.wyckoff_v6.data_loader import load_panel
from research.wyckoff_v6.fsm import run_fsm_and_signals
from research.wyckoff_v6.indicators import compute_indicators

RESULTS_JSON = REPO_ROOT / "research" / "wyckoff_v6_results.json"
REPORT_MD = REPO_ROOT / "research" / "wyckoff_v6_backtest_report.md"

SIGNAL_KEYS = [
    "M0a_V5",
    "M0a_B1",
    "M0b_4W",
    "M1a_FSM_SPRING",
    "M1b_FSM_SOS_JOC",
    "M1c_FSM_LPS",
    "M2a_BB_CHOKE",
    "M2b_DOJI_3BAR",
    "M2c_BOX_SINGLE",
    "M2c_BOX_SUSTAIN",
    "M2c_BOX_REGIME",
    "M2d_GOLDEN_PIT",
    "M3_V5_CORE",
    "M3_V5_RS",
    "M3_V6_UNFILTERED",
    "M3_V6_CORE",
    "M3_V6_STRICT",
]


def fmt_sig_cell(s: dict[str, Any]) -> str:
    return f"{s['n']}/{s['wr']:.1f}%/{s['mean']:+.2f}%/{s['pf']:.2f}"


def compute_benchmark_period(panel, col_mask, start_date: str, end_date: str) -> dict[str, Any]:
    from datetime import date as _date
    from research.wyckoff_v6.data_loader import compute_ew_ret

    si = int(np.searchsorted(panel.dates, start_date))
    ei = int(np.searchsorted(panel.dates, end_date, side="right") - 1)
    dt_slice = panel.dates[si : ei + 1]
    cal_days = (_date.fromisoformat(str(dt_slice[-1])) - _date.fromisoformat(str(dt_slice[0]))).days if len(dt_slice) >= 2 else 0
    n_years = max(cal_days / 365.25, 1e-6) if cal_days > 0 else max((ei - si + 1) / 243.0, 1e-6)
    bc = panel.b_close[si : ei + 1]
    b_cagr = float((bc[-1] / bc[0]) ** (1.0 / n_years) - 1.0)
    b_tot = float(bc[-1] / bc[0] - 1.0)
    b_dd = float((bc / np.maximum.accumulate(bc) - 1.0).min())
    if np.array_equal(col_mask, panel.mask_hs300_excl45):
        ew = panel.ew_excl45_ret[si : ei + 1]
    elif np.array_equal(col_mask, panel.mask_pool45):
        ew = panel.ew_pool45_ret[si : ei + 1]
    elif np.array_equal(col_mask, panel.mask_hs300):
        ew = panel.ew_hs300_ret[si : ei + 1]
    else:
        ew = compute_ew_ret(panel.close, panel.valid, col_mask)[si : ei + 1]
    ew_nav = np.cumprod(1.0 + np.where(np.arange(len(ew)) == 0, 0.0, ew))
    ew_cagr = float(ew_nav[-1] ** (1.0 / n_years) - 1.0)
    ew_tot = float(ew_nav[-1] - 1.0)
    ew_dd = float((ew_nav / np.maximum.accumulate(ew_nav) - 1.0).min())
    return {
        "hs300_tot_pct": round(b_tot * 100, 2),
        "hs300_cagr_pct": round(b_cagr * 100, 2),
        "hs300_dd_pct": round(b_dd * 100, 2),
        "ew_tot_pct": round(ew_tot * 100, 2),
        "ew_cagr_pct": round(ew_cagr * 100, 2),
        "ew_dd_pct": round(ew_dd * 100, 2),
    }


def main() -> int:
    t0 = time.time()
    print("[v6] Loading clean hfq panel (2015-01-01 to latest)...", flush=True)
    panel = load_panel(start_date="2015-01-01")
    print(
        f"[v6] Panel loaded: T={len(panel.dates)} ({panel.dates[0]}..{panel.dates[-1]}), "
        f"N={len(panel.codes)} (HS300={panel.mask_hs300.sum()}, Pool45={panel.mask_pool45.sum()}, Excl45={panel.mask_hs300_excl45.sum()})",
        flush=True,
    )

    print("[v6] Computing strictly causal indicators...", flush=True)
    ind = compute_indicators(panel)
    print(f"[v6] Indicators done ({time.time()-t0:.1f}s). Running FSM & signals...", flush=True)
    sig = run_fsm_and_signals(panel, ind)
    print(f"[v6] FSM done ({time.time()-t0:.1f}s).", flush=True)

    # 1. Benchmarks
    benchmarks = {
        "HS300_excl45_2015_2026": compute_benchmark_period(panel, panel.mask_hs300_excl45, "2015-01-01", "2026-12-31"),
        "HS300_excl45_2019_2026": compute_benchmark_period(panel, panel.mask_hs300_excl45, "2019-01-01", "2026-12-31"),
        "HS300_excl45_2015_2022": compute_benchmark_period(panel, panel.mask_hs300_excl45, "2015-01-01", "2022-12-31"),
        "HS300_excl45_2023_2026": compute_benchmark_period(panel, panel.mask_hs300_excl45, "2023-01-01", "2026-12-31"),
        "Pool45_2015_2026": compute_benchmark_period(panel, panel.mask_pool45, "2015-01-01", "2026-12-31"),
        "Pool45_2019_2026": compute_benchmark_period(panel, panel.mask_pool45, "2019-01-01", "2026-12-31"),
    }

    # 2. Signal-level forward return study
    print("[v6] Running signal-level study...", flush=True)
    sig_study: dict[str, dict[str, Any]] = {}
    for uname, umask in [("HS300_excl45", panel.mask_hs300_excl45), ("Pool45", panel.mask_pool45)]:
        u_res: dict[str, Any] = {}
        u_res["RANDOM"] = random_baseline(panel, ind, umask, sample_n=10000 if uname == "HS300_excl45" else 4000)
        for sk in SIGNAL_KEYS:
            u_res[sk] = eval_signal_returns(panel, ind, sig[sk], umask, horizons=(5, 10, 20, 40), adaptive_h=ind["n_eff_20"])
        sig_study[uname] = u_res

    # Breakout mask for repaired Livermore peer-relative time stop
    bo_mask = sig["M0b_4W"] | sig["M1b_FSM_SOS_JOC"] | sig["M2a_BB_CHOKE"] | sig["M2c_BOX_REGIME"]

    # 3. Portfolio Horizon Matrix (AI-era cycle question) on HS300_excl45 (primary) + Pool45
    print("[v6] Running portfolio horizon matrix...", flush=True)
    horizon_matrix: dict[str, Any] = {}
    for uname, umask in [("HS300_excl45", panel.mask_hs300_excl45), ("Pool45", panel.mask_pool45)]:
        hm: dict[str, Any] = {}
        for sk in ["M0a_V5", "M0b_4W", "M1b_FSM_SOS_JOC", "M2a_BB_CHOKE", "M2c_BOX_REGIME", "M3_V5_CORE", "M3_V6_CORE", "M3_V6_STRICT"]:
            hm[sk] = {}
            for hmode in ["fixed_5", "fixed_10", "fixed_20", "fixed_40", "adaptive"]:
                res = simulate_portfolio(
                    panel, ind, sig, sig[sk], umask,
                    start_date="2015-01-01", max_pos=5,
                    hold_mode=hmode, exit_mode="fixed_1r",
                    slippage_bps=0.0, is_breakout_mask=bo_mask,
                )
                hm[sk][hmode] = {"ALL": res["metrics"], "2015_2022": res["sub"].get("2015_2022", {}), "2023_2026": res["sub"].get("2023_2026", {})}
        horizon_matrix[uname] = hm

    # 4. Exit Ablation (M4), Position Sizing (E4 max_pos=2 vs 5), Slippage (0 vs 10bps), M5 Overlays
    print("[v6] Running M4 exit & M5 overlay ablations...", flush=True)
    ablation_configs = [
        # (label, sig_key, hold_mode, exit_mode, max_pos, slip_bps, loss_scale, dual_sleeve)
        ("V5_f20_1r_p5_s0",         "M0a_V5",         "fixed_20", "fixed_1r",       5,  0.0, False, False),
        ("V5_f20_1r_p2_s0",         "M0a_V5",         "fixed_20", "fixed_1r",       2,  0.0, False, False),
        ("V5_f20_1r_p5_s10",        "M0a_V5",         "fixed_20", "fixed_1r",       5, 10.0, False, False),
        ("V5_f20_struct_p5_s0",     "M0a_V5",         "fixed_20", "wyckoff_struct", 5,  0.0, False, False),
        ("V5_f20_half2r_p5_s0",     "M0a_V5",         "fixed_20", "wyckoff_half2r", 5,  0.0, False, False),
        ("V5_M3core_f20_struct_p5", "M3_V5_CORE",     "fixed_20", "wyckoff_struct", 5,  0.0, False, False),
        ("V5_M3rs_f20_struct_p5",   "M3_V5_RS",       "fixed_20", "wyckoff_struct", 5,  0.0, False, False),
        ("4W_f40_1r_p5_s0",         "M0b_4W",         "fixed_40", "fixed_1r",       5,  0.0, False, False),
        ("4W_ad_struct_p5_s0",      "M0b_4W",         "adaptive", "wyckoff_struct", 5,  0.0, False, False),
        ("V6unfilt_ad_1r_p5",       "M3_V6_UNFILTERED","adaptive","fixed_1r",       5,  0.0, False, False),
        ("V6core_f20_1r_p5",        "M3_V6_CORE",     "fixed_20", "fixed_1r",       5,  0.0, False, False),
        ("V6core_f20_struct_p5",    "M3_V6_CORE",     "fixed_20", "wyckoff_struct", 5,  0.0, False, False),
        ("V6core_ad_struct_p5",     "M3_V6_CORE",     "adaptive", "wyckoff_struct", 5,  0.0, False, False),
        ("V6core_ad_half2r_p5",     "M3_V6_CORE",     "adaptive", "wyckoff_half2r", 5,  0.0, False, False),
        ("V6core_ad_half2r_p5_s10", "M3_V6_CORE",     "adaptive", "wyckoff_half2r", 5, 10.0, False, False),
        ("V6core_ad_half2r_p5_ls",  "M3_V6_CORE",     "adaptive", "wyckoff_half2r", 5,  0.0, True,  False),
        ("V6core_ad_struct_p2",     "M3_V6_CORE",     "adaptive", "wyckoff_struct", 2,  0.0, False, False),
        ("V6strict_f20_1r_p5",      "M3_V6_STRICT",   "fixed_20", "fixed_1r",       5,  0.0, False, False),
        ("V6strict_ad_struct_p5",   "M3_V6_STRICT",   "adaptive", "wyckoff_struct", 5,  0.0, False, False),
        ("V6strict_ad_half2r_p5",   "M3_V6_STRICT",   "adaptive", "wyckoff_half2r", 5,  0.0, False, False),
        ("V6strict_ad_half2r_s10",  "M3_V6_STRICT",   "adaptive", "wyckoff_half2r", 5, 10.0, False, False),
        ("DualSleeve_ad_struct_p5", "M1b_FSM_SOS_JOC","adaptive", "wyckoff_struct", 5,  0.0, False, True),
        ("DualSleeve_ad_half2r_ls", "M1b_FSM_SOS_JOC","adaptive", "wyckoff_half2r", 5,  0.0, True,  True),
    ]
    ablations: dict[str, dict[str, Any]] = {}
    short_sleeve = sig["M2a_BB_CHOKE"] & sig["veto_clean"] & ind["b_above_ma60"][:, None]
    for uname, umask in [("HS300_excl45", panel.mask_hs300_excl45), ("Pool45", panel.mask_pool45)]:
        ab_u: dict[str, Any] = {}
        for label, sk, hm, em, mp, sl, ls, ds in ablation_configs:
            mask_use = (sig["M1b_FSM_SOS_JOC"] | sig["M1c_FSM_LPS"] | sig["M2c_BOX_REGIME"]) & sig["veto_clean"] & ind["b_above_ma60"][:, None] if ds else sig[sk]
            res = simulate_portfolio(
                panel, ind, sig, mask_use, umask,
                start_date="2015-01-01", max_pos=mp,
                hold_mode=hm, exit_mode=em,
                slippage_bps=sl, use_loss_scaling=ls,
                is_breakout_mask=bo_mask,
                stop_override=sig["fsm_stop"] if sk.startswith("M1") else None,
                dual_sleeve=ds,
                sleeve_short_mask=short_sleeve if ds else None,
            )
            ab_u[label] = {"ALL": res["metrics"], "2015_2022": res["sub"].get("2015_2022", {}), "2023_2026": res["sub"].get("2023_2026", {})}
        ablations[uname] = ab_u

    # 5. Walk-Forward OOS Evaluation (4 non-overlapping 2-year OOS folds: 2019-2026)
    print("[v6] Running Walk-Forward OOS folds (2019-2026)...", flush=True)
    folds = [("2019-01-01", "2020-12-31"), ("2021-01-01", "2022-12-31"), ("2023-01-01", "2024-12-31"), ("2025-01-01", "2026-12-31")]
    wf_candidates = [
        ("V5_baseline",        "M0a_V5",       "fixed_20", "fixed_1r",       5,  0.0, False),
        ("4W_benchmark",       "M0b_4W",       "fixed_20", "fixed_1r",       5,  0.0, False),
        ("V5_M3core_struct",   "M3_V5_CORE",   "fixed_20", "wyckoff_struct", 5,  0.0, False),
        ("V6core_ad_struct",   "M3_V6_CORE",   "adaptive", "wyckoff_struct", 5,  0.0, False),
        ("V6core_ad_half2r",   "M3_V6_CORE",   "adaptive", "wyckoff_half2r", 5,  0.0, False),
        ("V6strict_ad_struct", "M3_V6_STRICT", "adaptive", "wyckoff_struct", 5,  0.0, False),
        ("V6strict_ad_half2r", "M3_V6_STRICT", "adaptive", "wyckoff_half2r", 5,  0.0, False),
        ("V6core_f10_struct",  "M3_V6_CORE",   "fixed_10", "wyckoff_struct", 5,  0.0, False),
    ]
    walk_forward: dict[str, Any] = {}
    for uname, umask in [("HS300_excl45", panel.mask_hs300_excl45), ("Pool45", panel.mask_pool45)]:
        wf_u: dict[str, Any] = {}
        for label, sk, hm, em, mp, sl, ls in wf_candidates:
            fold_res = []
            for sd, ed in folds:
                r = simulate_portfolio(
                    panel, ind, sig, sig[sk], umask,
                    start_date=sd, end_date=ed, max_pos=mp,
                    hold_mode=hm, exit_mode=em, slippage_bps=sl, use_loss_scaling=ls,
                    is_breakout_mask=bo_mask,
                )
                fold_res.append(r["metrics"])
            # Also full stitched OOS 2019-2026 run (fresh 1M capital)
            r_all = simulate_portfolio(
                panel, ind, sig, sig[sk], umask,
                start_date="2019-01-01", end_date="2026-12-31", max_pos=mp,
                hold_mode=hm, exit_mode=em, slippage_bps=sl, use_loss_scaling=ls,
                is_breakout_mask=bo_mask,
            )
            wf_u[label] = {"folds": fold_res, "stitched_2019_2026": r_all["metrics"]}
        walk_forward[uname] = wf_u

    payload = {
        "generated_at": str(panel.dates[-1]),
        "elapsed_sec": round(time.time() - t0, 1),
        "universe_counts": {
            "total": len(panel.codes),
            "hs300": int(panel.mask_hs300.sum()),
            "pool45": int(panel.mask_pool45.sum()),
            "hs300_excl45": int(panel.mask_hs300_excl45.sum()),
        },
        "benchmarks": benchmarks,
        "signal_study": sig_study,
        "horizon_matrix": horizon_matrix,
        "ablations": ablations,
        "walk_forward": walk_forward,
    }
    RESULTS_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # Build concise, honest Chinese Markdown report
    lines: list[str] = []
    lines.append("# 威科夫 v6 研究回测与 Walk-Forward 实证报告")
    lines.append("")
    lines.append(f"> **数据**：`research/data_hs300/` 全样本 **336 只**（统一乘法后复权 `hfq`，含分红再投资；成交量单位：股；日期范围 `{panel.dates[0]}` 至 `{panel.dates[-1]}`）  ")
    lines.append("> **主验收场**：`HS300_excl45`（291 只沪深 300 剔除 Pool45，杜绝科技题材/幸存者过拟合）；`Pool45`（45 只）作副对照  ")
    lines.append("> **执行真实性**：`T+1`、一字涨跌停锁死、科创板 200 股/其余 100 股（按 `amount/vol` 真实成交均价取整）、佣金万 3 最低 ¥5 + 卖出印花税万 5、零前视偏差（`test_no_lookahead.py` 截断一致性通过）  ")
    lines.append("> **注意**：沪深 300 价格指数不含分红，而 `hfq` 含分红，因此报告**同时**对比 `sh000300` 与**等权股票池 (`EW_HS300_excl45` / `EW_Pool45`)**，防止股息与成分幸存偏差伪装成 alpha。")
    lines.append("")

    # Benchmarks table
    lines.append("## 1. 基准收益对照")
    lines.append("| 区间 / 池 | HS300 总收益 | HS300 CAGR | HS300 MaxDD | 等权池总收益 | 等权池 CAGR | 等权池 MaxDD |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for k, b in benchmarks.items():
        lines.append(f"| `{k}` | {b['hs300_tot_pct']:+.1f}% | {b['hs300_cagr_pct']:+.2f}% | {b['hs300_dd_pct']:.1f}% | {b['ew_tot_pct']:+.1f}% | {b['ew_cagr_pct']:+.2f}% | {b['ew_dd_pct']:.1f}% |")
    lines.append("")

    # Signal study tables
    for uname, title in [("HS300_excl45", "主验收场：`HS300_excl45`（291 只）"), ("Pool45", "副对照：`Pool45`（45 只）")]:
        lines.append(f"## 2. 信号层前瞻收益对照 — {title}")
        lines.append("口径：`t+1` 开盘买入（跳过一字涨停），扣双边 `0.13%` 成本。格式：`n / WR / 均值 / PF`。")
        lines.append("")
        lines.append("| 信号 | r5 (全期) | r10 (全期) | r20 (全期) | r40 (全期) | r_adapt (全期) | r20 (15–22) | r20 (23–26) |")
        lines.append("|---|---|---|---|---|---|---|---|")
        u_res = sig_study[uname]
        for sk in ["RANDOM"] + SIGNAL_KEYS:
            d = u_res[sk]
            ra = fmt_sig_cell(d["r_adapt"]["ALL"]) + f" (h={d['r_adapt']['mean_h']})" if "r_adapt" in d else "—"
            lines.append(
                f"| `{sk}` | {fmt_sig_cell(d['r5']['ALL'])} | {fmt_sig_cell(d['r10']['ALL'])} | "
                f"{fmt_sig_cell(d['r20']['ALL'])} | {fmt_sig_cell(d['r40']['ALL'])} | {ra} | "
                f"{fmt_sig_cell(d['r20']['15_22'])} | {fmt_sig_cell(d['r20']['23_26'])} |"
            )
        lines.append("")

    # Horizon matrix (AI-era cycle question)
    lines.append("## 3. AI 时代周期实验矩阵（组合层，`max_pos=5`，`fixed_1r`，`0bps`）")
    for uname in ["HS300_excl45", "Pool45"]:
        lines.append(f"### 3.x `{uname}` — 全期 / 2015–2022 / 2023–2026（CAGR / MaxDD / Sharpe / 笔数）")
        lines.append("| 信号 | `fixed_5` | `fixed_10` | `fixed_20` | `fixed_40` | `adaptive` |")
        lines.append("|---|---|---|---|---|---|")
        for sk in ["M0a_V5", "M0b_4W", "M1b_FSM_SOS_JOC", "M2a_BB_CHOKE", "M2c_BOX_REGIME", "M3_V5_CORE", "M3_V6_CORE", "M3_V6_STRICT"]:
            cells = []
            for hm in ["fixed_5", "fixed_10", "fixed_20", "fixed_40", "adaptive"]:
                m = horizon_matrix[uname][sk][hm]["ALL"]
                m1 = horizon_matrix[uname][sk][hm]["2015_2022"]
                m2 = horizon_matrix[uname][sk][hm]["2023_2026"]
                c_all = f"{m.get('cagr_pct',0):+.1f}%/{m.get('max_dd_pct',0):.1f}%/{m.get('sharpe',0):.2f} ({m.get('trades',0)})"
                c_sub = f"[{m1.get('cagr_pct',0):+.1f}%→{m2.get('cagr_pct',0):+.1f}%]" if m1 and m2 else ""
                cells.append(f"{c_all} {c_sub}")
            lines.append(f"| `{sk}` | " + " | ".join(cells) + " |")
        lines.append("")

    # Exit & Overlay Ablations (M4/M5)
    lines.append("## 4. M4 出场与 M5 组合层消融（2015–2026 全期）")
    for uname in ["HS300_excl45", "Pool45"]:
        lines.append(f"### `{uname}`")
        lines.append("| 方案 | CAGR | 超额 HS300 | 超额等权 | MaxDD | Sharpe | Calmar | 笔数 | WR | PF | 均持仓日 | 仓位% |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for label, d in ablations[uname].items():
            m = d["ALL"]
            lines.append(
                f"| `{label}` | {m['cagr_pct']:+.2f}% | {m['excess_hs300_pct']:+.2f}% | {m['excess_ew_pct']:+.2f}% | "
                f"{m['max_dd_pct']:.1f}% | {m['sharpe']:.2f} | {m['calmar']:.2f} | {m['trades']} | "
                f"{m['wr_pct']:.1f}% | {m['pf']:.2f} | {m['avg_hold_d']:.1f} | {m['exposure_pct']:.1f}% |"
            )
        lines.append("")

    # Walk-Forward OOS
    lines.append("## 5. Walk-Forward 样本外验证（2019–2026，4 段 × 2 年）")
    for uname in ["HS300_excl45", "Pool45"]:
        lines.append(f"### `{uname}`")
        lines.append("| 方案 | 19–20 | 21–22 | 23–24 | 25–26 | 连续 19–26 CAGR | 超额 HS300 | 超额等权 | MaxDD | Sharpe | 笔数 | PF |")
        lines.append("|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|")
        for label, d in walk_forward[uname].items():
            fcs = [f"{f.get('cagr_pct',0):+.1f}%/{f.get('max_dd_pct',0):.0f}%" for f in d["folds"]]
            st = d["stitched_2019_2026"]
            lines.append(
                f"| `{label}` | {fcs[0]} | {fcs[1]} | {fcs[2]} | {fcs[3]} | "
                f"{st['cagr_pct']:+.2f}% | {st['excess_hs300_pct']:+.2f}% | {st['excess_ew_pct']:+.2f}% | "
                f"{st['max_dd_pct']:.1f}% | {st['sharpe']:.2f} | {st['trades']} | {st['pf']:.2f} |"
            )
        lines.append("")

    lines.append(f"---\n*耗时 {time.time()-t0:.1f}s；研究参考，不构成投资建议。*")
    REPORT_MD.write_text("\n".join(lines), encoding="utf-8")
    print(f"[DONE] Saved {RESULTS_JSON} and {REPORT_MD} ({time.time()-t0:.1f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
