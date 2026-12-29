//! terrain.py's `_angles` in Rust: the same samples, formulas and tie rules, one azimuth at a time, so the answers
//! are the same (tests/test_kernel.py) and the work runs without Python's lock (areas are traced on threads).
//! Change the two together, and raise VERSION here and in kernel.py when what this computes or takes changes.
//!
//! The terrain comes as the arrays Python already holds. When a sample needs one that isn't in the list, the
//! call stops and names it; Python loads (or builds) it and calls again from that azimuth.

use std::cell::Cell;
use std::sync::atomic::{AtomicU64, Ordering::Relaxed};
use std::sync::{Arc, Mutex, OnceLock};

const VERSION: u32 = 3;
const R_EARTH: f64 = 6371008.8;
const DEG: f64 = std::f64::consts::PI / 180.0;

const COARSE: i32 = 0; // a 1x1 degree tile, keyed by its south-west corner
const FINE: i32 = 1; // a fine chunk, keyed by its south-west corner in units of fine_deg
const INT16: i32 = 0;
const FLOAT32: i32 = 1;

/// One loaded array (n x n, north row first). data null: known to hold nothing (open sea, no fine data).
#[repr(C)]
pub struct Tile {
    kind: i32,
    k0: i32,
    k1: i32,
    n: i32,
    dtype: i32,
    data: *const u8,
}

#[repr(C)]
pub struct Params {
    lat: f64,
    lon: f64,
    h_obs: f64,
    floor: f64,
    sea_offset: f64, // heights count from this many metres above the data's zero; a height of 0 stays 0 (sea.py)
    reff: f64,
    fine_within_m: f64, // negative: no fine data
    fine_deg: f64,
    fine_step: f64,
    peaks: i32,
    samples: i32,
    reach: i32,
    refine: i32,
    fixed: *const f64, // optional [azimuth][distance] heights from the CUDA sampler
}

enum Data<'a> {
    None,
    Int16(&'a [i16]),
    Float32(&'a [f32]),
}

struct Entry<'a> {
    kind: i32,
    k0: i32,
    k1: i32,
    n: usize,
    data: Data<'a>,
    bounds: Option<&'a [AtomicU64]>, // see Entry::range
}

struct Missing {
    kind: i32,
    k0: i32,
    k1: i32,
}

struct Terrain<'a> {
    tiles: Vec<Entry<'a>>,
    last: [Cell<usize>; 2], // the last tile found of each kind: most samples are in the same one
}

impl<'a> Terrain<'a> {
    fn find(&self, kind: i32, k0: i32, k1: i32) -> Result<&Entry<'a>, Missing> {
        let hit = |e: &Entry| e.kind == kind && e.k0 == k0 && e.k1 == k1;
        let last = &self.last[kind as usize];
        if let Some(e) = self.tiles.get(last.get()) {
            if hit(e) {
                return Ok(e);
            }
        }
        match self.tiles.iter().position(hit) {
            Some(i) => {
                last.set(i);
                Ok(&self.tiles[i])
            }
            None => Err(Missing { kind, k0, k1 }),
        }
    }
}

// The lowest and highest height in squares of 8 x 8 cells, then of 32 x 32, each worked out when first asked for and
// kept beside the array by kernel.py. Two threads may work out the same square: they write the same value.
const SMALL: usize = 8;
const GROUP: usize = 4;
const UNKNOWN: u64 = u64::MAX;
type Range = (f32, f32); // (lowest, highest)
const HOLE: Range = (f32::INFINITY, f32::NEG_INFINITY); // no data at all
const MIXED: Range = (f32::NEG_INFINITY, f32::INFINITY); // some data and some holes: anything is possible

fn squares(n: usize) -> (usize, usize) {
    let small = (n - 1).div_ceil(SMALL);
    (small, small.div_ceil(GROUP))
}

fn join(a: Option<Range>, b: Range) -> Option<Range> {
    Some(match a {
        None => b,
        Some(a) if (a == HOLE) != (b == HOLE) => MIXED,
        Some(a) => (a.0.min(b.0), a.1.max(b.1)),
    })
}

fn kept(slot: &AtomicU64, make: impl FnOnce() -> Range) -> Range {
    let v = slot.load(Relaxed);
    if v != UNKNOWN {
        return (f32::from_bits((v >> 32) as u32), f32::from_bits(v as u32));
    }
    let (lo, hi) = make();
    slot.store((lo.to_bits() as u64) << 32 | hi.to_bits() as u64, Relaxed);
    (lo, hi)
}

