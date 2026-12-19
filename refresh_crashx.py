#!/usr/bin/env python3
"""Crash detail feeds for the Traffic tab (any geography). Runs in the scheduled Action after refresh_geo.py.

From NYPD Motor Vehicle Collisions (h9gi-nx95), pulled month by month (cached in .cache/crashx.json;
the most recent REFRESH months are always re-pulled because crashes are uploaded late):

  feeds/crashx__<geo>.json   per area + city:
      n    crashes in the last 12 complete months
      hd   168 counts, hour x weekday (index = weekday*24 + hour, Monday = 0), last 12 complete months
      vt   {vehicle category: crashes involving at least one such vehicle}, last 12 complete months
      moy  12 counts, crashes by calendar month summed over the last 3 complete years
  feeds/crash_points.json    fatal crashes (last 12 months) + injury crashes (last 30 days of data)

Points carry date, time, location and counts only.
"""
import os, sys, json, time, datetime, requests
from concurrent.futures import ThreadPoolExecutor
from geo import GEOS, parse_lonlat, tag_point, taggers

BASE = 'https://data.cityofnewyork.us/resource/{}.json'
TOKEN = os.environ.get('SOCRATA_APP_TOKEN'); HEAD = {'X-App-Token': TOKEN} if TOKEN else {}
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, '.cache', 'crashx.json')
TODAY = datetime.date.today()
REFRESH = 3
WORKERS = 3
VERSION = 1   # bump to invalidate the cache when the month summary format changes

VEH = [  # (category, substrings) – first match wins; matched on the upper-cased vehicle type code
    ('E-bike / e-scooter / moped', ('E-BIKE', 'E BIKE', 'EBIKE', 'E-SCOOTER', 'SCOOTER', 'MOPED', 'PERSONAL CONV', 'E-SKATE')),
    ('Motorcycle', ('MOTORCYCLE', 'DIRT BIKE', 'MINIBIKE')),
    ('Bicycle', ('BICYC', 'BIKE')),
    ('Taxi / for-hire', ('TAXI', 'LIVERY', 'LIMO', 'FOR HIRE')),
    ('Bus', ('BUS',)),
    ('Emergency vehicle', ('AMBUL', 'POLICE', 'FIRE', 'FDNY', 'EMS', 'NYPD')),
    ('Car / SUV', ('SEDAN', 'WAGON', 'SPORT UTIL', 'SUV', 'CONVERTIBLE', 'DOOR', 'PASSENGER', 'HATCH', 'COUPE')),
    ('Pickup / van', ('PICK', 'PK', 'VAN')),
    ('Truck', ('TRUCK', 'TRACTOR', 'TRAILER', 'DUMP', 'GARBAGE', 'FLAT', 'TANKER', 'TOW', 'BOX', 'DELIV',
               'CHASSIS', 'REFRIG', 'CONCRETE', 'STAKE', 'CARRY ALL', 'CONSTRUCT', 'PLOW', 'UTILITY', 'MAIL')),
]
VEH_CATS = [c for c, _ in VEH] + ['Other / unknown']
_vt_cache = {}


def veh_cat(code):
    u = (code or '').strip().upper().replace('DELIVERY', 'DELIV')
    if not u:
        return None
    c = _vt_cache.get(u)
    if c is None:
        c = next((cat for cat, keys in VEH if any(k in u for k in keys)), 'Other / unknown')
        if u.startswith('UNK'):
            c = 'Car / SUV' if 'CAR' in u else 'Truck' if 'TRUCK' in u else 'Other / unknown'
        _vt_cache[u] = c
    return c


def soql(ds, **p):
    for wait in (0, 10, 30, 90):
        time.sleep(wait)
        try:
            r = requests.get(BASE.format(ds), params=p, headers=HEAD, timeout=600); r.raise_for_status(); return r.json()
        except Exception as e:
            err = e
    print(f'warn: {ds} fetch failed after retries: {str(err)[:120]}', file=sys.stderr); return None


def ym_add(ym, k):
    y, m = int(ym[:4]), int(ym[5:7]) + k
    while m > 12: m -= 12; y += 1
    while m < 1: m += 12; y -= 1
    return f'{y:04d}-{m:02d}'


