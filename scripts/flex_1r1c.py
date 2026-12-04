# -*- coding: utf-8 -*-
"""Aggregated 1R1C flexibility: oracle-vs-estimate test case.

The aggregate's heat pumps are lumped into one virtual building,

    C dT/dt = COP P + Q_gain - H (T - T_a),   T_min <= T <= T_max,   0 <= P <= P_max,

with the baseline P_base(t) assumed to hold the indoor temperature at T_set.
Since the model is linear, a deviation dP from the baseline moves the indoor
temperature by dT with C d(dT)/dt = COP dP - H dT, independent of Q_gain and
T_a. For one flexibility window of length dl starting at T_set, the largest
energy the aggregate can shift is reached by running at the power limit until
the comfort limit is hit, then holding the comfort limit:

    t*     = -(C/H) ln(1 - H dT_lim / (COP dP_max))      (inf if the band is never reached)
    E      = dP_max min(t*, dl) + (H dT_lim / COP) max(0, dl - t*)

with dP_max = P_max - P_base and dT_lim = T_max - T_set upward, and
dP_max = P_base and dT_lim = T_set - T_min downward. For H -> 0 this tends to
the closed form min(dP_max dl, C dT_lim / COP). A window is *power-limited*
when t* >= dl and *comfort-limited* otherwise.

The parameters map onto Paper A's fits: H = COP s_h (heating-arm slope),
P_max the capacity, P_base the heating baseline. C, the comfort band and COP
are external and shared by both runs. The test compares

* the **oracle** run: true summed capacity, submetered HP load as baseline,
  H from a hockey-stick fit to the submetered HP load, and
* the **estimated** run: Paper A's capacity s_h / m_h (pilot m_h), the net-load
  fit baseline s_h (T_h - T)^+, and H from the net-load fit,

and swaps one input at a time (capacity, baseline, H) to attribute the error.
This tests how estimation error carries into flexibility, not whether the
homes could deliver it: there is no measured flexibility ground truth.

Entry points (from the repo root, with ``scripts`` on the path)::

    python scripts/flex_1r1c.py              # everything below, results in results/flex_1r1c/
    python scripts/flex_1r1c.py kloten real blocking

Data needs: HEAPO + Swiss smart meters (Kloten, Hg, MqO) and WPuQ (Hamelin),
as for Table V. Nothing here edits the paper or its published artifacts.
"""
import os
import sys
import time

import numpy as np
import pandas as pd

OUTDIR = os.path.join('results', 'flex_1r1c')

# --- shared, assumed parameters --------------------------------------------
KWH_PER_MJ = 1 / 3.6
AREA_M2 = 150.0                       # heated area per home (assumed)
C_SPEC = {'light': 0.1, 'medium': 0.3, 'heavy': 0.5}   # MJ/(m2 K), Swiss archetypes (Zapparoli et al. 2025)
C_DEFAULT = 'medium'
BAND_GRID = (0.5, 1.0, 2.0)           # K, half-band either side of T_set (dT_up = dT_down)
BAND_DEFAULT = 1.0
DL_GRID = (1, 2, 4, 8)                # h, flexibility window
DL_DEFAULT = 4
COP = 3.0                             # shared, fixed
T_BINS = (-np.inf, -5, 0, 5, 10, np.inf)
T_BIN_LABELS = ('< -5', '-5..0', '0..5', '5..10', '>= 10')
INPUTS = ('cap', 'base', 'H')


def c_home_kwh(kind=C_DEFAULT, area=AREA_M2):
    """Effective heat capacity of one home (kWh/K) from the archetype value."""
    return C_SPEC[kind] * area * KWH_PER_MJ


# ===========================================================================
# Core: window flexibility of the 1R1C aggregate
# ===========================================================================
def _t_star(dp, C, H, dT, cop):
    """Time (h) to reach the comfort limit dT at constant deviation dp (kW_e).

    Returns inf where the limit is never reached (dp <= H dT / COP, or dp <= 0).
    Stable for H -> 0 (then C dT / (COP dp)).
    """
    dp, C, H, dT = np.broadcast_arrays(np.asarray(dp, float), np.asarray(C, float),
                                       np.asarray(H, float), np.asarray(dT, float))
    with np.errstate(divide='ignore', invalid='ignore'):
        lin = C * dT / (cop * dp)                       # H = 0 limit
        x = H * dT / (cop * dp)                         # fraction of dp needed to hold the limit
        fac = np.where(x > 1e-9, -np.log1p(-np.minimum(x, 1 - 1e-12)) / np.where(x > 1e-9, x, 1.0), 1.0)
        t = lin * fac
    return np.where((dp > 0) & (x < 1), t, np.inf)


