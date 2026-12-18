#!/usr/bin/env python3
"""Point-level datasets -> any-geography feeds (feeds/<dataset>__<geo>.json). Runs in the scheduled Action.

Currently: collisions (h9gi-nx95). Socrata pre-aggregates by (month, lat, lon) so we pull ~70k groups/yr
instead of ~100k rows, and each distinct coordinate is tagged once.

Periods in byArea/city:  "YYYY" for every year since 2013;  "YYYY-MM" for the last 25 months.
Optional env SOCRATA_APP_TOKEN raises rate limits.
"""
import os, sys, datetime, requests
from geo import Aggregator, parse_lonlat, tag_point, taggers

BASE = 'https://data.cityofnewyork.us/resource/{}.json'
TOKEN = os.environ.get('SOCRATA_APP_TOKEN'); HEAD = {'X-App-Token': TOKEN} if TOKEN else {}
TODAY = datetime.date.today()
PAGE = 200000


def soql_all(ds, **p):
    """Paged SoQL fetch. Returns list, or None if any page fails (caller keeps the old feed)."""
    out, off = [], 0
    while True:
        q = dict(p, **{'$limit': PAGE, '$offset': off})
        try:
            r = requests.get(BASE.format(ds), params=q, headers=HEAD, timeout=600); r.raise_for_status()
            rows = r.json()
        except Exception as e:
            print(f'warn: {ds} fetch failed at offset {off}: {e}', file=sys.stderr); return None
        out += rows
        if len(rows) < PAGE:
            return out
        off += PAGE


def month_floor(n):
    """First day of the month n months before the current month."""
    y, m = TODAY.year, TODAY.month - n
    while m <= 0:
        m += 12; y -= 1
    return datetime.date(y, m, 1)


# ---------- collisions ----------
CRASH_FIELDS = {  # output metric -> SoQL aggregate
    'crashes': 'count(1)',
    'inj': 'sum(number_of_persons_injured)',        'kill': 'sum(number_of_persons_killed)',
    'ped_inj': 'sum(number_of_pedestrians_injured)', 'ped_kill': 'sum(number_of_pedestrians_killed)',
    'cyc_inj': 'sum(number_of_cyclist_injured)',     'cyc_kill': 'sum(number_of_cyclist_killed)',
    'mot_inj': 'sum(number_of_motorist_injured)',    'mot_kill': 'sum(number_of_motorist_killed)',
}


def collisions(first_year=2013):
    sel = ', '.join(f'{v} as {k}' for k, v in CRASH_FIELDS.items())
    agg = Aggregator('collisions', list(CRASH_FIELDS))
    mo_since = month_floor(24).isoformat()[:7]
    cache = {}
    for yr in range(first_year, TODAY.year + 1):
        rows = soql_all('h9gi-nx95', **{
            '$select': f'date_trunc_ym(crash_date) as ym, latitude, longitude, {sel}',
            '$where': f"crash_date >= '{yr}-01-01T00:00:00' AND crash_date < '{yr + 1}-01-01T00:00:00'",
            '$group': 'ym, latitude, longitude', '$order': 'ym, latitude, longitude'})
        if rows is None:
            print('collisions: aborting, existing feeds kept', file=sys.stderr); return
        n = 0
        for r in rows:
            ym = (r.get('ym') or '')[:7]
            if not ym:
                continue
            m = {k: int(float(r.get(k) or 0)) for k in CRASH_FIELDS}
            n += m['crashes']
            ll = parse_lonlat(r)
            if ll is None:
                tags = None
            else:
                tags = cache.get(ll)
                if tags is None:
                    tags = cache[ll] = tag_point(*ll)
            agg.add_tagged(tags, ym[:4], m, weight=m['crashes'])           # coverage counted once, per crash
            if ym >= mo_since:
                agg.add_tagged(tags, ym, m, count=False)
        print(f'  collisions {yr}: {len(rows):,} groups, {n:,} crashes, {len(cache):,} coords tagged', flush=True)
    agg.write(generated=TODAY.isoformat(), dataset='collisions', source='NYPD Motor Vehicle Collisions (h9gi-nx95)',
              periods_note='YYYY = calendar year (current year is year-to-date); YYYY-MM = last 25 months')


if __name__ == '__main__':
    taggers()
    collisions()
