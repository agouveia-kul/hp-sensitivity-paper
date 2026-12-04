# -*- coding: utf-8 -*-
"""Utility tariff blocking in the Swiss HP data: masked rerun and event ground truth.

Swiss utilities can block heat pumps for set hours of the day on interruptible
tariffs. The 1R1C blocking scan of ``flex_1r1c`` found a recurring block on
cold days. This module

1. **detects** blocking events per HP and day from its hourly load: a recurring
   hour-of-day run (from cold days) in which the load drops below ``DROP``
   times the load in the hours around it;
2. **masks** them in the 15-min HP load: the block and the ``REBOUND_H`` hours
   after it are replaced by a line between the hour before and the hour after,
   rescaled to keep the span's energy. Daily energy is unchanged, so the daily
   net-load and HP-only fits barely move; what changes is the intraday shape
   (oracle hourly baseline) and the 99.9% robust peak (true capacity and the
   pilot m_h);
3. **reruns** the oracle-vs-estimate test of ``flex_1r1c`` on the masked pool
   and compares it with the unmasked run;
4. uses the events as **partial ground truth**. A blocking event is a real
   downward flexibility event of known length. For each one, the curtailed
   energy (counterfactual minus actual over the block, with the counterfactual
   the line between the hour before and the hour after the rebound) and the
   rebound (actual minus counterfactual after the block) are set against the
   1R1C E_down of the same window and day, with oracle and estimated inputs.
   Events in which a home stayed fully off also bound the comfort term: an
   assumed (C, band) whose E_down falls below the observed curtailment is
   inconsistent with the data (assuming comfort was kept, which is unobserved).

Time stamps are those of the pool (UTC). Only aggregated results go into the
report; per-HP tables are written locally as csv and should not be committed.

    python scripts/flex_blocking.py          # results in results/flex_blocking/
"""
import contextlib
import os
import sys

import numpy as np
import pandas as pd

import flex_1r1c as F

OUTDIR = os.path.join('results', 'flex_blocking')
DROP = 0.3            # block hour load below DROP x surrounding load
MIN_FRAC = 0.5        # ... on at least this share of cold days to count as a recurring block hour
T_COLD = 5.0          # degC, days used to find the recurring block hours
REBOUND_H = 2         # h after the block treated as rebound
CTX_H = 2             # h before the block and after the rebound used for the counterfactual
OFF_FRAC = 0.1        # a home is fully off if its block load is below this share of its counterfactual
SPD = 96              # 15-min slots per day


# ===========================================================================
# Detection
# ===========================================================================
def _runs(hours):
    """Contiguous runs [h0, h1) of a sorted list of hours (no wrap)."""
    out = []
    for h in hours:
        if out and h == out[-1][1]:
            out[-1][1] = h + 1
        else:
            out.append([h, h + 1])
    return [tuple(r) for r in out]


def _cf(x, h0, h1):
    """Counterfactual over [h0, h1 + REBOUND_H) of a flat hourly series x: line
    between the mean of CTX_H hours before and after. Returns (cf, ok)."""
    a, b = h0 - CTX_H, h1 + REBOUND_H + CTX_H
    if a < 0 or b > len(x):
        return None, False
    pre, post = np.nanmean(x[a:h0]), np.nanmean(x[h1 + REBOUND_H:b])
    if not (np.isfinite(pre) and np.isfinite(post)):
        return None, False
    n = h1 + REBOUND_H - h0
    t = (np.arange(n) + 0.5 + CTX_H / 2) / (n + CTX_H)          # mid-points between the context means
    return pre + (post - pre) * t, True


