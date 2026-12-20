"""The terrain a horizon is computed from, built from the server config: one place for serve.py (Horizons) and
make_horizon.py, so a horizon built on the command line is made from exactly the terrain the live server uses.

ServerTerrain(cfg) holds
  - tiles: terrain.Tiles over terrain.tiles_dir (plain 1" SRTM, "skadi"), the merged bare-earth layers
    (terrain.layers, dem_layers.py) wherever they are built, and the fine near-range terrain (terrain.fine);
  - the base level's settings (terrain.base, terrain_base.py) with the helpers it needs.

builds=False reads only what is already on disk: no layer tiles or fine chunks are built (a missing merged
tile then falls back to the plain tile), so a command-line run never writes to the server's data folders.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from zemaneh_shamayim.terrain import dem_layers
from zemaneh_shamayim.terrain import kernel
from zemaneh_shamayim.terrain import sea
from zemaneh_shamayim.terrain import terrain
from zemaneh_shamayim.terrain import terrain_base

log = logging.getLogger("zmanim.server_terrain")


class ServerTerrain:
    def __init__(self, cfg: dict, builds: bool = True, tiles_dir: Path | None = None, download: bool = True,
                 layers_dir: Path | None = None, fine_dir: Path | None = None):
        """layers_dir / fine_dir: read the merged tiles / fine chunks in these folders (a
        <terrain.layers.dir>/<signature> and a <terrain.fine.dir>/<signature> folder) instead of those the config
        names; nothing is built from them (make_horizon.py --layers / --fine, for a host where the config is not
        readable)."""
        t = cfg["terrain"]
        data = Path(cfg["data_dir"])
        self.folder = Path(tiles_dir or t["tiles_dir"] or data / "tiles")
        self.url = (t["tiles_url"] or None) if download else None
        self.user_agent = f"zmanim-sky-server/0.1 ({cfg.get('contact') or 'no contact'})"
        # Merged bare-earth tiles (dem_layers.py), when terrain.layers lists sources
        if layers_dir and not Path(layers_dir).is_dir():
            raise FileNotFoundError(f"no merged-tiles folder {layers_dir}")
        self.dem = Path(layers_dir).name if layers_dir else dem_layers.signature(t.get("layers"))
        self.dem_sources = [s["name"] for s in dem_layers.enabled_sources(t.get("layers"))]
        # the base level (terrain_base.py): its settings, and the layer sources that aren't bare earth
        self.base = terrain_base.settings(t.get("base"))
        # the measured sea level heights are counted from (sea.py); a configured file that can't be read is an error
        self.sea = None
        if t.get("sea_level"):
            self.sea = sea.SeaLevel(Path(cfg["data_dir"]) / t["sea_level"])
            self.base["sea"] = self.sea.signature
        self.surface_sources = {s["name"] for s in dem_layers.enabled_sources(t.get("layers")) if s.get("bare_earth") is False}
        self.layers_out = Path(layers_dir) if layers_dir else dem_layers.layers_dir(cfg)
        builder = None
        if builds and self.dem and t["layers"].get("auto_build"):
            try:
                builder = dem_layers.make_builder(cfg, terrain.Tiles(self.folder, self.url, user_agent=self.user_agent))
            except ImportError:
                log.warning("terrain.layers.auto_build is on but rasterio is not installed: "
                            "only prebuilt merged tiles will be used")
        if self.dem:
            log.info("bare-earth layers %s (%s): %s", self.dem, self.layers_out, ", ".join(self.dem_sources))
        self.tiles = terrain.Tiles(self.folder, self.url, user_agent=self.user_agent,
                                   layered_dir=self.layers_out, builder=builder)
        self.tiles.sea = self.sea
        self.base_store = data / "base-surfaces"       # the base level's built surfaces (terrain_base.py)
        # finer terrain for the near range (terrain.fine), e.g. USGS 3DEP 1/3"
        fine_cfg = cfg if builds else {**cfg, "terrain": {**t, "fine": {**(t.get("fine") or {}), "auto_build": False}}}
        if fine_dir:
            km = (t.get("fine") or {}).get("max_km", 10.0)
            self.tiles.fine = dem_layers.FineTiles.from_dir(Path(fine_dir), km, (t.get("fine") or {}).get("step_arcsec", 1 / 3))
        else:
            self.tiles.fine = dem_layers.make_fine(fine_cfg)
        self.fine = self.tiles.fine and {"sig": self.tiles.fine.sig, "km": self.tiles.fine.max_km}
        if self.fine:
            log.info("fine near-range terrain %s within %g km: %s", self.fine["sig"], self.fine["km"],
                     ", ".join(self.tiles.fine.names))

    def describe(self) -> str:
        return (f"terrain: bare-earth layers {self.dem or 'none (plain SRTM)'} ({', '.join(self.dem_sources) or self.layers_out}); "
                f"fine {self.fine['sig'] + ' within %g km' % self.fine['km'] if self.fine else 'none'}; "
                f"angles {'compiled (kernel.py)' if kernel.available() else 'numpy (kernel.py: not built)'}")

    def base_revs(self, tiles) -> str:
        """Which merged tiles a base surface was built from, and their revisions (dem_layers.py build --force): a
        stored surface is rebuilt when a tile under it was merged or rebuilt since."""
        if not self.dem or self.layers_out is None:
            return ""
        d = self.layers_out
        return json.dumps({f"{i},{j}": dem_layers.tile_rev(d, i, j) for i, j in tiles
                           if (d / f"{terrain.tile_name(i, j)}.json").exists()}, sort_keys=True)

    def non_bare(self, lat_i: int, lon_i: int) -> float | None:
        """The fraction of a 1x1 degree tile's land that isn't bare earth (the skadi fallback, or a layer source
        marked "bare_earth": false), for the base level (Decision 3); None for open sea."""
        name = terrain.tile_name(lat_i, lon_i)
        d = self.layers_out
        if d is not None:
            if (d / f"{name}.sea").exists():
                return None
            info = d / f"{name}.json"
            if info.exists():
                frac = json.loads(info.read_text()).get("fraction_by_source", {})
                land = 1.0 - frac.get("sea (no data)", 0.0)
                bad = sum(v for k, v in frac.items() if k == "skadi (fallback)" or k in self.surface_sources)
                return bad / land if land > 0 else None
        a = self.tiles.tile(lat_i, lon_i)               # the plain (skadi) tile: a surface model where it's land
        if a is None:
            return None
        land = float((a > 0).mean())
        return 1.0 if land > 0 else None

    def base_arg(self) -> dict:
        """terrain.horizon_set's `base`: the base level's candidates on every point."""
        return {"settings": self.base, "non_bare": self.non_bare, "key": self.dem or "",
                "store": self.base_store, "revs": self.base_revs}
