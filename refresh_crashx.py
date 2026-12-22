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
VERSION = 2   # bump to invalidate the cache when the month summary format changes
FIRST_YEAR = int(os.environ.get('CRASHX_FIRST_YEAR', '2016'))   # history kept for the adjustable time range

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
# coarser classes for "who crashed into whom" (order = display order in pair names)
CLASS_OF = {'Car / SUV': 'Car', 'Pickup / van': 'Car', 'Taxi / for-hire': 'Car', 'Emergency vehicle': 'Car',
            'Truck': 'Truck/bus', 'Bus': 'Truck/bus', 'Motorcycle': 'Motorcycle',
            'E-bike / e-scooter / moped': 'E-bike/scooter', 'Bicycle': 'Bicycle', 'Other / unknown': 'Other'}
CLASS_ORDER = ['Car', 'Truck/bus', 'Motorcycle', 'E-bike/scooter', 'Bicycle', 'Other']
NO_FACTOR = {'', 'UNSPECIFIED', 'DOES NOT APPLY', '1', '80'}


def crash_type(row):
    """(key, cited-vector index) for the crash-type table.
    key: 'A vs B' (two or more vehicles; first two listed), 'A vs pedestrian', 'A alone'.
    vec: [crashes, first party cited, second party cited, both cited, neither cited] for pairs;
         [crashes, vehicle cited, -, -, not cited] for pedestrian / single-vehicle crashes.
    'Cited' = the officer recorded a contributing factor (other than Unspecified) for that vehicle."""
    vs = []
    for i, (tk, fk) in enumerate((('vehicle_type_code1', 'contributing_factor_vehicle_1'), ('vehicle_type_code2', 'contributing_factor_vehicle_2'),
                                  ('vehicle_type_code_3', 'contributing_factor_vehicle_3'), ('vehicle_type_code_4', 'contributing_factor_vehicle_4'),
                                  ('vehicle_type_code_5', 'contributing_factor_vehicle_5'))):
        t, f = row.get(tk), (row.get(fk) or '').strip().upper()
        if not t and not f:
            continue
        vs.append((CLASS_OF.get(veh_cat(t) or 'Other / unknown', 'Other'), f not in NO_FACTOR))
    if not vs:
        return None
    ped = int(float(row.get('number_of_pedestrians_injured') or 0)) + int(float(row.get('number_of_pedestrians_killed') or 0)) > 0
    if ped and len(vs) == 1:
        c, cited = vs[0]
        return f'{c} vs pedestrian', (1 if cited else 4)
    if len(vs) == 1:
        c, cited = vs[0]
        return f'{c} alone', (1 if cited else 4)
    (a, ca), (b, cb) = vs[0], vs[1]
    if CLASS_ORDER.index(b) < CLASS_ORDER.index(a):
        (a, ca), (b, cb) = (b, cb), (a, ca)
    return f'{a} vs {b}', (3 if ca and cb else 1 if ca else 2 if cb else 4)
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
          'vehicle_type_code1, vehicle_type_code2, vehicle_type_code_3, vehicle_type_code_4, vehicle_type_code_5, '
          'contributing_factor_vehicle_1, contributing_factor_vehicle_2, contributing_factor_vehicle_3, '
          'contributing_factor_vehicle_4, contributing_factor_vehicle_5')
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
    city = {'n': 0, 'hd': {}, 'vt': {}, 'ct': {}}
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
        targets = [city] + ([out[g].setdefault(a, {'n': 0, 'hd': {}, 'vt': {}, 'ct': {}}) for g, a in tags.items() if a is not None] if tags else [])
        ct = crash_type(row)
        for t in targets:
            t['n'] += 1
            t['hd'][hd] = t['hd'].get(hd, 0) + 1
            for c in cats:
                t['vt'][c] = t['vt'].get(c, 0) + 1
            if ct:
                v = t['ct'].setdefault(ct[0], [0, 0, 0, 0, 0])
                v[0] += 1; v[ct[1]] += 1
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
    first = f'{FIRST_YEAR}-01'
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
        return {'n': 0, 'hd': [0] * 168, 'vt': {}, 'ct': {}}

    def fold(dst, src):
        dst['n'] += src['n']
        for k, v in src['hd'].items():
            dst['hd'][int(k)] += v
        for k, v in src['vt'].items():
            dst['vt'][k] = dst['vt'].get(k, 0) + v
        for k, v in src.get('ct', {}).items():
            d = dst['ct'].setdefault(k, [0, 0, 0, 0, 0])
            for i in range(5):
                d[i] += v[i]

    def slim(o):   # drop all-zero hour cells' trailing zeros? keep fixed length; just drop empty dicts
        return o

    years = sorted({int(m[:4]) for m in have})
    for g in GEOS:
        # base feed: last 12 complete months + month-of-year profile
        by, city = {}, blank()
        moy_city, moy_by = [0] * 12, {}
        for ym in have:
            s_ = cache['m'][ym]
            if ym in win:
                fold(city, s_['city'])
                for a, v in s_['geo'].get(g, {}).items():
                    fold(by.setdefault(a, blank()), v)
            if int(ym[:4]) in moy_years:
                mi = int(ym[5:7]) - 1
                moy_city[mi] += s_['city']['n']
                for a, v in s_['geo'].get(g, {}).items():
                    moy_by.setdefault(a, [0] * 12)[mi] += v['n']
        city['moy'] = moy_city
        for a in set(by) | set(moy_by):
            by.setdefault(a, blank())['moy'] = moy_by.get(a, [0] * 12)
        obj = {'generated': TODAY.isoformat(), 'geo': g, 'source': 'NYPD Motor Vehicle Collisions (h9gi-nx95)',
               'window': [win[0], win[-1]], 'data_through': last_day, 'moy_years': moy_years, 'years': years,
               'veh_cats': VEH_CATS, 'classes': CLASS_ORDER, 'city': city, 'byArea': by}
        with open(os.path.join(HERE, 'feeds', f'crashx__{g}.json'), 'w') as f:
            json.dump(obj, f, separators=(',', ':'))
        # one file per calendar year, so the page can add up any range of years
        for y in years:
            by_y, city_y, ms = {}, blank(), [m for m in have if m.startswith(str(y))]
            for ym in ms:
                s_ = cache['m'][ym]
                fold(city_y, s_['city'])
                for a, v in s_['geo'].get(g, {}).items():
                    fold(by_y.setdefault(a, blank()), v)
            o = {'generated': TODAY.isoformat(), 'geo': g, 'year': y, 'months': [ms[0], ms[-1]] if ms else [],
                 'data_through': last_day, 'city': city_y, 'byArea': by_y}
            with open(os.path.join(HERE, 'feeds', f'crashx__{g}__{y}.json'), 'w') as f:
                json.dump(o, f, separators=(',', ':'))
        print('wrote feeds/crashx__' + g + '[__YYYY].json')

    # points: every fatal crash since FIRST_YEAR (the page filters by the chosen range); injury crashes, last 30 days
    ld = datetime.date.fromisoformat(last_day)
    i_from = (ld - datetime.timedelta(days=29)).isoformat()
    fatal = sorted((p for m in have for p in cache['m'][m]['fatal']), key=lambda p: p[2], reverse=True)
    inj = sorted((p for m in have[-3:] for p in cache['m'][m]['inj'] if p[2] >= i_from), key=lambda p: p[2], reverse=True)
    pts = {'generated': TODAY.isoformat(), 'data_through': last_day,
           'fields': ['lat', 'lon', 'date', 'time', 'killed', 'injured', 'who (P pedestrian, C cyclist, M motorist)'],
           'fatal': {'from': f'{FIRST_YEAR}-01-01', 'pts': fatal}, 'injury': {'from': i_from, 'pts': inj}}
    with open(os.path.join(HERE, 'feeds', 'crash_points.json'), 'w') as f:
        json.dump(pts, f, separators=(',', ':'))
    print(f'wrote feeds/crash_points.json: {len(fatal)} fatal, {len(inj)} injury crashes')


if __name__ == '__main__':
    main()