def detect(hourly, T_daily, cap):
    """Blocking events of one HP from its hourly load (flat, 24 per day).

    Returns (runs, events): the recurring block runs found on cold days, and a
    frame of events (day, h0, h1 absolute hours, cf_block kWh, actual_block kWh,
    rebound kWh, off flag).
    """
    x = np.asarray(hourly, float); nd = len(x) // 24
    X = x[:nd * 24].reshape(nd, 24); cold = np.asarray(T_daily)[:nd] < T_COLD
    if cold.sum() < 5:
        return [], pd.DataFrame()
    xc = X[cold]
    nb = np.stack([np.roll(xc, k, axis=1) for k in (-2, -1, 1, 2)]).mean(0)
    low = (xc < DROP * nb) & (nb > 0.05 * cap)
    hrs = list(np.where(np.nanmean(low, 0) >= MIN_FRAC)[0])
    runs = _runs(hrs)
    ev = []
    for h0, h1 in runs:
        for d in range(nd):
            a0, a1 = d * 24 + h0, d * 24 + h1
            cf, ok = _cf(x, a0, a1)
            if not ok:
                continue
            L = a1 - a0
            cfb, act = cf[:L].sum(), x[a0:a1].sum()
            if not (cfb > 0.05 * cap * L and act < DROP * cfb):
                continue
            reb = float(np.nansum(x[a1:a1 + REBOUND_H] - cf[L:]))
            ev.append(dict(day=d, h0=a0, h1=a1, len_h=L, cf_block=float(cfb), actual_block=float(act),
                           curtailed=float(cfb - act), rebound=reb, off=bool(act < OFF_FRAC * cfb)))
    return runs, pd.DataFrame(ev)


def detect_pool(p, stations=('KLO', 'Hg', 'MqO')):
    """Events of every HP of the combined pool at the given stations.

    Returns {hp_row: (runs, events)} keyed by row of ``p['hp_mat']``.
    """
    w = p['weather_of']
    hourly = pd.DataFrame(p['hp_mat'].T, index=p['index']).resample('h').mean().to_numpy().T
    Td = {st: pd.Series(p['temperature'][st], index=p['index']).resample('D').mean().to_numpy()
          for st in stations}
    from hp_capacity import robust_series_peak
    out = {}
    for i, h in enumerate(p['hp_households']):
        st = w.get(h)
        if st not in stations:
            continue
        out[i] = detect(hourly[i], Td[st], robust_series_peak(p['hp_mat'][i]))
    return out


# ===========================================================================
# Masking
# ===========================================================================
def mask_series(s15, events):
    """Copy of a 15-min series with each event's block + rebound span replaced by
    an energy-conserving line between the CTX_H hours before and after."""
    y = np.array(s15, dtype=float, copy=True)
    k = SPD // 24
    for e in events.itertuples():
        a, b = e.h0 * k, (e.h1 + REBOUND_H) * k
        pa, pb = a - CTX_H * k, b + CTX_H * k
        if pa < 0 or pb > len(y):
            continue
        pre, post = np.nanmean(y[pa:a]), np.nanmean(y[b:pb])
        seg = y[a:b]
        if not (np.isfinite(pre) and np.isfinite(post)) or np.isnan(seg).any():
            continue
        n = b - a
        line = pre + (post - pre) * (np.arange(n) + 0.5 + CTX_H * k / 2) / (n + CTX_H * k)
        if line.sum() > 0:
            line *= seg.sum() / line.sum()
        y[a:b] = line
    return y


def masked_pool(p, det):
    """Shallow copy of the combined pool with the detected events masked."""
    q = dict(p)
    hm = np.array(p['hp_mat'], copy=True)
    for i, (_, ev) in det.items():
        if len(ev):
            hm[i] = mask_series(hm[i], ev).astype(hm.dtype)
    q['hp_mat'] = hm
    return q


@contextlib.contextmanager
def use_pool(q):
    """Make ``outputs`` see pool ``q`` as the combined pool (memo caches reset)."""
    import hp_pools as hpp
    import outputs as O
    orig = hpp.build_pool_combined
    saved = (dict(O._DAILY_POOLS), dict(O._KLOTEN_HOURLY))
    O._DAILY_POOLS.clear(); O._KLOTEN_HOURLY.clear()
    hpp.build_pool_combined = lambda *a, **k: q
    try:
        yield
    finally:
        hpp.build_pool_combined = orig
        O._DAILY_POOLS.clear(); O._KLOTEN_HOURLY.clear()
        O._DAILY_POOLS.update(saved[0]); O._KLOTEN_HOURLY.update(saved[1])


