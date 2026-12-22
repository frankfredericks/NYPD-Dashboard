#!/usr/bin/env python3
"""Crime timing (any geography) and subway-station crime for the Crime and Transit tabs.

Runs in the scheduled Action. Recomputes only when NYPD's complaint data has moved on (it is updated quarterly).

  feeds/crimehd__<geo>__<cat>.json  hour x weekday counts (index = weekday*24 + hour, Monday = 0) per area + city,
                                    last 12 complete months of complaint data, one file per crime category
  feeds/transit.json                subway station complexes (lines, areas, ridership, NYPD-recorded crimes),
                                    MTA subway major felonies per million riders, assaults/harassment of transit workers

Sources: NYPD Complaint Data (qgea-i56i historic + 5uac-w243 year to date) on NYC Open Data;
MTA Subway Stations (39hk-dx4f), Subway Station Monthly Ridership (ak4z-sape), MTA Major Felonies (yeek-jhmu)
and MTA Workplace Violence Penal Law Incidents (2xh4-m2qk) on data.ny.gov.
No names or personal details are read.
"""
import os, sys, json, math, time, datetime, requests
from concurrent.futures import ThreadPoolExecutor
from geo import GEOS, parse_lonlat, tag_point, taggers

NYC = 'https://data.cityofnewyork.us/resource/{}.json'
NYS = 'https://data.ny.gov/resource/{}.json'
TOKEN = os.environ.get('SOCRATA_APP_TOKEN'); HEAD = {'X-App-Token': TOKEN} if TOKEN else {}
HERE = os.path.dirname(os.path.abspath(__file__))
FEEDS = os.path.join(HERE, 'feeds')
TODAY = datetime.date.today()
HIST, YTD = 'qgea-i56i', '5uac-w243'
STATION_FROM = 2018
MATCH_M = 350          # a subway complaint is assigned to the nearest station complex within this distance
SUBWAY = 'TRANSIT - NYC SUBWAY'
BUS = ('BUS (NYC TRANSIT)', 'BUS STOP', 'BUS TERMINAL')

# when-grid categories: key -> (label, offence codes or None = all)
CATS = {
    'all': ('All reported crime', None),
    'violent': ('Violent crime', {'101', '104', '105', '106'}),
    'property': ('Property crime', {'107', '109', '110'}),
    'k105': ('Robbery', {'105'}), 'k106': ('Felony assault', {'106'}), 'k107': ('Burglary', {'107'}),
    'k109': ('Grand larceny', {'109'}), 'k110': ('Car theft', {'110'}), 'pl': ('Petit larceny', {'341'}),
    'a3': ('Misdemeanor assault', {'344'}), 'har': ('Harassment', {'578'}), 'sex': ('Sex crimes incl. rape', {'104', '116', '233'}),
    'transit': ('Subway and bus crime', 'T'),
}
# station categories
VICTIM = {'101', '104', '105', '106', '107', '109', '110', '113', '116', '121', '233', '341', '344', '351', '578'}
SCATS = {'all': None, 'victim': VICTIM, 'enf': 'ENF', 'fare': {'343'}, 'violent': {'101', '104', '105', '106'}, 'k105': {'105'}, 'k106': {'106'}, 'k109': {'109'},
         'pl': {'341'}, 'a3': {'344'}, 'har': {'578'}, 'sex': {'104', '116', '233'}}


def soql(base, ds, **p):
    err = None
    for wait in (0, 10, 30, 90):
        time.sleep(wait)
        try:
            r = requests.get(base.format(ds), params=p, headers=HEAD if 'cityofnewyork' in base else {}, timeout=600)
            if r.status_code == 400:
                print(f'warn: {ds} rejected query: {r.text[:200]}', file=sys.stderr); return None
            r.raise_for_status()
            return r.json()
        except Exception as e:
            err = e
    print(f'warn: {ds} failed: {str(err)[:160]}', file=sys.stderr)
    return None


def pages(base, ds, **p):
    out, off = [], 0
    while True:
        rows = soql(base, ds, **dict(p, **{'$limit': 50000, '$offset': off}))
        if rows is None:
            return None
        out += rows
        if len(rows) < 50000:
            return out
        off += 50000