def window_flex(p_base, p_max, C, H, dT_up, dT_down, dl, cop=COP):
    """Upward and downward flexible energy (kWh_e) of one window of length dl (h).

    All arguments broadcast. ``p_base`` is the mean baseline over the window,
    clipped to [0, p_max]. Returns a dict with E_up, E_down and the boolean
    comfort-limited flags cl_up, cl_down.
    """
    p_max = np.asarray(p_max, float)
    pb = np.clip(p_base, 0, p_max)
    out = {}
    for d, dp, dT in (('up', p_max - pb, dT_up), ('down', pb, dT_down)):
        ts = _t_star(dp, C, H, dT, cop)
        hold = np.asarray(H, float) * np.asarray(dT, float) / cop
        out['E_' + d] = dp * np.minimum(ts, dl) + hold * np.maximum(0.0, dl - ts)
        out['cl_' + d] = ts < dl
    return out


def window_mean(hourly, dl):
    """Mean of an hourly series over [t, t + dl) for every start hour t.

    The series is padded at its end with its last value, so the output has the
    input's length.
    """
    x = np.asarray(hourly, float)
    xp = np.concatenate([x, np.repeat(x[-1:], dl - 1)])
    cs = np.concatenate([[0.0], np.cumsum(xp)])
    return (cs[dl:dl + len(x)] - cs[:len(x)]) / dl


def daily_flex(base_h, p_max, C, H, dT, dl, cop=COP):
    """Daily flexibility from an hourly baseline: one window per start hour,
    averaged over the day's 24 start hours. Returns per-day arrays (E_up, E_down,
    shares of comfort-limited windows). ``C`` and ``dT`` may be column vectors
    (configs x 1) to evaluate several configurations at once."""
    pb = window_mean(base_h, dl)[None, :]
    r = window_flex(pb, p_max, C, H, dT, dT, dl, cop)
    nd = pb.shape[1] // 24
    return {k: np.asarray(v, float).reshape(*np.shape(v)[:-1], nd, 24).mean(-1) for k, v in r.items()}


# ===========================================================================
# Inputs of the two runs
# ===========================================================================
def run_inputs(T, hp_daily, hp_hourly, net_daily, cap_true, m_pilot):
    """Oracle and estimated inputs of one aggregate.

    ``T`` daily mean outdoor temperature, ``hp_daily``/``net_daily`` daily mean
    aggregate HP and net load (kW), ``hp_hourly`` hourly HP load (kW, 24 per
    day), ``cap_true`` summed HP capacity (kW), ``m_pilot`` the transferred SF
    sensitivity. Returns (oracle, estimate, info) where each run is a dict with
    cap, base (hourly kW), H_e (= s_h, kW_e/K; H = COP H_e) and the R1 mask.
    """
    from hp_common import fit_hockey_stick, T_BALANCE_BOUNDS
    _, sh, th, r2n = fit_hockey_stick(T, net_daily, T_BALANCE_BOUNDS)
    _, sh_o, th_o, r2o = fit_hockey_stick(T, hp_daily, T_BALANCE_BOUNDS)
    est_base_d = sh * np.maximum(0.0, th - T)
    orc = dict(cap=float(cap_true), base=np.asarray(hp_hourly, float), H_e=float(sh_o))
    est = dict(cap=float(sh / m_pilot), base=np.repeat(est_base_d, 24), H_e=float(sh))
    info = dict(s_h=sh, T_h=th, net_r2=r2n, s_h_hp=sh_o, T_h_hp=th_o, hp_r2=r2o,
                cap=float(cap_true), cap_est=float(sh / m_pilot), r1=T < th)
    return orc, est, info


def swapped(orc, est):
    """All runs of the attribution: oracle, estimate, and each input swapped.

    'orc+cap' is the oracle with the estimated capacity, 'est+cap' the estimate
    with the true capacity, and so on.
    """
    key = {'cap': 'cap', 'base': 'base', 'H': 'H_e'}
    runs = {'orc': orc, 'est': est}
    for k in INPUTS:
        runs['orc+' + k] = {**orc, key[k]: est[key[k]]}
        runs['est+' + k] = {**est, key[k]: orc[key[k]]}
    return runs


