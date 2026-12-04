# -*- coding: utf-8 -*-
"""Checks of the 1R1C window flexibility (no data needed).

    python -m pytest scripts/test_flex_1r1c.py -q
"""
import os
import sys

import numpy as np
import pytest
from scipy.optimize import linprog

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flex_1r1c as F  # noqa: E402


def lp_flex(p_base, p_max, C, H, dT, dl, cop, direction, steps=400):
    """Max shifted energy over dl by a discretised LP (exact-discretisation 1R1C)."""
    dt = dl / steps
    a = np.exp(-H * dt / C) if H > 0 else 1.0
    g = (1 - a) / H * cop if H > 0 else cop * dt / C       # dT_{k+1} = a dT_k + g dP_k
    # dT_k = sum_{j<k} a^{k-1-j} g dP_j ; constraint sign: up dT_k <= dT, down -dT_k <= dT
    s = 1 if direction == 'up' else -1
    A = np.zeros((steps, steps))
    for k in range(1, steps + 1):
        A[k - 1, :k] = g * a ** (k - 1 - np.arange(k))
    lo, hi = (0, p_max - p_base) if direction == 'up' else (0, p_base)   # magnitude of the deviation
    res = linprog(-np.ones(steps) * dt, A_ub=A, b_ub=np.full(steps, dT), bounds=[(lo, hi)] * steps,
                  method='highs')
    assert res.success
    return -res.fun


@pytest.mark.parametrize('H', [0.0, 0.5, 2.0, 6.0])
@pytest.mark.parametrize('dl', [1, 4, 8])
@pytest.mark.parametrize('dT', [0.5, 2.0])
def test_closed_form_matches_lp(H, dl, dT):
    p_base, p_max, C, cop = 6.0, 20.0, 12.5, 3.0
    r = F.window_flex(p_base, p_max, C, H, dT, dT, dl, cop)
    for d in ('up', 'down'):
        ref = lp_flex(p_base, p_max, C, H, dT, dl, cop, d)
        assert r['E_' + d] == pytest.approx(ref, rel=2e-3, abs=1e-3), (d, H, dl, dT)


def test_h_zero_limit_is_min_form():
    p_base, p_max, C, cop, dT = 5.0, 15.0, 10.0, 3.0, 1.0
    for dl in (0.5, 1, 2, 4, 8):
        r = F.window_flex(p_base, p_max, C, 0.0, dT, dT, dl, cop)
        assert r['E_up'] == pytest.approx(min((p_max - p_base) * dl, C * dT / cop))
        assert r['E_down'] == pytest.approx(min(p_base * dl, C * dT / cop))
    # small H converges to the same
    r0 = F.window_flex(p_base, p_max, C, 0.0, dT, dT, 4, cop)
    r1 = F.window_flex(p_base, p_max, C, 1e-6, dT, dT, 4, cop)
    assert r1['E_up'] == pytest.approx(r0['E_up'], rel=1e-5)


def test_binding_flags():
    # long window, small C -> comfort-limited; short window, big C -> power-limited
    r = F.window_flex(5.0, 15.0, 2.0, 0.5, 0.5, 0.5, 8, 3.0)
    assert r['cl_up'] and r['cl_down']
    r = F.window_flex(5.0, 15.0, 200.0, 0.5, 2.0, 2.0, 1, 3.0)
    assert not r['cl_up'] and not r['cl_down']


def test_zero_headroom():
    r = F.window_flex(15.0, 15.0, 10.0, 1.0, 1.0, 1.0, 4, 3.0)
    assert r['E_up'] == 0 and not r['cl_up']
    r = F.window_flex(0.0, 15.0, 10.0, 1.0, 1.0, 1.0, 4, 3.0)
    assert r['E_down'] == 0


def test_window_mean():
    x = np.arange(10.0)
    m = F.window_mean(x, 3)
    assert m[0] == pytest.approx(1.0) and m[7] == pytest.approx(8.0)
    assert m[-1] == pytest.approx(9.0) and len(m) == 10


def _synthetic(nd=365, seed=0):
    rng = np.random.default_rng(seed)
    T = 8 + 10 * np.sin(2 * np.pi * (np.arange(nd) - 100) / 365) + rng.normal(0, 2, nd)
    sh, th, cap = 1.0, 15.0, 40.0
    hp = sh * np.maximum(0, th - T) + 0.5
    prof = 1 + 0.3 * np.sin(2 * np.pi * (np.arange(24) - 6) / 24)
    hph = (hp[:, None] * prof[None, :]).ravel()
    net = hp + 8 + 0.2 * np.maximum(0, 14 - T) + rng.normal(0, 0.3, nd)
    return T, hp, hph, net, cap


def test_identical_inputs_give_ratio_one():
    pytest.importorskip('hp_common')
    T, hp, hph, net, cap = _synthetic()
    orc, est, info = F.run_inputs(T, hp, hph, net, cap, 0.025)
    cfgs, allr = F.default_configs()
    L = F.evaluate_aggregate(T, orc, orc, info, 10, cfgs[:3], all_runs_for=cfgs[:1])
    L['agg'] = 0
    S = F.score(L)
    assert np.allclose(S.up_ratio, 1) and np.allclose(S.down_ratio, 1)
    assert set(S.run) == {'orc', 'est', 'orc+cap', 'orc+base', 'orc+H', 'est+cap', 'est+base', 'est+H'}


def test_end_to_end_synthetic():
    pytest.importorskip('hp_common')
    T, hp, hph, net, cap = _synthetic()
    orc, est, info = F.run_inputs(T, hp, hph, net, cap, 0.025)
    cfgs, allr = F.default_configs()
    L = F.evaluate_aggregate(T, orc, est, info, 10, cfgs, all_runs_for=allr)
    L['agg'] = 0
    S = F.score(L)
    # swapping every input back to the oracle reproduces the oracle
    full = {**est, 'cap': orc['cap'], 'base': orc['base'], 'H_e': orc['H_e']}
    L2 = F.evaluate_aggregate(T, orc, full, info, 10, allr)
    L2['agg'] = 0
    S2 = F.score(L2)
    e = S2[(S2.run == 'est') & (S2.bin == 'all')]
    assert np.allclose(e.up_ratio, 1) and np.allclose(e.down_ratio, 1)
    # comfort-limited share rises with the window
    o = S[(S.run == 'orc') & (S.bin == 'all') & (S.C == 'medium') & (S.band == 1.0)].sort_values('dl')
    assert np.all(np.diff(o.up_cl.to_numpy()) >= 0)
    md = F.report(S, __import__('pandas').DataFrame([{k: v for k, v in info.items() if k != 'r1'}]), 'synthetic')
    assert 'Attribution' in md
