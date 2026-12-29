// One block per (observer, azimuth). Compiled together with heights.cu, without FMA.
//
// Double precision is slow on consumer GPUs, so most of a ray is judged in single precision first. Each run of steps
// gets the range its terrain can have (from squares of cells, as in native/src/lib.rs), and is read only if it could
// reach what the ray surely has elsewhere. These are bounds with a margin over the documented errors of sincosf,
// asinf (2 ulp) and atan2f (3 ulp): what is skipped can't be picked.
constexpr double EARTH = 6371008.8;
constexpr double DEG = 0.017453292519943295;
constexpr int NO_INDEX = 0x7fffffff;
struct Surface {
    const Tile *tiles;
    int nt;
    unsigned *missing;
    double within, deg, per_deg, per_step, offset, minimum;

    __device__ double at(double lat, double lon, double d) const {
        double h = 0.;
        for (int fine = 0; fine <= (d <= within); ++fine) {
            int i = (int)floor(fine ? lat*per_deg + 1e-9 : lat);
            int j = (int)floor(fine ? lon*per_deg + 1e-9 : lon);
            int q = 0;
            while (q < nt && (tiles[q].kind != fine || tiles[q].i != i || tiles[q].j != j)) ++q;
            if (q == nt) {
                unsigned key = (1u+fine)*0x1000000u + (i+2048)*4096u + j+2048;
                unsigned slot = (key * 2654435761u) >> 20;
                // A collision leaves the other tile to be discovered on the retry.
                if (!missing[slot]) atomicCAS(missing+slot, 0u, key);
                continue;
            }
            const Tile &t = tiles[q];
            if (!t.data) continue;
            if (fine) {
                double v = mix(t, (i*deg+deg-lat)*per_step, (lon-j*deg)*per_step, offset);
                if (isfinite(v)) h = v;
            } else h = mix(t, (i+1.-lat)*(t.n-1), (lon-j)*(t.n-1), offset);
        }
        return h < minimum ? minimum : h;
    }
};


// Allowance for single-precision positions and for a great circle's bend over a run: 13 m. Holds to 65 degrees of
// latitude, where the caller stops asking for it (`quick`).
constexpr float PAD = 2e-6f;
constexpr float SLACK = .01f;          // metres: interpolation, single-precision heights and angles
constexpr double NEAR_TIE = 1e-11;     // radians: Rust decides between angles closer than this
constexpr double NONE = -1e300;
#ifndef INFINITY
#define INFINITY __int_as_float(0x7f800000)
#endif
constexpr int SMALL = 8, LARGE = 32;

// ---- Lowest and highest value by square of cells: x lowest, y highest. No data: (inf, -inf). Some: (-inf, inf).
__device__ float2 join(float2 a, float2 b) {
    bool ha = a.x > a.y, hb = b.x > b.y;
    if (ha != hb) return make_float2(-INFINITY, INFINITY);
    return make_float2(fminf(a.x,b.x), fmaxf(a.y,b.y));
}
__device__ int squares(int n) { return (n-1+SMALL-1)/SMALL; }
__device__ float2 scan(const Tile &t, int i0, int i1, int j0, int j1) {
    float lo = INFINITY, hi = -INFINITY;
    int bad = 0;
    for (int i=i0; i<=i1; ++i) for (int j=j0; j<=j1; ++j) {
        float v = t.dtype ? ((const float*)t.data)[i*t.n+j] : (float)((const short*)t.data)[i*t.n+j];
        if (!isfinite(v)) { ++bad; continue; }
        lo = fminf(lo,v);
        hi = fmaxf(hi,v);
    }
    if (bad && bad != (i1-i0+1)*(j1-j0+1)) return make_float2(-INFINITY, INFINITY);
    return make_float2(lo, hi);
}
extern "C" __global__ void bounds(const Tile *tiles, int q, float2 *out, int large) {
    Tile t = tiles[q];
    int m = squares(t.n), side = large ? (m+3)/4 : m;
    int k = blockIdx.x*blockDim.x + threadIdx.x;
    if (k >= side*side) return;
    int i = k/side, j = k%side;
    if (!large) {
        out[k] = scan(t, i*SMALL, min((i+1)*SMALL,t.n-1), j*SMALL, min((j+1)*SMALL,t.n-1));
        return;
    }
    float2 all = out[i*4*m + j*4];
    for (int a=i*4; a<min(i*4+4,m); ++a) for (int b=j*4; b<min(j*4+4,m); ++b) all = join(all, out[a*m+b]);
    out[m*m+k] = all;
}