impl Entry<'_> {
    /// The range of the values in rows i0..=i1, columns j0..=j1.
    fn scan(&self, (i0, i1): (usize, usize), (j0, j1): (usize, usize)) -> Range {
        let (mut lo, mut hi, mut bad) = (f32::INFINITY, f32::NEG_INFINITY, 0u32);
        for i in i0..=i1 {
            let (from, to) = (i * self.n + j0, i * self.n + j1 + 1);
            match self.data {
                Data::None => return HOLE,
                Data::Int16(a) => {
                    for &v in &a[from..to] {
                        let v = v as f32;
                        lo = if v < lo { v } else { lo };
                        hi = if v > hi { v } else { hi };
                    }
                }
                Data::Float32(a) => {
                    for &v in &a[from..to] {
                        bad += (v.abs() >= f32::INFINITY || v.is_nan()) as u32;
                        lo = if v < lo { v } else { lo };
                        hi = if v > hi { v } else { hi };
                    }
                }
            }
        }
        if bad == 0 {
            (lo, hi)
        } else if bad as usize == (i1 - i0 + 1) * (j1 - j0 + 1) {
            HOLE
        } else {
            MIXED
        }
    }

    fn small(&self, slots: &[AtomicU64], i: usize, j: usize) -> Range {
        // a cell reaches the next row and column of values, so neighbouring squares share an edge
        let reach = |k: usize| (k * SMALL, ((k + 1) * SMALL).min(self.n - 1));
        kept(&slots[i * squares(self.n).0 + j], || self.scan(reach(i), reach(j)))
    }

    fn large(&self, slots: &[AtomicU64], i: usize, j: usize) -> Range {
        let (small, large) = squares(self.n);
        kept(&slots[small * small + i * large + j], || {
            let mut all = None;
            for k in i * GROUP..((i + 1) * GROUP).min(small) {
                for l in j * GROUP..((j + 1) * GROUP).min(small) {
                    all = join(all, self.small(slots, k, l));
                }
            }
            all.unwrap_or(MIXED)
        })
    }

    /// The range of the interpolated surface itself over a few cells: in each its extremes are at the corners of the
    /// part inside the box.
    fn corners(&self, r: (f64, f64), c: (f64, f64), i: (usize, usize), j: (usize, usize)) -> Range {
        let (mut lo, mut hi, mut bad) = (f64::INFINITY, f64::NEG_INFINITY, 0);
        let mut value = |r: f64, c: f64| match bilinear(self, r, c) {
            Some(v) if v.is_finite() => {
                lo = if v < lo { v } else { lo };
                hi = if v > hi { v } else { hi };
            }
            _ => bad += 1,
        };
        let count = (i.1 - i.0 + 2) * (j.1 - j.0 + 2);
        for k in i.0..=i.1 + 1 {
            let y = if k == i.0 { r.0 } else if k == i.1 + 1 { r.1 } else { k as f64 };
            for l in j.0..=j.1 + 1 {
                value(y, if l == j.0 { c.0 } else if l == j.1 + 1 { c.1 } else { l as f64 });
            }
        }
        match bad {
            // rounded outwards by less than SLACK_M
            0 => (lo as f32, hi as f32),
            // a hole inside a cell can miss its corners
            _ => match self.scan((i.0, i.1 + 1), (j.0, j.1 + 1)) { HOLE if bad == count => HOLE, _ => MIXED },
        }
    }

    /// Between what bilinear() can give for rows r0..=r1, columns c0..=c1. None: not known.
    fn range(&self, r0: f64, r1: f64, c0: f64, c1: f64) -> Option<Range> {
        let slots = self.bounds?;
        let cell = |x: f64| (x as i64).clamp(0, self.n as i64 - 2) as usize;
        let (i0, i1, j0, j1) = (cell(r0), cell(r1), cell(c0), cell(c1));
        let wide = (i1 - i0).max(j1 - j0);
        if wide < 3 {
            return Some(self.corners((r0, r1), (c0, c1), (i0, i1), (j0, j1)));
        }
        let near = wide < 3 * SMALL;
        let size = if near { SMALL } else { SMALL * GROUP };
        let mut all = None;
        for i in i0 / size..=i1 / size {
            for j in j0 / size..=j1 / size {
                all = join(all, if near { self.small(slots, i, j) } else { self.large(slots, i, j) });
            }
        }
        all
    }
}

/// Bilinear value at row r, column c (fractional) of an n x n array; None where it holds nothing.
fn bilinear(e: &Entry, r: f64, c: f64) -> Option<f64> {
    if matches!(e.data, Data::None) {
        return None;
    }
    let n = e.n;
    let i = (r as i64).clamp(0, n as i64 - 2) as usize;
    let j = (c as i64).clamp(0, n as i64 - 2) as usize;
    let (fy, fx) = (r - i as f64, c - j as f64);
    let k = i * n + j;
    let mix = |a: f64, b: f64, c_: f64, d: f64| {
        a * (1.0 - fy) * (1.0 - fx) + b * (1.0 - fy) * fx + c_ * fy * (1.0 - fx) + d * fy * fx
    };
    match e.data {
        Data::None => unreachable!(),
        Data::Int16(a) => Some(mix(a[k] as f64, a[k + 1] as f64, a[k + n] as f64, a[k + n + 1] as f64)),
        Data::Float32(a) => Some(mix(a[k] as f64, a[k + 1] as f64, a[k + n] as f64, a[k + n + 1] as f64)),
    }
}

fn above_sea(h: f64, offset: f64) -> f64 {
    if h == 0.0 {
        0.0
    } else {
        h - offset
    }
}

/// terrain._heights_on for one point: the fine data within its reach, else the 1" tiles, no lower than the floor.
fn longitude(lon: f64) -> f64 {
    // Preserve the addition and subtraction (and their rounding) in the common case.
    let shifted = lon + 180.0;
    let wrapped = if (0.0..360.0).contains(&shifted) { shifted } else { shifted.rem_euclid(360.0) };
    wrapped - 180.0
}

fn height(t: &Terrain, p: &Params, lat: f64, lon: f64, d: f64) -> Result<f64, Missing> {
    let lon = longitude(lon);
    let (ti, tj) = (lat.floor(), lon.floor());
    let e = t.find(COARSE, ti as i32, tj as i32)?;
    // Keep tile discovery and missing-tile errors in their original order.
    // Defer the coarse interpolation until we know the fine sample has a hole.
    if d <= p.fine_within_m {
        let k0 = (lat / p.fine_deg + 1e-9).floor();
        let k1 = (lon / p.fine_deg + 1e-9).floor();
        let e = t.find(FINE, k0 as i32, k1 as i32)?;
        let r = (k0 * p.fine_deg + p.fine_deg - lat) / p.fine_step;
        let c = (lon - k1 * p.fine_deg) / p.fine_step;
        if let Some(v) = bilinear(e, r, c) {
            let v = above_sea(v, p.sea_offset);
            if v.is_finite() {
                return Ok(if v < p.floor { p.floor } else { v });
            }
        }
    }
    let side = e.n as f64 - 1.0;
    let h = match bilinear(e, (ti + 1.0 - lat) * side, (lon - tj) * side) {
        Some(v) => above_sea(v, p.sea_offset),
        None => 0.0,
    };
    Ok(if h < p.floor { p.floor } else { h })
}

/// A stretch of a ray: its lowest and highest latitude and longitude (degrees, not wrapped), all of it within the
/// fine data's reach or all of it beyond.
#[derive(Clone, Copy)]
struct Box4 {
    lat: (f64, f64),
    lon: (f64, f64),
    pad: f64, // how far past the samples it reaches, at most
    near: bool,
}

// More than interpolation, the cells' edges and rounding can add to a corner's height (m).
const SLACK_M: f64 = 0.01;

/// The squares (of `cell`: tiles or chunks) a box is in: one, or the two its ends are in. None: more, or an edge too
/// close to its ends to tell. Every square given has a sample of the stretch in it, so asking for its array loads
/// nothing that reading the samples wouldn't.
fn covers(b: &Box4, cell: impl Fn(f64) -> f64) -> Option<[(f64, f64); 2]> {
    let (south, north, west, east) = (cell(b.lat.0), cell(b.lat.1), cell(b.lon.0), cell(b.lon.1));
    let apart = |a: f64, z: f64, (lo, hi): (f64, f64)| {
        a + 1.0 == z && cell(lo + 2.0 * b.pad) == a && cell(hi - 2.0 * b.pad) == z
    };
    if (south == north && (west == east || apart(west, east, b.lon))) || (west == east && apart(south, north, b.lat)) {
        Some([(south, west), (north, east)])
    } else {
        None
    }
}

