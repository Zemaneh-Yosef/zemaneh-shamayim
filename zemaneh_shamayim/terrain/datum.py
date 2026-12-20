#!/usr/bin/env python3
"""Every elevation source's heights converted to one vertical datum, EGM2008, before they are merged.

A source's "vertical_crs" (an EPSG code, or a list of them for a source spanning several, the first whose
geoid grid covers a place) says what its heights are measured from. The shift is built here in explicit
steps at each point:

    source height + geoid  ->  ellipsoidal height in the source's frame  ->  ITRF2014 (= WGS84)
                                                                         ->  minus the EGM2008 geoid

Why not Transformer.from_crs(<source compound CRS>, "EPSG:4326+3855"): PROJ takes NAD83 for WGS84 there
(their ellipsoidal heights differ by about 0.9 m in Colorado and 1.1 m in Quebec), and where a geoid grid's
declared area ends it answers with a "ballpark" shift of zero, even with only_best=True.

A grid that can't be read is an error, never a shift of zero. Grids are PROJ's: install them
(`pyproj sync --system-directory --file <grid>`) or set PROJ_NETWORK=ON.
"""
from __future__ import annotations

import math
import threading

import numpy as np

# vertical CRS -> the frame its geoid model is in, and its grids as (file, (west, south, east, north) covered)
NAD83_2011, NAD83_CSRS, ITRF = "EPSG:6319", "EPSG:8251", "EPSG:7912"
DATUMS = {
    3855: (None, []),                                                     # EGM2008: nothing to do
    5703: (NAD83_2011, [("us_noaa_g2018u0.tif", (-130.0, 24.0, -60.0, 58.0)),         # NAVD88: CONUS
                        ("us_noaa_g2012ba0.tif", (-188.0, 49.0, -126.0, 72.0))]),     # and Alaska
    6647: (NAD83_CSRS, [("ca_nrc_CGG2013n83.tif", (-170.0, 10.0, -10.0, 90.0))]),     # CGVD2013
    5720: (None, [("fr_ign_RAF20.tif", (-5.5, 42.0, 8.5, 51.5))]),                    # NGF-IGN69
    5721: (None, [("fr_ign_RAC23.tif", (8.4, 41.2, 9.75, 43.25))]),                   # NGF-IGN78 (Corsica)
    5773: (None, [("us_nga_egm96_15.tif", (-180.0, -90.0, 180.0, 90.0))]),            # EGM96
}
EGM2008_GRID = "us_nga_egm08_25.tif"
NODE_DEG = 0.0025            # the shift is computed this far apart and interpolated (within 1 cm, see the tests)


class DatumShiftError(RuntimeError):
    pass


def parse(vertical_crs) -> list[int]:
    """"EPSG:5703", 5703 or a list of them -> EPSG codes. Raises if missing or not one handled here."""
    if not vertical_crs:
        raise DatumShiftError('no "vertical_crs" (the EPSG code of the vertical datum its heights are in)')
    codes = []
    for v in vertical_crs if isinstance(vertical_crs, list) else [vertical_crs]:
        try:
            code = int(str(v).upper().removeprefix("EPSG:"))
        except ValueError:
            code = None
        if code not in DATUMS:
            raise DatumShiftError(f'vertical_crs {v!r} is not one of {", ".join(f"EPSG:{c}" for c in DATUMS)}')
        codes.append(code)
    return codes


_local = threading.local()       # pyproj transformers are used by the thread that made them


def _cached(key, make):
    cache = _local.__dict__.setdefault("cache", {})
    if key not in cache:
        cache[key] = make()
    return cache[key]


def _geoid(grid: str):
    """(lon, lat, h) -> (lon, lat, h + N) forward, h - N inverse, N from the grid."""
    from pyproj import Transformer
    deg, rad = "+step +proj=unitconvert +xy_in=deg +xy_out=rad", "+step +proj=unitconvert +xy_in=rad +xy_out=deg"

    def make():
        try:
            return Transformer.from_pipeline(f"+proj=pipeline {deg} +step +proj=vgridshift +grids={grid} "
                                             f"+multiplier=1 {rad}")
        except Exception as e:
            raise DatumShiftError(f"geoid grid {grid} is not available (install it with `pyproj sync`, or set "
                                  f"PROJ_NETWORK=ON): {e}") from e
    return _cached(grid, make)


