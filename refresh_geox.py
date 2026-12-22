#!/usr/bin/env python3
"""Any-geography feeds for shootings, arrests, 911 calls, 311 requests and traffic citations.
Runs in the scheduled Action after refresh_geo.py (collisions) and writes the same feed shape:

  feeds/<name>__<geo>.json   byArea{id:{period:{metric:n}}}, city{period:{metric:n}}, periods "YYYY" + "YYYY-MM"
  feeds/c311types__<geo>.json  top 311 request types per area, last 12 complete months

Each source is pulled one month at a time, grouped by (latitude, longitude[, split]) so a month is
10k-200k rows rather than 0.5M records, every distinct coordinate is tagged once, and the per-area
month summary is cached in .cache/geox.json (restored between runs by actions/cache). A month is
re-pulled when it is new, recent (REFRESH months) or was cached before its source had caught up
(the NYPD year-to-date tables are updated quarterly). seed/geox_cache.json.gz (committed) spares
the first Actions run the ~2 h backfill of the 911 history.

No names or personal fields are requested from any source.
"""
import os, sys, json, gzip, time, datetime, requests
from concurrent.futures import ThreadPoolExecutor
from geo import GEOS, parse_lonlat, tag_point, taggers

BASE = 'https://data.cityofnewyork.us/resource/{}.json'
TOKEN = os.environ.get('SOCRATA_APP_TOKEN'); HEAD = {'X-App-Token': TOKEN} if TOKEN else {}
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, '.cache', 'geox.json')
SEED = os.path.join(HERE, 'seed', 'geox_cache.json.gz')
TODAY = datetime.date.today()
REFRESH = 3
WORKERS = int(os.environ.get('GEOX_WORKERS', '3'))
VERSION = 1
PAGE = 50000
TYPES_TOP = 25      # 311 types kept per month (citywide top N) for the per-area type breakdown

# Keep in sync with POLICE_INIT in refresh_live.py / index.html
POLICE_INIT = ('VISIBILITY PATROL', 'STATION INSPECTION', 'TRAIN RUN', 'TRAIN ORDER MAINTENANCE', 'TRANSIT PATROL/INSPECTION',
               'HOUSE OF WORSHIP VISIT', 'YOUTH HOME VISIT', 'COMMUNITY TIME', 'COMMUNITY EVENT', 'ALL OUT DIRECTED')
PI_CASE = 'case(' + ' OR '.join(f"typ_desc like '{t}%'" for t in POLICE_INIT) + ",'p',true,'c')"

# crime complaints: one key per (offense code | law class | transit premises) -> dashboard categories
CRIME_SPLIT = ("ky_cd||'|'||law_cat_cd||'|'||case(prem_typ_desc='TRANSIT - NYC SUBWAY','s',"
               "prem_typ_desc in('BUS (NYC TRANSIT)','BUS STOP','BUS TERMINAL'),'b',true,'')")
CRIME_M = ['all', 'fel', 'mis', 'vio', 'k101', 'k104', 'k105', 'k106', 'k107', 'k109', 'k110', 'pl', 'a3', 'har', 'sub', 'bus', 'subv', 'busv']
# offences with a victim (people or property) - excludes enforcement-driven ones such as fare evasion, drugs, weapons, rules
VICTIM_KY = {'101', '104', '105', '106', '107', '109', '110', '113', '116', '121', '233', '341', '344', '351', '578'}
CRIME_KY = {'101': 'k101', '104': 'k104', '105': 'k105', '106': 'k106', '107': 'k107', '109': 'k109', '110': 'k110',
            '341': 'pl', '344': 'a3', '578': 'har'}


def crime_fn(k, n):
    ky, law, t = (str(k or '').split('|') + ['', '', ''])[:3]
    d = {m: 0 for m in CRIME_M}
    d['all'] = n
    law = law.upper()
    if law.startswith('FEL'): d['fel'] = n
    elif law.startswith('MIS'): d['mis'] = n
    elif law.startswith('VIO'): d['vio'] = n
    m = CRIME_KY.get(ky.split('.')[0])
    if m: d[m] = n
    v = ky.split('.')[0] in VICTIM_KY
    if t == 's': d['sub'] = n; d['subv'] = n if v else 0
    elif t == 'b': d['bus'] = n; d['busv'] = n if v else 0
    return d