def ym_add(ym, k):
    y, m = int(ym[:4]), int(ym[5:]) + k
    while m > 12: y, m = y + 1, m - 12
    while m < 1: y, m = y - 1, m + 12
    return f'{y}-{m:02d}'


def table_for(ym, ytd_year):
    return YTD if int(ym[:4]) >= ytd_year else HIST


def hd_index(d, t):
    try:
        dt = datetime.date(int(d[:4]), int(d[5:7]), int(d[8:10]))
        return dt.weekday() * 24 + int(str(t)[:2])
    except Exception:
        return None


def dist_m(lon1, lat1, lon2, lat2):
    dx = (lon2 - lon1) * 111320 * math.cos(math.radians(lat1)); dy = (lat2 - lat1) * 110540
    return math.hypot(dx, dy)


class Stations:
    def __init__(self, cx):
        self.cx = cx; self.grid = {}
        for cid, c in cx.items():
            self.grid.setdefault((round(c['lat'] * 100), round(c['lon'] * 100)), []).append(cid)

    def nearest(self, lon, lat):
        best, bd = None, MATCH_M
        gy, gx = round(lat * 100), round(lon * 100)
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for cid in self.grid.get((gy + dy, gx + dx), ()):
                    c = self.cx[cid]; d = dist_m(lon, lat, c['lon'], c['lat'])
                    if d < bd:
                        best, bd = cid, d
        return best


def load_complexes():
    last = soql(NYS, 'ak4z-sape', **{'$select': 'max(month) as m'})
    if not last:
        return None, None
    lm = last[0]['m'][:7]
    rows = soql(NYS, 'ak4z-sape', **{'$select': 'station_complex_id, station_complex, borough, latitude, longitude',
                                     '$where': f"month = '{lm}-01T00:00:00'", '$limit': 2000})
    st = soql(NYS, '39hk-dx4f', **{'$select': 'complex_id, daytime_routes, line, gtfs_latitude, gtfs_longitude', '$limit': 2000})
    if not rows or st is None:
        return None, None
    cx = {}
    for r in rows:
        try:
            cx[str(r['station_complex_id'])] = {'name': r['station_complex'], 'boro': r.get('borough', ''),
                                                'lat': float(r['latitude']), 'lon': float(r['longitude']), 'routes': set()}
        except Exception:
            pass
    for r in st:
        c = cx.get(str(r.get('complex_id')))
        if c:
            c['routes'].update((r.get('daytime_routes') or '').split())
    return cx, lm


def ridership(ms):
    """{complex: riders} summed over the months in ms (list of YYYY-MM)."""
    rows = pages(NYS, 'ak4z-sape', **{'$select': 'station_complex_id as c, sum(ridership) as r',
                                      '$where': f"month >= '{ms[0]}-01T00:00:00' AND month <= '{ms[-1]}-01T00:00:00'",
                                      '$group': 'station_complex_id'})
    return {str(r['c']): float(r['r'] or 0) for r in rows or []}


