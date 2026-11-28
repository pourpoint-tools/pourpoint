# Consolidated Benchmark & Parity Report — Pourpoint `v0.5.0` vs `v0.6.0rc1`

- **Vision:** [Pourpoint 0.6.0 release candidate and benchmark report](../visions/2026-11-28-pourpoint-0-6-0-release-candidate-and-benchmark-report.md)
- **Overhaul vision:** [Pourpoint 0.6.0 correctness, performance, and API overhaul](../visions/2026-11-28-pourpoint-0-6-0-correctness-performance-and-api-overhaul.md)
- **Issue & delivery:** `#238`, [PR #240](https://github.com/pourpoint-tools/pourpoint/pull/240), prerelease [`v0.6.0rc1`](https://github.com/pourpoint-tools/pourpoint/releases/tag/v0.6.0rc1)
- **Harness & machine-readable receipts:** [`v0-6-0rc1-benchmarks/`](v0-6-0rc1-benchmarks/) (`workloads.json`, `worker.py`, `compare_outputs.py`, `run_benchmarks.py`, and `results/*.json`)

> [!IMPORTANT]
> Stable `v0.6.0` is **not** published as part of this work. External user testing of `pourpoint==0.6.0rc1` and maintainer review/approval of this report remain prerequisites for cutting stable `v0.6.0`.

---

## 1. Revisions, Environment, and Datasets

### Code Revisions & Package Environment

| Component | `v0.5.0` Baseline | `v0.6.0rc1` Release Candidate |
| --- | --- | --- |
| Git commit | `efed954b9f65e05ed975f4ef0c963df14fdedf1f` | `f2b28429d4855c084a1e731881bc98c2ddec4c04` |
| Python | `3.13.14` (`Clang 22.1.3`) | `3.13.14` (`Clang 22.1.3`) |
| Key dependencies | `numpy 2.5.3`, `pyarrow 25.0.1`, `shapely 2.2.0`, `pyproj 3.8.0`, `rasterio 1.5.2`, `obstore 0.11.1`, `fsspec 2026.9.0` | Identical locked dependency versions |

### Host Resources vs. 16 GB Laptop Design Envelope

- **Measurement host:** Apple M4 Max (`16` CPUs), **`64.0 GiB`** (`68,719,476,736` bytes) physical RAM, `macOS-15.7.3-arm64`.
- **Design target:** **16 GB laptop suitability** (leaving headroom for OS and normal applications). Every single-target and batch workload in this matrix was evaluated by actual process peak RSS (`resource.getrusage(RUSAGE_SELF).ru_maxrss`, reported natively in bytes on macOS and converted to MiB using $1\text{ MiB} = 2^{20}\text{ B}$) and Python heap allocation peaks (`tracemalloc`).

### Live-Verified HFX 0.4.0 Datasets & Limitations

| Dataset | Location | Live-Verified `manifest.json` SHA-256 | Supported Scope & Caveats |
| --- | --- | --- | --- |
| **TDX Hydro** | `s3://pourpoint-hfx/tdx/hfx-0.4.0/NGA-TDX-Hydro-20230126-full62-20261121/` | `787ccdd094764c0a4d8724e4bb2cc9a06ca6c5a48996a3ae01da3b0866b16e8c` | Vector-only `level=0` (`catchments`, `rivers`; no `river_nodes`, no rasters). Declares `completeness="partial"` with `upstream_boundary_cuts` ([HFX #289](https://github.com/pourpoint-tools/hfx/issues/289#issuecomment-7062414732)); all benchmark targets verified `coverage.status == "complete"` under strict `allow_incomplete=False`. |
| **GRIT v1.0** | `https://basin-delineations-public.upstream.tech/grit/hfx-v0.4.0/` | `156c4c535e1cf60cbcae1742413ef17de045d8471157efd6ac5ef34a667175be` | `catchments` levels 1–2 (`completeness="complete"`), `rivers`, `river_nodes`, external `EPSG:8857` GRASS COGs. **Limitation:** GRIT v1.0 raster-merge flow-direction loops ([HFX #269](https://github.com/pourpoint-tools/hfx/issues/269#issuecomment-7104717277)) can leave refinement holes; whole-subbasin (`refine=False`) and raster-refinement (`refine=True`) suites are benchmarked separately. |
| **MERIT Hydro** *(optional sample)* | `s3://pourpoint-hfx/merit/hfx-0.4.0/merit-hydro-v1.0.1-basins-v1.0-bugfix1-20261118-connectivity-candidate/` | `9d3d48af7fe6f1dbd9661621cba307d662e6a35eee65f7de3911a6c31edecb2d` | `level=0` (`completeness="partial"`, same-bucket `EPSG:4326` MERIT rasters). Some closures are incomplete ([HFX #292](https://github.com/pourpoint-tools/hfx/issues/292); confirmed live on Danube at Ulm); sample uses a verified complete-coverage alpine basin without relaxing safeguards. |

---

## 2. Measurement Methodology & Boundaries

Each revision ran in its own isolated virtual environment (`v0.5.0` vs `0.6.0rc1`) and isolated subprocesses per phase:

1. **Full end-to-end single-target workflow:**
   `HydroFabric(..., cache=True, cache_dir=...)` → `select_rivers(nearby box)` *(omitted when `snap_radius_m=null`)* → `snap` → `delineate` → `select_rivers(watershed)` → `QGISBundle.write` (including `add_result`, `add_vector("rivers", ...)`, and `add_vector("requested_point", ...)`).
   - Controlled API comparison: explicit `cache=True` is passed to both versions. For watershed river selection, `v0.5.0` receives `delineation.geometry` while `0.6.0rc1` receives `delineation` directly (verifying composable result reuse).
   - Default cache check (`default_cache_check` in `results/timings.json`) separately verifies that `HydroFabric(url)` defaults to persistent caching (`cache=True`) on remote sources in both versions, while `0.6.0rc1`'s `cache="auto"` disables disk caching on local paths (`ValueError: offline access requires cache=True` on an empty local dir vs `ValueError: offline cache missing JSON snapshot for manifest.json` in `v0.5.0`).
2. **Cache lifecycle phases:**
   - `cold`: fresh empty application `cache_dir` (1 run). Note: a fresh local application cache is **not** a cold OS page cache or cold CDN/object-store edge cache.
   - `warm_online`: new subprocess reopening the populated cache with `offline=False` (`reopen` first query including lazy index/bounds/header preparation, followed by `3` same-reader repeats reporting median, min, and max).
   - `warm_offline`: new subprocess reopening the populated cache with `offline=True` (asserting `fabric.stats.requests == 0`), reporting `reopen` and `3` same-reader repeats.
3. **Separated instrumentation:** `tracemalloc` (`alloc` mode: single `warm_offline` reopen subprocess) and `cProfile` (`profile` mode on `0.6.0rc1` `warm_offline` reopen) ran in separate subprocesses so instrumentation overhead never distorted timings. In the single-target summary tables below, the `warm_offline repeat (med)` row shows both `tracemalloc` peak MiB and that single-reopen `alloc` subprocess's peak RSS (which can be lower than the `warm_offline reopen` timing subprocess because the timing subprocess runs `reopen` + `3` repeats consecutively). Parity outputs (`witness` mode) ran untimed into `.worktrees/bench-scratch/` and temporary private witnesses were deleted after `results/parity.json` was generated.
4. **Disk & transfer metrics:** `requests`, `transferred_bytes`, and `cache_hit_bytes` come from `fabric.stats` deltas (payload bytes, not wire/TLS framing). Cache disk usage sums all `ranges.sqlite3`, `-wal`, and `-shm` files under `cache_dir` (`db_count=1` for TDX/MERIT, `db_count=2` for GRIT with external rasters). Across all cleanly closed runs, `-wal` and `-shm` checkpointed to `0` bytes on close.

---

## 3. Performance Results (`v0.5.0` vs `0.6.0rc1`)

### 3.1 TDX Hydro — Vector-Only Workflows (`level=0`, `refine=False`, `merge=True`)

#### Single-Target End-to-End Summary

| Workload (`subbasins` / `rivers`) | Phase | `v0.5.0` Time (s) | `0.6.0rc1` Time (s) | Speedup | `v0.5.0` → `0.6.0rc1` Peak RSS (MiB) | `v0.5.0` → `0.6.0rc1` `tracemalloc` (MiB) | `v0.5.0` → `0.6.0rc1` Requests / Xfer (MB) / Disk (MB) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| **`tdx_hillslope`** (`25` / `25`) | `cold` | 24.785 | **7.262** | **3.41×** | 1187.1 → 1166.0 | — | 150 → **73** / 73.86 → 72.66 / 74.17 → 72.87 |
| Chur Alps `(9.53, 46.85)` | `warm_online` reopen | 0.856 | **0.644** | 1.33× | 1136.8 → 1115.9 | — | 0 → 0 |
| | `warm_online` repeat (med) | 0.384 | **0.104** | **3.68×** | — | — | `[0.103, 0.105]` |
| | `warm_offline` reopen | 0.835 | **0.636** | 1.31× | 1154.6 → 1124.9 | — | 0 → 0 |
| | `warm_offline` repeat (med) | 0.359 | **0.101** | **3.56×** | 1104.9 → 1085.7 | 130.50 → 128.95 | `[0.100, 0.101]` |
| **`tdx_alpine_medium`** (`123` / `123`) | `cold` | 20.798 | **11.356** | **1.83×** | 1244.8 → 1239.5 | — | 307 → **113** / 83.09 → 81.89 / 83.63 → 82.16 |
| Rhone Brig `(7.99, 46.32)` | `warm_online` reopen | 1.465 | **0.880** | 1.66× | 1234.1 → 1184.5 | — | 0 → 0 |
| | `warm_online` repeat (med) | 0.998 | **0.340** | **2.93×** | — | — | `[0.340, 0.342]` |
| | `warm_offline` reopen | 1.454 | **0.880** | 1.65× | 1253.7 → 1201.7 | — | 0 → 0 |
| | `warm_offline` repeat (med) | 0.959 | **0.337** | **2.85×** | 1153.1 → 1124.8 | 130.21 → 129.09 | `[0.335, 0.341]` |
| **`tdx_mainstem_large`** (`4,026` / `4,027`→`4,028`) | `cold` | 96.813 | **29.195** | **3.32×** | 2094.2 → 2156.2 | — | 978 → **172** / 141.01 → 138.76 / 142.51 → 139.17 |
| Rhine Basel `(7.5890, 47.5596)` | `warm_online` reopen | 33.726 | **12.827** | **2.63×** | 2620.5 → 2861.2 | — | 0 → 0 |
| | `warm_online` repeat (med) | 34.152 | **11.942** | **2.86×** | — | — | `[11.899, 12.354]` |
| | `warm_offline` reopen | 34.352 | **13.219** | **2.60×** | 2775.5 → 2806.6 | — | 0 → 0 |
| | `warm_offline` repeat (med) | 34.139 | **12.825** | **2.66×** | 2028.3 → 2230.0 | 130.51 → 169.08 | `[12.689, 12.914]` |

#### TDX Stage Breakdown (`warm_offline` repeat median, seconds)

| Workload | Version | `select_nearby_rivers` | `snap` | `delineate` | `select_watershed_rivers` | `qgis_export` |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `tdx_hillslope` | `v0.5.0` → `0.6.0rc1` | 0.019 → **0.010** | 0.118 → **0.009** | 0.171 → **0.062** | 0.026 → **0.012** | 0.023 → **0.008** |
| `tdx_alpine_medium` | `v0.5.0` → `0.6.0rc1` | 0.021 → **0.011** | 0.249 → **0.013** | 0.491 → **0.257** | 0.111 → **0.041** | 0.088 → **0.016** |
| `tdx_mainstem_large` | `v0.5.0` → `0.6.0rc1` | 0.042 → **0.023** | 0.263 → **0.007** | 11.441 → 12.135 | 19.655 → **0.255** | 2.761 → **0.405** |

On `tdx_mainstem_large`, `0.6.0rc1` cuts `select_watershed_rivers` by **77×** (`19.655s → 0.255s`), `snap` by **40×** (`0.263s → 0.0066s`), `qgis_export` by **6.8×**, and `warm_offline` `cache_hit_bytes` from `394.1 MB` to `145.2 MB`. `delineate` remains `~11.2–12.1s` in both versions because `shapely.union_all` across 4,026 dense TDX `level=0` catchment polygons takes `10.78s` in GEOS (see Section 5).

#### TDX Heterogeneous 6-Target Batch (`25` to `5,809` subbasins, `snap_onto` shared nearby rivers)

| Mode | `v0.5.0` Total (s) | `0.6.0rc1` Total (s) | Speedup | `v0.5.0` → `0.6.0rc1` Peak RSS (MiB) | `v0.5.0` → `0.6.0rc1` Requests / Xfer (MB) |
| --- | ---: | ---: | ---: | ---: | --- |
| `cold` (`n_jobs=1`) | 127.321 | **73.160** | **1.74×** | 2660.8 → 2673.2 | 1801 → **415** / 226.71 → 222.37 |
| `cold` (`n_jobs=4`) | 94.087 | **38.329** | **2.45×** | 3921.5 → 4025.3 | 1804 → **430** / 354.36 → 350.50 |
| `warm_offline` (`n_jobs=1`) | 41.599 | **31.885** | **1.30×** | 2523.6 → 2598.8 | `cache_hit`: 1159.98 → **256.94** MB |
| `warm_offline` (`n_jobs=4`) | 60.043 | **14.198** | **4.23×** | 3841.9 → 4518.0 | `cache_hit`: 1289.96 → **395.03** MB |

Note that `v0.5.0` regressed from `41.60s` (`n_jobs=1`) to `60.04s` (`n_jobs=4`) on `warm_offline` due to static round-robin scheduling and global `_WORKSPACE` lock contention, whereas `0.6.0rc1` scales `31.88s → 14.20s` (**2.25×** parallel speedup) at `4.41 GiB` peak RSS across 4 concurrent large basins.

---

### 3.2 GRIT — Whole-Subbasin Vector Workflows (`refine=False`, `merge=True`)

#### Single-Target End-to-End Summary

| Workload (`subbasins` / `rivers` / `nodes`) | Phase | `v0.5.0` Time (s) | `0.6.0rc1` Time (s) | Speedup | `v0.5.0` → `0.6.0rc1` Peak RSS (MiB) | `v0.5.0` → `0.6.0rc1` `tracemalloc` (MiB) | `v0.5.0` → `0.6.0rc1` Requests / Xfer (MB) / Disk (MB) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| **`grit_vec_small`** (`25` / `25` / `26`) | `cold` | 53.203 | **28.843** | **1.84×** | 581.4 → 575.5 | — | 324 → **120** / 47.83 → 45.58 / 48.37 → 45.85 |
| Chur L2 `(9.53, 46.85)` | `warm_online` reopen | 0.328 | **0.250** | 1.31× | 588.5 → 558.8 | — | 0 → 0 |
| | `warm_online` repeat (med) | 0.159 | **0.060** | **2.64×** | — | — | `[0.060, 0.061]` |
| | `warm_offline` reopen | 0.290 | **0.243** | 1.19× | 568.5 → 574.1 | — | 0 → 0 |
| | `warm_offline` repeat (med) | 0.121 | **0.057** | **2.11×** | 531.5 → 515.8 | 35.29 → 39.23 | `[0.057, 0.061]` |
| **`grit_vec_medium`** (`424` / `4,818` / `4,809`) | `cold` | 94.613 | **44.898** | **2.11×** | 653.1 → 684.8 | — | 681 → **174** / 88.19 → 82.79 / 89.19 → 83.16 |
| Rhine Basel L1 `(7.5890, 47.5596)` | `warm_online` reopen | 5.296 | **0.627** | **8.44×** | 817.3 → 781.9 | — | 0 → 0 |
| | `warm_online` repeat (med) | 5.130 | **0.427** | **12.00×** | — | — | `[0.421, 0.432]` |
| | `warm_offline` reopen | 5.144 | **0.627** | **8.20×** | 778.5 → 724.2 | — | 0 → 0 |
| | `warm_offline` repeat (med) | 5.105 | **0.423** | **12.06×** | 611.2 → 640.1 | 35.29 → 54.05 | `[0.419, 0.424]` |
| **`grit_vec_large`** (`4,816` / `4,818` / `4,809`) | `cold` | 109.268 | **49.719** | **2.20×** | 707.0 → 757.7 | — | 761 → **210** / 95.17 → 89.77 / 96.27 → 90.21 |
| Rhine Basel L2 `(7.5890, 47.5596)` | `warm_online` reopen | 7.245 | **1.191** | **6.08×** | 881.0 → 888.1 | — | 0 → 0 |
| | `warm_online` repeat (med) | 6.736 | **0.915** | **7.37×** | — | — | `[0.912, 0.922]` |
| | `warm_offline` reopen | 10.300 | **1.180** | **8.73×** | 654.5 → 918.7 | — | 0 → 0 |
| | `warm_offline` repeat (med) | 10.017 | **0.915** | **10.94×** | 678.2 → 718.2 | 35.29 → 65.42 | `[0.907, 0.930]` |

#### GRIT Vector Stage Breakdown (`warm_offline` repeat median, seconds)

| Workload | Version | `select_nearby_rivers` | `snap` | `delineate` | `select_watershed_rivers` | `qgis_export` |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `grit_vec_small` | `v0.5.0` → `0.6.0rc1` | 0.023 → **0.011** | 0.010 → **0.001** | 0.038 → **0.027** | 0.021 → **0.012** | 0.030 → **0.008** |
| `grit_vec_medium` | `v0.5.0` → `0.6.0rc1` | 0.024 → **0.011** | 0.015 → **0.002** | 0.249 → **0.233** | 1.844 → **0.094** | 2.970 → **0.083** |
| `grit_vec_large` | `v0.5.0` → `0.6.0rc1` | 0.063 → **0.012** | 0.020 → **0.002** | 0.904 → **0.671** | 2.850 → **0.093** | 6.161 → **0.131** |

On `grit_vec_large` (4,816 subbasins, 4,818 rivers, 4,809 nodes), `0.6.0rc1` cuts `qgis_export` by **47.2×** (`6.161s → 0.1305s`), `select_watershed_rivers` by **30.5×** (`2.850s → 0.0934s`), and warm cache-hit reads by **4.8×** (`465.5 MB → 96.6 MB`), finishing the entire end-to-end delineation + river network + QGIS export in **0.915s** under **0.9 GiB** RSS.

#### GRIT Level-1 6-Target Batch (`1` to `424` subbasins, `refine=False`)

| Mode | `v0.5.0` Total (s) | `0.6.0rc1` Total (s) | Speedup | `v0.5.0` → `0.6.0rc1` Peak RSS (MiB) | `v0.5.0` → `0.6.0rc1` Requests / Xfer (MB) |
| --- | ---: | ---: | ---: | ---: | --- |
| `cold` (`n_jobs=1`) | 139.751 | **70.064** | **1.99×** | 745.3 → 576.5 | 1009 → **272** / 110.71 → 104.48 |
| `cold` (`n_jobs=4`) | 96.156 | **40.586** | **2.37×** | 1089.6 → 1030.2 | 1098 → **332** / 147.82 → 137.16 |
| `warm_offline` (`n_jobs=1`) | 2.413 | **0.996** | **2.42×** | 721.7 → 639.1 | `cache_hit`: 271.66 → **154.18** MB |
| `warm_offline` (`n_jobs=4`) | 3.085 | **0.711** | **4.34×** | 988.2 → 1050.0 | `cache_hit`: 304.08 → **190.60** MB |

---

### 3.3 GRIT — Raster Refinement Workflows (`refine=True`, `merge=True`)

> [!WARNING]
> **GRIT v1.0 dataset limitation ([HFX #269](https://github.com/pourpoint-tools/hfx/issues/269#issuecomment-7104717277)):** GRIT v1.0 drainage-direction rasters contain merge loops that trap upstream cells and understate contributing area (e.g., `grit_ref_medium` at `(1.83, 41.61)` resolves to only `1` contributing subbasin out of `39` selected subbasins). These benchmarks measure software regression and performance, not hydrologic correctness.

| Workload (`subs` / `rivers` / raster `H×W`) | Phase | `v0.5.0` Time (s) | `0.6.0rc1` Time (s) | Speedup | `v0.5.0` → `0.6.0rc1` Peak RSS (MiB) | `v0.5.0` → `0.6.0rc1` `tracemalloc` (MiB) | `v0.5.0` → `0.6.0rc1` Requests / Xfer (MB) / Disk (MB) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| **`grit_ref_small`** (`3` / `25` / `532×894`) | `cold` | 56.618 | **37.107** | **1.53×** | 587.4 → 584.4 | — | 330 → **141** / 48.36 → 46.11 / 48.90 → 46.42 |
| Chur L1 `(9.53, 46.85)` | `warm_online` reopen | 0.843 | **0.351** | **2.40×** | 613.6 → 629.5 | — | 0 → 0 |
| | `warm_online` repeat (med) | 0.651 | **0.139** | **4.69×** | — | — | `[0.138, 0.139]` |
| | `warm_offline` reopen | 0.803 | **0.343** | **2.34×** | 594.2 → 600.0 | — | 0 → 0 |
| | `warm_offline` repeat (med) | 0.612 | **0.135** | **4.53×** | 555.3 → 548.6 | 35.29 → 39.23 | `[0.135, 0.159]` |
| **`grit_ref_medium`** (`1` / `0` / `2893×2072`) | `cold` | 68.659 | **56.812** | **1.21×** | 748.0 → 683.9 | — | 292 → **183** / 44.34 → 44.34 / 44.83 → 44.68 |
| Spain L1 `(1.83, 41.61)`, no snap | `warm_online` reopen | 1.101 | **1.009** | 1.09× | 990.2 → 956.8 | — | 0 → 0 |
| | `warm_online` repeat (med) | 0.860 | **0.760** | 1.13× | — | — | `[0.756, 0.763]` |
| | `warm_offline` reopen | 1.071 | **1.005** | 1.07× | 873.0 → 875.2 | — | 0 → 0 |
| | `warm_offline` repeat (med) | 0.843 | **0.763** | 1.10× | 713.8 → 677.7 | 131.75 → **112.51** | `[0.755, 0.769]` |
| **`grit_ref_large`** (`424` / `4,816` / `5896×11543`) | `cold` | 398.486 | **273.508** | **1.46×** | 2582.3 → 2533.4 | — | 1287 → **780** / 180.01 → 174.61 / 181.98 → 175.96 |
| Rhine Basel L1 `(7.5890, 47.5596)` | `warm_online` reopen | 88.623 | **11.382** | **7.79×** | 3713.4 → **3275.4** | — | 0 → 0 |
| *(README workflow)* | `warm_online` repeat (med) | 83.407 | **10.365** | **8.05×** | — | — | `[10.259, 10.379]` |
| | `warm_offline` reopen | 84.662 | **11.476** | **7.38×** | 4062.9 → **3302.2** | — | 0 → 0 |
| | `warm_offline` repeat (med) | 83.372 | **10.535** | **7.91×** | 2891.6 → **2517.1** | 1437.92 → **1220.65** | `[10.421, 10.545]` |

#### GRIT Refinement Stage Breakdown (`warm_offline` repeat median, seconds)

| Workload | Version | `select_nearby_rivers` | `snap` | `delineate` | `select_watershed_rivers` | `qgis_export` |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `grit_ref_small` | `v0.5.0` → `0.6.0rc1` | 0.022 → **0.011** | 0.010 → **0.001** | 0.480 → **0.053** | 0.022 → **0.011** | 0.079 → **0.060** |
| `grit_ref_medium` | `v0.5.0` → `0.6.0rc1` | — | — | 0.174 → **0.107** | 0.003 → 0.003 | 0.666 → 0.651 |
| `grit_ref_large` | `v0.5.0` → `0.6.0rc1` | 0.023 → **0.012** | 0.004 → **0.0004** | 61.787 → **2.206** | 10.415 → **0.107** | 11.176 → **8.148** |

On Rhine at Basel (`grit_ref_large`, `68.06M` native raster cells), `delineate` dropped **28.0×** (`61.787s → 2.206s`), `select_watershed_rivers` dropped **97.7×** (`10.415s → 0.107s`), peak Python `tracemalloc` allocations fell **15.1%** (`1437.9 MiB → 1220.6 MiB`), and warm RSS fell **18.7%** (`4062.9 MiB → 3302.2 MiB`). `qgis_export` (`8.15s`) is dominated by `rasterio` encoding two `5896×11543` DEFLATE GeoTIFFs (`raster_0.tif` + `raster_1.tif`).

---

### 3.4 MERIT Hydro — Optional Real-Data Refinement Sample (`level=0`, `refine=True`)

`merit_ref_small` (`rhone_brig` `(7.99, 46.32)`, `19` subbasins, `19` rivers, `431×697` `EPSG:4326` MERIT rasters, `coverage.status == "complete"` under strict `allow_incomplete=False`):

| Phase | `v0.5.0` Time (s) | `0.6.0rc1` Time (s) | Speedup | `v0.5.0` → `0.6.0rc1` Peak RSS (MiB) | Notes |
| --- | ---: | ---: | ---: | ---: | --- |
| `cold` | 11.657 | **7.139** | **1.63×** | 317.7 → 306.0 | Requests `213 → 99`, xfer `16.63 → 15.45 MB`, disk `16.95 → 15.62 MB` |
| `warm_online` reopen / repeat | 0.497 / 0.426 | **0.207** / **0.127** | 2.40× / **3.36×** | 369.2 → 313.8 | `[0.126, 0.128]` s |
| `warm_offline` reopen / repeat | 0.480 / 0.403 | **0.205** / **0.125** | 2.34× / **3.23×** | 313.6 → 313.3 | `delineate`: `0.289s → 0.063s`, `tracemalloc`: `11.36 → 10.95 MiB` |

---

### 3.5 QGIS `vectors.gpkg` Export Size & Collective `source_arrow` Storage

| Workload | `v0.5.0` `vectors.gpkg` (MB) | `0.6.0rc1` `vectors.gpkg` (MB) | Size Change | `v0.5.0` → `0.6.0rc1` `source_arrow` Rows |
| --- | ---: | ---: | ---: | ---: |
| `tdx_hillslope` (`25` subbasins, `25` rivers) | 1.462 | **1.225** | -16.2% | 51 → **3** |
| `tdx_alpine_medium` (`123` subbasins, `123` rivers) | 6.484 | **5.296** | -18.3% | 247 → **3** |
| `tdx_mainstem_large` (`4,026` subbasins, `4,028` rivers) | 224.481 | **184.132** | -18.0% | 8,054 → **13** |
| `grit_vec_medium` (`424` subbasins, `4,818` rivers, `4,809` nodes) | 74.260 | **15.200** | **-79.5%** | 10,053 → **5** |
| `grit_vec_large` (`4,816` subbasins, `4,818` rivers, `4,809` nodes) | 104.153 | **28.279** | **-72.8%** | 14,445 → **6** |
| `grit_ref_large` (`424` subbasins, `4,816` rivers, `4,807` nodes) | 75.645 | **16.593** | **-78.1%** | 10,049 → **5** |
| `merit_ref_small` (`19` subbasins, `19` rivers) | 0.635 | **0.492** | -22.6% | 39 → **3** |

*(In `tdx_mainstem_large`, `source_arrow` has `13` rows rather than `3` because the 4,026/4,028-feature IPC streams exceed SQLite's 8 MiB `part_size` threshold and segment cleanly across ordered `part` blobs.)*

---

## 4. Logical Output & Export Parity

Every single-target workload was verified in untimed `witness` mode via `compare_outputs.py`:

| Workload | Subbasin IDs & Order | Attributes SHA-256 | Coverage Exact | Snap Delta (m) | Watershed `equals` | `sym_diff` ($\text{deg}^2$) | Hausdorff ($\text{deg}$) | Rivers IDs & Geom | `source_arrow` ID Order | Outlet & Rasters Equal |
| --- | --- | --- | --- | ---: | --- | ---: | ---: | --- | --- | --- |
| `tdx_hillslope` | Exact | Match | Match | 0.0 | `True` | `0.0` | `0.0` | Exact | Match | — |
| `tdx_alpine_medium` | Exact | Match | Match | `9.40e-11` | `True` | `0.0` | `0.0` | Exact | Match | — |
| `tdx_mainstem_large` | Exact | Match | Match | 0.0 | `True` | `0.0` | `0.0` | *4027→4028*\* | Match | — |
| `grit_vec_small` | Exact | Match | Match | 0.0 | `True` | `0.0` | `0.0` | Exact | Match | — |
| `grit_vec_medium` | Exact | Match | Match | 0.0 | `True` | `0.0` | `0.0` | Exact | Match | — |
| `grit_vec_large` | Exact | Match | Match | 0.0 | `True` | `0.0` | `0.0` | Exact | Match | — |
| `grit_ref_small` | Exact | Match | Match | 0.0 | `False`\*\* | `8.305e-14` | `2.493e-11` | Exact | Match | `True` / exact |
| `grit_ref_medium` | Exact | Match | Match | 0.0 | `True` | `0.0` | `0.0` | Exact | Match | `True` / exact |
| `grit_ref_large` | Exact | Match | Match | 0.0 | `False`\*\* | `0.0` | `5.038e-11` | Exact | Match | `True` / exact |
| `merit_ref_small` | Exact | Match | Match | 0.0 | `True` | `0.0` | `0.0` | Exact | Match | `True` / exact |

### Investigated Parity Notes

- **\*`tdx_mainstem_large` river count (`4,027` in `v0.5.0` vs `4,028` in `0.6.0rc1`):** Inspection confirmed the single difference is TDX river ID `3897609` (`source_id=128141`, `local_catchment_ids=[]`, `upstream_ids=[3897557, 3897600]`, `downstream_ids=[3897316]`), a zero-length two-identical-coordinate `LineString([(6.955948..., 46.966010...), (6.955948..., 46.966010...)])` representing a TDX virtual confluence stub strictly inside the watershed (`covers=True`). `v0.5.0` called `river.geometry.intersection(footprint)` unconditionally, which collapses zero-length lines to `LINESTRING EMPTY` and drops the connecting edge. `0.6.0rc1` uses `footprint.covers(geom)` first and retains `_linework(geom)`, preserving the interior virtual-stub edge and keeping `vectors.gpkg` / `river_connections` intact.
- **\*\*`grit_ref_small` & `grit_ref_large` sub-nanodegree GEOS boundary precision:** Both workloads match bit-for-bit on `outlet_cell` and all raster/mask NumPy arrays (`np.array_equal` = `True`). On `grit_ref_large`, `sym_diff_deg2 = 0.0` and `hausdorff = 5.038e-11°` (~5.6 mm); on `grit_ref_small`, `sym_diff_deg2 = 8.305e-14 deg²` (relative `2.67e-12`) and `hausdorff = 2.493e-11°` (~2.8 mm). This arises purely because `0.6.0rc1` reuses the dissolved raster watershed polygon (`GranularRefinement.geometry`) directly rather than performing a second full-basin GEOS union over individually clipped `SubbasinContribution` polygons (`v0.5.0`).
- **Intentional `0.6.0` layout/API differences accounted for:** `cache="auto"` default vs `cache=True`; collective `source_arrow` (`kind="features"` / `kind="nodes"`) replacing per-row `feature:<fid>` / `node` streams; `select_rivers` accepting `DelineationResult` directly; and `tdx_alpine_medium` snap delta `9.40e-11 m` (<0.1 nm) between 64-iteration golden-section variants.

---

## 5. Profiling & Attribution (Pourpoint vs. Datasets vs. HFX 0.4.0 Format)

From `results/profiles.json` (`cProfile` on `0.6.0rc1` `warm_offline` reopen):

| Workload (`total_s`) | Dominant Cost | Observed Share | Attribution |
| --- | --- | --- | --- |
| `tdx_mainstem_large` (`12.57s`) | `shapely.union_all` (`10.78s`) | **85.8%** | **Dataset geometry density + GEOS union:** 4,026 unsimplified TDX `level=0` catchment polygons take `10.78s` to union vs `0.62s` for 4,816 GRIT `level=2` polygons. |
| `grit_vec_large` (`1.47s`) | `shapely.union_all` (`0.62s`), `select_rivers` (`0.30s`), `candidates` (`0.23s`), `relationships` (`0.18s`), `qgis_export` (`0.16s`) | Balanced | **Pourpoint + HFX 0.4.0:** Warm vector pipeline is already sub-second on repeats (`0.915s`); `candidates` + `RowGroupBounds` (`55` Parquet row-group reads) + `426` `relationships` / `429` `_IndexedIPC.read` calls account for ~30% of warm reopen. |
| `grit_ref_large` (`11.42s`) | `QGISBundle.write` (`8.04s`, self `7.92s`), `RasterReader.read` (`0.95s`), `_trace` (`0.90s`), `shapes` (`0.44s`), `intersection` (`0.29s`) | **70.4%** export / **25.3%** refinement | **Pourpoint export + native TIFFs:** Writing and DEFLATE-compressing two `5896×11543` GeoTIFFs (`rasterio`) now dominates refined export (`8.04s`); vectorized `_trace` is down to `0.90s`. |

### Separating Pourpoint Costs, Dataset Limits, and HFX 0.4.0 Format Limits

1. **Pourpoint-side implementation costs:**
   - **GeoTIFF DEFLATE encoding in `QGISBundle.write`:** Dominates `grit_ref_large` (`7.92s` of `11.42s`) because `rasterio` compresses full masked native grids synchronously with `compress="deflate"`.
   - **`RowGroupBounds` & `SpatialManifest` cold/reopen initialization:** Rebuilding row-group bounds on reopen takes `~0.2–0.4s` across `catchments`/`rivers` (`~0.32s` on `tdx_mainstem_large`).
   - **GEOS union on high-vertex polygons:** `union_all` dominates `tdx_mainstem_large` (`10.78s`); bounded spatial grouping (`_union.py`) prevents catastrophic memory blowups while preserving exact GEOS semantics.
2. **Dataset defects and coverage limits:**
   - **GRIT v1.0 flow-direction merge loops ([HFX #269](https://github.com/pourpoint-tools/hfx/issues/269#issuecomment-7104717277)):** Causes under-traced catchments during `refine=True`; requires `refine=False` for whole-subbasin hydrology until GRIT v1.1 rasters land.
   - **TDX / MERIT partial connectivity & virtual stubs:** Require explicit `allow_incomplete=False` completeness checks (catching partial closures such as MERIT Danube at Ulm) and `covers`-aware river retention for zero-length virtual stubs (`3897609`).
3. **Demonstrated HFX 0.4.0 format-level limitations (empirical baseline for any future HFX `0.5.0` discussion):**
   - **Cold spatial bootstrap transfer amplification:** Even a **25-subbasin** hillslope transfers **`72.66 MB` (`73` requests)** on TDX and **`45.58 MB` (`120` requests)** on GRIT (`grit_ref_large` transfers `174.61 MB` across `780` requests). Because global HFX 0.4.0 Parquet files store ~`2,000–2,700` row groups (`8,192` rows/group ordered by level and 16-bit Morton center), spatial `candidates()` and `RowGroupBounds` must fetch multi-MiB Parquet footers, `bbox`/`level` metadata columns, and 8,192-row geometry chunks across nearby Morton boxes (`11.5–14.6s` cold on GRIT `select_nearby_rivers` alone).
   - **No overview or regional subsetting in external COGs:** Large regional refinement (`grit_ref_large`) transfers `~90 MB` of external raster tile ranges cold over HTTPS.
   - Per the vision boundary, these hotspots are documented empirically without modifying the canonical HFX 0.4.0 contract (`../hfx/docs/site/index.md`) and without assuming a format redesign is required.

---

## 6. 16 GB Laptop Suitability & Limitations

- **Single-target suitability:** Peak RSS across all 10 single-target workflows ranges from **`306.0 MiB` (`merit_ref_small`)** to **`3.22 GiB` (`3,302.2 MiB` on `grit_ref_large`, down from `3.97 GiB` in `v0.5.0`)**, with `4,026`-subbasin TDX vector + QGIS export peaking at **`2.11–2.74 GiB`** (`169.1 MiB` Python `tracemalloc`) and `4,816`-subbasin GRIT vector + QGIS export peaking at **`0.74–0.90 GiB`**. All measured single-target workflows fit comfortably within a **16 GB laptop** envelope with >12 GiB remaining for OS and applications.
- **Parallel batch suitability:** `grit_vec_batch` (`n_jobs=4`) peaks at **`1.03 GiB`**. `tdx_batch` (`n_jobs=4`, running 6 basins up to `5,809` unsimplified TDX subbasins simultaneously) peaks at **`4.41 GiB` (`4,518.0 MiB`)**, vs **`2.54 GiB`** at `n_jobs=1`. Users running giant multi-thousand-subbasin batches alongside heavy desktop apps on a 16 GB laptop can keep `n_jobs=1` or `2` to bound concurrent worker memory.
- **Known exclusions & scope boundaries:**
  - Multi-ten-thousand-subbasin continental stress cases (e.g., TDX Columbia at Pasco `32,084` subbasins observed during target probing) and continental-scale raster refinements were not included in the standard controlled matrix; 16 GB laptop claims apply to the measured small/medium/multi-thousand-subbasin (`≤ 5,809` subbasins) workloads above.
  - Cold runs reflect single-run public HTTPS/S3 network conditions from one macOS host and do not isolate CDN edge caching.

---

## 7. Reproduction

With worktrees at `v0.5.0` (`efed954b`) and `0.6.0rc1` (`f2b28429`) synced via `uv sync --frozen --group dev` and `[hetzner-pourpoint]` configured in `~/.aws/`:

```bash
uv run --frozen python planning/experimentation/v0-6-0rc1-benchmarks/run_benchmarks.py \
  --v050-python <v0.5.0-worktree>/.venv/bin/python \
  --rc1-python <0.6.0rc1-worktree>/.venv/bin/python \
  --v050-repo <v0.5.0-worktree> \
  --rc1-repo <0.6.0rc1-worktree> \
  --scratch-dir .worktrees/bench-scratch/repro
```