# name -> tables (historic first; a month is read from the first table whose date range covers it),
# date field, first year, optional split expression, metric function of (split value, n)
SPECS = {
    'shootings': dict(tables=['5ucz-vwe8'], date='occur_date', first=2006, split=None, metrics=['shootings'],
                      fn=lambda k, n: {'shootings': n}, source='NYPD Shooting Incidents (5ucz-vwe8)', swap=True),
    'arrests':   dict(tables=['8h9b-rp9u', 'uip8-fykc'], date='arrest_date', first=2006,
                      split='law_cat_cd', metrics=['arrests', 'felony'],
                      fn=lambda k, n: {'arrests': n, 'felony': n if k == 'F' else 0},
                      source='NYPD Arrests (8h9b-rp9u historic + uip8-fykc year to date)'),
    'n911':      dict(tables=['d6zx-ckhd', 'n2zq-pubd'], date='create_date', first=2018,
                      split=PI_CASE, metrics=['calls', 'pi'],
                      fn=lambda k, n: {'calls': n, 'pi': n if k == 'p' else 0},
                      source='NYPD Calls for Service (d6zx-ckhd historic + n2zq-pubd year to date)'),
    'c311':      dict(tables=['erm2-nwe9'], date='created_date', first=2020, split=None, metrics=['requests'],
                      fn=lambda k, n: {'requests': n}, source='NYC 311 Service Requests (erm2-nwe9)'),
    'citations': dict(tables=['bme5-7ty4', '57p3-pdcj'], date='violation_date', first=2018, split=None,
                      metrics=['citations'], fn=lambda k, n: {'citations': n},
                      source='NYPD B Summons / moving violations (bme5-7ty4 historic + 57p3-pdcj year to date)'),
    'crime':     dict(tables=['qgea-i56i', '5uac-w243'], date='cmplnt_fr_dt', first=int(os.environ.get('CRIME_FIRST_YEAR', '2010')),
                      split=CRIME_SPLIT, metrics=CRIME_M, fn=crime_fn, sparse=True,
                      source='NYPD Complaint Data (qgea-i56i historic + 5uac-w243 year to date)'),
}
GKEYS = list(GEOS)
CHUNKED = {'d6zx-ckhd'}


def soql(ds, **p):
    err = None
    for wait in (0, 10, 30, 90):
        time.sleep(wait)
        try:
            r = requests.get(BASE.format(ds), params=p, headers=HEAD, timeout=900)
            if r.status_code == 400:      # bad query: retrying will not help
                print(f'warn: {ds} rejected query: {r.text[:200]}', file=sys.stderr); return None
            r.raise_for_status()
            return r.json()
        except Exception as e:
            err = e
    print(f'warn: {ds} failed after retries: {str(err)[:160]}', file=sys.stderr)
    return None


def soql_pages(ds, **p):
    out, off = [], 0
    while True:
        rows = soql(ds, **dict(p, **{'$limit': PAGE, '$offset': off}))
        if rows is None:
            return None
        out += rows
        if len(rows) < PAGE:
            return out
        off += PAGE


def table_ranges(spec):
    """[(table, first 'YYYY-MM', last date)] for each table."""
    out = []
    for t in spec['tables']:
        r = soql(t, **{'$select': f"min({spec['date']}) as a, max({spec['date']}) as b"})
        if not r or not r[0].get('a'):
            print(f'warn: no range for {t}', file=sys.stderr); return None
        out.append((t, r[0]['a'][:7], r[0]['b'][:10]))
    return out


def months(first_year, last_ym):
    y, m = first_year, 1
    while f'{y}-{m:02d}' <= last_ym:
        yield f'{y}-{m:02d}'
        m += 1
        if m == 13:
            y, m = y + 1, 1


def next_month(ym):
    y, m = int(ym[:4]), int(ym[5:]) + 1
    return f'{y + (m > 12)}-{(m - 1) % 12 + 1:02d}'


_tag_cache = {}


def tags_for(ll):
    t = _tag_cache.get(ll)
    if t is None:
        t = _tag_cache[ll] = tag_point(*ll)
    return t