/// (lowest, highest) that height() can give in the box; None: not known, take the samples.
fn height_range(t: &Terrain, p: &Params, b: &Box4) -> Result<Option<(f64, f64)>, Missing> {
    let b = &Box4 { lat: b.lat, lon: (longitude(b.lon.0), longitude(b.lon.1)), ..*b };
    if b.lon.1 < b.lon.0 {
        return Ok(None);
    }
    let Some(tiles) = covers(b, f64::floor) else { return Ok(None) };
    let mut found = [None; 2];
    for (e, &(i, j)) in found.iter_mut().zip(&tiles) {
        *e = Some(t.find(COARSE, i as i32, j as i32)?);
    }
    let mut range: Option<Range> = None;
    let mut add = |(lo, hi): Range| {
        let (a, z) = range.unwrap_or(HOLE);
        range = Some((a.min(lo), z.max(hi)));
    };
    let mut holes = !b.near;
    if b.near {
        let Some(chunks) = covers(b, |x| (x / p.fine_deg + 1e-9).floor()) else { return Ok(None) };
        for (q, &(k0, k1)) in chunks.iter().enumerate() {
            if q == 1 && chunks[0] == chunks[1] {
                break;
            }
            let f = t.find(FINE, k0 as i32, k1 as i32)?;
            if matches!(f.data, Data::None) {
                holes = true;
                continue;
            }
            let row = |lat: f64| (k0 * p.fine_deg + p.fine_deg - lat) / p.fine_step;
            let col = |lon: f64| (lon - k1 * p.fine_deg) / p.fine_step;
            match f.range(row(b.lat.1), row(b.lat.0), col(b.lon.0), col(b.lon.1)) {
                None | Some(MIXED) => return Ok(None),
                Some(HOLE) => holes = true,
                Some(x) => add(x),
            }
        }
    }
    if holes {
        for (q, (e, &(i, j))) in found.iter().flatten().zip(&tiles).enumerate() {
            if q == 1 && tiles[0] == tiles[1] {
                break;
            }
            if matches!(e.data, Data::None) {
                add((0.0, 0.0)); // open sea: 0 without the offset, as below
                continue;
            }
            let side = e.n as f64 - 1.0;
            match e.range((i + 1.0 - b.lat.1) * side, (i + 1.0 - b.lat.0) * side,
                          (b.lon.0 - j) * side, (b.lon.1 - j) * side) {
                None | Some(MIXED) | Some(HOLE) => return Ok(None),
                Some(x) => add(x),
            }
        }
    }
    Ok(range.map(|(lo, hi)| {
        let (lo, hi) = (lo as f64 - SLACK_M, hi as f64 + SLACK_M);
        let (mut low, mut high) = (lo - p.sea_offset, hi - p.sea_offset);
        if lo <= 0.0 && hi >= 0.0 {
            // above_sea keeps 0
            (low, high) = (low.min(0.0), high.max(0.0));
        }
        (low.max(p.floor), high.max(p.floor))
    }))
}

// Keep libm operations on the same CPU for both paths. CUDA's asin and atan2 can
// differ in the last bit, enough to change a sample near a tile boundary.
#[inline]
fn destination(sp1: f64, cp1: f64, l1: f64, sa: f64, ca: f64, sd: f64, cd: f64) -> (f64, f64) {
    let (lat, delta) = displacement(sp1, cp1, sa, ca, sd, cd);
    (lat, (l1 + delta) / DEG)
}

#[inline]
fn displacement(sp1: f64, cp1: f64, sa: f64, ca: f64, sd: f64, cd: f64) -> (f64, f64) {
    let sp2 = sp1 * cd + cp1 * sd * ca;
    let lat = sp2.clamp(-1.0, 1.0).asin() / DEG;
    (lat, (sa * sd * cp1).atan2(cd - sp1 * sp2))
}

fn same_grid(a: &[f64], b: &[f64]) -> bool {
    a.len() == b.len() && a.iter().zip(b).all(|(x, y)| x.to_bits() == y.to_bits())
}

// Consecutive steps looked at together: at most this many, over at most this distance.
const RUN: usize = 16;
const RUN_M: f64 = 2500.0;
// Beyond this latitude no samples are skipped.
const MAX_LAT: f64 = 80.0;
// A great circle over a distance d strays from the box of its two ends by at most (d/R)^2 / 8 * tan(lat) / cos(lat)
// (radians), the last part under 33 to MAX_LAT; and a little for rounding.
fn stray(d: f64) -> f64 {
    d / R_EARTH * d / R_EARTH * (36.0 / 8.0) + 1e-10
}

/// Runs of steps, each all within the fine data's reach or all beyond it.
fn runs(ds: &[f64], within: f64) -> Vec<(usize, usize)> {
    let mut out = Vec::new();
    let mut start = 0;
    for s in 1..=ds.len() {
        if s == ds.len() || s - start == RUN || ds[s] - ds[start] > RUN_M
            || (ds[s] <= within) != (ds[start] <= within) {
            out.push((start, s));
            start = s;
        }
    }
    out
}

/// The box of a stretch of length d between two samples: latitudes (degrees), longitude displacements (radians).
fn ends(a: (f64, f64), b: (f64, f64), d: f64) -> [f64; 4] {
    let pad = stray(d);
    [a.0.min(b.0) - pad / DEG, a.0.max(b.0) + pad / DEG, a.1.min(b.1) - pad, a.1.max(b.1) + pad]
}

/// One direction's samples: the box around each run (latitudes, longitude displacements), and the runs' own samples,
/// worked out for those that are read.
struct Path {
    boxes: Vec<[f64; 4]>,
    samples: Vec<OnceLock<Box<[(f64, f64)]>>>,
}

// A grid row shares the latitude and longitude displacement of each sample.
// The observer longitude is added in radians at the original rounding point.
// No terrain, tile pointers, observer heights or results are retained.
struct Row {
    latitude: f64,
    within: f64,
    az: Vec<f64>,
    ds: Vec<f64>,
    paths: Vec<OnceLock<Path>>,
}