def evaluate_aggregate(T, orc, est, info, n_hp, configs, cop=COP, all_runs_for=None):
    """Per-day flexibility of every run and configuration of one aggregate.

    ``configs`` is a list of (dl, c_kind, band). Runs other than 'orc' and 'est'
    are evaluated only for the configurations in ``all_runs_for``. Returns a
    long DataFrame with one row per (config, run, temperature bin) for the R1
    days, holding summed E_up, E_down, day counts and comfort-limited shares,
    plus an 'all' bin.
    """
    all_runs_for = set(all_runs_for or [])
    runs = swapped(orc, est)
    r1 = info['r1']; nd = len(T)
    tb = pd.cut(T, T_BINS, labels=T_BIN_LABELS, right=False)
    rows = []
    by_dl = {}
    for cfg in configs:
        by_dl.setdefault(cfg[0], []).append(cfg)
    for dl, cfgs in by_dl.items():
        Cv = np.array([[c_home_kwh(c) * n_hp] for _, c, _ in cfgs])
        Bv = np.array([[b] for _, _, b in cfgs])
        for name, r in runs.items():
            idx = [i for i, cfg in enumerate(cfgs) if name in ('orc', 'est') or cfg in all_runs_for]
            if not idx:
                continue
            f = daily_flex(r['base'][:nd * 24], r['cap'], Cv[idx], cop * r['H_e'], Bv[idx], dl, cop)
            for j, i in enumerate(idx):
                _, c, b = cfgs[i]
                d = pd.DataFrame({'E_up': f['E_up'][j], 'E_down': f['E_down'][j],
                                  'cl_up': f['cl_up'][j], 'cl_down': f['cl_down'][j], 'bin': tb})[r1]
                g = d.groupby('bin', observed=False).agg(E_up=('E_up', 'sum'), E_down=('E_down', 'sum'),
                                                         cl_up=('cl_up', 'mean'), cl_down=('cl_down', 'mean'),
                                                         days=('E_up', 'size')).reset_index()
                tot = pd.DataFrame([dict(bin='all', E_up=d.E_up.sum(), E_down=d.E_down.sum(),
                                         cl_up=d.cl_up.mean(), cl_down=d.cl_down.mean(), days=len(d))])
                g = pd.concat([g.astype({'bin': str}), tot], ignore_index=True)
                g.insert(0, 'run', name); g.insert(0, 'band', b); g.insert(0, 'C', c); g.insert(0, 'dl', dl)
                rows.append(g)
    return pd.concat(rows, ignore_index=True)


def default_configs():
    cfgs = [(dl, c, b) for dl in DL_GRID for c in C_SPEC for b in BAND_GRID]
    return cfgs, [(DL_DEFAULT, C_DEFAULT, BAND_DEFAULT)]


# ===========================================================================
# Kloten aggregates (Section IV design) and the real aggregates (Table V)
# ===========================================================================
def kloten_members(K=None, validate=True):
    """Replay ``outputs._kloten_design``'s draw (same seed and order).

    Yields (row, split, N, N_hp, H, F, m_pilot) with H the HP rows and F the
    HP-free homes of each aggregate. The draw depends only on the pool sizes, so
    it is the same for a masked pool; the pilot m_h is refitted on ``K`` (the
    Kloten daily pool, default the unmasked one). With ``validate`` the
    capacities and pilots are checked against the cached Section IV design.
    """
    import outputs as O
    if K is None:
        K = O._daily_pools(include_wpuq=False)['KLO']
    G = O._kloten_design()['rows'] if validate else None
    rng = np.random.default_rng(0); nfree = K['free'].shape[0]
    i = 0
    for s in range(20):
        A, B = O._pilot_split(len(K['cap']), rng)
        m = O._pilot_fit(K['T'], K, A)[1]
        for N in O.N_GRID_K:
            for nh in O.NHP_GRID_K:
                if nh > N:
                    continue
                for _ in range(3):
                    H = rng.choice(B, nh, replace=False)
                    F = rng.choice(nfree, N - nh, replace=False) if N > nh else np.array([], int)
                    if validate and not (np.isclose(K['cap'][H].sum(), G.cap.iloc[i])
                                         and np.isclose(m, G.m_pilot.iloc[i])):
                        raise RuntimeError('replay does not reproduce _kloten_design; rebuild it')
                    yield i, s, N, nh, H, F, m
                    i += 1


