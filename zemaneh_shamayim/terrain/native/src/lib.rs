//! terrain.py's `_angles` in Rust: the same samples, formulas and tie rules, one azimuth at a time, so the answers
//! are the same (tests/test_kernel.py) and the work runs without Python's lock (areas are traced on threads).
//! Change the two together, and raise VERSION here and in kernel.py when what this computes or takes changes.
//!
//! The terrain comes as the arrays Python already holds. When a sample needs one that isn't in the list, the
//! call stops and names it; Python loads (or builds) it and calls again from that azimuth.

use std::cell::Cell;
use std::sync::{Arc, Mutex, OnceLock};

const VERSION: u32 = 2;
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

// A grid row shares the latitude and longitude displacement of each sample.
// The observer longitude is added in radians at the original rounding point.
// No terrain, tile pointers, observer heights or results are retained.
struct Row {
    latitude: f64,
    az: Vec<f64>,
    ds: Vec<f64>,
    rays: Vec<OnceLock<Vec<(f64, f64)>>>,
}

fn shared_row(latitude: f64, az: &[f64], ds: &[f64]) -> Option<Arc<Row>> {
    static ROWS: Mutex<Vec<Arc<Row>>> = Mutex::new(Vec::new());
    if az.len() > 4096 || ds.len() > 8192 ||
        !(100_000..=1_500_000).contains(&(az.len() * ds.len())) {
        return None;
    }
    let mut rows = ROWS.lock().unwrap();
    if let Some(row) = rows.iter().find(|r| r.latitude.to_bits() == latitude.to_bits()
        && same_grid(&r.az, az) && same_grid(&r.ds, ds)) {
        return Some(row.clone());
    }
    // Two sides for each of two successive latitudes. Compute lazily outside the lock.
    if rows.len() == 4 { rows.remove(0); }
    let row = Arc::new(Row {
        latitude, az: az.to_vec(), ds: ds.to_vec(),
        rays: (0..az.len()).map(|_| OnceLock::new()).collect(),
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

/// One azimuth's samples: along the fixed steps, then in the windows around its crests.
#[derive(Default)]
struct Ray {
    h: Vec<f64>,
    rise: Vec<f64>,
    maxima: Vec<f64>,
    near_d: Vec<f64>,
    near_h: Vec<f64>,
    near_rise: Vec<f64>,
}

const BLOCK: usize = 32;

impl Ray {
    // The same fixed samples are searched for many curvature coefficients. For ordered
    // distances and nonnegative curvature, max(rise) - first_distance * coef bounds
    // every angle in a block. Equality cannot displace an earlier winner.
    fn index(&mut self) {
        self.maxima.clear();
        self.maxima.extend(self.rise.chunks(BLOCK).map(|block| {
            block.iter().copied().fold(f64::NEG_INFINITY, f64::max)
        }));
    }

    fn coarse(&self, ds: &[f64], coef: f64) -> (usize, f64) {
        if self.maxima.is_empty() || coef < 0.0 {
            return highest(&self.rise, ds, coef);
        }
        let (mut at, mut best) = (0, f64::NEG_INFINITY);
        for (b, &top) in self.maxima.iter().enumerate() {
            let start = b * BLOCK;
            if top - ds[start] * coef <= best {
                continue;
            }
            let end = (start + BLOCK).min(ds.len());
            let (i, v) = highest(&self.rise[start..end], &ds[start..end], coef);
            if v > best {
                at = start + i;
                best = v;
            }
        }
        (at, best)
    }

    /// (angle, distance, height) of the highest point under this curvature term, coarse and refined.
    fn pick(&self, ds: &[f64], coef: f64) -> (f64, f64, f64) {
        let (k, mut val) = self.coarse(ds, coef);
        let (mut d, mut h) = (ds[k], self.h[k]);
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
    fn every(&self, ds: &[f64], kalt: &[f64], found: &mut [(f64, f64)]) {
        let at = |i: usize, found: &mut [(f64, f64)]| {
            let (_, d, h) = self.pick(ds, (1.0 - kalt[i]) / (2.0 * R_EARTH));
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

/// The distances to sample finely: windows around the highest local maxima under standard refraction, and around
/// each of kref's highest steps.
fn windows(ray: &Ray, ds: &[f64], p: &Params, kref: &[f64], peak: &mut Vec<f64>, centres: &mut Vec<usize>) {
    let rise = &ray.rise;
    let n = ds.len();
    let ang = |s: usize| rise[s] - ds[s] / (2.0 * p.reff);
    peak.clear();
    centres.clear();
    // Stable top peaks, including the first non-peaks if fewer than requested.
    let limit = (p.peaks as usize).min(n);
    let (mut prev, mut curr) = (0.0, ang(0));
    for s in 0..n {
        let next = if s + 1 < n { ang(s + 1) } else { 0.0 };
        let top = s == 0 || s == n - 1 || (curr >= prev && curr >= next);
        peak.push(if top { curr } else { f64::NEG_INFINITY });
        (prev, curr) = (curr, next);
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
    for k in kref {
        centres.push(ray.coarse(ds, (1.0 - k) / (2.0 * R_EARTH)).0);
    }
    centres.sort_unstable();
    centres.dedup();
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

/// Traces az[from..]; returns the first azimuth not done and the terrain it lacks (None: all done).
#[allow(clippy::too_many_arguments)]
fn trace(t: &Terrain, p: &Params, az: &[f64], from: usize, ds: &[f64], kalt: &[f64], kref: &[f64], out: &mut Out, fixed: &[f64]) -> (usize, Option<Missing>) {
    let n = ds.len();
    let (p1, l1) = (p.lat * DEG, p.lon * DEG);
    let (sp1, cp1) = (p1.sin(), p1.cos());
    let along: Vec<(f64, f64)> = ds.iter().map(|d| (d / R_EARTH).sin_cos()).collect();
    let row = if fixed.is_empty() && !kalt.is_empty() {
        shared_row(p.lat, az, ds)
    } else {
        None
    };
    let table = shared_windows(ds, p);
    let mut ray = Ray::default();
    let ordered = ds.windows(2).all(|pair| pair[0] <= pair[1]);
    let (mut peak, mut centres) = (Vec::new(), Vec::new());
    let mut found = vec![(0.0, 0.0); kalt.len()];
    for a in from..az.len() {
        let (sa, ca) = (az[a] * DEG).sin_cos();
        // terrain.destinations
        let point = |sd: f64, cd: f64, d: f64| -> Result<f64, Missing> {
            let (lat, lon) = destination(sp1, cp1, l1, sa, ca, sd, cd);
            height(t, p, lat, lon, d)
        };
        ray.h.clear();
        ray.rise.clear();
        let coords = row.as_ref().map(|r| r.rays[a].get_or_init(|| {
            along.iter().map(|&(sd, cd)| displacement(sp1, cp1, sa, ca, sd, cd)).collect()
        }));
        for (s, &(sd, cd)) in along.iter().enumerate() {
            let sample = if let Some(coords) = coords {
                let (lat, delta) = coords[s];
                height(t, p, lat, (l1 + delta) / DEG, ds[s])
            } else if fixed.is_empty() {
                point(sd, cd, ds[s])
            } else {
                Ok(fixed[a * n + s])
            };
            match sample {
                Ok(h) => {
                    ray.h.push(h);
                    ray.rise.push((h - p.h_obs) / ds[s]);
                }
                Err(m) => return (a, Some(m)),
            }
        }
        if ordered && !kalt.is_empty() {
            ray.index();
        }
        ray.near_d.clear();
        ray.near_h.clear();
        ray.near_rise.clear();
        if p.refine != 0 && n >= 3 {
            windows(&ray, ds, p, kref, &mut peak, &mut centres);
            let mut sample = |(d, sd, cd)| {
                let h = point(sd, cd, d)?;
                ray.near_d.push(d);
                ray.near_h.push(h);
                ray.near_rise.push((h - p.h_obs) / d);
                Ok::<_, Missing>(())
            };
            for &c in &centres {
                let status = if let Some(w) = &table {
                    let steps = w.centres[c].get_or_init(|| refinement(ds, c, p).collect());
                    steps.iter().copied().try_for_each(&mut sample)
                } else {
                    refinement(ds, c, p).try_for_each(&mut sample)
                };
                if let Err(m) = status {
                    return (a, Some(m));
                }
            }
        }
        let (val, d0, h0) = ray.pick(ds, 1.0 / (2.0 * p.reff));
        out.best_a[a] = val;
        out.best_d[a] = d0;
        out.best_h[a] = h0;
        if kalt.is_empty() {
            continue;
        }
        ray.every(ds, kalt, &mut found);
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
        out.low[a] = if ordered {
            ray.h[..ds.partition_point(|&d| d <= far)].iter().copied().fold(f64::INFINITY, f64::min)
        } else {
            ds.iter().zip(&ray.h).filter(|(d, _)| **d <= far).fold(f64::INFINITY, |low, (_, &h)| low.min(h))
        };
    }
    (az.len(), None)
}

#[no_mangle]
pub extern "C" fn kernel_version() -> u32 {
    VERSION
}

/// Returns the number of azimuths done. Fewer than `na`: `need` holds (kind, k0, k1) of the array to add.
///
/// # Safety
/// Every pointer must hold as many items as its count says (kernel.py is the only caller): tiles[ntiles], each
/// with n x n values of its dtype; az, best_*, alt_n, low [na]; alt_d, alt_h [na * nalt]; ds[n]; need[3].
/// When non-null p.fixed must hold na * n heights.
#[no_mangle]
pub unsafe extern "C" fn kernel_angles(
    p: *const Params, tiles: *const Tile, ntiles: usize, az: *const f64, na: usize, from: usize, ds: *const f64,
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
        .map(|t| {
            let size = t.n as usize * t.n as usize;
            let data = match (t.data.is_null(), t.dtype) {
                (true, _) => Data::None,
                (false, INT16) => Data::Int16(from_raw_parts(t.data as *const i16, size)),
                (false, FLOAT32) => Data::Float32(from_raw_parts(t.data as *const f32, size)),
                _ => Data::None,
            };
            Entry { kind: t.kind, k0: t.k0, k1: t.k1, n: t.n as usize, data }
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
        Entry { kind: t.kind, k0: t.k0, k1: t.k1, n, data }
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
                ray.rise = (0..n).map(|i| ((i * seed + i / 13 * seed) % 31) as f64 / 1000.0).collect();
                ray.index();
                for coef in [-1e-8, 0.0, 1e-8, 1e-7, 1e-4] {
                    assert_eq!(ray.coarse(&ds, coef), highest(&ray.rise, &ds, coef));
                }
            }
        }
    }
}
