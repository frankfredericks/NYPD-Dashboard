#!/usr/bin/env python3
"""Homicide feed for the Crime tab, from official NYPD data only.  NO NAMES.

Source: NYPD complaint microdata, murder & non-negligent manslaughter (ky_cd = 101):
  qgea-i56i (historic, complete years) + 5uac-w243 (current year; NYPD updates it quarterly).
Each record is one victim. The datasets carry no names; we additionally drop every person attribute
(victim/suspect age, race, sex) and keep only date, time, location and a short place context.
Cross-reference: a homicide is marked "shooting" when an NYPD shooting-incident record (5ucz-vwe8)
falls on the same or an adjacent day within 300 m.

Writes
  feeds/homicides.json            incident list (last LIST_YEARS complete years + year to date), newest first
  feeds/homicides__<geo>.json     yearly victim counts per area (2006 on), via geo.Aggregator
"""
import os, sys, json, math, time, datetime, requests
from geo import Aggregator, GEOS, parse_lonlat, tag_point, taggers

BASE = 'https://data.cityofnewyork.us/resource/{}.json'
TOKEN = os.environ.get('SOCRATA_APP_TOKEN'); HEAD = {'X-App-Token': TOKEN} if TOKEN else {}
HERE = os.path.dirname(os.path.abspath(__file__))
TODAY = datetime.date.today()
FIRST_YEAR = 2006
LIST_YEARS = 8    # incident list + map: this many full years before the latest year (adjustable range on the page)
MATCH_M = 300

# Fields requested. Deliberately excludes vic_* / susp_* and anything else describing a person.
FIELDS = ('cmplnt_num, cmplnt_fr_dt, cmplnt_fr_tm, rpt_dt, addr_pct_cd, boro_nm, loc_of_occur_desc, '
          'prem_typ_desc, juris_desc, parks_nm, station_name, hadevelopt, latitude, longitude')

LOC = {'INSIDE': 'Inside', 'OUTSIDE': 'Outside', 'FRONT OF': 'In front of', 'REAR OF': 'Behind', 'OPPOSITE OF': 'Across from'}
PREM = {  # NYPD premises codes -> plain English (unlisted codes are lower-cased as-is)
    'STREET': 'street', 'MULTI DWELL - APT BUILD': 'apartment building', 'MULTI DWELL - PUBLIC HOUS': 'public housing',
    'RESIDENCE-HOUSE': 'house', 'RESIDENCE - APT. HOUSE': 'apartment building', 'RESIDENCE - PUBLIC HOUSING': 'public housing',
    'RESIDENCE-PUBLIC HOUSING': 'public housing', 'TRANSIT - NYC SUBWAY': 'subway', 'PARK/PLAYGROUND': 'park or playground',
    'GROCERY/BODEGA': 'grocery or bodega', 'COMMERCIAL BUILDING': 'commercial building', 'HOSPITAL': 'hospital',
    'BAR/NIGHT CLUB': 'bar or nightclub', 'RESTAURANT/DINER': 'restaurant', 'FAST FOOD': 'fast-food restaurant',
    'PARKING LOT/GARAGE (PUBLIC)': 'public parking lot', 'PARKING LOT/GARAGE (PRIVATE)': 'private parking lot',
    'HIGHWAY/PARKWAY': 'highway', 'PUBLIC BUILDING': 'public building', 'HOMELESS SHELTER': 'shelter',
    'STORE UNCLASSIFIED': 'store', 'CHAIN STORE': 'chain store', 'DELI': 'deli', 'GAS STATION': 'gas station',
    'PVT HOUSE': 'private house', 'MULTI DWELL - PUBLIC HOUS': 'public housing building', 'COMMERCIAL BLDG': 'commercial building',
    'SOCIAL CLUB/POLICY LOCATI': 'social club', 'TELECOMM. STORE': 'phone store', 'DEPT STORE': 'department store',
    'SMALL MERCHANT': 'small store', 'BEAUTY/NAIL SALON': 'beauty or nail salon', 'HOTEL/MOTEL': 'hotel or motel',
    'DRY CLEANER/LAUNDRY': 'laundromat or dry cleaner', 'FACTORY/WAREHOUSE': 'factory or warehouse',
    'PHOTO/COPY STORE': 'photo or copy store', 'OTHER': '', '(null)': '',
}


def soql(ds, **p):
    for wait in (0, 10, 30, 90):
        time.sleep(wait)
        try:
            r = requests.get(BASE.format(ds), params=p, headers=HEAD, timeout=600); r.raise_for_status(); return r.json()
        except Exception as e:
            err = e
    print(f'warn: {ds} fetch failed after retries: {str(err)[:120]}', file=sys.stderr); return None


def soql_all(ds, **p):
    out, off = [], 0
    while True:
        r = soql(ds, **dict(p, **{'$limit': 50000, '$offset': off}))
        if r is None:
            return None
        out += r
        if len(r) < 50000:
            return out
        off += 50000


def clean(v):
    v = (v or '').strip()
    return '' if v.upper() in ('(NULL)', 'NULL', 'N/A', 'NA') else v


def title(s):
    return ' '.join(w.capitalize() if len(w) > 2 else w.lower() for w in s.lower().split())