FIELDS = ('crash_date, crash_time, latitude, longitude, number_of_persons_injured, number_of_persons_killed, '
          'number_of_pedestrians_injured, number_of_pedestrians_killed, number_of_cyclist_injured, number_of_cyclist_killed, '
          'number_of_motorist_injured, number_of_motorist_killed, '
          'vehicle_type_code1, vehicle_type_code2, vehicle_type_code_3, vehicle_type_code_4, vehicle_type_code_5')
_tagc = {}


def fetch_month(ym):
    """One month of crashes -> compact summary {geo:{area:{n,hd,vt}}, city, pts:{fatal,inj}, last}. None on failure."""
    nxt = ym_add(ym, 1)
    rows, off = [], 0
    while True:
        r = soql('h9gi-nx95', **{'$select': FIELDS, '$limit': 50000, '$offset': off, '$order': 'collision_id',
                                 '$where': f"crash_date >= '{ym}-01T00:00:00' AND crash_date < '{nxt}-01T00:00:00'"})
        if r is None:
            return None
        rows += r
        if len(r) < 50000:
            break
        off += 50000
    out = {g: {} for g in GEOS}
    city = {'n': 0, 'hd': {}, 'vt': {}}
    fatal, inj, last = [], [], ''
    for row in rows:
        d = (row.get('crash_date') or '')[:10]
        if not d:
            continue
        last = max(last, d)
        try:
            hh = int((row.get('crash_time') or '0:0').split(':')[0]) % 24
        except ValueError:
            hh = 0
        dt = datetime.date.fromisoformat(d)
        hd = str(dt.weekday() * 24 + hh)
        cats = {veh_cat(row.get(k)) for k in ('vehicle_type_code1', 'vehicle_type_code2', 'vehicle_type_code_3',
                                               'vehicle_type_code_4', 'vehicle_type_code_5')} - {None}
        ll = parse_lonlat(row)
        tags = None
        if ll:
            k = (round(ll[0], 6), round(ll[1], 6))
            tags = _tagc.get(k)
            if tags is None:
                tags = _tagc[k] = tag_point(*ll)
        targets = [city] + ([out[g].setdefault(a, {'n': 0, 'hd': {}, 'vt': {}}) for g, a in tags.items() if a is not None] if tags else [])
        for t in targets:
            t['n'] += 1
            t['hd'][hd] = t['hd'].get(hd, 0) + 1
            for c in cats:
                t['vt'][c] = t['vt'].get(c, 0) + 1
        num = lambda f: int(float(row.get(f) or 0))
        k_, i_ = num('number_of_persons_killed'), num('number_of_persons_injured')
        if ll and (k_ or i_):
            who = ''.join(s for s, f in (('P', 'pedestrians'), ('C', 'cyclist'), ('M', 'motorist'))
                          if num(f'number_of_{f}_killed') or num(f'number_of_{f}_injured'))
            pt = [round(ll[1], 5), round(ll[0], 5), d, (row.get('crash_time') or '')[:5], k_, i_, who]
            (fatal if k_ else inj).append(pt)
    return {'geo': out, 'city': city, 'fatal': fatal, 'inj': inj, 'last': last, 'rows': len(rows)}


def load_cache():
    try:
        with open(CACHE) as f:
            c = json.load(f)
        return c if c.get('v') == VERSION else {'v': VERSION, 'm': {}}
    except Exception:
        return {'v': VERSION, 'm': {}}


def save_cache(c):
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    tmp = CACHE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(c, f, separators=(',', ':'))
    os.replace(tmp, CACHE)