fn shared_row(p: &Params, az: &[f64], ds: &[f64]) -> Option<Arc<Row>> {
    static ROWS: Mutex<Vec<Arc<Row>>> = Mutex::new(Vec::new());
    if az.len() > 4096 || ds.len() > 8192 ||
        !(100_000..=1_500_000).contains(&(az.len() * ds.len())) {
        return None;
    }
    let mut rows = ROWS.lock().unwrap();
    if let Some(row) = rows.iter().find(|r| r.latitude.to_bits() == p.lat.to_bits()
        && r.within.to_bits() == p.fine_within_m.to_bits() && same_grid(&r.az, az) && same_grid(&r.ds, ds)) {
        return Some(row.clone());
    }
    // Two sides for each of two successive latitudes. Compute lazily outside the lock.
    if rows.len() == 4 { rows.remove(0); }
    let row = Arc::new(Row {
        latitude: p.lat, within: p.fine_within_m, az: az.to_vec(), ds: ds.to_vec(),
        paths: (0..az.len()).map(|_| OnceLock::new()).collect(),
    });
    rows.push(row.clone());
    Some(row)
}

// A refinement window depends only on the step grid and its centre.
struct Windows {
    ds: Vec<f64>,
    reach: usize,
    samples: usize,
    centres: Vec<OnceLock<Vec<(f64, f64, f64)>>>,
}

fn shared_windows(ds: &[f64], p: &Params) -> Option<Arc<Windows>> {
    static TABLE: Mutex<Option<Arc<Windows>>> = Mutex::new(None);
    if p.refine == 0 || p.samples != 81 || ds.len() > 4096 { return None; }
    let mut table = TABLE.lock().unwrap();
    let reach = p.reach as usize;
    let samples = p.samples as usize;
    if let Some(w) = table.as_ref() {
        if w.reach == reach && w.samples == samples && same_grid(ds, &w.ds) {
            return Some(w.clone());
        }
    }
    let w = Arc::new(Windows {
        ds: ds.to_vec(), reach, samples,
        centres: (0..ds.len()).map(|_| OnceLock::new()).collect(),
    });
    *table = Some(w.clone());
    Some(w)
}

/// Collect only the tiles actually touched, including coarse fallbacks for fine holes.
/// # Safety
/// Valid params, az[na], ds[n], xy[na*n][2], keys[capacity][3]. Zero means retry on CPU.
#[no_mangle]
pub unsafe extern "C" fn kernel_grid(
    p: &Params, az: *const f64, na: usize, ds: *const f64, n: usize,
    xy: *mut [f64; 2], keys: *mut [i32; 3], capacity: usize,
) -> usize {
    let ds = std::slice::from_raw_parts(ds, n);
    let along: Vec<_> = ds.iter().map(|d| (d / R_EARTH).sin_cos()).collect();
    let p1 = p.lat * DEG;
    let (sp, cp) = (p1.sin(), p1.cos());
    let mut seen = Vec::new();
    let mut last = [None; 2];
    let mut add = |kind: i32, i: f64, j: f64| {
        let key = [kind, i.floor() as i32, j.floor() as i32];
        let prev = &mut last[kind as usize];
        if *prev != Some(key) {
            *prev = Some(key);
            if !seen.contains(&key) {
                if seen.len() == capacity { return false; }
                keys.add(seen.len()).write(key);
                seen.push(key);
            }
        }
        true
    };
    for (a, angle) in std::slice::from_raw_parts(az, na).iter().enumerate() {
        let (sa, ca) = (angle * DEG).sin_cos();
        for (s, &(sd, cd)) in along.iter().enumerate() {
            let (lat, lon) = destination(sp, cp, p.lon * DEG, sa, ca, sd, cd);
            let lon = longitude(lon);
            if !add(COARSE, lat, lon) || (ds[s] <= p.fine_within_m &&
                !add(FINE, lat / p.fine_deg + 1e-9, lon / p.fine_deg + 1e-9)) {
                return 0;
            }
            xy.add(a * n + s).write([lat, lon]);
        }
    }
    seen.len()
}

/// The index of the first largest value of rise - d * coef, and that value.
fn highest(rise: &[f64], d: &[f64], coef: f64) -> (usize, f64) {
    let (mut best, mut at) = (f64::NEG_INFINITY, 0);
    for (i, (r, d)) in rise.iter().zip(d).enumerate() {
        let v = r - d * coef;
        if v > best {
            best = v;
            at = i;
        }
    }
    (at, best)
}

/// One azimuth's samples: those read of the fixed steps, then in the windows around its crests.
#[derive(Default)]
struct Ray {
    at: Vec<usize>, // which step each is; the arrays below have only the steps that were read
    d: Vec<f64>,
    h: Vec<f64>,
    rise: Vec<f64>,
    maxima: Vec<f64>,
    near_d: Vec<f64>,
    near_h: Vec<f64>,
    near_rise: Vec<f64>,
}

const BLOCK: usize = 32;

impl Ray {
    fn clear(&mut self) {
        self.at.clear();
        for v in [&mut self.d, &mut self.h, &mut self.rise, &mut self.maxima, &mut self.near_d, &mut self.near_h,
                  &mut self.near_rise] {
            v.clear();
        }
    }

    // The same fixed samples are searched for many curvature coefficients. For ordered
    // distances and nonnegative curvature, max(rise) - first_distance * coef bounds
    // every angle in a block. Equality cannot displace an earlier winner.
    fn index(&mut self) {
        self.maxima.clear();
        self.maxima.extend(self.rise.chunks(BLOCK).map(|block| {
            block.iter().copied().fold(f64::NEG_INFINITY, f64::max)
        }));
    }

    fn coarse(&self, coef: f64) -> (usize, f64) {
        if self.maxima.is_empty() || coef < 0.0 {
            return highest(&self.rise, &self.d, coef);
        }
        let (mut at, mut best) = (0, f64::NEG_INFINITY);
        for (b, &top) in self.maxima.iter().enumerate() {
            let start = b * BLOCK;
            if top - self.d[start] * coef <= best {
                continue;
            }
            let end = (start + BLOCK).min(self.d.len());
            let (i, v) = highest(&self.rise[start..end], &self.d[start..end], coef);
            if v > best {
                at = start + i;
                best = v;
            }
        }
        (at, best)
    }

    /// (angle, distance, height) of the highest point under this curvature term, coarse and refined.
    fn pick(&self, coef: f64) -> (f64, f64, f64) {
        let (k, mut val) = self.coarse(coef);
        let (mut d, mut h) = (self.d[k], self.h[k]);
        if !self.near_d.is_empty() {
            let (k, v) = highest(&self.near_rise, &self.near_d, coef);
            if v > val {
                val = v;
                d = self.near_d[k];
                h = self.near_h[k];
            }
        }
        (val, d, h)
    }