def run_kloten(configs=None, all_runs_for=None, limit=None, validate=True):
    """Oracle vs estimate on the 1260 Kloten aggregates. Returns (long frame, info frame)."""
    import outputs as O
    if configs is None:
        configs, all_runs_for = default_configs()
    K = O._daily_pools(include_wpuq=False)['KLO']; Kh = O._kloten_hourly()
    T = K['T']; nd = len(T)
    if len(Kh['T']) < nd * 24:
        raise RuntimeError('hourly Kloten series shorter than the daily one')
    out, info = [], []
    t0 = time.time()
    for i, s, N, nh, H, F, m in kloten_members(K, validate):
        if limit is not None and i >= limit:
            break
        hp = K['hp'][H].sum(0); net = hp + K['own'][H].sum(0) + K['free'][F].sum(0)
        hph = Kh['hp'][H].sum(0)[:nd * 24]
        orc, est, inf = run_inputs(T, hp, hph, net, K['cap'][H].sum(), m)
        L = evaluate_aggregate(T, orc, est, inf, nh, configs, all_runs_for=all_runs_for)
        L.insert(0, 'agg', i)
        out.append(L)
        info.append(dict(agg=i, split=s, N=N, N_hp=nh, m_pilot=m, **{k: v for k, v in inf.items() if k != 'r1'},
                         r1_days=int(inf['r1'].sum())))
        if i % 100 == 0:
            print(f'  kloten aggregate {i} ({time.time() - t0:.0f} s)', flush=True)
    return pd.concat(out, ignore_index=True), pd.DataFrame(info)


def run_real(configs=None, all_runs_for=None):
    """Oracle vs estimate on Hg, MqO and Hamelin with the full Kloten pilot m_h."""
    import outputs as O
    if configs is None:
        configs, all_runs_for = default_configs()
    D = O._daily_pools(); K = D['KLO']
    _, km, _ = O._pilot_fit(K['T'], K, np.arange(len(K['cap'])))
    out, info = [], []
    for st in ('Hg', 'MqO', 'WPUQ'):
        X = D[st]; T = X['T']; nd = len(T)
        hp = X['hp'].sum(0); net = hp + X['own'].sum(0)
        hph = O._station_hourly(st).sum(0)
        if len(hph) < nd * 24:
            print(f'  {st}: hourly series shorter than daily ({len(hph)} < {nd * 24}); skipped')
            continue
        orc, est, inf = run_inputs(T, hp, hph[:nd * 24], net, X['cap'].sum(), km)
        L = evaluate_aggregate(T, orc, est, inf, len(X['cap']), configs, all_runs_for=all_runs_for)
        L.insert(0, 'agg', st)
        out.append(L)
        info.append(dict(agg=st, N_hp=len(X['cap']), m_pilot=km, **{k: v for k, v in inf.items() if k != 'r1'},
                         r1_days=int(inf['r1'].sum())))
    return pd.concat(out, ignore_index=True), pd.DataFrame(info)


# ===========================================================================
# Scoring
# ===========================================================================
def _wape(e, a):
    e, a = np.asarray(e, float), np.asarray(a, float)
    return float(np.abs(e - a).sum() / np.abs(a).sum() * 100)


def score(L, ref='orc'):
    """Per (config, run, bin): median/IQR of run/oracle ratio and WAPE across
    aggregates, for E_up and E_down, and the mean comfort-limited share."""
    keys = ['dl', 'C', 'band', 'bin']
    R = L[L.run == ref].set_index(keys + ['agg'])[['E_up', 'E_down', 'cl_up', 'cl_down']]
    rows = []
    for (dl, c, b, run, bn), g in L.groupby(keys[:3] + ['run', 'bin'], sort=False):
        g = g.set_index(keys + ['agg'])
        r = R.loc[g.index]
        row = dict(dl=dl, C=c, band=b, run=run, bin=bn, n=len(g), days=float(g.days.sum()))
        for d in ('up', 'down'):
            e, a = g['E_' + d].to_numpy(), r['E_' + d].to_numpy()
            ok = a > 0
            q = e[ok] / a[ok]
            row[f'{d}_ratio'] = float(np.median(q)) if ok.any() else np.nan
            row[f'{d}_q25'] = float(np.quantile(q, .25)) if ok.any() else np.nan
            row[f'{d}_q75'] = float(np.quantile(q, .75)) if ok.any() else np.nan
            row[f'{d}_wape'] = _wape(e, a) if ok.any() else np.nan
            row[f'{d}_cl'] = float(np.average(g['cl_' + d], weights=g.days)) if g.days.sum() else np.nan
            row[f'{d}_cl_orc'] = float(np.average(r['cl_' + d], weights=g.days)) if g.days.sum() else np.nan
        rows.append(row)
    return pd.DataFrame(rows)