def place(r):
    loc = LOC.get(clean(r.get('loc_of_occur_desc')).upper(), '')
    raw = clean(r.get('prem_typ_desc')).upper()
    prem = PREM.get(raw, raw.lower().replace('/', ' or '))
    detail = ''
    if clean(r.get('station_name')):
        detail = title(clean(r['station_name'])) + ' station'
    elif clean(r.get('parks_nm')):
        detail = title(clean(r['parks_nm']))
    elif clean(r.get('hadevelopt')):
        detail = title(clean(r['hadevelopt'])) + ' Houses'
    if not prem:
        s = {'Inside': 'Indoors', 'Outside': 'Outdoors'}.get(loc, loc) if loc else 'Location type not recorded'
    elif prem == 'street':
        s = 'On the street'
    elif prem == 'subway':
        s = 'In the subway'
    elif loc in ('', 'Outside'):
        s = prem[0].upper() + prem[1:] + (' (outside)' if loc else '')
    else:
        s = f'{loc} {"an" if prem[0] in "aeiou" else "a"} {prem}'
    return (s + (f' ({detail})' if detail else '')).strip()


def dist_m(a, b):
    dy = (a[0] - b[0]) * 111320
    dx = (a[1] - b[1]) * 111320 * math.cos(math.radians(a[0]))
    return math.hypot(dx, dy)


def main():
    taggers()
    rows = {}
    since = f'{FIRST_YEAR}-01-01T00:00:00'
    for ds in ('qgea-i56i', '5uac-w243'):
        r = soql_all(ds, **{'$select': FIELDS, '$where': f"ky_cd = 101 AND cmplnt_fr_dt >= '{since}'", '$order': 'cmplnt_num'})
        if r is None:
            print('homicides: fetch failed, existing feeds kept', file=sys.stderr); return
        for x in r:
            rows[x['cmplnt_num']] = x    # YTD wins over historic for the same complaint
        print(f'  {ds}: {len(r):,} records', flush=True)
    shots = soql_all('5ucz-vwe8', **{'$select': 'occur_date, latitude, longitude',
                                     '$where': f"occur_date >= '{since}'", '$order': 'occur_date'})
    sday = {}
    for s in shots or []:
        try:   # 5ucz-vwe8 has latitude/longitude swapped for some years (e.g. 2024): fix by sign
            a, b = float(s.get('latitude')), float(s.get('longitude'))
            if a < 0 < b:
                s['latitude'], s['longitude'] = b, a
        except (TypeError, ValueError):
            pass
        ll = parse_lonlat(s)
        if ll:
            sday.setdefault((s.get('occur_date') or '')[:10], []).append((ll[1], ll[0]))
    print(f'  shootings: {len(shots or []):,} records', flush=True)

    agg = Aggregator('homicides', ['victims', 'shooting'])
    last = max((x.get('cmplnt_fr_dt') or '')[:10] for x in rows.values())
    list_from = f'{int(last[:4]) - LIST_YEARS}-01-01'
    inc = []
    for x in rows.values():
        d = (x.get('cmplnt_fr_dt') or '')[:10]
        if not d:
            continue
        ll = parse_lonlat(x)
        shoot = 0
        if ll and shots is not None:
            dd = datetime.date.fromisoformat(d)
            for k in (-1, 0, 1):
                for p in sday.get((dd + datetime.timedelta(days=k)).isoformat(), ()):
                    if dist_m((ll[1], ll[0]), p) <= MATCH_M:
                        shoot = 1; break
                if shoot:
                    break
        tags = tag_point(*ll) if ll else None
        agg.add_tagged(tags, d[:4], {'victims': 1, 'shooting': shoot})
        if d >= list_from:
            inc.append({'d': d, 't': clean(x.get('cmplnt_fr_tm'))[:5],
                        'lat': round(ll[1], 5) if ll else None, 'lon': round(ll[0], 5) if ll else None,
                        'pct': clean(x.get('addr_pct_cd')), 'boro': title(clean(x.get('boro_nm'))),
                        'place': place(x), 'shooting': bool(shoot),
                        'juris': {'N.Y. TRANSIT POLICE': 'Transit', 'N.Y. HOUSING POLICE': 'Housing'}.get(clean(x.get('juris_desc')).upper(), ''),
                        'g': {k: v for k, v in (tags or {}).items() if v is not None}})
    inc.sort(key=lambda i: (i['d'], i['t']), reverse=True)
    meta = dict(generated=TODAY.isoformat(), data_through=last, updated='quarterly',
                source='NYPD Complaint Data (qgea-i56i historic, 5uac-w243 year-to-date), murder & non-negligent manslaughter; '
                       'shooting match: NYPD Shooting Incidents (5ucz-vwe8)',
                note='One record per victim, by date of occurrence. No names or personal attributes are stored.')
    agg.write(**meta)
    os.makedirs(os.path.join(HERE, 'feeds'), exist_ok=True)
    geos = list(GEOS)
    cols = ['d', 't', 'lat', 'lon', 'pct', 'boro', 'place', 'shooting', 'juris']
    rows_out = [[i[c] if c != 'shooting' else int(i[c]) for c in cols] + [[i['g'].get(g) for g in geos]] for i in inc]
    with open(os.path.join(HERE, 'feeds', 'homicides.json'), 'w') as f:
        json.dump(dict(meta, list_from=list_from, columns=cols + ['areas'], area_geos=geos, incidents=rows_out),
                  f, separators=(',', ':'))
    print(f'wrote feeds/homicides.json: {len(inc)} incidents since {list_from}; {sum(i["shooting"] for i in inc)} matched to a shooting')


if __name__ == '__main__':
    main()