def pull_month(name, spec, table, ym, thr, want_types=False):
    """Fetch one month and reduce it to {'geo':{g:{area:[metrics]}}, 'city':[metrics], 'n':records, 'unm':no-coords,
    'out':{g:n outside}, 'thr':source last date, ['ty':{g:{area:{type:n}}, 'cty':{type:n}}]}."""
    lo, hi = f'{ym}-01T00:00:00', f'{next_month(ym)}-01T00:00:00'
    where = f"{spec['date']} >= '{lo}' AND {spec['date']} < '{hi}'"
    split = spec['split']
    sel = 'latitude, longitude' + (f', {split} as k' if split else '') + ', count(1) as n'
    grp = 'latitude, longitude' + (', k' if split else '')
    # the 55M-row 911 history times out on whole-month scans: query it a week at a time
    cuts = [f'{ym}-01', f'{ym}-08', f'{ym}-15', f'{ym}-22', f'{next_month(ym)}-01'] if table in CHUNKED else [f'{ym}-01', f'{next_month(ym)}-01']
    rows = []
    for a, b in zip(cuts, cuts[1:]):
        part = soql_pages(table, **{'$select': sel, '$where': f"{spec['date']} >= '{a}T00:00:00' AND {spec['date']} < '{b}T00:00:00'",
                                    '$group': grp, '$order': grp})
        if part is None:
            return None
        rows += part      # same coordinate can appear in several chunks: summed below
    M = spec['metrics']
    geo = {g: {} for g in GKEYS}; city = [0] * len(M); n_all = unm = 0; out = {g: 0 for g in GKEYS}
    for r in rows:
        n = int(float(r.get('n') or 0))
        vals = spec['fn'](r.get('k'), n); vec = [vals[m] for m in M]
        n_all += n
        for i, v in enumerate(vec):
            city[i] += v
        ll = parse_lonlat(r)
        if ll is None and spec.get('swap'):
            ll = parse_lonlat(r, latf='longitude', lonf='latitude')   # 5ucz-vwe8 has lat/lon swapped before 2026
        if ll is None:
            unm += n; continue
        tg = tags_for(ll)
        for g in GKEYS:
            a = tg.get(g)
            if a is None:
                out[g] += n; continue
            cell = geo[g].get(a)
            if cell is None:
                cell = geo[g][a] = [0] * len(M)
            for i, v in enumerate(vec):
                cell[i] += v
    res = {'geo': geo, 'city': city, 'n': n_all, 'unm': unm, 'out': out, 'thr': thr, 'tbl': table}
    if want_types:
        trows = soql_pages(table, **{'$select': 'latitude, longitude, complaint_type as t, count(1) as n', '$where': where,
                                     '$group': 'latitude, longitude, t', '$order': 'latitude, longitude, t'})
        if trows is None:
            return None
        ctot = {}
        for r in trows:
            if r.get('t'):
                ctot[r['t']] = ctot.get(r['t'], 0) + int(float(r.get('n') or 0))
        keep = set(sorted(ctot, key=lambda t: -ctot[t])[:TYPES_TOP])
        ty = {g: {} for g in GKEYS}
        for r in trows:
            t = r.get('t')
            if t not in keep:
                continue
            ll = parse_lonlat(r)
            if ll is None:
                continue
            n = int(float(r.get('n') or 0)); tg = tags_for(ll)
            for g in GKEYS:
                a = tg.get(g)
                if a is not None:
                    d = ty[g].setdefault(a, {}); d[t] = d.get(t, 0) + n
        res['ty'] = ty; res['cty'] = ctot
    return res


def load_cache():
    for path, opener in ((CACHE, open), (SEED, lambda p: gzip.open(p, 'rt'))):
        try:
            c = json.load(opener(path))
            if c.get('v') == VERSION:
                print('cache:', os.path.relpath(path, HERE), flush=True); return c
        except Exception:
            pass
    return {'v': VERSION, 'd': {}}


def save_cache(c):
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    tmp = CACHE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(c, f, separators=(',', ':'))
    os.replace(tmp, CACHE)


def ym_shift(ym, k):
    y, m = int(ym[:4]), int(ym[5:]) - k
    while m <= 0:
        y, m = y - 1, m + 12
    return f'{y}-{m:02d}'


def write_feed(name, spec, cache_d, data_through):
    M = spec['metrics']; cur = TODAY.isoformat()[:7]
    mo_since = ym_shift(cur, 24)
    keys = sorted(cache_d)
    by = {g: {} for g in GKEYS}; city = {}; tot = unm = 0; out = {g: 0 for g in GKEYS}

    def bump(d, period, vec):
        c = d.setdefault(period, {m: 0 for m in M})
        for i, m in enumerate(M):
            c[m] += vec[i]
    for ym in keys:
        e = cache_d[ym]
        periods = [ym[:4]] + ([ym] if ym >= mo_since else [])
        tot += e['n']; unm += e['unm']
        for g in GKEYS:
            out[g] += e['out'][g]
        for p in periods:
            bump(city, p, e['city'])
            for g in GKEYS:
                for a, vec in e['geo'][g].items():
                    bump(by[g].setdefault(a, {}), p, vec)
    pct = lambda n: round(100.0 * n / tot, 1) if tot else 0.0
    os.makedirs(os.path.join(HERE, 'feeds'), exist_ok=True)
    for g in GKEYS:
        bg = by[g]
        if spec.get('sparse'):   # drop zero metrics to keep the many-metric crime feed small (the page reads missing as 0)
            bg = {a: {p: {m: v for m, v in c.items() if v} for p, c in d.items()} for a, d in bg.items()}
        obj = {'generated': TODAY.isoformat(), 'dataset': name, 'source': spec['source'], 'data_through': data_through,
               'geo': g, 'metric_fields': M, 'byArea': bg, 'city': city, 'total_records': tot,
               'unmapped_pct': pct(unm), 'outside_pct': pct(out[g]),
               'periods_note': 'YYYY = calendar year (latest year partial); YYYY-MM = last 25 months'}
        with open(os.path.join(HERE, 'feeds', f'{name}__{g}.json'), 'w') as f:
            json.dump(obj, f, separators=(',', ':'))
    print(f'wrote feeds/{name}__*.json  ({tot:,} records, {pct(unm)}% without coordinates, through {data_through})', flush=True)


