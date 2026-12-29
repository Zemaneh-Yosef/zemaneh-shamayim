"""Halachic towns (ibur ha'ir, Shulchan Aruch O.C. 398) for area=ibur, from a GeoJSON of outlines worked out elsewhere.

    python3 -m zemaneh_shamayim.areas.import_outlines towns.geojson /var/lib/zmanim-sky/halachic-towns.sqlite

A municipal border is a line on a map; the halachic town is every home joined to the next within 70 2/3 amot, so it can
take in several villages, or only part of one. Which view it was drawn by (398 has several) is in each feature's name
and source. soferbooks-zmanim's techum/tools/outline-geojson.mjs writes the file from building footprints; anything
else that draws towns can too: a FeatureCollection of Polygon / MultiPolygon features in lon/lat, each with "id" and
"name", and optionally "source" and "country". Standard library only. The file is written whole and swapped in, so the
server picks it up without a restart.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from . import areas


def to_area(feature: dict) -> dict:
    geometry, p = feature["geometry"], feature["properties"]
    if geometry["type"] not in ("Polygon", "MultiPolygon"):
        raise ValueError(f"{p.get('id')}: {geometry['type']} is not an outline")
    polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    points = [pt for polygon in polygons for ring in polygon for pt in ring]
    if not points or not all(-180 <= x <= 180 and -90 <= y <= 90 for x, y, *_ in points):
        raise ValueError(f"{p.get('id')}: an outline needs lon/lat points")
    lons, lats = [pt[0] for pt in points], [pt[1] for pt in points]
    bbox = [round(v, 6) for v in (min(lats), min(lons), max(lats), max(lons))]
    return {"id": str(p["id"]), "name": str(p["name"]), "kind": areas.HALACHIC_KIND, "level": areas.LEVEL_LOCALITY,
            "source": str(p.get("source", "")), "country": str(p.get("country", "")), "bbox": bbox,
            "radiusKm": round(areas.half_diagonal_km(bbox), 2),
            # a ring's repeated last point is left out, as build_areas.py stores them
            "polygons": [[[round(v, 6) for pt in (ring[:-1] if ring[0] == ring[-1] else ring) for v in pt[:2]]
                          for ring in polygon] for polygon in polygons]}


def import_outlines(source: Path, target: Path) -> int:
    features = json.loads(Path(source).read_text(encoding="utf-8"))["features"]
    towns = [to_area(f) for f in features]
    if len({t["id"] for t in towns}) != len(towns):
        raise ValueError("two outlines have the same id")
    tmp = Path(f"{target}.tmp")
    areas.write_areas(tmp, towns, {"from": Path(source).name})
    os.replace(tmp, target)
    return len(towns)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("geojson", type=Path)
    ap.add_argument("sqlite", type=Path)
    a = ap.parse_args()
    print(f"{import_outlines(a.geojson, a.sqlite)} halachic towns written to {a.sqlite}")
