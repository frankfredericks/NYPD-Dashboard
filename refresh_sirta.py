#!/usr/bin/env python3
"""Serious traffic injuries for the Traffic tab: NYC DOT SIRTA (xeqp-qz8h). ▲ Quarterly, NOT nightly.

SIRTA covers crashes DOT reviewed because someone was severely injured or killed (2022 on).
Kept separate from the nightly NYPD collisions series by design; never merged into it.
Points are tagged by coordinates; rows DOT published without coordinates fall back to the
precinct / community board / council / NTA / ZIP fields DOT supplies (no fallback for
assembly, senate or congressional districts, so those count the row as unmapped).

Writes feeds/sirta__<geo>.json  (periods: "YYYY" and "YYYY-Qn"; metrics: crashes, severe, fatal)
"""
import os, sys, time, datetime, requests
from geo import Aggregator, GEOS, parse_lonlat, tag_point, taggers
import json

BASE = 'https://data.cityofnewyork.us/resource/{}.json'
TOKEN = os.environ.get('SOCRATA_APP_TOKEN'); HEAD = {'X-App-Token': TOKEN} if TOKEN else {}
HERE = os.path.dirname(os.path.abspath(__file__))
TODAY = datetime.date.today()


def soql(ds, **p):
    for wait in (0, 10, 30, 90):
        time.sleep(wait)
        try:
            r = requests.get(BASE.format(ds), params=p, headers=HEAD, timeout=600); r.raise_for_status(); return r.json()
        except Exception as e:
            err = e
    print(f'warn: {ds} fetch failed after retries: {str(err)[:120]}', file=sys.stderr); return None


def main():
    taggers()
    with open(os.path.join(HERE, 'boundaries', 'index.json')) as f:
        ix = json.load(f)
    valid = {g: {a['id'] for a in ix[g]['areas']} for g in GEOS if g in ix}
    rows, off = [], 0
    while True:
        r = soql('xeqp-qz8h', **{'$select': 'crash_date, total_severe_injuries, total_fatalities, latitude, longitude, '
                                            'crash_police_precinct, community_board, council_district, zipcode, '
                                            'neighborhood_tabulation_area_nta_2020_',
                                 '$where': 'crash_date IS NOT NULL', '$order': 'open_data_crash_id',
                                 '$limit': 50000, '$offset': off})
        if r is None:
            print('sirta: fetch failed, existing feeds kept', file=sys.stderr); return
        rows += r
        if len(r) < 50000:
            break
        off += 50000
    agg = Aggregator('sirta', ['crashes', 'severe', 'fatal'])
    fb = 0
    last = ''
    for x in rows:
        d = (x.get('crash_date') or '')[:10]
        if not d:
            continue
        last = max(last, d)
        m = {'crashes': 1, 'severe': int(float(x.get('total_severe_injuries') or 0)),
             'fatal': int(float(x.get('total_fatalities') or 0))}
        ll = parse_lonlat(x)
        if ll:
            tags = tag_point(*ll)
        else:
            def ok(g, v):
                v = str(v or '').strip().split('.')[0]
                return v if v in valid.get(g, ()) else None
            tags = {'precinct': ok('precinct', x.get('crash_police_precinct')), 'cb': ok('cb', x.get('community_board')),
                    'council': ok('council', x.get('council_district')), 'zcta': ok('zcta', x.get('zipcode')),
                    'nta': ok('nta', x.get('neighborhood_tabulation_area_nta_2020_'))}
            if not any(tags.values()):
                tags = None
            else:
                fb += 1
        q = (int(d[5:7]) - 1) // 3 + 1
        agg.add_tagged(tags, d[:4], m)
        agg.add_tagged(tags, f'{d[:4]}-Q{q}', m, count=False)
    agg.write(generated=TODAY.isoformat(), data_through=last, updated='quarterly',
              source='NYC DOT Serious Injury Response, Tracking & Analysis Program — SIRTA (xeqp-qz8h)',
              note=f'{fb} crashes published without coordinates were placed using the district fields DOT supplies.')
    print(f'sirta: {len(rows):,} crashes through {last}; {fb} placed by district fields')


if __name__ == '__main__':
    main()
