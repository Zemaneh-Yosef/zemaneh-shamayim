"""Scanline equivalent of areas.area_contains for regular terrain samples."""
import numpy as np


def _edges(rings):
    edges = []
    for ring in rings:
        xy = np.asarray(ring, dtype=float).reshape(-1, 2)
        edges.append(np.column_stack((xy, np.roll(xy, 1, axis=0))))
    return np.concatenate(edges).T


class ObserverMask:
    """Pair each vertex with its predecessor once. Each polygon has its own parity."""

    def __init__(self, polygons):
        self.polygons = [_edges(rings) for rings in polygons if rings]

    def row(self, lat, lons):
        """Count crossings to the right, sharing the work across a latitude."""
        inside = np.zeros(len(lons), dtype=bool)
        for x, y, prev_x, prev_y in self.polygons:
            crosses = (y > lat) != (prev_y > lat)
            if not crosses.any():
                continue
            a, b = x[crosses], y[crosses]
            cuts = (prev_x[crosses] - a) * (lat - b) / (prev_y[crosses] - b) + a
            right = len(cuts) - np.searchsorted(np.sort(cuts), lons, side="right")
            inside |= right % 2 == 1
        return inside

    def points(self, lats, lons):
        """Evaluate an irregular grid or a peak cross in the original order."""
        order = np.argsort(lats)
        starts = np.flatnonzero(np.diff(lats[order])) + 1
        inside = np.zeros(len(lats), dtype=bool)
        for indices in np.split(order, starts):
            if len(indices):
                inside[indices] = self.row(lats[indices[0]], lons[indices])
        return inside