def main():
    taggers()
    rng = soql(NYC, YTD, **{'$select': 'max(cmplnt_fr_dt) as b'})
    if not rng:
        print('complaint data unavailable; feeds kept', file=sys.stderr); return
    thr = rng[0]['b'][:10]; ytd_year = int(thr[:4])
    last = thr[:7]
    y, m = int(last[:4]), int(last[5:])
    if int(thr[8:10]) < 28:
        last = ym_add(last, -1)
    win = [ym_add(last, -k) for k in range(11, -1, -1)]
    old = None
    try:
        old = json.load(open(os.path.join(FEEDS, 'transit.json')))
    except Exception:
        pass
    if old and old.get('data_through') == thr and old.get('window') == [win[0], win[-1]] and '--force' not in sys.argv:
        print(f'crime timing + transit: complaint data unchanged (through {thr}); refreshing MTA series only')
        mta_series(old); write(os.path.join(FEEDS, 'transit.json'), old); return

    cx, rlm = load_complexes()
    stn = Stations(cx) if cx else None

    # ---- raw complaints for the 12-month window ----
    def pull(ym):
        return ym, pages(NYC, table_for(ym, ytd_year), **{
            '$select': 'cmplnt_fr_dt as d, cmplnt_fr_tm as t, ky_cd as k, prem_typ_desc as p, latitude, longitude',
            '$where': f"cmplnt_fr_dt >= '{ym}-01T00:00:00' AND cmplnt_fr_dt < '{ym_add(ym, 1)}-01T00:00:00'"})
    with ThreadPoolExecutor(3) as ex:
        got = dict(ex.map(pull, win))
    if any(v is None for v in got.values()):
        print('warn: complaint window incomplete; feeds kept', file=sys.stderr); return
    G = list(GEOS)
    hd = {c: {'city': [0] * 168, 'by': {g: {} for g in G}} for c in CATS}
    st_win = {}; n = unm = midnight = noon = 0; tagc = {}
    for ym in win:
        for r in got[ym]:
            k = str(r.get('k') or '').split('.')[0]; p = (r.get('p') or '').upper()
            i = hd_index(r.get('d') or '', r.get('t') or '')
            n += 1
            tr = 'T' if (p == SUBWAY or p in BUS) else None
            cats = [c for c, (_, codes) in CATS.items() if codes is None or (codes == 'T' and tr) or (codes != 'T' and k in codes)]
            ll = parse_lonlat(r)
            if ll is None:
                unm += 1
            if i is not None:
                tt = str(r.get('t') or '')
                midnight += tt.startswith('00:00'); noon += tt.startswith('12:00')
                tg = None
                if ll is not None:
                    tg = tagc.get(ll)
                    if tg is None:
                        tg = tagc[ll] = tag_point(*ll)
                for c in cats:
                    hd[c]['city'][i] += 1
                    if tg:
                        for g in G:
                            a = tg.get(g)
                            if a is not None:
                                v = hd[c]['by'][g].get(a)
                                if v is None:
                                    v = hd[c]['by'][g][a] = [0] * 168
                                v[i] += 1
            if p == SUBWAY and ll is not None and stn:
                cid = stn.nearest(*ll)
                if cid:
                    d = st_win.setdefault(cid, {})
                    for c, codes in SCATS.items():
                        if codes is None or (codes == 'ENF' and k not in VICTIM) or (codes != 'ENF' and k in codes):
                            d[c] = d.get(c, 0) + 1
    print(f'window {win[0]}..{win[-1]}: {n:,} complaints ({unm:,} without location); '
          f'{100*midnight/max(n,1):.1f}% logged at 00:00, {100*noon/max(n,1):.1f}% at 12:00', flush=True)
    for c in CATS:
        for g in G:
            write(os.path.join(FEEDS, f'crimehd__{g}__{c}.json'),
                  {'generated': TODAY.isoformat(), 'cat': c, 'label': CATS[c][0], 'geo': g, 'window': [win[0], win[-1]],
                   'data_through': thr, 'city': hd[c]['city'], 'byArea': hd[c]['by'][g],
                   'midnight_pct': round(100 * midnight / max(n, 1), 1), 'noon_pct': round(100 * noon / max(n, 1), 1)})
    print('wrote feeds/crimehd__<geo>__<cat>.json', flush=True)

    if not cx:
        print('warn: MTA station list unavailable; transit.json not rewritten', file=sys.stderr); return
    # ---- station history: subway complaints per complex per year ----
    years = list(range(STATION_FROM, ytd_year + 1)); st_year = {}; sub_tot = {}; sub_vic = {}; matched = {}
    for yr in years:
        tbl = YTD if yr >= ytd_year else HIST
        vcase = "case(ky_cd in(" + ','.join(f"'{k}'" for k in sorted(VICTIM)) + "),'v',true,'e')"
        rows = pages(NYC, tbl, **{'$select': f'latitude, longitude, {vcase} as v, count(1) as n',
                                  '$where': f"prem_typ_desc = '{SUBWAY}' AND cmplnt_fr_dt >= '{yr}-01-01T00:00:00' AND cmplnt_fr_dt < '{yr+1}-01-01T00:00:00'",
                                  '$group': 'latitude, longitude, v'})
        if rows is None:
            continue
        for r in rows:
            c = int(float(r.get('n') or 0)); sub_tot[yr] = sub_tot.get(yr, 0) + c
            if r.get('v') == 'v': sub_vic[yr] = sub_vic.get(yr, 0) + c
            ll = parse_lonlat(r); cid = stn.nearest(*ll) if ll else None
            if cid:
                d = st_year.setdefault(cid, {}).setdefault(str(yr), [0, 0])   # [crimes with a victim, enforcement]
                d[0 if r.get('v') == 'v' else 1] += c
                matched[yr] = matched.get(yr, 0) + c
    rid_win = ridership(win)
    rid_year = {}
    for yr in years:
        last_m = f'{yr}-12' if yr < ytd_year else last
        if f'{yr}-01' > rlm:
            continue
        rid_year[str(yr)] = ridership([f'{yr}-01', min(last_m, rlm)])
    stations = []
    for cid, c in cx.items():
        tg = tag_point(c['lon'], c['lat']) or {}
        stations.append({'id': cid, 'name': c['name'], 'boro': c['boro'], 'lat': round(c['lat'], 5), 'lon': round(c['lon'], 5),
                         'routes': sorted(c['routes'], key=lambda x: (not x.isdigit(), x)), 'areas': {g: tg.get(g) for g in G},
                         'win': st_win.get(cid, {}), 'riders': round(rid_win.get(cid, 0)),
                         'yr': st_year.get(cid, {}), 'ryr': {y: round(d.get(cid, 0)) for y, d in rid_year.items() if d.get(cid)}})
    out = {'generated': TODAY.isoformat(), 'data_through': thr, 'window': [win[0], win[-1]], 'ridership_through': rlm,
           'station_years': [str(y) for y in years], 'stations': stations,
           'subway_total_year': {str(k): v for k, v in sub_tot.items()},
           'subway_victim_year': {str(k): v for k, v in sub_vic.items()},
           'matched_pct_year': {str(k): round(100 * matched.get(k, 0) / v, 1) for k, v in sub_tot.items() if v},
           'match_radius_m': MATCH_M,
           'sources': {'complaints': 'NYPD Complaint Data (qgea-i56i + 5uac-w243), premises = TRANSIT - NYC SUBWAY',
                       'stations': 'MTA Subway Stations (39hk-dx4f)', 'ridership': 'MTA Subway Station Monthly Ridership (ak4z-sape)',
                       'felonies': 'MTA Major Felonies (yeek-jhmu)', 'workers': 'MTA Workplace Violence Penal Law Incidents (2xh4-m2qk)'}}
    mta_series(out)
    write(os.path.join(FEEDS, 'transit.json'), out)
    print(f"wrote feeds/transit.json: {len(stations)} complexes; matched {out['matched_pct_year']}", flush=True)


