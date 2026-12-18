#!/usr/bin/env python3
"""One-time: 2020 Census population for every area in every GEOS geography -> boundaries/population.json.

Source: Census TIGER/Line 2020 tabblock20 for NY (POP20 + interior point per block). Only the .dbf is read,
via HTTP range requests (~40 MB of a 326 MB zip). Each NYC block's interior point is tagged with geo.py and
its population summed. Rerun after redistricting / boundary changes (after build_boundaries.py).
Needs: pip install pyshp shapely requests
"""
import io, json, os, zipfile, datetime, collections, requests, shapefile
from geo import GEOS, HERE, tag_point

URL = 'https://www2.census.gov/geo/tiger/TIGER2020/TABBLOCK20/tl_2020_36_tabblock20.zip'
NYC_COUNTIES = {'005', '047', '061', '081', '085'}  # Bronx, Brooklyn, Manhattan, Queens, Staten Island


class HTTPFile(io.RawIOBase):
    """Seekable read-only file over HTTP range requests, so zipfile can pull one member."""
    def __init__(self, url):
        self.url, self.pos = url, 0
        self.size = int(requests.head(url, timeout=60).headers['content-length'])
    def readable(self): return True
    def seekable(self): return True
    def tell(self): return self.pos
    def seek(self, off, whence=0):
        self.pos = {0: off, 1: self.pos + off, 2: self.size + off}[whence]; return self.pos
    def readinto(self, b):
        n = min(len(b), self.size - self.pos)
        if n <= 0:
            return 0
        r = requests.get(self.url, headers={'Range': f'bytes={self.pos}-{self.pos + n - 1}'}, timeout=600)
        r.raise_for_status(); d = r.content
        b[:len(d)] = d; self.pos += len(d); return len(d)


def main():
    z = zipfile.ZipFile(io.BufferedReader(HTTPFile(URL), buffer_size=8 << 20))
    dbf = z.read(next(n for n in z.namelist() if n.endswith('.dbf')))
    rdr = shapefile.Reader(dbf=io.BytesIO(dbf))
    f = [x[0] for x in rdr.fields[1:]]
    ci, lat, lon, pop = f.index('COUNTYFP20'), f.index('INTPTLAT20'), f.index('INTPTLON20'), f.index('POP20')
    out = {g: collections.Counter() for g in GEOS}
    total = untagged = 0
    unt = collections.Counter()
    for rec in rdr.iterRecords():
        if rec[ci] not in NYC_COUNTIES or not rec[pop]:
            continue
        p = int(rec[pop]); total += p
        tags = tag_point(float(rec[lon]), float(rec[lat]))
        for g, a in tags.items():
            if a is None:
                unt[g] += p
            else:
                out[g][a] += p
    res = {g: dict(sorted(c.items())) for g, c in out.items()}
    res['_meta'] = {'source': 'US Census 2020 P.L. 94-171 via TIGER/Line tabblock20 (POP20)', 'nyc_total': total,
                    'unassigned_by_geo': dict(unt), 'built': datetime.date.today().isoformat()}
    with open(os.path.join(HERE, 'boundaries/population.json'), 'w') as fh:
        json.dump(res, fh, separators=(',', ':'))
    print(f'NYC 2020 population {total:,}; unassigned by geo:', dict(unt))
    for g in GEOS:
        v = sorted(res[g].values())
        print(f'  {g:9s} {len(v):4d} areas  min {v[0]:>9,}  median {v[len(v)//2]:>9,}  max {v[-1]:>9,}')


if __name__ == '__main__':
    main()