def write_types(cache_d, data_through):
    last = data_through[:7]
    if data_through < f'{last}-28':          # current month incomplete
        last = ym_shift(last, 1)
    win = [ym_shift(last, k) for k in range(11, -1, -1)]
    if not all(ym in cache_d and 'ty' in cache_d[ym] for ym in win):
        print('warn: 311 type months missing; c311types not written', file=sys.stderr); return
    city = {}
    for ym in win:
        for t, n in cache_d[ym]['cty'].items():
            city[t] = city.get(t, 0) + n
    for g in GKEYS:
        by = {}
        for ym in win:
            for a, d in cache_d[ym]['ty'][g].items():
                o = by.setdefault(a, {})
                for t, n in d.items():
                    o[t] = o.get(t, 0) + n
        by = {a: dict(sorted(d.items(), key=lambda x: -x[1])[:12]) for a, d in by.items()}
        obj = {'generated': TODAY.isoformat(), 'geo': g, 'window': [win[0], win[-1]], 'data_through': data_through,
               'source': 'NYC 311 Service Requests (erm2-nwe9)', 'byArea': by,
               'city': dict(sorted(city.items(), key=lambda x: -x[1]))}
        with open(os.path.join(HERE, 'feeds', f'c311types__{g}.json'), 'w') as f:
            json.dump(obj, f, separators=(',', ':'))
    print(f'wrote feeds/c311types__*.json ({win[0]}..{win[-1]})', flush=True)


def run(name, cache, only_months=None):
    spec = SPECS[name]
    rng = table_ranges(spec)
    if rng is None:
        print(f'{name}: source unavailable, existing feeds kept', file=sys.stderr); return
    data_through = max(b for _, _, b in rng)
    last_ym = data_through[:7]
    cd = cache['d'].setdefault(name, {})
    cutoff = ym_shift(TODAY.isoformat()[:7], REFRESH)
    types_from = ym_shift(last_ym, 13)
    todo = []
    for ym in months(spec['first'], last_ym):
        tbl = next((t for t, a, b in rng if a <= ym <= b[:7]), None)
        if tbl is None:
            continue
        thr = next(b for t, a, b in rng if t == tbl)
        e = cd.get(ym)
        want_types = name == 'c311' and ym >= types_from
        stale = (e is None or ym >= cutoff or e.get('thr', '') < f'{next_month(ym)}-01' and e.get('thr', '') < thr
                 or e.get('tbl') != tbl or (want_types and 'ty' not in e))
        if stale and (only_months is None or ym in only_months):
            todo.append((ym, tbl, thr, want_types))
    print(f'{name}: {len(todo)} month(s) to pull, through {data_through}', flush=True)
    done = 0
    with ThreadPoolExecutor(WORKERS) as ex:
        futs = {ex.submit(pull_month, name, spec, t, ym, thr, wt): ym for ym, t, thr, wt in todo}
        for f in futs:
            ym = futs[f]; r = f.result()
            if r is None:
                print(f'  {name} {ym}: failed (kept cached copy if any)', file=sys.stderr); continue
            cd[ym] = r; done += 1
            print(f"  {name} {ym}: {r['n']:,} records", flush=True)
            if done % 6 == 0:
                save_cache(cache)
    # drop bulky type detail outside the window
    for ym, e in cd.items():
        if 'ty' in e and ym < types_from:
            e.pop('ty', None); e.pop('cty', None)
    save_cache(cache)
    write_feed(name, spec, cd, data_through)
    if name == 'c311':
        write_types(cd, data_through)


if __name__ == '__main__':
    taggers()
    cache = load_cache()
    names = sys.argv[1:] or list(SPECS)
    for nm in names:
        try:
            run(nm, cache)
        except Exception as e:
            print(f'warn: {nm} failed: {e}', file=sys.stderr)
    if os.environ.get('GEOX_WRITE_SEED'):
        slim = {'v': VERSION, 'd': {k: {ym: {kk: vv for kk, vv in e.items() if kk not in ('ty', 'cty')} for ym, e in d.items()}
                                     for k, d in cache['d'].items()}}
        with gzip.open(SEED, 'wt') as f:
            json.dump(slim, f, separators=(',', ':'))
        print('wrote', os.path.relpath(SEED, HERE))