    /// The highest point for every coefficient in kalt. The winner's distance never falls as k rises, so where
    /// two coefficients share it, so do all between them: the range is halved only where they differ.
    fn every(&self, kalt: &[f64], found: &mut [(f64, f64)]) {
        let at = |i: usize, found: &mut [(f64, f64)]| {
            let (_, d, h) = self.pick(curve(kalt[i]));
            found[i] = (d, h);
        };
        fn between(i: usize, j: usize, found: &mut [(f64, f64)], at: &dyn Fn(usize, &mut [(f64, f64)])) {
            if found[i].0 == found[j].0 {
                for m in i + 1..j {
                    found[m] = found[i];
                }
                return;
            }
            if j - i < 2 {
                return;
            }
            let m = (i + j) / 2;
            at(m, found);
            between(i, m, found, at);
            between(m, j, found, at);
        }
        if kalt.is_empty() {
            return;
        }
        at(0, found);
        at(kalt.len() - 1, found);
        between(0, kalt.len() - 1, found, &at);
    }
}

fn curve(k: f64) -> f64 {
    (1.0 - k) / (2.0 * R_EARTH)
}

/// The highest angle seen so far on this ray for each curvature term used: a stretch that stays under all of them
/// can't hold a point any of them would pick.
struct Seen {
    terms: Vec<([f64; 4], [f64; 4])>, // (coefficients, highest angles), four at a time for the compiler to vectorize
}

impl Seen {
    fn new(coefs: &[f64]) -> Seen {
        let four = |c: &[f64]| std::array::from_fn(|i| c[i.min(c.len() - 1)]);
        Seen { terms: coefs.chunks(4).map(|c| (four(c), [f64::NEG_INFINITY; 4])).collect() }
    }

    fn clear(&mut self) {
        for (_, best) in &mut self.terms {
            *best = [f64::NEG_INFINITY; 4];
        }
    }

    fn add(&mut self, rise: f64, d: f64) {
        for (coefs, best) in &mut self.terms {
            for (b, c) in best.iter_mut().zip(coefs) {
                let v = rise - d * *c;
                *b = if v > *b { v } else { *b };
            }
        }
    }

    /// Whether every angle of a rise up to `top` at d or farther is lower than what was seen.
    fn hides(&self, top: f64, d: f64) -> bool {
        self.terms.iter().all(|(coefs, best)| {
            let mut hidden = [false; 4];
            for ((h, b), c) in hidden.iter_mut().zip(best).zip(coefs) {
                *h = top - d * c < *b;
            }
            hidden == [true; 4]
        })
    }
}

/// The steepest rise to a height of at most `climb` above the eye, somewhere between d0 and d1.
fn steepest(climb: f64, d0: f64, d1: f64) -> f64 {
    climb / if climb > 0.0 { d0 } else { d1 }
}

/// The highest local maxima under standard refraction, as (angle, step), highest first and equal ones in the order they
/// were added.
struct Peaks {
    top: Vec<(f64, usize)>,
    limit: usize,
}

impl Peaks {
    /// The angle a stretch must stay under to have none of them.
    fn least(&self) -> f64 {
        if self.top.len() < self.limit { f64::NEG_INFINITY } else { self.top.last().map_or(f64::INFINITY, |t| t.0) }
    }

    fn add(&mut self, v: f64, s: usize) {
        if v.is_nan() || v <= self.least() {
            return;
        }
        if self.top.len() == self.limit {
            self.top.pop();
        }
        let pos = self.top.iter().position(|t| v > t.0).unwrap_or(self.top.len());
        self.top.insert(pos, (v, s));
    }

    /// Those of a whole ray of n steps. A stretch that was skipped is lower than all of them, so it counts as
    /// -infinity beside a step next to it.
    fn of(&mut self, ray: &Ray, n: usize, coef2: f64) {
        self.top.clear();
        let ang = |i: usize| ray.rise[i] - ray.d[i] / coef2;
        let count = ray.at.len();
        let (mut prev, mut curr) = (f64::NEG_INFINITY, ang(0));
        for i in 0..count {
            let s = ray.at[i];
            let after = if i + 1 < count { ang(i + 1) } else { f64::NEG_INFINITY };
            let next = if i + 1 < count && ray.at[i + 1] == s + 1 { after } else { f64::NEG_INFINITY };
            if s == 0 || s == n - 1 || (curr >= prev && curr >= next) {
                self.add(curr, s);
            }
            prev = if next == f64::NEG_INFINITY { next } else { curr };
            curr = after;
        }
    }
}

/// The steps to sample finely around when a whole ray has fewer local maxima than asked for: those it has, then its
/// first other steps.
fn few_peaks(ray: &Ray, coef2: f64, limit: usize, centres: &mut Vec<usize>) {
    let n = ray.d.len();
    let ang = |s: usize| ray.rise[s] - ray.d[s] / coef2;
    let peak: Vec<f64> = (0..n).map(|s| {
        let top = s == 0 || s == n - 1 || (ang(s) >= ang(s - 1) && ang(s) >= ang(s + 1));
        if top { ang(s) } else { f64::NEG_INFINITY }
    }).collect();
    centres.clear();
    for s in 0..n {
        if centres.len() == limit {
            if limit == 0 || peak[s] <= peak[centres[limit - 1]] {
                continue;
            }
            centres.pop();
        }
        let mut pos = centres.len();
        while pos > 0 && peak[s] > peak[centres[pos - 1]] {
            pos -= 1;
        }
        centres.insert(pos, s);
    }
}

// Distances and their trigonometric terms are invariant across azimuths and observers.
fn refinement(ds: &[f64], c: usize, p: &Params) -> impl Iterator<Item = (f64, f64, f64)> {
    let lo = ds[c.saturating_sub(p.reach as usize)];
    let hi = ds[(c + p.reach as usize).min(ds.len() - 1)];
    let samples = p.samples as usize;
    let step = 1.0 / (samples as f64 - 1.0);
    (0..samples).map(move |i| {
        let f = if i + 1 == samples { 1.0 } else { i as f64 * step };
        let d = lo + (hi - lo) * f;
        let (sd, cd) = (d / R_EARTH).sin_cos();
        (d, sd, cd)
    })
}

