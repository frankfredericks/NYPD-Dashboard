# NYC Precinct Public Safety Dashboard

index.html loads core_data.json (crime + DV, 2000-present) and the live feeds, all refreshed on a schedule; it falls back to the baked snapshot if a file is missing.

## Auto-refresh (GitHub Action, every 6h)
- refresh_core.py downloads NYPD CompStat "Historical Crime Data by Precinct" Excel + annual DV xlsx, re-parses, rebuilds core_data.json (validated; keeps the old file if a download/parse fails).
- refresh_live.py writes the shootings/arrests/traffic/311/911/citations feeds + 311 resolution time.
- CCRB + the population model carry forward from core_base.json.

## One-time setup
1. Replace the whole folder (easiest). 2. Commit. 3. Actions -> Run workflow. 4. Runs every 6h; hard-refresh the site.

## Crash detail, maps and homicide feed

| Script | Source | Output | Updates |
|---|---|---|---|
| `refresh_crashx.py` | NYPD collisions `h9gi-nx95` (month cache in `.cache/crashx.json`) | `feeds/crashx__<geo>.json` (vehicle types, hour × weekday, month of year), `feeds/crash_points.json` | nightly |
| `refresh_sirta.py` | NYC DOT SIRTA `xeqp-qz8h` | `feeds/sirta__<geo>.json` | ▲ quarterly source |
| `refresh_homicides.py` | NYPD complaint data `qgea-i56i` + `5uac-w243` (ky_cd 101); shooting match `5ucz-vwe8` | `feeds/homicides.json`, `feeds/homicides__<geo>.json` | ▲ quarterly source |

Homicide feed rule: **no names, ages or other personal attributes** are requested or stored — date, time, location and place type only.
Maps use Leaflet (cdnjs) with CARTO/OpenStreetMap basemap tiles; areas and points still draw offline, the street basemap does not.