# ===========================================================================
# Ground truth from events
# ===========================================================================
def event_truth(p, det, km, station='KLO'):
    """Blocking events as partial ground truth.

    (a) Per HP event: observed curtailment vs that home's oracle 1R1C E_down for
        the block length, for every C and band; share of fully-off events whose
        curtailment exceeds the model (configuration inconsistent with data).
    (b) Aggregate of all blocking HPs at the station, at their modal block run:
        observed aggregate curtailment and rebound per R1 day vs E_down with
        oracle and estimated inputs (net-load fit of those homes, pilot ``km``).
    Returns (per-event frame, consistency frame, aggregate-day frame).
    """
    from hp_common import fit_hockey_stick, T_BALANCE_BOUNDS
    from hp_capacity import robust_series_peak
    w = p['weather_of']
    T = pd.Series(p['temperature'][station], index=p['index']).resample('D').mean().to_numpy()
    hourly = pd.DataFrame(p['hp_mat'].T, index=p['index']).resample('h').mean().to_numpy().T
    rows = []
    for i, (runs, ev) in det.items():
        if w.get(p['hp_households'][i]) != station or not len(ev):
            continue
        cap = robust_series_peak(p['hp_mat'][i])
        daily = hourly[i][:len(T) * 24].reshape(len(T), 24).mean(1)
        ok = np.isfinite(daily) & np.isfinite(T)
        try:
            sh = fit_hockey_stick(T[ok], daily[ok], T_BALANCE_BOUNDS)[1]
        except Exception:
            continue
        e = ev.copy(); e['hp'] = i; e['cap'] = cap; e['s_h'] = sh; e['T'] = T[e.day.to_numpy()]
        rows.append(e)
    E = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()
    cons = []
    if len(E):
        for c in F.C_SPEC:
            for b in F.BAND_GRID:
                m = F.window_flex((E.cf_block / E.len_h).to_numpy(), E.cap.to_numpy(), F.c_home_kwh(c),
                                  F.COP * E.s_h.to_numpy(), b, b, E.len_h.to_numpy())['E_down']
                E[f'model_{c}_{b}'] = m
                off = E.off.to_numpy(); cu = E.curtailed.to_numpy()
                cons.append(dict(C=c, band=b, comfort_kwh=F.c_home_kwh(c) * b / F.COP,
                                 off_events=int(off.sum()),
                                 share_exceeding=float((cu[off] > 1.02 * m[off]).mean()) if off.any() else np.nan,
                                 median_obs_over_model=float(np.median(cu[off] / m[off])) if off.any() else np.nan))
    C = pd.DataFrame(cons)

    # (b) aggregate of the blocking HPs
    hps = sorted({int(i) for i in E.hp}) if len(E) else []
    if not hps:
        return E, C, pd.DataFrame()
    runs = pd.Series([r for i in hps for r in det[i][0]]).value_counts()
    h0, h1 = runs.index[0]
    x = np.nansum(hourly[hps], 0)
    orow = {h: j for j, h in enumerate(p['households'])}
    own = np.nansum(pd.DataFrame(p['other_mat'][[orow[p['hp_households'][i]] for i in hps]].T,
                                 index=p['index']).resample('h').mean().to_numpy().T, 0)
    nd = len(T); hpd = x[:nd * 24].reshape(nd, 24).mean(1); netd = hpd + own[:nd * 24].reshape(nd, 24).mean(1)
    ok = np.isfinite(T)
    cap = float(sum(robust_series_peak(p['hp_mat'][i]) for i in hps))
    _, sh, th, _ = fit_hockey_stick(T[ok], netd[ok], T_BALANCE_BOUNDS)
    _, sho, _, _ = fit_hockey_stick(T[ok], hpd[ok], T_BALANCE_BOUNDS)
    part = E.groupby('day').hp.nunique()
    L = h1 - h0; n = len(hps)
    agg = []
    for d in np.where(ok & (T < th))[0]:
        a0, a1 = d * 24 + h0, d * 24 + h1
        cf, good = _cf(x, a0, a1)
        if not good:
            continue
        cfb = cf[:L].sum(); act = x[a0:a1].sum()
        r = dict(day=int(d), T=float(T[d]), participation=float(part.get(d, 0)) / n,
                 curtailed=float(cfb - act), rebound=float(np.sum(x[a1:a1 + REBOUND_H] - cf[L:])),
                 rebound_peak=float(np.max(x[a1:a1 + REBOUND_H]) / max(cf[L:].mean(), 1e-9)), cf_block=float(cfb))
        for c in F.C_SPEC:
            for b in F.BAND_GRID:
                Cagg = F.c_home_kwh(c) * n
                o = F.window_flex(cfb / L, cap, Cagg, F.COP * sho, b, b, L)
                e = F.window_flex(sh * max(0.0, th - T[d]), sh / km, Cagg, F.COP * sh, b, b, L)
                r[f'orc_{c}_{b}'] = float(o['E_down']); r[f'est_{c}_{b}'] = float(e['E_down'])
        agg.append(r)
    A = pd.DataFrame(agg)
    A.attrs.update(dict(n_hp=n, run=(int(h0), int(h1)), cap=cap, cap_est=sh / km, s_h=sh, T_h=th, s_h_hp=sho))
    return E, C, A