struct Range { float lo, hi; bool known; };

struct Judge {
    const Surface &s;
    const float2 *const *squares_of;

    __device__ int find(int fine, int i, int j) const {
        int q = 0;
        while (q < s.nt && (s.tiles[q].kind != fine || s.tiles[q].i != i || s.tiles[q].j != j)) ++q;
        return q;
    }
    __device__ float2 inside(int q, double r0, double r1, double c0, double c1) const {
        const Tile &t = s.tiles[q];
        int i0 = min(max((int)r0,0),t.n-2), i1 = min(max((int)r1,0),t.n-2);
        int j0 = min(max((int)c0,0),t.n-2), j1 = min(max((int)c1,0),t.n-2);
        int wide = max(i1-i0, j1-j0);
        if (wide < 5) return scan(t, i0, i1+1, j0, j1+1);
        int m = squares(t.n), size = wide < 3*SMALL ? SMALL : LARGE;
        const float2 *from = squares_of[q];
        if (size == LARGE) { from += m*m; m = (m+3)/4; }
        i0 /= size; i1 /= size; j0 /= size; j1 /= size;
        float2 all = from[i0*m+j0];
        for (int i=i0; i<=i1; ++i) for (int j=j0; j<=j1; ++j) all = join(all, from[i*m+j]);
        return all;
    }
    // What at() can give between these latitudes and longitudes (degrees, not wrapped), all of it within the fine
    // data's reach or all beyond. Unknown wherever a tile isn't here yet: reading the samples then asks for it.
    __device__ Range over(double south, double north, double west, double east, bool near) const {
        Range none = {-INFINITY, INFINITY, false};
        if (west < -180. && east < -180.) { west += 360.; east += 360.; }
        if (west >= 180.) { west -= 360.; east -= 360.; }
        if (west < -180. || east >= 180.) return none;
        float lo = INFINITY, hi = -INFINITY;
        bool holes = !near;
        for (int fine=near; fine>=0; --fine) {
            if (!fine && !holes) break;
            double unit = fine ? s.deg : 1., per = fine ? s.per_deg : 1., nudge = fine ? 1e-9 : 0.;
            int i0 = (int)floor(south*per+nudge), i1 = (int)floor(north*per+nudge);
            int j0 = (int)floor(west*per+nudge), j1 = (int)floor(east*per+nudge);
            if (i1-i0 > 1 || j1-j0 > 1) return none;
            for (int i=i0; i<=i1; ++i) for (int j=j0; j<=j1; ++j) {
                int q = find(fine,i,j);
                if (q == s.nt) return none;
                const Tile &t = s.tiles[q];
                if (!t.data) {
                    if (fine) holes = true;
                    else { lo = fminf(lo,0.f); hi = fmaxf(hi,0.f); }
                    continue;
                }
                double top = i*unit+unit, left = j*unit, step = fine ? s.per_step : t.n-1.;
                float2 v = inside(q, (top-north)*step, (top-south)*step, (west-left)*step, (east-left)*step);
                if (v.x > v.y) {
                    if (!fine) return none;
                    holes = true;
                    continue;
                }
                lo = fminf(lo,v.x);
                hi = fmaxf(hi,v.y);
            }
        }
        // the coarse tiles must be here too: at() asks for them first
        if (near && !holes) for (int c=0; c<4; ++c)
            if (find(0,(int)floor(c&1?north:south),(int)floor(c&2?east:west)) == s.nt) return none;
        if (!isfinite(lo) || !isfinite(hi)) return none;
        lo -= SLACK;
        hi += SLACK;
        float a = lo-(float)s.offset, b = hi-(float)s.offset;
        if (lo <= 0.f && hi >= 0.f) { a = fminf(a,0.f); b = fmaxf(b,0.f); }     // 0 stays 0 (mix)
        Range out = {fmaxf(a,(float)s.minimum), fmaxf(b,(float)s.minimum), true};
        return out;
    }
};