def _fmt_md(df, cols, floatfmt='{:.2f}'):
    head = '| ' + ' | '.join(cols) + ' |\n|' + '---|' * len(cols) + '\n'
    body = ''
    for r in df[cols].itertuples(index=False):
        body += '| ' + ' | '.join(floatfmt.format(v) if isinstance(v, (float, np.floating)) else str(v)
                                  for v in r) + ' |\n'
    return head + body


def report(S, info, name):
    """Markdown summary of one scored set (default config, swaps, bins, sweep)."""
    dflt = (S.dl == DL_DEFAULT) & (S.C == C_DEFAULT) & (S.band == BAND_DEFAULT)
    md = [f'## {name}\n',
          f'{len(info)} aggregates. Default configuration: window {DL_DEFAULT} h, C {C_DEFAULT} '
          f'({c_home_kwh():.1f} kWh/K per home), band ±{BAND_DEFAULT} K, COP {COP}. Ratios are run / oracle of the '
          f'summed flexible energy over the R1 days of each aggregate (median [IQR] across aggregates); '
          f'"comfort-limited" is the share of windows where the comfort band binds before the power limit.\n']
    cap_ratio = (info.cap_est / info.cap)
    md.append(f'Inputs: capacity ratio est/true median {cap_ratio.median():.3f} '
              f'[{cap_ratio.quantile(.25):.3f}, {cap_ratio.quantile(.75):.3f}]; s_h net/HP-only median '
              f'{(info.s_h / info.s_h_hp).median():.3f}; T_h net − HP-only median {(info.T_h - info.T_h_hp).median():+.2f} K.\n')
    md.append('### Attribution (default configuration, all R1 days)\n')
    A = S[dflt & (S.bin == 'all')].copy()
    order = ['est', 'orc+cap', 'orc+base', 'orc+H', 'est+cap', 'est+base', 'est+H']
    A = A.set_index('run').loc[[r for r in order if r in set(A.run)]].reset_index()
    for d in ('up', 'down'):
        A[f'{d} ratio [IQR]'] = [f'{m:.2f} [{a:.2f}, {b:.2f}]' for m, a, b in zip(A[f'{d}_ratio'], A[f'{d}_q25'], A[f'{d}_q75'])]
        A[f'{d} WAPE %'] = A[f'{d}_wape'].map('{:.1f}'.format)
        A[f'{d} comfort-lim.'] = A[f'{d}_cl'].map('{:.0%}'.format)
    md.append(_fmt_md(A, ['run', 'up ratio [IQR]', 'up WAPE %', 'up comfort-lim.',
                          'down ratio [IQR]', 'down WAPE %', 'down comfort-lim.']))
    md.append('\n`orc+X`: oracle with input X estimated; `est+X`: estimate with input X true. '
              f'Oracle comfort-limited share: up {A.up_cl_orc.iloc[0]:.0%}, down {A.down_cl_orc.iloc[0]:.0%}.\n')
    md.append('### By temperature bin (default configuration, estimate vs oracle)\n')
    B = S[dflt & (S.run == 'est')].copy()
    B['bin'] = pd.Categorical(B['bin'], list(T_BIN_LABELS) + ['all'], ordered=True)
    B = B.sort_values('bin')
    for d in ('up', 'down'):
        B[f'{d} ratio [IQR]'] = [f'{m:.2f} [{a:.2f}, {b:.2f}]' for m, a, b in zip(B[f'{d}_ratio'], B[f'{d}_q25'], B[f'{d}_q75'])]
        B[f'{d} WAPE %'] = B[f'{d}_wape'].map('{:.1f}'.format)
        B[f'{d} CL orc/est'] = [f'{a:.0%}/{b:.0%}' for a, b in zip(B[f'{d}_cl_orc'], B[f'{d}_cl'])]
    B['days'] = (B.days / B.n).map('{:.0f}'.format)
    md.append(_fmt_md(B, ['bin', 'days', 'up ratio [IQR]', 'up WAPE %', 'up CL orc/est',
                          'down ratio [IQR]', 'down WAPE %', 'down CL orc/est']))
    md.append('\n`days`: mean R1 days per aggregate in the bin. `CL`: comfort-limited share of windows.\n')
    md.append('### Sweep: window, C and band (estimate vs oracle, all R1 days)\n')
    W = S[(S.run == 'est') & (S.bin == 'all')].copy()
    W['C'] = pd.Categorical(W['C'], list(C_SPEC), ordered=True)
    W = W.sort_values(['dl', 'C', 'band'])
    for d in ('up', 'down'):
        W[f'{d} ratio'] = W[f'{d}_ratio'].map('{:.2f}'.format)
        W[f'{d} WAPE %'] = W[f'{d}_wape'].map('{:.1f}'.format)
        W[f'{d} CL'] = W[f'{d}_cl_orc'].map('{:.0%}'.format)
    W['dl (h)'] = W.dl; W['band (±K)'] = W.band
    md.append(_fmt_md(W, ['dl (h)', 'C', 'band (±K)', 'up ratio', 'up WAPE %', 'up CL',
                          'down ratio', 'down WAPE %', 'down CL']))
    md.append('\n`CL`: comfort-limited share of the oracle windows.\n')
    return '\n'.join(md)