# ===========================================================================
# Driver
# ===========================================================================
def _compare(S0, S1, I0, I1):
    """Default-config and sweep comparison of unmasked (0) vs masked (1) scores."""
    md = []
    md.append(f'Inputs: true capacity masked/unmasked median {np.median(I1.cap / I0.cap):.3f} '
              f'[{np.quantile(I1.cap / I0.cap, .25):.3f}, {np.quantile(I1.cap / I0.cap, .75):.3f}]; '
              f'pilot m_h masked/unmasked median {np.median(I1.m_pilot / I0.m_pilot):.3f}; '
              f'capacity est/true median unmasked {np.median(I0.cap_est / I0.cap):.3f}, masked {np.median(I1.cap_est / I1.cap):.3f}; '
              f'HP-only s_h masked/unmasked {np.median(I1.s_h_hp / I0.s_h_hp):.3f}.\n')
    keys = ['dl', 'C', 'band', 'run', 'bin']
    M = S0.merge(S1, on=keys, suffixes=('_u', '_m'))
    d = M[(M.dl == F.DL_DEFAULT) & (M.C == F.C_DEFAULT) & (M.band == F.BAND_DEFAULT) & (M.bin == 'all')]
    md.append('### Attribution, default configuration (run / oracle, median; WAPE %)\n')
    rows = []
    for r in d.itertuples():
        rows.append(dict(run=r.run, up_u=f'{r.up_ratio_u:.2f} ({r.up_wape_u:.1f})', up_m=f'{r.up_ratio_m:.2f} ({r.up_wape_m:.1f})',
                         down_u=f'{r.down_ratio_u:.2f} ({r.down_wape_u:.1f})', down_m=f'{r.down_ratio_m:.2f} ({r.down_wape_m:.1f})',
                         cl_down=f'{r.down_cl_orc_u:.0%} / {r.down_cl_orc_m:.0%}'))
    md.append(F._fmt_md(pd.DataFrame(rows), ['run', 'up_u', 'up_m', 'down_u', 'down_m', 'cl_down']))
    md.append('\n`_u` unmasked, `_m` blocking masked; `cl_down` oracle comfort-limited share of down windows (unmasked / masked).\n')
    md.append('### By temperature bin, estimate vs oracle, default configuration\n')
    b = M[(M.dl == F.DL_DEFAULT) & (M.C == F.C_DEFAULT) & (M.band == F.BAND_DEFAULT) & (M.run == 'est')].copy()
    b['bin'] = pd.Categorical(b['bin'], list(F.T_BIN_LABELS) + ['all'], ordered=True); b = b.sort_values('bin')
    rows = [dict(bin=r.bin, up_u=f'{r.up_ratio_u:.2f} ({r.up_wape_u:.1f})', up_m=f'{r.up_ratio_m:.2f} ({r.up_wape_m:.1f})',
                 down_u=f'{r.down_ratio_u:.2f} ({r.down_wape_u:.1f})', down_m=f'{r.down_ratio_m:.2f} ({r.down_wape_m:.1f})')
            for r in b.itertuples()]
    md.append(F._fmt_md(pd.DataFrame(rows), ['bin', 'up_u', 'up_m', 'down_u', 'down_m']))
    md.append('\n### Sweep, estimate vs oracle (all R1 days): unmasked → masked\n')
    w = M[(M.run == 'est') & (M.bin == 'all')].copy()
    w['C'] = pd.Categorical(w['C'], list(F.C_SPEC), ordered=True); w = w.sort_values(['dl', 'C', 'band'])
    rows = [dict(dl=r.dl, C=r.C, band=r.band, up=f'{r.up_ratio_u:.2f} → {r.up_ratio_m:.2f}',
                 up_wape=f'{r.up_wape_u:.1f} → {r.up_wape_m:.1f}', down=f'{r.down_ratio_u:.2f} → {r.down_ratio_m:.2f}',
                 down_wape=f'{r.down_wape_u:.1f} → {r.down_wape_m:.1f}') for r in w.itertuples()]
    md.append(F._fmt_md(pd.DataFrame(rows), ['dl', 'C', 'band', 'up', 'up_wape', 'down', 'down_wape']))
    return '\n'.join(md)


