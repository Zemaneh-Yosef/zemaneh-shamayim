struct Tile {
    int kind, i, j, n, dtype;
    const void *data;
};

__device__ double sample(const Tile &t, int k) {
    return t.dtype ? ((const float*)t.data)[k] : ((const short*)t.data)[k];
}

__device__ double mix(const Tile &t, double r, double c, double offset) {
    int i = min(max((int)r, 0), t.n - 2);
    int j = min(max((int)c, 0), t.n - 2);
    double fy = r - i, fx = c - j;
    int k = i * t.n + j;
    // Preserve Rust's evaluation order. Compile with --fmad=false.
    double h = sample(t,k) * (1.0-fy) * (1.0-fx) + sample(t,k+1) * (1.0-fy) * fx
             + sample(t,k+t.n) * fy * (1.0-fx) + sample(t,k+t.n+1) * fy * fx;
    return h == 0.0 ? 0.0 : h - offset;
}

extern "C" __global__ void heights(const double2 *xy, const double *ds, const Tile *tiles,
                                   double *out, int count, int n, int nt, double within,
                                   double deg, double step, double offset, double minimum) {
    int k = blockIdx.x * blockDim.x + threadIdx.x;
    if (k >= count) return;
    double lat = xy[k].x, lon = xy[k].y;
    for (int fine = ds[k % n] <= within; fine >= 0; --fine) {
        double i = floor(fine ? lat / deg + 1e-9 : lat);
        double j = floor(fine ? lon / deg + 1e-9 : lon);
        int q = 0;
        while (q < nt && (tiles[q].kind != fine || tiles[q].i != i || tiles[q].j != j)) ++q;
        if (q == nt) break;
        const Tile &t = tiles[q];
        double h = 0.0;
        if (fine) {
            if (!t.data) continue;
            h = mix(t, (i * deg + deg - lat) / step, (lon - j * deg) / step, offset);
            if (!isfinite(h)) continue;
        } else if (t.data) {
            h = mix(t, (i + 1.0 - lat) * (t.n-1), (lon - j) * (t.n-1), offset);
        }
        out[k] = h < minimum ? minimum : h;
        return;
    }
    out[k] = nan("");  // Tile discovery disagreed. Retry this batch on CPU.
}
