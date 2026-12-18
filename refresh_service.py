#!/usr/bin/env python3
"""311 complaints + 311 resolution time + 911 response time, by precinct (the precinct NYPD/311 record on
each request — no ZIP estimation). Runs in the scheduled Action after refresh_live.py.

Writes (same schemas the dashboard already reads, plus one new feed):
  complaints311.json  {years, topTypes, byPrecinct:{p:{total:{yr},types:{type:{yr}}}}, city:{total,types}}
  c311_monthly.json   {months, byP:{p:{ym:n}}}
  wait311.json        {years, byPrecinct:{p:{yr:avg_days}}, city:{yr:avg_days}}
  n911_resp.json      {years, through, byPrecinct:{p:{yr:{cls:{avg,n}}}}, city:{yr:{cls:{avg,n}}}}   (NEW)

Socrata times out on year-sized groupings of these tables, so everything is queried one month at a time
and cached in .cache/service.json (restored between runs by actions/cache, not committed). A run fetches
only months missing from the cache plus the most recent REFRESH months. With no cache it rebuilds
everything (~2 h); seed/service_cache.json.gz (committed once) prevents that; a normal run takes ~2 min.
"""
import os, sys, gzip, json, time, datetime, collections, requests
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = 'https://data.cityofnewyork.us/resource/{}.json'
TOKEN = os.environ.get('SOCRATA_APP_TOKEN'); HEAD = {'X-App-Token': TOKEN} if TOKEN else {}
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, '.cache', 'service.json')
TODAY = datetime.date.today()
REFRESH = 3            # always re-pull this many most recent months (late closures, late uploads)
C311_START = (2020, 1)    # erm2-nwe9 covers 2020-present (2010-19 is a separate dataset)
CAD_START = (2018, 1)
G = 'generated'
WORKERS = 3          # concurrent month fetches (more triggers 503s)


def fetch_many(fn, months, store, label, cache):
    """Fetch months concurrently; store non-empty results; checkpoint the cache every 6 months."""
    done = 0
    with ThreadPoolExecutor(WORKERS) as ex:
        futs = {ex.submit(fn, ym): ym for ym in months}
        for f in as_completed(futs):
            ym = futs[f]
            try:
                got = f.result()
            except Exception as e:
                print(f'warn: {label} {ym}: {e}', file=sys.stderr); continue
            if got:
                store(ym, got); done += 1
                if done % 6 == 0:
                    save_cache(cache)

# minutes between two floating timestamps (date_diff_d alone truncates to whole days)
def minutes(a, b):
    return (f"(date_diff_d(date_trunc_ymd({a}), date_trunc_ymd({b}))*1440"
            f" + date_extract_hh({a})*60 + date_extract_mm({a}) + date_extract_ss({a})/60"
            f" - date_extract_hh({b})*60 - date_extract_mm({b}) - date_extract_ss({b})/60)")


def soql(ds, **p):
    """GET with retries: the 311 endpoint returns intermittent 503s under load."""
    for wait in (0, 10, 30, 90):
        time.sleep(wait)
        try:
            r = requests.get(BASE.format(ds), params=p, headers=HEAD, timeout=600); r.raise_for_status(); return r.json()
        except Exception as e:
            err = e
    print(f'warn: {ds} fetch failed after retries: {str(err)[:120]}', file=sys.stderr); return None


def write(name, obj):
    with open(os.path.join(HERE, name), 'w') as f:
        json.dump(obj, f, separators=(',', ':'))
    print('wrote', name)


def months_from(start):
    y, m = start
    while (y, m) <= (TODAY.year, TODAY.month):
        yield f'{y}-{m:02d}'
        m += 1
        if m > 12:
            y, m = y + 1, 1


def month_range(ym):
    y, m = int(ym[:4]), int(ym[5:])
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return f"'{y}-{m:02d}-01T00:00:00'", f"'{ny}-{nm:02d}-01T00:00:00'"


def recent(ym):
    return ym in list(months_from(C311_START))[-REFRESH:]


def pct311(v):
    """'Precinct 61' -> '61'; 'Unspecified'/None -> None."""
    try:
        return str(int(str(v).split()[-1]))
    except (ValueError, IndexError):
        return None


SEED = os.path.join(HERE, 'seed', 'service_cache.json.gz')   # one-time committed snapshot; avoids a ~2 h first run


def load_cache():
    for path, opener in ((CACHE, open), (SEED, lambda p: gzip.open(p, 'rt'))):
        try:
            with opener(path) as f:
                c = json.load(f)
            print(f'cache: loaded {os.path.relpath(path, HERE)}')
            return c
        except Exception:
            continue
    return {}


def save_cache(c):
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    with open(CACHE, 'w') as f:
        json.dump(c, f, separators=(',', ':'))