def main():
    import hp_pools as hpp
    import outputs as O
    os.makedirs(OUTDIR, exist_ok=True)
    md = ['# Tariff blocking: masked rerun and event ground truth\n',
          'Generated by `scripts/flex_blocking.py`. Defaults as in `flex_1r1c`: window '
          f'{F.DL_DEFAULT} h, C {F.C_DEFAULT} ({F.c_home_kwh():.1f} kWh/K per home), band ±{F.BAND_DEFAULT} K, COP {F.COP}. '
          f'Detection: block hours recurring on ≥{MIN_FRAC:.0%} of days below {T_COLD} °C with load < {DROP} × the hours around; '
          f'rebound {REBOUND_H} h; times in UTC.\n']
    p = hpp.build_pool_combined(verbose=False)
    print('detecting blocking events ...')
    det = detect_pool(p)
    w = p['weather_of']
    summ = []
    for st in ('KLO', 'Hg', 'MqO'):
        rows = [(i, r, e) for i, (r, e) in det.items() if w.get(p['hp_households'][i]) == st]
        withb = [x for x in rows if len(x[2])]
        allruns = pd.Series([f'{a:02d}-{b:02d}h' for _, r, e in withb for a, b in r]).value_counts()
        summ.append(dict(station=st, n_hp=len(rows), with_blocking=len(withb),
                         events=int(sum(len(e) for _, _, e in withb)),
                         median_events_per_hp=float(np.median([len(e) for _, _, e in withb])) if withb else 0,
                         share_fully_off=float(np.mean(np.concatenate([e.off.to_numpy() for _, _, e in withb]))) if withb else np.nan,
                         block_runs=', '.join(f'{k} ({v})' for k, v in allruns.head(4).items())))
    md.append('## Detected blocking\n')
    md.append(F._fmt_md(pd.DataFrame(summ), ['station', 'n_hp', 'with_blocking', 'events', 'median_events_per_hp',
                                             'share_fully_off', 'block_runs'], '{:.2f}'))
    md.append('\n`block_runs`: most common recurring block windows (number of HPs).\n')
    pd.concat([e.assign(hp=i) for i, (_, e) in det.items() if len(e)]).to_csv(os.path.join(OUTDIR, 'events_per_hp.csv'), index=False)

    print('unmasked Kloten run ...')
    L0, I0 = F.run_kloten(validate=True)
    S0 = F.score(L0)
    q = masked_pool(p, det)
    print('masked Kloten run ...')
    with use_pool(q):
        L1, I1 = F.run_kloten(validate=False)
        R1, J1 = F.run_real()
    S1 = F.score(L1)
    S0.to_csv(os.path.join(OUTDIR, 'kloten_scores_unmasked.csv'), index=False)
    S1.to_csv(os.path.join(OUTDIR, 'kloten_scores_masked.csv'), index=False)
    md.append('## Oracle vs estimate with blocking masked (Kloten, 1260 aggregates)\n')
    md.append(_compare(S0, S1, I0, I1))
    R0, J0 = F.run_real()
    md.append('\n## Real aggregates, estimate / oracle at the default configuration: unmasked → masked\n')
    rr = []
    for a in J0['agg']:
        def rat(Lx, d):
            x = Lx[(Lx['agg'] == a) & (Lx.dl == F.DL_DEFAULT) & (Lx.C == F.C_DEFAULT) & (Lx.band == F.BAND_DEFAULT) & (Lx.bin == 'all')]
            x = x.set_index('run')['E_' + d]
            return x['est'] / x['orc']
        j0, j1 = J0.set_index('agg').loc[a], J1.set_index('agg').loc[a]
        rr.append(dict(agg=a, cap=f'{j0.cap:.1f} → {j1.cap:.1f}', cap_ratio=f'{j0.cap_est / j0.cap:.2f} → {j1.cap_est / j1.cap:.2f}',
                       up=f'{rat(R0, "up"):.2f} → {rat(R1, "up"):.2f}', down=f'{rat(R0, "down"):.2f} → {rat(R1, "down"):.2f}'))
    md.append(F._fmt_md(pd.DataFrame(rr), ['agg', 'cap', 'cap_ratio', 'up', 'down']))
    md.append('\nWPUQ (Hamelin) is not masked; its pilot m_h changes with the masked Kloten pilot only.\n')

    print('event ground truth ...')
    K = O._daily_pools(include_wpuq=False)['KLO']
    km = O._pilot_fit(K['T'], K, np.arange(len(K['cap'])))[1]
    E, C, A = event_truth(p, det, km)
    E.to_csv(os.path.join(OUTDIR, 'event_truth_per_hp.csv'), index=False)
    md.append('## Blocking events as ground truth (Kloten)\n')
    if len(E):
        off = E[E.off]
        md.append(f'{len(E)} events at {E.hp.nunique()} HPs; {len(off)} with the home fully off '
                  f'(block load < {OFF_FRAC:.0%} of counterfactual). Per home and event: curtailed energy median '
                  f'{E.curtailed.median():.2f} kWh [{E.curtailed.quantile(.25):.2f}, {E.curtailed.quantile(.75):.2f}], '
                  f'rebound / curtailed median {np.median(E.rebound / E.curtailed):.2f} '
                  f'[{np.quantile(E.rebound / E.curtailed, .25):.2f}, {np.quantile(E.rebound / E.curtailed, .75):.2f}].\n')
        md.append('### Which assumed (C, band) are consistent with the fully-off events?\n')
        md.append('Share of fully-off events whose observed curtailment exceeds the oracle 1R1C E_down of that home '
                  '(inconsistent, if comfort was kept), and the median observed / model ratio:\n')
        Cc = C.copy(); Cc['C'] = pd.Categorical(Cc['C'], list(F.C_SPEC), ordered=True); Cc = Cc.sort_values(['C', 'band'])
        md.append(F._fmt_md(Cc, ['C', 'band', 'comfort_kwh', 'off_events', 'share_exceeding', 'median_obs_over_model'], '{:.2f}'))
    if len(A):
        at = A.attrs
        md.append(f"\n### Aggregate of the {at['n_hp']} blocking HPs, block {at['run'][0]:02d}-{at['run'][1]:02d} h UTC, R1 days\n")
        md.append(f"Capacity true {at['cap']:.1f} kW, estimated {at['cap_est']:.1f} kW. Per day: participation median "
                  f"{A.participation.median():.0%}; curtailed median {A.curtailed.median():.1f} kWh; rebound / curtailed median "
                  f"{np.median(A.rebound / A.curtailed):.2f}; rebound peak / counterfactual median {A.rebound_peak.median():.2f} "
                  f"(max {A.rebound_peak.max():.2f}).\n")
        tb = pd.cut(A['T'], F.T_BINS, labels=F.T_BIN_LABELS, right=False)
        c, b = F.C_DEFAULT, F.BAND_DEFAULT
        G = A.assign(bin=tb).groupby('bin', observed=True).agg(
            days=('day', 'size'), participation=('participation', 'median'), curtailed=('curtailed', 'sum'),
            rebound=('rebound', 'sum'), orc=(f'orc_{c}_{b}', 'sum'), est=(f'est_{c}_{b}', 'sum')).reset_index()
        G['obs/orc'] = G.curtailed / G.orc; G['obs/est'] = G.curtailed / G.est; G['est/orc'] = G.est / G.orc
        G['rebound/curt'] = G.rebound / G.curtailed
        md.append('Observed curtailment vs model E_down for the same window (default C and band), summed per temperature bin. '
                  '`obs/orc` < 1 reflects partial participation; `est/orc` is the estimation error on event days:\n')
        md.append(F._fmt_md(G.astype({'bin': str}), ['bin', 'days', 'participation', 'curtailed', 'orc', 'est',
                                                     'obs/orc', 'obs/est', 'est/orc', 'rebound/curt'], '{:.2f}'))
        A.to_csv(os.path.join(OUTDIR, 'event_truth_aggregate.csv'), index=False)
    with open(os.path.join(OUTDIR, 'REPORT.md'), 'w', encoding='utf-8') as fh:
        fh.write('\n'.join(md))
    print(f'wrote {OUTDIR}/REPORT.md')


if __name__ == '__main__':
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:0] = [here, os.path.join(here, '..', 'src')]
    main()
