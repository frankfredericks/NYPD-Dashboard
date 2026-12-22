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
| `refresh_crashx.py` | NYPD collisions `h9gi-nx95`, 2016–present (month cache in `.cache/crashx.json`) | `feeds/crashx__<geo>.json` (last 12 months + month-of-year), `feeds/crashx__<geo>__<YYYY>.json` (one per year, for the adjustable period), `feeds/crash_points.json` (all fatal crashes since 2016, injury crashes last 30 days) | nightly |
| `refresh_sirta.py` | NYC DOT SIRTA `xeqp-qz8h` | `feeds/sirta__<geo>.json` | ▲ quarterly source |
| `refresh_homicides.py` | NYPD complaint data `qgea-i56i` + `5uac-w243` (ky_cd 101); shooting match `5ucz-vwe8` | `feeds/homicides.json`, `feeds/homicides__<geo>.json` | ▲ quarterly source |

Homicide feed rule: **no names, ages or other personal attributes** are requested or stored — date, time, location and place type only.
Maps use Leaflet (cdnjs) with OpenStreetMap's standard tiles (no API key; CARTO basemaps began requiring one in late 2026). Night mode inverts the tiles with a CSS filter. Areas and points still draw offline; the street basemap does not.

Crash types ("who crashed into whom") classify each crash by its first two vehicles, or vehicle + pedestrian, and count whether the officer recorded a contributing factor for each vehicle. That is not a legal finding of fault, and before ~2020 the second vehicle was rarely coded.

## Every dataset by any geography

`refresh_geox.py` tags shootings (`5ucz-vwe8`), arrests (`8h9b-rp9u` + `uip8-fykc`), 911 calls for service (`d6zx-ckhd` + `n2zq-pubd`, with the police-initiated split), 311 requests (`erm2-nwe9`) and moving-violation summonses (`bme5-7ty4` + `57p3-pdcj`) to every geography by each record's coordinates, and writes `feeds/<dataset>__<geo>.json` plus `feeds/c311types__<geo>.json` (top 311 types, last 12 months).
Months are cached in `.cache/geox.json`; `seed/geox_cache.json.gz` holds a committed snapshot so the first Actions run does not re-pull the 911 history (~2 h). The NYPD year-to-date tables update quarterly, so those cards carry a ▲ flag.

Still precinct-only: CompStat crime history and rankings, domestic violence, CCRB, 311 resolution time, 911 response times and call-type mix, crash contributing factors.

Shootings use `5ucz-vwe8` only (one row per incident, 2006–present). `833y-fsy8` is a victim-level copy of 2006–2024; summing both double-counted those years until Dec 2026.

## Crime by any geography, timing, hate crimes, subway & bus, Get Involved

| Script | Source | Output | Cadence |
|---|---|---|---|
| `refresh_geox.py` (`crime` spec) | NYPD Complaint Data `qgea-i56i` + `5uac-w243`, 2010–present (`CRIME_FIRST_YEAR`) | `feeds/crime__<geo>.json`: all crime, felony/misdemeanor/violation, each of the seven major felonies, petit larceny, misdemeanor assault, harassment, subway and bus crime (and the part with a victim) | quarterly source |
| `refresh_crimex.py` | same complaints (12-month window) + MTA on data.ny.gov: stations `39hk-dx4f`, monthly ridership `ak4z-sape`, Major Felonies `yeek-jhmu`, workplace violence `2xh4-m2qk` | `feeds/crimehd__<geo>__<cat>.json` (hour × weekday per crime type), `feeds/transit.json` (stations with lines, areas, entries, crimes; MTA felony rates; transit-worker incidents) | recomputed when NYPD data moves; MTA series every run |
| `refresh_civic.py` | NYPD Hate Crimes `bqiq-cu78`; Community Boards `ruf7-3wgc`; Council Members `uvw5-9znb` | `feeds/hate.json` (month, precinct, bias group/motive, law class — nothing finer exists), `feeds/involved.json` | every run |

- The Crime tab has sections: Overview (crime trend, rankings, timing grid), Violence (homicides, shootings, domestic violence), Hate crimes, Police activity (arrests, CCRB).
- Precinct view keeps CompStat (2000–present). Other geographies use complaint records placed by location; totals run within a few percent of CompStat.
- Still precinct-only because the source has no location: CompStat history/rankings, domestic violence, CCRB, hate crimes (citywide is shown instead).
- Subway station crime = complaints with premises "TRANSIT - NYC SUBWAY", assigned to the nearest station complex within 350 m (~97–99% matched). About 40% of 2025 subway complaints are fare evasion, so the default measure is crimes with a victim.
- Get Involved: address search uses NYC Planning GeoSearch (`geosearch.planninglabs.nyc`) from the browser — the one runtime call to a non-dashboard service. Areas are found by point-in-polygon on `boundaries/web/*.geojson`. State/federal officials are linked, not named (new terms begin January 2027).