struct Out<'a> {
    best_a: &'a mut [f64],
    best_d: &'a mut [f64],
    best_h: &'a mut [f64],
    alt_d: &'a mut [f64], // len(az) x len(kalt)
    alt_h: &'a mut [f64],
    alt_n: &'a mut [i32],
    low: &'a mut [f64],
}

// Samples of a refinement window looked at together.
const PART: usize = 10;
// Directions whose ranges are worked out together.
const FAN: usize = 16;

/// Traces az[from..]; returns the first azimuth not done and the terrain it lacks (None: all done).
///
/// Most of a ray can't matter: a stretch is skipped when the highest its terrain could reach (height_range) is
/// strictly under what the ray already has for every coefficient, and under its highest peaks. The answer is the
/// one all the samples would give, to the last bit (tests/test_skipping.py).
#[allow(clippy::too_many_arguments)]
fn trace(t: &Terrain, p: &Params, az: &[f64], from: usize, ds: &[f64], kalt: &[f64], kref: &[f64], out: &mut Out, fixed: &[f64]) -> (usize, Option<Missing>) {
    let n = ds.len();
    let (p1, l1) = (p.lat * DEG, p.lon * DEG);
    let (sp1, cp1) = (p1.sin(), p1.cos());
    let along: Vec<(f64, f64)> = ds.iter().map(|d| (d / R_EARTH).sin_cos()).collect();
    let shared = if fixed.is_empty() { shared_row(p, az, ds) } else { None };
    let table = shared_windows(ds, p);
    let runs = runs(ds, p.fine_within_m);
    let ordered = ds.windows(2).all(|pair| pair[0] <= pair[1]);
    let refine = p.refine != 0 && n >= 3;
    let limit = (p.peaks as usize).min(n);
    let mut peaks = Peaks { top: Vec::new(), limit };
    let coef2 = 2.0 * p.reff;
    let mut coefs = vec![1.0 / coef2];
    coefs.extend(kalt.iter().chain(kref).map(|&k| curve(k)));
    coefs.sort_unstable_by(f64::total_cmp);
    coefs.dedup();
    let reach_deg = ds.last().map_or(0.0, |d| d / R_EARTH / DEG);
    let skip = ordered && fixed.is_empty() && n > 0 && ds[0] > 0.0 && coefs[0] >= 0.0
        && p.lat.abs() + reach_deg < MAX_LAT;
    let mut seen = Seen::new(&coefs);
    let mut ray = Ray::default();
    // each run's samples as they are read, then put together in order in `ray`
    let (mut h_all, mut rise_all) = (vec![0.0; n], vec![0.0; n]);
    let mut known = vec![false; n];
    let mut first: Vec<usize> = Vec::new(); // the runs with the last direction's crests
    let run_of: Vec<usize> = runs.iter().enumerate().flat_map(|(r, &(i, j))| (i..j).map(move |_| r)).collect();
    let mut centres: Vec<usize> = Vec::new();
    let mut skipped: Vec<(usize, f64)> = Vec::new(); // (run, lowest height it could have)
    let mut found = vec![(0.0, 0.0); kalt.len()];
    let range = |b: &[f64; 4], d: f64, near: bool| {
        height_range(t, p, &Box4 { lat: (b[0], b[1]), lon: ((l1 + b[2]) / DEG, (l1 + b[3]) / DEG),
                                   pad: stray(d) / DEG * 1.01, near })
    };
    // Neighbouring directions cross much the same terrain: each run's range over FAN of them, tried first.
    let mut fan: Vec<Option<(f64, f64)>> = Vec::new();
    let mut fanned = 0; // the directions before this one are in `fan`
    for a in from..az.len() {
        let (sa, ca) = (az[a] * DEG).sin_cos();
        // terrain.destinations
        let shift = |(sd, cd): (f64, f64)| displacement(sp1, cp1, sa, ca, sd, cd);
        let read = |(lat, delta): (f64, f64), d: f64| height(t, p, lat, (l1 + delta) / DEG, d);
        let path = |a: usize| {
            let (sa, ca) = (az[a] * DEG).sin_cos();
            let shift = |(sd, cd): (f64, f64)| displacement(sp1, cp1, sa, ca, sd, cd);
            Path {
            boxes: if fixed.is_empty() { runs.iter().map(|&(i, j)| ends(shift(along[i]), shift(along[j - 1]), ds[j - 1] - ds[i])).collect() }
                   else { Vec::new() },
            samples: runs.iter().map(|_| OnceLock::new()).collect(),
        }};
        if skip && a >= fanned {
            fan.clear();
            fanned = a + 1;
            if let Some(row) = &shared {
                let end = (a + FAN).min(az.len());
                if az[a..end].windows(2).all(|x| (x[1] - x[0]).abs() < 0.2) {
                    fanned = end;
                    let boxes: Vec<_> = (a..end).map(|b| &row.paths[b].get_or_init(|| path(b)).boxes).collect();
                    for (r, &(i, j)) in runs.iter().enumerate() {
                        let all = boxes[1..].iter().fold(boxes[0][r], |x, b| {
                            let y = b[r];
                            [x[0].min(y[0]), x[1].max(y[1]), x[2].min(y[2]), x[3].max(y[3])]
                        });
                        match range(&all, ds[j - 1] - ds[i], ds[i] <= p.fine_within_m) {
                            Ok(x) => fan.push(x),
                            Err(m) => return (a, Some(m)),
                        }
                    }
                }
            }
        }
        let own;
        let path = match &shared {
            Some(row) => row.paths[a].get_or_init(|| path(a)),
            None => { own = path(a); &own }
        };
        let samples = |r: usize| path.samples[r].get_or_init(|| {
            along[runs[r].0..runs[r].1].iter().map(|&x| shift(x)).collect()
        });
        ray.clear();
        seen.clear();
        peaks.top.clear();
        skipped.clear();
        known.fill(false);
        for (q, r) in first.iter().copied().chain(0..runs.len()).enumerate() {
            let (i, j) = runs[r];
            if known[i] {
                continue;
            }
            if skip && q >= first.len() {
                let hidden = |hi: f64| {
                    let top = steepest(hi - p.h_obs, ds[i], ds[j - 1]);
                    (!refine || top - ds[i] / coef2 < peaks.least()) && seen.hides(top, ds[i])
                };
                if let Some(&Some((lo, hi))) = fan.get(r) {
                    if hidden(hi) {
                        skipped.push((r, lo));
                        continue;
                    }
                }
                match range(&path.boxes[r], ds[j - 1] - ds[i], ds[i] <= p.fine_within_m) {
                    Ok(Some((lo, hi))) if hidden(hi) => {
                        skipped.push((r, lo));
                        continue;
                    }
                    Err(m) => return (a, Some(m)),
                    _ => {}
                }
            }
            let coords = if fixed.is_empty() { &samples(r)[..] } else { &[] };
            for s in i..j {
                let h = if fixed.is_empty() {
                    match read(coords[s - i], ds[s]) {
                        Ok(h) => h,
                        Err(m) => return (a, Some(m)),
                    }
                } else {
                    fixed[a * n + s]
                };
                h_all[s] = h;
                rise_all[s] = (h - p.h_obs) / ds[s];
            }
            known[i..j].fill(true);
            if skip {
                let (k, v) = highest(&rise_all[i..j], &ds[i..j], 0.0);
                seen.add(v, ds[i + k]);
                if refine {
                    // the steps whose neighbours are now both known: each comes up once
                    let ang = |s: usize| rise_all[s] - ds[s] / coef2;
                    for s in i.max(2) - 1..(j + 1).min(n - 1) {
                        if known[s - 1] && known[s] && known[s + 1] && ang(s) >= ang(s - 1) && ang(s) >= ang(s + 1) {
                            peaks.add(ang(s), s);
                        }
                    }
                }
            }
        }
        for &(i, j) in &runs {
            if known[i] {
                ray.at.extend(i..j);
                ray.d.extend_from_slice(&ds[i..j]);
                ray.h.extend_from_slice(&h_all[i..j]);
                ray.rise.extend_from_slice(&rise_all[i..j]);
            }
        }
        if ordered {
            ray.index();
        }
        if refine {
            peaks.of(&ray, n, coef2);
            centres.clear();
            if peaks.top.len() < limit {
                few_peaks(&ray, coef2, limit, &mut centres); // nothing was skipped
            } else {
                centres.extend(peaks.top.iter().map(|t| t.1));
            }
            for &k in kref {
                let i = ray.coarse(curve(k)).0;
                seen.add(ray.rise[i], ray.d[i]);
                centres.push(ray.at[i]);
            }
            centres.sort_unstable();
            centres.dedup();
            if skip {
                first.clear();
                first.extend(centres.iter().map(|&c| run_of[c]));
            }
            for &c in &centres {
                let own;
                let steps = match &table {
                    Some(w) => w.centres[c].get_or_init(|| refinement(ds, c, p).collect()),
                    None => { own = refinement(ds, c, p).collect::<Vec<_>>(); &own }
                };
                let last = steps.len() - 1;
                // whether nothing between two of its samples can matter
                let hidden = |seen: &Seen, i: usize, j: usize, from: (f64, f64), to: (f64, f64)| {
                    let (d0, d1) = (steps[i].0, steps[j].0);
                    let near = d0 <= p.fine_within_m;
                    if !skip || near != (d1 <= p.fine_within_m) || d1 - d0 > 4.0 * RUN_M {
                        return Ok(false);
                    }
                    Ok(range(&ends(from, to, d1 - d0), d1 - d0, near)?
                        .is_some_and(|(_, hi)| seen.hides(steepest(hi - p.h_obs, d0, d1), d0)))
                };
                let mut from = shift((steps[0].1, steps[0].2));
                match hidden(&seen, 0, last, from, shift((steps[last].1, steps[last].2))) {
                    Ok(true) => continue,
                    Ok(false) => {}
                    Err(m) => return (a, Some(m)),
                }
                for i in (0..last).step_by(PART) {
                    let j = (i + PART).min(last); // the next part's first (the window's last goes with this one)
                    let end = if j == last { j + 1 } else { j };
                    let to = shift((steps[j].1, steps[j].2));
                    match hidden(&seen, i, j, from, to) {
                        Ok(true) => {
                            from = to;
                            continue;
                        }
                        Ok(false) => {}
                        Err(m) => return (a, Some(m)),
                    }
                    let start = ray.near_d.len();
                    for (k, &(d, sd, cd)) in steps.iter().enumerate().take(end).skip(i) {
                        let h = match read(if k == i { from } else { shift((sd, cd)) }, d) {
                            Ok(h) => h,
                            Err(m) => return (a, Some(m)),
                        };
                        ray.near_d.push(d);
                        ray.near_h.push(h);
                        ray.near_rise.push((h - p.h_obs) / d);
                    }
                    if skip {
                        let (k, v) = highest(&ray.near_rise[start..], &ray.near_d[start..], 0.0);
                        seen.add(v, ray.near_d[start + k]);
                    }
                    from = to;
                }
            }
        }
        let (val, d0, h0) = ray.pick(1.0 / coef2);
        out.best_a[a] = val;
        out.best_d[a] = d0;
        out.best_h[a] = h0;
        if kalt.is_empty() {
            continue;
        }
        ray.every(kalt, &mut found);
        let row = a * kalt.len();
        let mut count = 0;
        let mut far = d0;
        for &(d, h) in found.iter() {
            // the same crest as the main point (within two steps of it) is no alternative, nor is a point at the floor
            if (d - d0).abs() <= 2.0 * (0.004 * d0).max(15.0) || h <= p.floor {
                continue;
            }
            if (0..count).any(|q| out.alt_d[row + q] == d && out.alt_h[row + q] == h) {
                continue;
            }
            out.alt_d[row + count] = d;
            out.alt_h[row + count] = h;
            count += 1;
            far = far.max(d);
        }
        out.alt_n[a] = count as i32;
        let mut low = ray.d.iter().zip(&ray.h).filter(|(d, _)| **d <= far).fold(f64::INFINITY, |low, (_, &h)| low.min(h));
        // the skipped runs that could go lower, the lowest first
        skipped.retain(|&(r, lo)| lo < low && ds[runs[r].0] <= far);
        while let Some(k) = (0..skipped.len()).min_by(|&x, &y| skipped[x].1.total_cmp(&skipped[y].1)) {
            let (r, lo) = skipped.swap_remove(k);
            if lo >= low {
                break;
            }
            let (i, j) = runs[r];
            // `lo` may be the fan's
            match range(&path.boxes[r], ds[j - 1] - ds[i], ds[i] <= p.fine_within_m) {
                Ok(Some((lo, _))) if lo >= low => continue,
                Err(m) => return (a, Some(m)),
                _ => {}
            }
            for (s, &x) in (i..j).zip(samples(r).iter()) {
                if ds[s] <= far {
                    match read(x, ds[s]) {
                        Ok(h) => low = low.min(h),
                        Err(m) => return (a, Some(m)),
                    }
                }
            }
        }
        out.low[a] = low;
    }
    (az.len(), None)
}