def main():
    taggers()
    cache = load_cache()
    cur = TODAY.isoformat()[:7]
    first = f'{TODAY.year - 3}-01'                 # 3 complete years + this year
    months, m = [], first
    while m <= cur:
        months.append(m); m = ym_add(m, 1)
    todo = [m for m in months if m not in cache['m'] or m >= ym_add(cur, -REFRESH + 1)]
    for m in list(cache['m']):
        if m < first:
            del cache['m'][m]
    # injury points are only kept for the newest months (bulky); refetched months bring their own
    print(f'crashx: {len(todo)} months to fetch', flush=True)
    done = 0
    with ThreadPoolExecutor(WORKERS) as ex:
        for ym, res in zip(todo, ex.map(fetch_month, todo)):
            if res is None:
                print(f'  {ym}: failed (cached copy kept if any)', file=sys.stderr); continue
            cache['m'][ym] = res; done += 1
            print(f'  {ym}: {res["rows"]:,} crashes', flush=True)
            if done % 6 == 0:
                save_cache(cache)
    have = sorted(cache['m'])
    if not have:
        print('crashx: no data, feeds unchanged', file=sys.stderr); return
    for m in have[:-3]:
        cache['m'][m]['inj'] = []
    save_cache(cache)

    last_day = max(cache['m'][m]['last'] for m in have if cache['m'][m]['last'])
    last_ym = last_day[:7]
    # the last month counts as complete only if the data reaches its final days
    nd = (datetime.date.fromisoformat(ym_add(last_ym, 1) + '-01') - datetime.timedelta(days=1)).day
    end = last_ym if int(last_day[8:]) >= nd - 1 else ym_add(last_ym, -1)
    win = [ym_add(end, -k) for k in range(11, -1, -1)]
    if any(w not in cache['m'] for w in win):
        print('crashx: missing months in the 12-month window:', [w for w in win if w not in cache['m']], file=sys.stderr)
    moy_years = [TODAY.year - 3, TODAY.year - 2, TODAY.year - 1]

    def blank():
        return {'n': 0, 'hd': [0] * 168, 'vt': {}, 'moy': [0] * 12}

    def fold(dst, src, in_win, moy_idx):
        if in_win:
            dst['n'] += src['n']
            for k, v in src['hd'].items():
                dst['hd'][int(k)] += v
            for k, v in src['vt'].items():
                dst['vt'][k] = dst['vt'].get(k, 0) + v
        if moy_idx is not None:
            dst['moy'][moy_idx] += src['n']

    for g in GEOS:
        by, city = {}, blank()
        for ym in have:
            s = cache['m'][ym]
            in_win = ym in win
            moy_idx = int(ym[5:7]) - 1 if int(ym[:4]) in moy_years else None
            if not in_win and moy_idx is None:
                continue
            fold(city, s['city'], in_win, moy_idx)
            for a, v in s['geo'].get(g, {}).items():
                fold(by.setdefault(a, blank()), v, in_win, moy_idx)
        obj = {'generated': TODAY.isoformat(), 'geo': g, 'source': 'NYPD Motor Vehicle Collisions (h9gi-nx95)',
               'window': [win[0], win[-1]], 'data_through': last_day, 'moy_years': moy_years,
               'veh_cats': VEH_CATS, 'city': city, 'byArea': by}
        with open(os.path.join(HERE, 'feeds', f'crashx__{g}.json'), 'w') as f:
            json.dump(obj, f, separators=(',', ':'))
        print('wrote feeds/crashx__' + g + '.json')

    # points: fatal crashes in the last 12 months of data, injury crashes in the last 30 days of data
    ld = datetime.date.fromisoformat(last_day)
    f_from, i_from = (ld - datetime.timedelta(days=365)).isoformat(), (ld - datetime.timedelta(days=29)).isoformat()
    fatal = sorted((p for m in have for p in cache['m'][m]['fatal'] if p[2] >= f_from), key=lambda p: p[2], reverse=True)
    inj = sorted((p for m in have[-3:] for p in cache['m'][m]['inj'] if p[2] >= i_from), key=lambda p: p[2], reverse=True)
    pts = {'generated': TODAY.isoformat(), 'data_through': last_day,
           'fields': ['lat', 'lon', 'date', 'time', 'killed', 'injured', 'who (P pedestrian, C cyclist, M motorist)'],
           'fatal': {'from': f_from, 'pts': fatal}, 'injury': {'from': i_from, 'pts': inj}}
    with open(os.path.join(HERE, 'feeds', 'crash_points.json'), 'w') as f:
        json.dump(pts, f, separators=(',', ':'))
    print(f'wrote feeds/crash_points.json: {len(fatal)} fatal, {len(inj)} injury crashes')


if __name__ == '__main__':
    main()