struct Direction {
    double sp, cp, l1, sa, ca;
    // degrees, the longitude not wrapped
    __device__ double2 point(double d) const {
        double sd, cd;
        sincos(d/EARTH, &sd, &cd);
        double sp2 = sp*cd + cp*sd*ca;
        return make_double2(asin(fmax(-1., fmin(1., sp2))) / DEG, (l1 + atan2(sa*sd*cp, cd-sp*sp2)) / DEG);
    }
    // latitude and the change in longitude, radians
    __device__ float2 rough(float d) const {
        float sd, cd, p = (float)sp, q = (float)cp;
        sincosf(d/(float)EARTH, &sd, &cd);
        float sp2 = p*cd + q*sd*(float)ca;
        return make_float2(asinf(fmaxf(-1.f,fminf(1.f,sp2))), atan2f((float)sa*sd*q, cd-p*sp2));
    }
    __device__ Range over(const Judge &judge, float2 a, float2 b, bool near) const {
        return judge.over((fminf(a.x,b.x)-(double)PAD)/DEG, (fmaxf(a.x,b.x)+(double)PAD)/DEG,
                          (l1+fminf(a.y,b.y)-PAD)/DEG, (l1+fmaxf(a.y,b.y)+PAD)/DEG, near);
    }
};
__device__ double land(const Surface &surface, double2 at, double d) {
    double lon = at.y + 180.;
    if (lon < 0.) lon += 360.;
    if (lon >= 360.) lon -= 360.;
    return surface.at(at.x, lon-180., d);
}

// A short stretch of a great circle as a cubic through four of its points, in Newton's form. Over 2.5 km it is off by
// (d/R)^4 / 1944 times the fourth derivative: rounding, to 65 degrees of latitude.
struct Cubic {
    double2 c[4];
    __device__ void prepare() {
        double2 f0=c[0], f1=c[1], f2=c[2], f3=c[3];
        c[1] = make_double2(3.*(f1.x-f0.x), 3.*(f1.y-f0.y));
        c[2] = make_double2(4.5*((f2.x-f1.x)-(f1.x-f0.x)), 4.5*((f2.y-f1.y)-(f1.y-f0.y)));
        c[3] = make_double2(4.5*(((f3.x-f2.x)-(f2.x-f1.x))-((f2.x-f1.x)-(f1.x-f0.x))),
                            4.5*(((f3.y-f2.y)-(f2.y-f1.y))-((f2.y-f1.y)-(f1.y-f0.y))));
    }
    __device__ double2 at(double t) const {
        double u = t-1./3., v = t-2./3.;
        return make_double2(c[0].x + t*(c[1].x + u*(c[2].x + v*c[3].x)),
                            c[0].y + t*(c[1].y + u*(c[2].y + v*c[3].y)));
    }
};