# ---------------- 311 ----------------
def fetch_311_month(ym):
    lo, hi = month_range(ym)
    typ = soql('erm2-nwe9', **{'$select': 'police_precinct, complaint_type, count(1) as n',
                               '$where': f'created_date >= {lo} AND created_date < {hi}',
                               '$group': 'police_precinct, complaint_type', '$limit': 50000})
    # Server-side date math is too slow on 311's volume (>200 s/month). Group by (created day, closed day)
    # instead (~20 s/month) and compute calendar-day differences here.
    pairs = soql('erm2-nwe9', **{'$select': 'police_precinct, date_trunc_ymd(created_date) as cd, date_trunc_ymd(closed_date) as xd, count(1) as n',
                                 '$where': f'created_date >= {lo} AND created_date < {hi} AND closed_date IS NOT NULL',
                                 '$group': 'police_precinct, cd, xd', '$limit': 500000})
    wait = None
    if pairs is not None:
        acc = collections.defaultdict(lambda: [0, 0])
        for r in pairs:
            try:
                k = (datetime.date.fromisoformat(r['xd'][:10]) - datetime.date.fromisoformat(r['cd'][:10])).days
                n = int(float(r['n']))
            except (KeyError, TypeError, ValueError):
                continue
            if 0 <= k <= 365:
                a = acc[pct311(r.get('police_precinct')) or '_none']; a[0] += k * n; a[1] += n
        wait = {p: v for p, v in acc.items()}
    if typ is None or wait is None or not typ:
        return None
    t = collections.defaultdict(dict)
    for r in typ:
        p = pct311(r.get('police_precinct')) or '_none'
        t[p][r.get('complaint_type') or 'Unspecified'] = int(float(r['n']))
    return {'typ': dict(t), 'wait': wait}


def c311(cache):
    c = cache.setdefault('c311', {})          # ym -> {'tot':{p:n}, 'typ':{p:{type:n}} (until folded), 'wait':{p:[days,n]}}
    years_folded = cache.setdefault('c311_typ_year', {})   # yr -> {p:{type:n}}
    todo = [ym for ym in months_from(C311_START) if ym not in c or recent(ym)]
    print(f'311: fetching {len(todo)} months', flush=True)
    def store(ym, got):
        c[ym] = {'tot': {p: sum(v.values()) for p, v in got['typ'].items()}, 'typ': got['typ'], 'wait': got['wait']}
        print(f'  311 {ym}: {sum(c[ym]["tot"].values()):,} requests', flush=True)
    fetch_many(fetch_311_month, todo, store, '311', cache)
    # fold complete, no-longer-refreshed years' type detail into yearly totals (keeps cache small)
    for yr in sorted({ym[:4] for ym in c}):
        ms = [f'{yr}-{m:02d}' for m in range(1, 13)]
        if yr in years_folded or not all(m in c and 'typ' in c[m] for m in ms) or any(recent(m) for m in ms):
            continue
        agg = collections.defaultdict(lambda: collections.Counter())
        for m in ms:
            for p, d in c[m].pop('typ').items():
                agg[p].update(d)
        years_folded[yr] = {p: dict(v) for p, v in agg.items()}

    def year_types(yr):
        if yr in years_folded:
            return years_folded[yr]
        agg = collections.defaultdict(lambda: collections.Counter())
        for ym, v in c.items():
            if ym[:4] == yr:
                for p, d in v.get('typ', {}).items():
                    agg[p].update(d)
        return agg

    years = sorted({ym[:4] for ym in c})
    if not years:
        return
    cur = str(TODAY.year)
    ytypes = {yr: year_types(yr) for yr in years}
    # top types over the last three calendar years (current year to date + two prior)
    tc = collections.Counter()
    for yr in years[-3:]:
        for p, d in ytypes[yr].items():
            tc.update(d)
    top = [t for t, _ in tc.most_common(12)]
    byP = collections.defaultdict(lambda: {'total': {}, 'types': collections.defaultdict(dict)})
    city = {'total': collections.Counter(), 'types': collections.defaultdict(collections.Counter)}
    for ym, v in c.items():
        for p, n in v['tot'].items():
            city['total'][ym[:4]] += n
            if p != '_none':
                byP[p]['total'][ym[:4]] = byP[p]['total'].get(ym[:4], 0) + n
    for yr in years:
        for p, d in ytypes[yr].items():
            for t in top:
                n = d.get(t, 0)
                city['types'][t][yr] += n
                if p != '_none' and n:
                    byP[p]['types'][t][yr] = n
    write('complaints311.json', {G: TODAY.isoformat(), 'source': 'NYC 311 Service Requests (erm2-nwe9), by the precinct 311 records on each request',
                                 'years': [int(y) for y in years], 'partialYear': int(cur), 'topTypes': top,
                                 'byPrecinct': {p: {'total': v['total'], 'types': dict(v['types'])} for p, v in byP.items()},
                                 'city': {'total': dict(city['total']), 'types': {t: dict(v) for t, v in city['types'].items()}}})
    months = sorted(c)[-17:]
    mo = collections.defaultdict(dict)
    for ym in months:
        for p, n in c[ym]['tot'].items():
            if p != '_none':
                mo[p][ym] = n
    write('c311_monthly.json', {G: TODAY.isoformat(), 'source': 'NYC 311', 'months': months, 'byP': dict(mo)})
    # resolution time: request-weighted average days from creation to closure (closed within 365 days)
    wn = collections.defaultdict(lambda: collections.defaultdict(float)); wd = collections.defaultdict(lambda: collections.defaultdict(int))
    for ym, v in c.items():
        for p, (days, n) in v['wait'].items():
            for key in (p, '_city'):
                wn[key][ym[:4]] += days; wd[key][ym[:4]] += n
    # current year excluded: requests still open can't be counted yet, so it would read artificially fast
    avg = lambda k: {y: round(wn[k][y] / wd[k][y], 1) for y in wn[k] if wd[k][y] and y != cur}
    write('wait311.json', {G: TODAY.isoformat(), 'source': 'NYC 311 average calendar days from request to closure (same day = 0; all agencies; closed within a year)',
                           'years': [int(y) for y in years if y != cur],
                           'byPrecinct': {p: avg(p) for p in wn if p not in ('_none', '_city')}, 'city': avg('_city')})


