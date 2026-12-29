// One block per (observer, azimuth). Compiled together with heights.cu, without FMA.
constexpr double EARTH = 6371008.8;
constexpr double DEG = 0.017453292519943295;
constexpr int NO_INDEX = 0x7fffffff;
struct Surface {
    const Tile *tiles;
    int nt;
    unsigned *missing;
    double within, deg, step, offset, minimum;

    __device__ double at(double lat, double lon, double d) const {
        double h = 0.;
        for (int fine = 0; fine <= (d <= within); ++fine) {
            int i = (int)floor(fine ? lat / deg + 1e-9 : lat);
            int j = (int)floor(fine ? lon / deg + 1e-9 : lon);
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
                double v = mix(t, (i*deg+deg-lat)/step, (lon-j*deg)/step, offset);
                if (isfinite(v)) h = v;
            } else h = mix(t, (i+1.-lat)*(t.n-1), (lon-j)*(t.n-1), offset);
        }
        return h < minimum ? minimum : h;
    }
};

struct Direction {
    double sp, cp, l1, sa, ca;
    __device__ double height(const Surface &surface, double d) const {
        double sd, cd;
        sincos(d/EARTH, &sd, &cd);
        double sp2 = sp*cd + cp*sd*ca;
        double lat = asin(fmax(-1., fmin(1., sp2))) / DEG;
        double lon = (l1 + atan2(sa*sd*cp, cd-sp*sp2)) / DEG + 180.;
        if (lon < 0.) lon += 360.;
        if (lon >= 360.) lon -= 360.;
        return surface.at(lat, lon-180., d);
    }
};

// Stable maximum, preferring earlier fixed samples to equal refined samples.
__device__ void take(double x, int i, double &best, int &index) {
    if (x > best || (x == best && i < index)) { best = x; index = i; }
}
__device__ int winner(double best, int index) {
    for (int step=16; step; step>>=1) {
        double v = __shfl_down_sync(0xffffffff, best, step);
        int i = __shfl_down_sync(0xffffffff, index, step);
        take(v, i, best, index);
    }
    return __shfl_sync(0xffffffff, index, 0);
}
__device__ int highest(const double *rise, const double *ds, const double *nearby,
                       int n, int extra, double coef) {
    double best = -1e300;
    int index = NO_INDEX;
    for (int i=threadIdx.x%32; i<n+extra; i+=32) {
        double d = i<n ? ds[i] : nearby[i-n];
        take(rise[i] - d*coef, i, best, index);
    }
    return winner(best, index);
}