# ===========================================================================
# Tariff blocking periods (exploratory partial ground truth)
# ===========================================================================
def blocking_scan(t_cold=5.0, drop=0.3, min_days=0.5):
    """Look for recurring utility blocking hours in the Kloten submetered HP load.

    For each HP, on cold days (T < t_cold), compares each hour-of-day's median
    load with the median of the hours two either side. An hour whose load falls
    below ``drop`` times its neighbours on at least ``min_days`` of the cold days
    is a candidate blocking hour. Returns (per-HP frame, aggregate profile).

    For HPs with candidate blocks, the observed curtailed energy per cold day
    (neighbour-interpolated baseline minus actual over the block) is set
    against the oracle 1R1C E_down of that one home for a window of the block's
    length, at every C and band of the grid.
    """
    import outputs as O
    K = O._daily_pools(include_wpuq=False)['KLO']; Kh = O._kloten_hourly()
    T = K['T']; nd = len(T); cold = T < t_cold
    X = Kh['hp'][:, :nd * 24].reshape(len(K['cap']), nd, 24)
    prof = pd.DataFrame({'hour': np.arange(24),
                         'mean_sf_cold': (X[:, cold].sum(0) / K['cap'].sum()).mean(0),
                         'share_off_cold': (X[:, cold] < 0.02 * K['cap'][:, None, None]).mean((0, 1))})
    rows = []
    from hp_common import fit_hockey_stick, T_BALANCE_BOUNDS
    for i in range(X.shape[0]):
        x = X[i, cold]                                       # cold days x 24
        nb = np.stack([np.roll(x, k, axis=1) for k in (-2, -1, 1, 2)]).mean(0)   # wraps midnight
        low = (x < drop * nb) & (nb > 0.05 * K['cap'][i])
        frac = low.mean(0)
        hrs = np.where(frac >= min_days)[0]
        if not len(hrs):
            rows.append(dict(hp=i, cap=K['cap'][i], block_hours='', frac=float(frac.max())))
            continue
        bl = len(hrs)
        curtailed = ((nb - x)[:, hrs].clip(0)).sum(1)         # kWh per cold day (hourly means)
        try:
            _, sh_o, _, _ = fit_hockey_stick(T, K['hp'][i], T_BALANCE_BOUNDS)
        except Exception:
            sh_o = np.nan
        base_block = nb[:, hrs].mean(1)
        r = dict(hp=i, cap=K['cap'][i], block_hours=','.join(map(str, hrs)), frac=float(frac[hrs].mean()),
                 cold_days=int(cold.sum()), observed_kwh=float(np.median(curtailed)))
        for c in C_SPEC:
            for b in BAND_GRID:
                f = window_flex(base_block, K['cap'][i], c_home_kwh(c), COP * sh_o, b, b, bl)
                r[f'model_{c}_{b}'] = float(np.median(f['E_down']))
        rows.append(r)
    return pd.DataFrame(rows), prof


