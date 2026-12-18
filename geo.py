#!/usr/bin/env python3
"""Geography layer: tag point records against every boundary set, aggregate by any geography.

Single source of truth = GEOS. Adding a geography = add a GeoJSON to boundaries/ (normalized to
properties {id, label} by build_boundaries.py) + one line here. Every geocoded dataset then splits
by it automatically.

    from geo import GEOS, tag_point, Aggregator
    tag_point(-73.95, 40.72)  -> {"precinct":"94","cb":"301","council":"33",...}
"""
import json, os
from shapely.geometry import shape, Point
from shapely.strtree import STRtree
from shapely.prepared import prep

HERE = os.path.dirname(os.path.abspath(__file__))

# key -> boundary file (pipeline-resolution) + UI label. Web-resolution copies live in boundaries/web/.
GEOS = {
    "precinct": {"file": "boundaries/precincts.geojson",           "label": "Police Precinct",          "src": "y76i-bdw7"},
    "cb":       {"file": "boundaries/community_districts.geojson", "label": "Community Board",          "src": "5crt-au7u"},
    "council":  {"file": "boundaries/council.geojson",             "label": "City Council District",    "src": "872g-cjhh"},
    "assembly": {"file": "boundaries/assembly.geojson",            "label": "State Assembly District",  "src": "5yfv-9hkp"},
    "senate":   {"file": "boundaries/senate.geojson",              "label": "State Senate District",    "src": "afns-vxeu"},
    "congress": {"file": "boundaries/congress.geojson",            "label": "US Congressional District","src": "j3u5-usz2"},
    "zcta":     {"file": "boundaries/modzcta.geojson",             "label": "ZIP (MODZCTA)",            "src": "pri4-ifjk"},
    "nta":      {"file": "boundaries/nta.geojson",                 "label": "Neighborhood (NTA)",       "src": "9nt8-h7nd"},
}

# NYC bounding box; points outside are treated as bad geocodes (Socrata has 0,0 and 40.0,-74.0 junk).
NYC_BBOX = (-74.30, 40.47, -73.68, 40.93)


def _tagger(cfg):
    gj = json.load(open(os.path.join(HERE, cfg["file"])))
    polys, ids = [], []
    for f in gj["features"]:
        polys.append(shape(f["geometry"]))
        ids.append(str(f["properties"]["id"]))
    tree = STRtree(polys)
    prepared = [prep(p) for p in polys]

    def tag(lon, lat):
        p = Point(lon, lat)
        for idx in tree.query(p):  # bbox candidates (shapely 2 returns indices)
            if prepared[idx].contains(p):
                return ids[idx]
        return None
    return tag


_TAGGERS = None
def taggers():
    global _TAGGERS
    if _TAGGERS is None:
        _TAGGERS = {k: _tagger(cfg) for k, cfg in GEOS.items()}
    return _TAGGERS


def parse_lonlat(row, latf="latitude", lonf="longitude"):
    """Return (lon, lat) floats or None. Rejects nulls, zeros, and points outside NYC."""
    try:
        lat = float(row.get(latf)); lon = float(row.get(lonf))
    except (TypeError, ValueError):
        return None
    x0, y0, x1, y1 = NYC_BBOX
    if not (x0 <= lon <= x1 and y0 <= lat <= y1):
        return None
    return lon, lat


def tag_point(lon, lat, geos=None):
    """{geo_key: area_id or None} for every geography (or the subset `geos`)."""
    t = taggers()
    if lon is None or lat is None:
        return {k: None for k in (geos or GEOS)}
    return {k: t[k](lon, lat) for k in (geos or GEOS)}


class Aggregator:
    """Accumulate metric dicts per (geo, area, period) and emit feeds/<dataset>__<geo>.json.

        agg = Aggregator("collisions", ["crashes","inj","kill"])
        agg.add(lon, lat, "2026-11", {"crashes":1,"inj":2,"kill":0})
        agg.write(generated="2026-12-18", source="NYPD MV Collisions h9gi-nx95")
    Rows with no usable coordinates count toward city totals and `unmapped_pct`, never dropped.
    """
    def __init__(self, dataset, metric_fields, geos=None):
        self.dataset, self.fields = dataset, list(metric_fields)
        self.geos = list(geos or GEOS)
        self.by = {g: {} for g in self.geos}
        self.city = {}
        self.total = 0
        self.unmapped = 0
        self.outside = {g: 0 for g in self.geos}  # had coords but fell in no polygon (water, bridges)

    def _bump(self, d, period, metrics):
        cell = d.setdefault(period, {f: 0 for f in self.fields})
        for f in self.fields:
            cell[f] += metrics.get(f, 0) or 0

    def add_tagged(self, tags, period, metrics, weight=1, count=True):
        """Use when the caller already tagged the point (tags=None means no coords).
        weight = records this row represents (for pre-grouped rows); count=False skips the coverage
        tallies, for when one row is added to several periods (e.g. a year and a month)."""
        if count:
            self.total += weight
        self._bump(self.city, period, metrics)
        if tags is None:
            if count:
                self.unmapped += weight
            return
        for g in self.geos:
            a = tags.get(g)
            if a is None:
                if count:
                    self.outside[g] += weight
            else:
                self._bump(self.by[g].setdefault(a, {}), period, metrics)

    def add(self, lon, lat, period, metrics, weight=1, count=True):
        tags = tag_point(lon, lat, self.geos) if lon is not None else None
        self.add_tagged(tags, period, metrics, weight, count)

    def write(self, outdir="feeds", **meta):
        os.makedirs(os.path.join(HERE, outdir), exist_ok=True)
        pct = lambda n: round(100.0 * n / self.total, 1) if self.total else 0.0
        for g in self.geos:
            obj = dict(meta)
            obj.update({
                "geo": g, "metric_fields": self.fields,
                "byArea": self.by[g], "city": self.city,
                "total_records": self.total,
                "unmapped_pct": pct(self.unmapped),             # no/invalid coordinates
                "outside_pct": pct(self.outside[g]),            # coords, but outside every polygon
            })
            path = os.path.join(HERE, outdir, f"{self.dataset}__{g}.json")
            with open(path, "w") as f:
                json.dump(obj, f, separators=(",", ":"))
            print("wrote", os.path.relpath(path, HERE))