#[no_mangle]
pub extern "C" fn kernel_version() -> u32 {
    VERSION
}

/// How many 64-bit values the bounds of an n x n array take.
#[no_mangle]
pub extern "C" fn kernel_bounds_size(n: usize) -> usize {
    let (small, large) = squares(n);
    small * small + large * large
}

/// Returns the number of azimuths done. Fewer than `na`: `need` holds (kind, k0, k1) of the array to add.
///
/// # Safety
/// Every pointer must hold as many items as its count says (kernel.py is the only caller): tiles[ntiles], each
/// with n x n values of its dtype; az, best_*, alt_n, low [na]; alt_d, alt_h [na * nalt]; ds[n]; need[3].
/// bounds[ntiles]: null, or kernel_bounds_size(n) values kept with an array that never changes, all bits set at first.
/// When non-null p.fixed must hold na * n heights.
#[no_mangle]
pub unsafe extern "C" fn kernel_angles(
    p: *const Params, tiles: *const Tile, bounds: *const *const AtomicU64, ntiles: usize, az: *const f64, na: usize, from: usize, ds: *const f64,
    n: usize, kalt: *const f64, nalt: usize, kref: *const f64, nref: usize, best_a: *mut f64, best_d: *mut f64,
    best_h: *mut f64, alt_d: *mut f64, alt_h: *mut f64, alt_n: *mut i32, low: *mut f64, need: *mut i32,
) -> usize {
    use std::slice::{from_raw_parts, from_raw_parts_mut};
    // the only place raw pointers are read: everything after works on checked slices
    fn list<'a, T>(ptr: *const T, len: usize) -> &'a [T] {
        if len == 0 {
            &[]
        } else {
            unsafe { from_raw_parts(ptr, len) }
        }
    }
    let tiles = list(tiles, ntiles)
        .iter()
        .zip(list(bounds, ntiles))
        .map(|(t, &b)| {
            let size = t.n as usize * t.n as usize;
            let data = match (t.data.is_null(), t.dtype) {
                (true, _) => Data::None,
                (false, INT16) => Data::Int16(from_raw_parts(t.data as *const i16, size)),
                (false, FLOAT32) => Data::Float32(from_raw_parts(t.data as *const f32, size)),
                _ => Data::None,
            };
            let bounds = if b.is_null() || matches!(data, Data::None) {
                None
            } else {
                Some(from_raw_parts(b, kernel_bounds_size(t.n as usize)))
            };
            Entry { kind: t.kind, k0: t.k0, k1: t.k1, n: t.n as usize, data, bounds }
        })
        .collect();
    let terrain = Terrain { tiles, last: [Cell::new(0), Cell::new(0)] };
    let mut out = Out {
        best_a: from_raw_parts_mut(best_a, na),
        best_d: from_raw_parts_mut(best_d, na),
        best_h: from_raw_parts_mut(best_h, na),
        alt_d: from_raw_parts_mut(alt_d, na * nalt),
        alt_h: from_raw_parts_mut(alt_h, na * nalt),
        alt_n: from_raw_parts_mut(alt_n, na),
        low: from_raw_parts_mut(low, na),
    };
    let fixed = if (*p).fixed.is_null() { &[][..] } else { list((*p).fixed, na * n) };
    let (done, missing) = trace(&terrain, &*p, list(az, na), from, list(ds, n), list(kalt, nalt), list(kref, nref), &mut out, fixed);
    if let Some(m) = missing {
        from_raw_parts_mut(need, 3).copy_from_slice(&[m.kind, m.k0, m.k1]);
    }
    done
}

