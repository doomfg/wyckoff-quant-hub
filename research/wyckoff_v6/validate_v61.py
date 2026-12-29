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

from research.wyckoff_v6.backtest import simulate_portfolio, summarize_trades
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

    payload = {
        "generated_at": str(panel.dates[-1]),
        "elapsed_sec": round(time.time() - t0, 1),
        "plateau": plateau,
        "universe_results": universe_results,
        "walk_forward_10bps": wf_results,
        "calendar_benchmarks": {"hs300": hs300_ann, "ew_excl45": ew_ann},
        "stress_tests": stress,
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