// Stable maximum, preferring earlier samples to equal later ones.
__device__ void take(double x, int i, double &best, int &index) {
    if (x > best || (x == best && i < index)) { best = x; index = i; }
}
// The warp's, given to every lane.
__device__ int winner(double &best, int index) {
    for (int step=16; step; step>>=1) {
        double v = __shfl_down_sync(0xffffffff, best, step);
        int i = __shfl_down_sync(0xffffffff, index, step);
        take(v, i, best, index);
    }
    best = __shfl_sync(0xffffffff, best, 0);
    return __shfl_sync(0xffffffff, index, 0);
}
// The highest angle, the earliest sample that has it, and the highest at any other distance.
struct Best {
    double v, d, second;
    int i;
    __device__ void clear() { v = second = NONE; d = -1.; i = NO_INDEX; }
    __device__ void take(double x, double at, int k) {
        if (x > v || (x == v && k < i)) {
            if (at != d) second = v;
            v = x; d = at; i = k;
        } else if (at != d && x > second) second = x;
    }
    __device__ void reduce() {
        for (int step=16; step; step>>=1) {
            double x = __shfl_down_sync(0xffffffff, v, step), at = __shfl_down_sync(0xffffffff, d, step);
            double other = __shfl_down_sync(0xffffffff, second, step);
            int k = __shfl_down_sync(0xffffffff, i, step);
            // lanes past the end repeat themselves: the same distance, so nothing changes
            if (threadIdx.x%32 + step < 32) {
                take(x, at, k);
                second = fmax(second, other);
            }
        }
        v = __shfl_sync(0xffffffff, v, 0);
        second = __shfl_sync(0xffffffff, second, 0);
        i = __shfl_sync(0xffffffff, i, 0);
    }
    __device__ bool tied() const { return v-second < NEAR_TIE; }
};
__device__ float warp_max(float v) {
    for (int step=16; step; step>>=1) v = fmaxf(v, __shfl_xor_sync(0xffffffff, v, step));
    return v;
}

// The samples read, in the order of their steps and then of the windows. Their single-precision copies find the few
// that can be the highest for a coefficient; only those are compared in double precision.
struct Samples {
    double *rise, *h, *dist;
    float *frise, *fdist;
    __device__ void put(int i, double d, double height, double eye) const {
        double x = (height-eye)/d;
        dist[i] = d; h[i] = height; rise[i] = x;
        frise[i] = (float)x; fdist[i] = (float)d;
    }
    __device__ Best highest(int count, double coef) const {
        float top = -INFINITY, c = (float)coef;
        for (int i=threadIdx.x%32; i<count; i+=32) top = fmaxf(top, frise[i]-fdist[i]*c);
        top = warp_max(top);
        // over the rounding of two copies, a product and a difference, and over NEAR_TIE
        top -= 5e-7f*(fabsf(top)+.05f);
        Best best;
        best.clear();
        for (int i=threadIdx.x%32; i<count; i+=32)
            if (frise[i]-fdist[i]*c >= top) best.take(rise[i]-dist[i]*coef, dist[i], i);
        best.reduce();
        return best;
    }
};