def _frame(crs: str):
    """The source frame's (lon, lat, ellipsoidal height) -> ITRF2014 (the WGS84 of the tiles)."""
    from pyproj import Transformer
    return _cached(crs, lambda: Transformer.from_crs(crs, ITRF, always_xy=True, only_best=True,
                                                     allow_ballpark=False))


def shift_at(code: int, lon, lat) -> np.ndarray:
    """EGM2008 height minus source height at WGS84 points (arrays); NaN outside this datum's geoid grids."""
    lon, lat = np.asarray(lon, dtype=np.float64), np.asarray(lat, dtype=np.float64)
    frame, grids = DATUMS[code]
    out = np.full(lon.shape, np.nan)
    if code == 3855:
        out[...] = 0.0
        return out
    for grid, (west, south, east, north) in grids:
        x, y = lon, lat
        if frame:                                          # where the point is in the source's frame
            x, y, _ = _frame(frame).transform(lon, lat, np.zeros(lon.shape), direction="INVERSE")
            x, y = np.asarray(x), np.asarray(y)
        xw = (x - west) % 360 + west                       # Alaska's grid runs past 180 W
        m = np.isnan(out) & (xw >= west) & (xw <= east) & (y >= south) & (y <= north)
        if not m.any():
            continue
        h = np.asarray(_geoid(grid).transform(x[m], y[m], np.zeros(int(m.sum())))[2])   # of source height 0
        if frame:
            h = np.asarray(_frame(frame).transform(x[m], y[m], h)[2])
        h = np.asarray(_geoid(EGM2008_GRID).transform(lon[m], lat[m], h, direction="INVERSE")[2])
        if not np.isfinite(h).all():
            raise DatumShiftError(f"EPSG:{code}: no shift from {grid} / {EGM2008_GRID} inside their area "
                                  f"(a grid could not be read)")
        out[m] = h
    return out


def shift_grid(codes: list[int], transform, n: int) -> "np.ndarray | None":
    """The shift at the pixel centres of the n x n geographic grid (`transform`): float32, NaN where none of
    the datums' grids covers. None when the heights are EGM2008 already."""
    if codes == [3855]:
        return None
    cells = max(1, math.ceil((n - 1) * abs(transform.a) / NODE_DEG))
    at = np.linspace(0.0, n - 1, cells + 1)                # node positions, in pixels
    lon, lat = np.meshgrid(transform.c + (at + 0.5) * transform.a, transform.f + (at + 0.5) * transform.e)
    node = np.full(lon.shape, np.nan)
    for code in codes:
        m = np.isnan(node)
        if m.any():
            node[m] = shift_at(code, lon[m], lat[m])
    px = np.arange(n) * cells / (n - 1)
    i = np.minimum(px.astype(int), cells - 1)
    f = px - i
    rows = node[i] * (1 - f)[:, None] + node[i + 1] * f[:, None]
    return (rows[:, i] * (1 - f) + rows[:, i + 1] * f).astype(np.float32)


def source_frame(crs) -> "tuple[str, str] | None":
    """For a dataset whose horizontal CRS is on NAD83 (1-1.5 m from WGS84): (that frame, its geographic
    CRS as WKT). None for any other: GDAL's reprojection to WGS84 is used as it is."""
    def make():
        from pyproj import CRS
        geo = CRS.from_wkt(wkt).geodetic_crs
        name = geo.datum.name.upper() if geo is not None else ""
        if "NAD83" not in name and "NORTH AMERICAN DATUM 1983" not in name:
            return None
        return (NAD83_CSRS if "CSRS" in name or "CANAD" in name else NAD83_2011), geo.to_2d().to_wkt()

    wkt = crs.to_wkt()
    return _cached(("src", wkt), make)


def frame_offset(frame: str, lon: float, lat: float) -> tuple[float, float]:
    """(dlon, dlat) to add to a WGS84 position to get the same ground point's coordinates in `frame`."""
    x, y, _ = _frame(frame).transform(lon, lat, 0.0, direction="INVERSE")
    return x - lon, y - lat