# ---------------- 911 response time ----------------
CLS = {'Critical': 'critical', 'Serious': 'serious', 'Non Critical': 'noncritical', 'Non CIP': 'other'}


def fetch_911_month(ym):
    lo, hi = month_range(ym)
    sel = f'nypd_pct_cd as p, cip_jobs as c, sum({minutes("arrivd_ts", "add_ts")}) as mins, count(1) as n'
    where = (f'create_date >= {lo} AND create_date < {hi} AND arrivd_ts IS NOT NULL AND arrivd_ts >= add_ts'
             f' AND date_diff_d(arrivd_ts, add_ts) < 1 AND nypd_pct_cd IS NOT NULL')
    for ds in (('n2zq-pubd',) if ym[:4] == str(TODAY.year) else ('d6zx-ckhd', 'n2zq-pubd')):
        r = soql(ds, **{'$select': sel, '$where': where, '$group': 'nypd_pct_cd, cip_jobs', '$limit': 5000})
        if r:
            out = collections.defaultdict(dict)
            for row in r:
                k = CLS.get(row.get('c'))
                try:
                    p = str(int(float(row['p'])))
                except (TypeError, ValueError):
                    continue
                if k:
                    out[p][k] = [round(float(row['mins']), 1), int(float(row['n']))]
            return dict(out)
    return None   # not published yet (NYPD releases CAD data quarterly)


def n911_resp(cache):
    c = cache.setdefault('resp', {})
    todo = [ym for ym in months_from(CAD_START) if ym not in c or recent(ym)]
    print(f'911: fetching {len(todo)} months', flush=True)
    def store(ym, got):
        c[ym] = got
        print(f'  911 {ym}: {sum(v.get("critical", [0, 0])[1] for v in got.values()):,} critical calls with an arrival', flush=True)
    fetch_many(fetch_911_month, todo, store, '911', cache)
    if not c:
        return
    through = max(c)
    sm = collections.defaultdict(lambda: collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0, 0])))
    for ym, v in c.items():
        for p, d in v.items():
            for k, (mins, n) in d.items():
                for key in (p, '_city'):
                    a = sm[key][ym[:4]][k]; a[0] += mins; a[1] += n
    fmt = lambda d: {y: {k: {'avg': round(m / n, 1), 'n': n} for k, (m, n) in ks.items() if n} for y, ks in d.items()}
    write('n911_resp.json', {G: TODAY.isoformat(),
                             'source': 'NYPD Calls for Service (d6zx-ckhd, n2zq-pubd): minutes from call entry to first officer on scene',
                             'through': through, 'years': sorted(int(y) for y in sm['_city']),
                             'byPrecinct': {p: fmt(d) for p, d in sm.items() if p != '_city'}, 'city': fmt(sm['_city'])})


if __name__ == '__main__':
    cache = load_cache()
    for fn in (c311, n911_resp):
        try:
            fn(cache)
        except Exception as e:
            print(f'warn: {fn.__name__} failed: {e}', file=sys.stderr)
        save_cache(cache)
    print('done.')