# ===========================================================================
# Driver
# ===========================================================================
def main(parts=('kloten', 'real', 'blocking')):
    os.makedirs(OUTDIR, exist_ok=True)
    md = ['# Aggregated 1R1C flexibility: oracle vs estimate\n',
          'Generated by `scripts/flex_1r1c.py`. See the module docstring for the model.\n']
    if 'kloten' in parts:
        print('Kloten aggregates ...')
        L, I = run_kloten()
        L.to_pickle(os.path.join(OUTDIR, 'kloten_long.pkl')); I.to_csv(os.path.join(OUTDIR, 'kloten_info.csv'), index=False)
        S = score(L); S.to_csv(os.path.join(OUTDIR, 'kloten_scores.csv'), index=False)
        md.append(report(S, I, 'Kloten aggregates (Section IV design)'))
    if 'real' in parts:
        print('real aggregates ...')
        L, I = run_real()
        L.to_csv(os.path.join(OUTDIR, 'real_long.csv'), index=False); I.to_csv(os.path.join(OUTDIR, 'real_info.csv'), index=False)
        dflt = (L.dl == DL_DEFAULT) & (L.C == C_DEFAULT) & (L.band == BAND_DEFAULT) & (L.bin == 'all')
        P = L[dflt].pivot_table(index='agg', columns='run', values=['E_up', 'E_down'])
        rr = []
        for a in P.index:
            row = dict(agg=a)
            for d in ('up', 'down'):
                o = P.loc[a, ('E_' + d, 'orc')]
                for run in ('est', 'orc+cap', 'orc+base', 'orc+H'):
                    row[f'{d} {run}'] = P.loc[a, ('E_' + d, run)] / o
            rr.append(row)
        R = pd.DataFrame(rr)
        md.append('## Real aggregates (full Kloten pilot m_h)\n')
        md.append(_fmt_md(I.assign(cap_ratio=I.cap_est / I.cap), ['agg', 'N_hp', 'cap', 'cap_est', 'cap_ratio', 'T_h', 'T_h_hp', 'r1_days'], '{:.2f}'))
        md.append('\nRun / oracle ratio of the R1 flexible energy, default configuration:\n')
        md.append(_fmt_md(R, list(R.columns)))
        Sr = L[(L.bin == 'all')].pivot_table(index=['agg', 'dl', 'C', 'band'], columns='run', values=['E_up', 'E_down'])
        sw = pd.DataFrame({'up est/orc': Sr[('E_up', 'est')] / Sr[('E_up', 'orc')],
                           'down est/orc': Sr[('E_down', 'est')] / Sr[('E_down', 'orc')]}).reset_index()
        sw.to_csv(os.path.join(OUTDIR, 'real_sweep.csv'), index=False)
        md.append('\nFull sweep in `real_sweep.csv`.\n')
    if 'blocking' in parts:
        print('blocking scan ...')
        Bk, prof = blocking_scan()
        Bk.to_csv(os.path.join(OUTDIR, 'blocking_per_hp.csv'), index=False)
        prof.to_csv(os.path.join(OUTDIR, 'blocking_profile.csv'), index=False)
        hit = Bk[Bk.block_hours != '']
        md.append('## Tariff blocking scan (Kloten, cold days, exploratory)\n')
        md.append(f'{len(hit)} of {len(Bk)} HPs show a recurring candidate blocking hour.\n')
        md.append('Aggregate cold-day profile (mean SF and share of HPs off by hour):\n')
        md.append(_fmt_md(prof, ['hour', 'mean_sf_cold', 'share_off_cold'], '{:.3f}'))
        if len(hit):
            md.append('\nPer HP: observed curtailed energy per cold day vs the oracle 1R1C E_down of that home:\n')
            cols = ['hp', 'cap', 'block_hours', 'frac', 'observed_kwh'] + [c for c in hit.columns if c.startswith('model_')]
            md.append(_fmt_md(hit, cols))
    with open(os.path.join(OUTDIR, 'REPORT.md'), 'w', encoding='utf-8') as fh:
        fh.write('\n'.join(md))
    print(f'wrote {OUTDIR}/REPORT.md')


if __name__ == '__main__':
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:0] = [here, os.path.join(here, '..', 'src')]
    main(tuple(sys.argv[1:]) or ('kloten', 'real', 'blocking'))