/// Re-evaluate only the distances selected on the GPU, using the CPU math library.
/// Row layout: angle, main distance/height, minimum distance/height, then
/// zero-terminated alternate distance/height pairs. Never change selected distances.
///
/// # Safety
/// Same tile contract as kernel_angles. az[na], rows[na * stride].
#[no_mangle]
pub unsafe extern "C" fn kernel_resample(
    p: &Params, tiles: *const Tile, nt: usize, az: *const f64, na: usize,
    rows: *mut f64, stride: usize,
) -> bool {
    if stride < 5 || stride % 2 == 0 { return false; }
    let entries = std::slice::from_raw_parts(tiles, nt).iter().map(|t| {
        let n = t.n as usize;
        let data = if t.data.is_null() {
            Data::None
        } else if t.dtype == INT16 {
            Data::Int16(std::slice::from_raw_parts(t.data.cast(), n * n))
        } else {
            Data::Float32(std::slice::from_raw_parts(t.data.cast(), n * n))
        };
        Entry { kind: t.kind, k0: t.k0, k1: t.k1, n, data, bounds: None }
    }).collect();
    let terrain = Terrain { tiles: entries, last: [Cell::new(0), Cell::new(0)] };
    let p1 = p.lat * DEG;
    let (sp, cp) = (p1.sin(), p1.cos());
    let output = std::slice::from_raw_parts_mut(rows, na * stride);
    for (&a, row) in std::slice::from_raw_parts(az, na).iter().zip(output.chunks_exact_mut(stride)) {
        let (sa, ca) = (a * DEG).sin_cos();
        for i in (1..stride).step_by(2) {
            let d = row[i];
            if d == 0.0 { continue; }
            let (sd, cd) = (d / R_EARTH).sin_cos();
            let (lat, lon) = destination(sp, cp, p.lon * DEG, sa, ca, sd, cd);
            match height(&terrain, p, lat, lon, d) {
                Ok(h) => row[i+1] = h,
                Err(_) => return false,
            }
        }
        row[0] = (row[2] - p.h_obs) / row[1] - row[1] * (1.0 / (2.0 * p.reff));
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn block_search_matches_first_maximum() {
        for n in [1, 31, 32, 33, 65, 1203] {
            let ds: Vec<_> = (0..n).map(|i| 1000.0 + i as f64 * 15.0).collect();
            let mut ray = Ray::default();
            for seed in 0..16 {
                ray.d = ds.clone();
                ray.rise = (0..n).map(|i| ((i * seed + i / 13 * seed) % 31) as f64 / 1000.0).collect();
                ray.index();
                for coef in [-1e-8, 0.0, 1e-8, 1e-7, 1e-4] {
                    assert_eq!(ray.coarse(coef), highest(&ray.rise, &ds, coef));
                }
            }
        }
    }
}
