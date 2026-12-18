#!/usr/bin/env python3
"""One-time (re)build of boundaries/. NOT run nightly — boundaries are static; rerun after redistricting.

Downloads each GEOS source from NYC Open Data, normalizes properties to {id, label}, and writes:
  boundaries/<name>.geojson      pipeline resolution (~1 m simplification) for point tagging
  boundaries/web/<name>.geojson  browser resolution (~20 m simplification, 5-dp coords) for Leaflet
  boundaries/index.json          {geo: {label, areas:[{id,label}], src, built}} for the UI picker

Usage: python build_boundaries.py [--raw DIR]   (DIR: reuse already-downloaded raw GeoJSON)
"""
import json, os, sys, datetime, requests
from shapely.geometry import shape, mapping
from geo import GEOS, HERE

BORO = {"1": "Manhattan", "2": "Bronx", "3": "Brooklyn", "4": "Queens", "5": "Staten Island"}
CB_MAX = {"1": 12, "2": 12, "3": 18, "4": 14, "5": 3}  # higher codes = Joint Interest Areas (parks, airports)


def ordinal(n):
    n = int(n)
    suf = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


def norm(geo, p):
    """Raw DCP properties -> (id, label). Field names verified against Nov-2026 releases."""
    if geo == "precinct":
        i = str(int(float(p["precinct"]))); return i, f"{ordinal(i)} Precinct"
    if geo == "cb":
        i = str(int(float(p["boro_cd"]))); b, n = i[0], int(i[1:])
        if n > CB_MAX[b]:
            return i, f"{BORO[b]} — Joint Interest Area {i} (park/airport)"
        return i, f"{BORO[b]} CB {n}"
    if geo == "council":
        i = str(int(float(p["coundist"]))); return i, f"Council District {i}"
    if geo == "assembly":
        i = str(int(float(p["assembly_district"]))); return i, f"Assembly District {i}"
    if geo == "senate":
        i = str(int(float(p["st_sen_dist"]))); return i, f"Senate District {i}"
    if geo == "congress":
        i = str(int(float(p["cong_dist"]))); return i, f"NY-{i}"
    if geo == "zcta":
        i = str(p["modzcta"]); lab = p.get("label") or i
        return i, (i if lab == i else f"{i} ({lab})")
    if geo == "nta":
        i = p["nta2020"]; return i, f"{p['ntaname']} ({p['boroname']})"
    raise KeyError(geo)


def rounded(geom, dp):
    """Round coordinates to dp decimals (GeoJSON mapping)."""
    def r(c):
        if isinstance(c[0], (int, float)):
            return [round(c[0], dp), round(c[1], dp)]
        return [r(x) for x in c]
    m = mapping(geom)
    return {"type": m["type"], "coordinates": r(m["coordinates"])}


def main():
    raw = sys.argv[sys.argv.index("--raw") + 1] if "--raw" in sys.argv else None
    os.makedirs(os.path.join(HERE, "boundaries/web"), exist_ok=True)
    index = {}
    for geo, cfg in GEOS.items():
        name = os.path.basename(cfg["file"])
        if raw and os.path.exists(os.path.join(raw, name)):
            gj = json.load(open(os.path.join(raw, name)))
        else:
            url = f"https://data.cityofnewyork.us/resource/{cfg['src']}.geojson"
            r = requests.get(url, params={"$limit": 5000}, timeout=300); r.raise_for_status(); gj = r.json()
        merged = {}  # some sources split one district into several features; union them
        for f in gj["features"]:
            if not f.get("geometry"):
                continue
            i, lab = norm(geo, f["properties"])
            g = shape(f["geometry"]).buffer(0)
            merged[i] = (lab, merged[i][1].union(g) if i in merged else g)
        key = lambda i: (0, int(i), "") if i.isdigit() else (1, 0, i)
        ids = sorted(merged, key=key)
        for out, tol, dp in ((cfg["file"], 0.00001, 6), (f"boundaries/web/{name}", 0.0002, 5)):
            feats = [{"type": "Feature", "properties": {"id": i, "label": merged[i][0]},
                      "geometry": rounded(merged[i][1].simplify(tol, preserve_topology=True), dp)} for i in ids]
            with open(os.path.join(HERE, out), "w") as fh:
                json.dump({"type": "FeatureCollection", "features": feats}, fh, separators=(",", ":"))
            print(f"{geo:9s} {len(feats):4d} areas -> {out} ({os.path.getsize(os.path.join(HERE, out))//1024} KB)")
        index[geo] = {"label": cfg["label"], "src": cfg["src"],
                      "areas": [{"id": i, "label": merged[i][0]} for i in ids]}
    index["_built"] = datetime.date.today().isoformat()
    with open(os.path.join(HERE, "boundaries/index.json"), "w") as fh:
        json.dump(index, fh, separators=(",", ":"))
    print("wrote boundaries/index.json")


if __name__ == "__main__":
    main()
