#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Truncation invariance unit test: guarantees zero lookahead bias in indicators + FSM."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from research.wyckoff_v6.data_loader import load_panel
from research.wyckoff_v6.fsm import run_fsm_and_signals
from research.wyckoff_v6.indicators import compute_indicators


def main() -> int:
    cutoff = "2023-06-30"
    print(f"[test_no_lookahead] Loading truncated panel (<= {cutoff}) and full panel...", flush=True)
    p_full = load_panel(start_date="2015-01-01")
    p_trunc = load_panel(start_date="2015-01-01", end_date=cutoff)

    k = len(p_trunc.dates)
    assert np.array_equal(p_full.dates[:k], p_trunc.dates), "Date prefix mismatch"
    assert p_full.codes == p_trunc.codes, "Code order mismatch"

    ind_full = compute_indicators(p_full)
    ind_trunc = compute_indicators(p_trunc)

    sig_full = run_fsm_and_signals(p_full, ind_full)
    sig_trunc = run_fsm_and_signals(p_trunc, ind_trunc)

    # Check every array in indicators
    checked = 0
    for key, v_tr in ind_trunc.items():
        v_fl = ind_full[key][:k]
        if v_tr.dtype == bool:
            assert np.array_equal(v_tr, v_fl), f"Indicator bool mismatch on {key}"
        else:
            np.testing.assert_allclose(v_tr, v_fl, rtol=1e-10, atol=1e-12, equal_nan=True, err_msg=f"Indicator mismatch on {key}")
        checked += 1

    # Check every array in fsm/signals
    for key, v_tr in sig_trunc.items():
        v_fl = sig_full[key][:k]
        if v_tr.dtype == bool:
            assert np.array_equal(v_tr, v_fl), f"Signal bool mismatch on {key}"
        else:
            np.testing.assert_allclose(v_tr, v_fl, rtol=1e-10, atol=1e-12, equal_nan=True, err_msg=f"Signal mismatch on {key}")
        checked += 1

    # Verify non-empty signal counts on prefix
    for sk in ["M0a_V5", "M0b_4W", "M1a_FSM_SPRING", "M1b_FSM_SOS_JOC", "M1c_FSM_LPS", "M2a_BB_CHOKE", "M2c_BOX_REGIME", "dist_veto"]:
        n = int(sig_trunc[sk].sum())
        print(f"  {sk:18s}: {n:6d} events in prefix <= {cutoff}")
        assert n > 0 or sk == "M1c_FSM_LPS", f"Unexpected zero events for {sk}"

    print(f"[PASS] All {checked} indicator & FSM arrays are strictly causal (zero lookahead)!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