def mta_series(out):
    """MTA-published subway felony counts and rates, and transit-worker incidents (monthly)."""
    rows = pages(NYS, 'yeek-jhmu', **{'$select': 'month, felony_type, felony_count, crimes_per_million_riders',
                                      '$where': "agency = 'NYCT'", '$order': 'month'})
    if rows:
        fel = {}
        for r in rows:
            m = r['month'][:7]; t = r['felony_type']
            d = fel.setdefault(m, {})
            d[t] = [int(float(r.get('felony_count') or 0)), float(r.get('crimes_per_million_riders') or 0)]
        out['felonies'] = fel
    rows = pages(NYS, '2xh4-m2qk', **{'$select': 'month, agency, measure, total', '$order': 'month',
                                      '$where': "agency in ('NYCT Subway/SIR', 'NYCT Bus/MTA Bus')"})
    if rows:
        wk = {}
        for r in rows:
            m = r['month'][:7]; a = 'subway' if 'Subway' in r['agency'] else 'bus'
            d = wk.setdefault(m, {}).setdefault(a, {})
            d[r['measure']] = d.get(r['measure'], 0) + int(float(r.get('total') or 0))
        out['workers'] = wk


def write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(obj, f, separators=(',', ':'))
    os.replace(tmp, path)


if __name__ == '__main__':
    main()
