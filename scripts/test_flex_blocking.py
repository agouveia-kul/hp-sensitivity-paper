# -*- coding: utf-8 -*-
"""Checks of blocking detection, masking and event truth on a synthetic pool (no data needed).

    python -m pytest scripts/test_flex_blocking.py -q
"""
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
pytest.importorskip('hp_common')
import flex_blocking as B  # noqa: E402


def synthetic_pool(n_hp=6, n_free=4, seed=0, block=(10, 11), blocked=(0, 1, 2, 3)):
    rng = np.random.default_rng(seed)
    idx = pd.date_range('2023-01-01', '2023-12-31 23:45', freq='15min')
    nd = len(idx) // 96
    Td = 8 + 10 * np.sin(2 * np.pi * (np.arange(nd) - 100) / 365) + rng.normal(0, 2, nd)
    T15 = np.repeat(Td, 96)
    hp = np.zeros((n_hp, len(idx)))
    for i in range(n_hp):
        base = np.repeat(0.25 * np.maximum(0, 15 - Td) + 0.1, 96) * rng.uniform(0.8, 1.2)
        x = base * (1 + 0.1 * rng.normal(size=len(idx))).clip(0.2)
        x = np.minimum(x, 4.0)
        if i in blocked:
            X = x.reshape(nd, 96)
            a, b = block[0] * 4, block[1] * 4
            cut = X[:, a:b].sum(1)
            X[:, a:b] = 0.0
            X[:, b:b + 8] += cut[:, None] / 8 * 0.9      # rebound, 90% of curtailed
            x = X.ravel()
        hp[i] = x
    hh = [f'h{i}' for i in range(n_hp)] + [f'f{i}' for i in range(n_free)]
    other = rng.uniform(0.2, 0.6, (len(hh), len(idx)))
    return dict(index=idx, hp_mat=hp.astype(np.float32), other_mat=other.astype(np.float32),
                hp_households=hh[:n_hp], households=hh, weather_of={h: 'KLO' for h in hh},
                temperature={'KLO': T15}), Td


def test_detect_finds_block_and_rebound():
    p, Td = synthetic_pool()
    det = B.detect_pool(p, stations=('KLO',))
    for i in range(4):
        runs, ev = det[i]
        assert runs == [(10, 11)]
        assert len(ev) > 100 and ev.off.mean() > 0.95
        assert np.median(ev.rebound / ev.curtailed) == pytest.approx(0.9, abs=0.15)
    for i in (4, 5):
        assert det[i][0] == [] and len(det[i][1]) == 0


def test_mask_conserves_energy_and_removes_dip():
    p, Td = synthetic_pool()
    det = B.detect_pool(p, stations=('KLO',))
    q = B.masked_pool(p, det)
    d0 = p['hp_mat'].reshape(6, -1, 96).sum(2); d1 = q['hp_mat'].reshape(6, -1, 96).sum(2)
    assert np.allclose(d0, d1, rtol=1e-4)
    X1 = q['hp_mat'][0].reshape(-1, 96)
    cold = Td < 5
    assert X1[cold, 40:44].mean() > 0.5 * X1[cold, 32:40].mean()
    assert np.array_equal(q['hp_mat'][5], p['hp_mat'][5])
    # rebound peak removed from the robust peak
    from hp_capacity import robust_series_peak
    assert robust_series_peak(q['hp_mat'][0]) < robust_series_peak(p['hp_mat'][0])


def test_event_truth_runs():
    p, Td = synthetic_pool()
    det = B.detect_pool(p, stations=('KLO',))
    E, C, A = B.event_truth(p, det, km=0.02)
    assert E.hp.nunique() == 4 and len(C) == 9 and len(A) > 50
    assert A.attrs['run'] == (10, 11)
    # a tiny comfort term is exceeded by fully-off events, a huge one is not
    light = C[(C.C == 'light') & (C.band == 0.5)].share_exceeding.iloc[0]
    heavy = C[(C.C == 'heavy') & (C.band == 2.0)].share_exceeding.iloc[0]
    assert heavy <= light
    assert A.participation.median() > 0.9


def test_use_pool_patches_outputs():
    O = pytest.importorskip('outputs')
    p, Td = synthetic_pool()
    for st in ('Hg', 'MqO'):
        p['temperature'][st] = p['temperature']['KLO']
    det = B.detect_pool(p, stations=('KLO',))
    q = B.masked_pool(p, det)
    with B.use_pool(p):
        c0 = O._daily_pools(include_wpuq=False)['KLO']['cap'].copy()
    with B.use_pool(q):
        K1 = O._daily_pools(include_wpuq=False)['KLO']
        c1 = K1['cap'].copy()
        h1 = O._kloten_hourly()['hp']
    assert (c1[:4] < c0[:4]).all() and np.allclose(c1[4:], c0[4:])
    assert h1.shape == (6, 8760)
    assert not O._DAILY_POOLS          # caches restored to their (empty) state