// runs[nr+1]: where each run of steps starts. run_of[n]: the run of each step.
// quick: rays stay under 65 degrees of latitude, so runs can be judged and positions interpolated.
extern "C" __global__ void trace(const double *spots, const double *az, const double *ds,
        const double *cfg, const Tile *tiles, unsigned *missing, const int *runs, const int *run_of,
        const float2 *const *squares_of, double *out, int nt, int na, int n, int nr, int refine, int nk, int stride,
        int quick, int bytes, char *workspace, int firstRay) {
    // Everything as long as the ray is in global memory, `bytes` a block. In shared memory only one block fits on a
    // processor at a time, and it mostly waits: twice as slow.
    int capacity = n + (refine ? (nk ? 15 : 3)*81 : 0);
    Cubic *paths = (Cubic*)(workspace + (long long)blockIdx.x*bytes);
    float4 *probe = (float4*)(paths + max(nr,15));     // run: angle's rise at a probe (lowest, highest), its distance
    double *rise = (double*)(probe + nr), *h = rise + capacity, *dist = h + capacity;
    double *peak = dist + capacity;                    // sample read: its angle if a local maximum
    float *frise = (float*)(peak + n), *fdist = frise + capacity;
    float *lowest = fdist + capacity;                  // run: lowest height it can have
    int *slot = (int*)(lowest + nr);                   // run: its first sample's place among those read, or -1
    int *order = slot + nr;                            // run: its place among the runs read
    int *step = order + nr;                            // sample read: its step
    Samples samples = {rise, h, dist, frise, fdist};
    __shared__ int centres[15], selected[24], length, uncertain, count, again, chosen[8];
    __shared__ float seen[24], third;
    __shared__ double far, low, low_at;
    int id = threadIdx.x, lane = id%32, warp = id/32, threads = blockDim.x;
    if (!id) uncertain = 0;
    int a = firstRay + blockIdx.x;
    const double *obs = spots + (a/na)*3;
    double eye = obs[2];
    double *row = out + (long long)a*stride;
    Direction dir;
    sincos(obs[0]*DEG, &dir.sp, &dir.cp);
    sincos(az[a%na]*DEG, &dir.sa, &dir.ca);
    dir.l1 = obs[1]*DEG;
    Surface surface = {tiles,nt,missing,cfg[0],cfg[1],1./cfg[1],1./cfg[2],cfg[3],cfg[4]};
    Judge judge = {surface, squares_of};

    // ---- which runs to read
    if (quick) {
        for (int r=id; r<nr; r+=threads) {
            int mid = (runs[r]+runs[r+1])/2;
            float d = (float)ds[mid];
            float2 p = dir.rough(d);
            Range at = dir.over(judge, p, p, ds[mid]<=surface.within);
            probe[r] = make_float4((at.lo-(float)eye)/d, (at.hi-(float)eye)/d, d, 0.f);
        }
        __syncthreads();
        for (int k=warp; k<=nk; k+=threads/32) {
            float v = -INFINITY, c = (float)cfg[6+k];
            for (int r=lane; r<nr; r+=32) v = fmaxf(v, probe[r].x-probe[r].z*c);
            v = warp_max(v);
            if (!lane) seen[k] = v;
        }
        // A probe surely above both its neighbours has a local maximum between them at least as high as itself, and
        // no two such maxima are the same: the third highest is under the third highest peak.
        if (!id) third = refine ? -INFINITY : INFINITY;
        __syncthreads();
        if (refine && !warp) {
            float c = (float)cfg[6];
            float top = INFINITY;
            for (int k=0; k<3; ++k) {
                float v = -INFINITY;
                for (int r=max(lane,0); r<nr-1; r+=32) {
                    if (!r) continue;
                    float x = probe[r].x-probe[r].z*c;
                    if (x >= probe[r-1].y-probe[r-1].z*c && x >= probe[r+1].y-probe[r+1].z*c && x < top) v = fmaxf(v,x);
                }
                top = warp_max(v);
            }
            if (!lane) third = top;
        }
        __syncthreads();
    }
    for (int r=id; r<nr; r+=threads) {
        slot[r] = 0;
        lowest[r] = -INFINITY;
        if (!quick) continue;
        int i = runs[r], j = runs[r+1]-1;
        float d0 = (float)ds[i], d1 = (float)ds[j];
        Range over = dir.over(judge, dir.rough(d0), dir.rough(d1), ds[i]<=surface.within);
        if (!over.known) continue;
        lowest[r] = over.lo;
        float climb = over.hi-(float)eye, top = climb/(climb>0.f ? d0 : d1);
        bool hidden = top-d0*(float)cfg[6] < third;
        for (int k=0; k<=nk && hidden; ++k) hidden = top-d0*(float)cfg[6+k] < seen[k];
        if (hidden) slot[r] = -1;
    }
    __syncthreads();
    __shared__ int nread;
    if (!id) {
        count = nread = 0;
        for (int r=0; r<nr; ++r) if (slot[r] >= 0) {
            slot[r] = count;
            order[r] = nread++;
            count += runs[r+1]-runs[r];
        }
    }
    __syncthreads();
    for (int r=id; r<nr; r+=threads) if (slot[r] >= 0)
        for (int s=runs[r]; s<runs[r+1]; ++s) step[slot[r]+s-runs[r]] = s;

    // ---- the steps read, exactly
    if (quick) {
        for (int k=id; k<nr*4; k+=threads) if (slot[k/4] >= 0) {
            int r = k/4;
            double d0 = ds[runs[r]], d1 = ds[runs[r+1]-1];
            paths[order[r]].c[k%4] = dir.point(d0+(d1-d0)*((k%4)*(1./3.)));
        }
        __syncthreads();
        for (int k=id; k<nread; k+=threads) paths[k].prepare();
    }
    __syncthreads();
    int m = count;
    for (int i=id; i<m; i+=threads) {
        int s = step[i], r = run_of[s];
        double d = ds[s];
        double2 at;
        if (quick) {
            double d0 = ds[runs[r]], d1 = ds[runs[r+1]-1];
            at = paths[order[r]].at(d1>d0 ? (d-d0)/(d1-d0) : 0.);
        } else at = dir.point(d);
        samples.put(i, d, land(surface, at, d), eye);
    }
    __syncthreads();

    // ---- windows around the crests
    int extra = 0;
    if (refine && n>=3) {
        for (int i=id; i<m; i+=threads) {
            int s = step[i];
            double v = rise[i]-dist[i]*cfg[6];
            // a run that was skipped is lower than the peaks
            if (s && s<n-1 && ((i && step[i-1]==s-1 && v<rise[i-1]-dist[i-1]*cfg[6]) ||
                               (i<m-1 && step[i+1]==s+1 && v<rise[i+1]-dist[i+1]*cfg[6]))) v = NONE;
            peak[i] = v;
        }
        __syncthreads();
        if (warp==0) {
            double last = 0.;
            for (int k=0; k<4; ++k) {
                double best = NONE;
                int index = NO_INDEX;
                for (int i=lane; i<m; i+=32) {
                    int s = step[i];
                    if ((k>0 && centres[0]==s) || (k>1 && centres[1]==s) || (k>2 && centres[2]==s)) continue;
                    take(peak[i], s, best, index);
                }
                int ix = winner(best, index);
                if (k<3) { if (!lane) centres[k] = ix; }
                else if (!lane && best>NONE && last-best<NEAR_TIE) atomicExch(&uncertain,1);
                last = best;
                __syncwarp();
            }
        }
        if (nk && (warp==1 || warp==2)) {
            int j = warp==1 ? 0 : 11;
            Best b = samples.highest(m, cfg[7+2*j]);
            if (!lane) { centres[3+j] = step[b.i]; if (b.tied()) atomicExch(&uncertain,1); }
        }
        __syncthreads();
        // Identical endpoint winners also maximize every intermediate coefficient.
        if (nk && centres[3]!=centres[14]) {
            for (int j=warp+1; j<11; j+=threads/32) {
                Best b = samples.highest(m, cfg[7+j*2]);
                if (!lane) { centres[3+j] = step[b.i]; if (b.tied()) atomicExch(&uncertain,1); }
            }
        }
        __syncthreads();
        if (!id) {
            length = 0;
            int found = !nk ? 3 : centres[3]==centres[14] ? 4 : 15;
            for (int i=0; i<found; ++i) {
                int v = centres[i], j = 0;
                while (j<length && centres[j]<v) ++j;
                if (j<length && centres[j]==v) continue;
                for (int b=length; b>j; --b) centres[b] = centres[b-1];
                centres[j] = v;
                ++length;
            }
        }
        __syncthreads();
        extra = length*81;
        if (quick) {
            for (int k=id; k<length*4; k+=threads) {
                int c = centres[k/4];
                double lo = ds[max(0,c-2)], hi = ds[min(n-1,c+2)];
                paths[k/4].c[k%4] = dir.point(lo+(hi-lo)*((k%4)*(1./3.)));
            }
            __syncthreads();
            if (id < length) paths[id].prepare();
            __syncthreads();
        }
        for (int i=id; i<extra; i+=threads) {
            int c = centres[i/81], t = i%81;
            double lo = ds[max(0,c-2)], hi = ds[min(n-1,c+2)];
            double f = t==80 ? 1. : t*(1./80.), d = lo + (hi-lo)*f;
            samples.put(m+i, d, land(surface, quick ? paths[i/81].at(f) : dir.point(d), d), eye);
        }
        __syncthreads();
    }

    // ---- the crests, for each coefficient
    if (warp==0 || (nk && (warp==1 || warp==2))) {
        int k = warp==2 ? nk : warp;
        Best b = samples.highest(m+extra, cfg[6+k]);
        if (!lane) { selected[k] = b.i; if (b.tied()) atomicExch(&uncertain,1); }
    }
    __syncthreads();
    if (nk && selected[1]!=selected[nk]) {
        for (int k=warp+2; k<nk; k+=threads/32) {
            Best b = samples.highest(m+extra, cfg[6+k]);
            if (!lane) { selected[k] = b.i; if (b.tied()) atomicExch(&uncertain,1); }
        }
    }
    __syncthreads();
    if (!id) {
        int main = selected[0];
        double d0 = dist[main];
        row[0] = rise[main]-d0*cfg[6];
        row[1] = far = d0;
        row[2] = h[main];
        int next = 5;
        int kinds = nk && selected[1]==selected[nk] ? 1 : nk;
        for (int j=1; j<=kinds; ++j) {
            int ix = selected[j];
            double d = dist[ix];
            if (fabs(d-d0)<=2.*fmax(.004*d0,15.) || h[ix]<=surface.minimum) continue;
            bool duplicate = false;
            for (int k=5; k<next; k+=2) if (row[k]==d && row[k+1]==h[ix]) duplicate=true;
            if (!duplicate) {
                row[next++] = d;
                row[next++] = h[ix];
                far = fmax(d,far);
            }
        }
    }
    __syncthreads();

    // ---- the lowest height out to the farthest of them
    if (nk) {
        if (!warp) {
            double best = NONE;
            int index = NO_INDEX;
            for (int i=lane; i<m && dist[i]<=far; i+=32) take(-h[i], i, best, index);
            int ix = winner(best, index);
            // none if the farthest is in a window just before the first run read
            bool any = ix != NO_INDEX;
            if (any && h[ix] > surface.minimum)
                for (int i=lane; i<m && dist[i]<=far; i+=32)
                    if (i!=ix && h[i]-h[ix]<1e-7) atomicExch(&uncertain,1);
            if (!lane) { low = any ? h[ix] : 1e300; low_at = any ? dist[ix] : 0.; }
        }
        __syncthreads();
        // then the skipped runs that could go lower, eight at a time, the lowest first
        while (quick) {
            if (!id) {
                again = 0;
                for (int r=0; r<nr && ds[runs[r]]<=far; ++r) {
                    if (slot[r] != -1 || lowest[r] >= (float)low) continue;
                    int j = again<8 ? again++ : 8;
                    while (j>0 && lowest[r]<lowest[chosen[j-1]]) { if (j<8) chosen[j] = chosen[j-1]; --j; }
                    if (j<8) chosen[j] = r;
                }
            }
            __syncthreads();
            int number = again;
            if (!number) break;
            double best = NONE;
            int index = NO_INDEX;
            for (int k=id; k<number*16; k+=threads) {
                int r = chosen[k/16], s = runs[r]+k%16;
                if (s < runs[r+1] && ds[s] <= far) take(-land(surface, dir.point(ds[s]), ds[s]), s, best, index);
            }
            double mine = best;
            int own = index;
            int ix = winner(best, index);
            __syncthreads();
            for (int w=0; w<threads/32; ++w) {
                if (w==warp && !lane && ix!=NO_INDEX) {
                    if (fabs(-best-low)<1e-7 && low>surface.minimum) uncertain = 1;
                    if (-best < low) { low = -best; low_at = ds[ix]; }
                }
                __syncthreads();
            }
            if (own!=NO_INDEX && ds[own]!=low_at && -mine-low<1e-7 && low>surface.minimum) atomicExch(&uncertain,1);
            if (!id) for (int k=0; k<number; ++k) slot[chosen[k]] = -2;
            __syncthreads();
        }
        if (!id) { row[3] = low_at; row[4] = low; }
    }
    __syncthreads();
    if (!id && uncertain) row[3] = -1.;
}