extern "C" __global__ void trace(const double *spots, const double *az, const double *ds,
        const double *cfg, const Tile *tiles, unsigned *missing, double *out,
        int nt, int na, int n, int refine, int nk, int stride,
        double *workspace, int firstRay) {
    // Only the storage location changes for long rays. Keep the entire ray
    // together so peaks and tie order are independent of the launch size.
    extern __shared__ double shared[];
    int capacity = n + (refine ? (nk ? 15 : 3)*81 : 0);
    double *rise = workspace ? workspace + (long long)blockIdx.x*(3LL*capacity-n) : shared;
    double *h = rise + capacity;
    double *nearby = h + capacity;
    __shared__ int centres[15], selected[24], length, uncertain;
    if (!threadIdx.x) uncertain = 0;
    __shared__ double far;
    int a = firstRay + blockIdx.x, lane = threadIdx.x%32, warp = threadIdx.x/32;
    const double *obs = spots + (a/na)*3;
    double eye = obs[2], reff = cfg[5];
    double *row = out + (long long)a*stride;
    Direction dir;
    sincos(obs[0]*DEG, &dir.sp, &dir.cp);
    sincos(az[a%na]*DEG, &dir.sa, &dir.ca);
    dir.l1 = obs[1]*DEG;
    Surface surface = {tiles,nt,missing,cfg[0],cfg[1],cfg[2],cfg[3],cfg[4]};
    for (int i=threadIdx.x; i<n; i+=blockDim.x) {
        h[i] = dir.height(surface, ds[i]);
        rise[i] = (h[i]-eye)/ds[i];
    }
    __syncthreads();
    int extra = 0;
    if (refine && n>=3) {
        if (warp==0) {
            for (int k=0; k<3; ++k) {
                double best = -1e300;
                int index = NO_INDEX;
                for (int i=lane; i<n; i+=32) {
                    if ((k>0 && centres[0]==i) || (k>1 && centres[1]==i)) continue;
                    double v = rise[i] - ds[i]/(2.*reff);
                    if (i && i<n-1 && (v<rise[i-1]-ds[i-1]/(2.*reff) ||
                                        v<rise[i+1]-ds[i+1]/(2.*reff))) v = -1e300;
                    take(v, i, best, index);
                }
                int ix = winner(best, index);
                if (!lane) centres[k] = ix;
                __syncwarp();
            }
        }
        if (nk && (warp==1 || warp==2)) {
            int j = warp==1 ? 0 : 11;
            int ix = highest(rise, ds, nearby, n, 0, cfg[7+2*j]);
            if (!lane) centres[3+j] = ix;
        }
        __syncthreads();
        // Identical endpoint winners also maximize every intermediate coefficient.
        if (nk && centres[3]!=centres[14]) {
            for (int j=warp+1; j<11; j+=blockDim.x/32) {
                int ix = highest(rise, ds, nearby, n, 0, cfg[7+j*2]);
                if (!lane) centres[3+j] = ix;
            }
        }
        __syncthreads();
        if (!threadIdx.x) {
            length = 0;
            int count = !nk ? 3 : centres[3]==centres[14] ? 4 : 15;
            for (int i=0; i<count; ++i) {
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
        for (int i=threadIdx.x; i<extra; i+=blockDim.x) {
            int c = centres[i/81], t = i%81;
            double lo = ds[max(0,c-2)], hi = ds[min(n-1,c+2)];
            double d = lo + (hi-lo)*(t==80 ? 1. : t*(1./80.));
            nearby[i] = d;
            h[n+i] = dir.height(surface, d);
            rise[n+i] = (h[n+i]-eye)/d;
        }
        __syncthreads();
    }
    if (warp==0 || (nk && (warp==1 || warp==2))) {
        int k = warp==2 ? nk : warp;
        int ix = highest(rise, ds, nearby, n, extra, cfg[6+k]);
        if (!lane) selected[k] = ix;
    }
    __syncthreads();
    if (nk && selected[1]!=selected[nk]) {
        for (int k=warp+2; k<nk; k+=blockDim.x/32) {
            int ix = highest(rise, ds, nearby, n, extra, cfg[6+k]);
            if (!lane) selected[k] = ix;
        }
    }
    __syncthreads();
    if (!threadIdx.x) {
        int main = selected[0];
        double d0 = main<n ? ds[main] : nearby[main-n];
        row[0] = rise[main]-d0*cfg[6];
        row[1] = far = d0;
        row[2] = h[main];
        int next = 5;
        int count = nk && selected[1]==selected[nk] ? 1 : nk;
        for (int j=1; j<=count; ++j) {
            int ix = selected[j];
            double d = ix<n ? ds[ix] : nearby[ix-n];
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
    if (!warp && nk) {
        double best = -1e300;
        int index = NO_INDEX;
        for (int i=lane; i<n && ds[i]<=far; i+=32) take(-h[i], i, best, index);
        int ix = winner(best, index);
        if (h[ix] > surface.minimum) {
            for (int i=lane; i<n && ds[i]<=far; i+=32)
                if (i!=ix && h[i]-h[ix]<1e-7) atomicExch(&uncertain,1);
        }
        if (!lane) { row[3] = ds[ix]; row[4] = h[ix]; }
    }
    // Revisit near ties on the CPU, including adjacent windows representing
    // the same physical location by slightly different double distances.
    if (warp) {
        int count = nk && selected[1]==selected[nk] ? 2 : nk;
        for (int j=warp-1; j<=count; j+=blockDim.x/32-1) {
            int k = (j==2 && count==2) ? nk : j;
            int ix = selected[k];
            double d0 = ix<n ? ds[ix] : nearby[ix-n];
            double value = rise[ix] - d0*cfg[6+k];
            bool tied = false;
            for (int i=lane; i<n+extra; i+=32) {
                double d = i<n ? ds[i] : nearby[i-n];
                tied |= (d!=d0 && value-(rise[i]-d*cfg[6+k]) < 1e-12);
            }
            if (__any_sync(0xffffffff,tied) && !lane) atomicExch(&uncertain,1);
        }
    }
    __syncthreads();
    if (!threadIdx.x && uncertain) row[3] = -1.;
}
