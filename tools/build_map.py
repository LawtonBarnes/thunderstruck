#!/usr/bin/env python3
"""Builds data/map.json -- THUNDERSTRUCK's "plastic overlay" linework --
from Natural Earth 10m GeoJSON (public domain). Run once on a PC, commit
the result; the Pi never downloads map data.

    python tools/build_map.py <dir with the Natural Earth .geojson files>

Keeps state lines and the Red River, clipped to BBOX, with points thinned
to roughly MIN_STEP_DEG apart -- the overlay is meant to look hand-traced,
not survey-grade.
"""
import json
import math
import sys
from pathlib import Path

BBOX = (-103.0, 29.0, -91.0, 36.6)  # lon0, lat0, lon1, lat1 -- a bit past the screen edges
MIN_STEP_DEG = 0.03
RIVERS = {"Red"}
# West of the Arkansas corner the Red River *is* the Texas/Oklahoma state
# line -- drawing both would double the stroke, so only its run on past
# Texarkana toward Shreveport is kept.
RIVER_MIN_LON = -94.0


def inside(pt):
    return BBOX[0] <= pt[0] <= BBOX[2] and BBOX[1] <= pt[1] <= BBOX[3]


def clip_and_thin(coords):
    """Splits a line into the runs that fall inside BBOX, thinning each."""
    runs, run, last = [], [], None

    def close():
        # Always end a run on its true last point, or the thinning leaves
        # gaps where one Natural Earth segment hands off to the next.
        if last is not None and run and run[-1] != last:
            run.append(last)
        if len(run) >= 2:
            runs.append(run)

    for pt in coords:
        if inside(pt):
            last = [round(pt[0], 4), round(pt[1], 4)]
            if not run or math.dist(run[-1], last) >= MIN_STEP_DEG:
                run.append(last)
        else:
            close()
            run, last = [], None
    close()
    return runs


def lines_of(geom):
    if geom["type"] == "LineString":
        return [geom["coordinates"]]
    if geom["type"] == "MultiLineString":
        return geom["coordinates"]
    return []


def main():
    src = Path(sys.argv[1])
    out = {"states": [], "rivers": []}
    states = json.loads((src / "ne_10m_admin_1_states_provinces_lines.geojson").read_text(encoding="utf-8"))
    for feat in states["features"]:
        p = feat["properties"]
        if p.get("ADM0_NAME") != "United States of America":
            continue
        for line in lines_of(feat["geometry"]):
            out["states"].extend(clip_and_thin(line))
    rivers = json.loads((src / "ne_10m_rivers_lake_centerlines.geojson").read_text(encoding="utf-8"))
    for feat in rivers["features"]:
        if feat["properties"].get("name") not in RIVERS:
            continue
        for line in lines_of(feat["geometry"]):
            east = [pt for pt in line if pt[0] >= RIVER_MIN_LON]
            out["rivers"].extend(clip_and_thin(east))
    dest = Path(__file__).resolve().parent.parent / "data" / "map.json"
    dest.parent.mkdir(exist_ok=True)
    dest.write_text(json.dumps(out, separators=(",", ":")))
    print(f"{dest}: {len(out['states'])} state runs, {len(out['rivers'])} river runs, "
          f"{dest.stat().st_size} bytes")


if __name__ == "__main__":
    main()
