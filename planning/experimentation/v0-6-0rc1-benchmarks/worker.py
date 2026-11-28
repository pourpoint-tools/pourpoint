"""Isolated subprocess worker for v0.5.0 vs 0.6.0rc1 benchmark measurements."""

from __future__ import annotations

import argparse
import configparser
import cProfile
import hashlib
import json
import pstats
import re
import resource
import shutil
import sqlite3
import sys
import tempfile
import tracemalloc
from collections.abc import Callable
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path
from statistics import median
from time import perf_counter
from typing import Any

import numpy as np
from shapely.geometry import Point, box

import pourpoint as pp


def load_storage_options(profile: str | None) -> dict[str, str] | None:
    """Load S3 endpoint/region/credentials from ~/.aws at runtime without persisting them."""
    if profile is None:
        return None
    cfg = configparser.ConfigParser()
    cfg.read(Path.home() / ".aws/config")
    cred = configparser.ConfigParser()
    cred.read(Path.home() / ".aws/credentials")
    sec = cfg[f"profile {profile}"]
    csec = cred[profile]
    return {
        "endpoint": sec["endpoint_url"],
        "region": sec["region"],
        "access_key_id": csec["aws_access_key_id"],
        "secret_access_key": csec["aws_secret_access_key"],
    }


def peak_rss_bytes() -> int:
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return raw if sys.platform == "darwin" else raw * 1024


def cache_disk_stats(cache_dir: Path) -> dict[str, int]:
    main_db = 0
    wal = 0
    shm = 0
    other = 0
    db_count = 0
    if cache_dir.exists():
        for path in cache_dir.rglob("*"):
            if not path.is_file():
                continue
            size = path.stat().st_size
            if path.name.endswith(".sqlite3"):
                main_db += size
                db_count += 1
            elif path.name.endswith(".sqlite3-wal"):
                wal += size
            elif path.name.endswith(".sqlite3-shm"):
                shm += size
            else:
                other += size
    return {
        "db_count": db_count,
        "main_db_bytes": main_db,
        "wal_bytes": wal,
        "shm_bytes": shm,
        "other_bytes": other,
        "total_bytes": main_db + wal + shm + other,
    }


def stats_delta(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    return {k: after[k] - before[k] for k in after}


def gpkg_metrics(bundle_dir: Path) -> dict[str, Any]:
    gpkg = bundle_dir / "vectors.gpkg"
    with sqlite3.connect(gpkg) as db:
        arrow_rows = db.execute("SELECT COUNT(*) FROM source_arrow").fetchone()[0]
        arrow_bytes = db.execute("SELECT COALESCE(SUM(LENGTH(payload)), 0) FROM source_arrow").fetchone()[0]
        kinds = dict(
            db.execute(
                """
                SELECT CASE WHEN kind LIKE 'feature:%' THEN 'feature:*' ELSE kind END AS kind_group, COUNT(*)
                FROM source_arrow
                GROUP BY kind_group
                ORDER BY kind_group
                """
            )
        )
    return {
        "vectors_gpkg_bytes": gpkg.stat().st_size,
        "source_arrow_rows": arrow_rows,
        "source_arrow_payload_bytes": arrow_bytes,
        "source_arrow_kinds": kinds,
    }


def _normalize_profile_path(filename: str) -> str:
    """Normalize local checkout, venv, and stdlib file paths for portable artifacts."""
    if not filename or filename.startswith(("~", "<")):
        return filename
    normalized = filename.replace("\\", "/")
    repo_root = str(Path(__file__).resolve().parents[3]).replace("\\", "/")
    if normalized.startswith(repo_root + "/"):
        rel = normalized[len(repo_root) + 1 :]
        if "/site-packages/" in rel:
            return "site-packages/" + rel.split("/site-packages/", 1)[1]
        return rel
    if "/site-packages/" in normalized:
        return "site-packages/" + normalized.split("/site-packages/", 1)[1]
    for marker in ("/src/", "/planning/", "/tests/", "/scripts/"):
        if marker in normalized:
            return marker.lstrip("/") + normalized.split(marker, 1)[1]

    m = re.search(r"/lib/python\d+\.\d+/(.+)$", normalized)
    if m:
        return "stdlib/" + m.group(1)
    return Path(normalized).name


def run_single_workflow(
    fabric: pp.HydroFabric,
    workload: dict[str, Any],
    bundle_dir: Path,
    *,
    is_rc1: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    pt = Point(workload["lon"], workload["lat"])
    stages: dict[str, float] = {}
    stage_stats: dict[str, dict[str, int]] = {}

    def timed(name: str, fn: Callable[[], Any]) -> Any:
        before = asdict(fabric.stats)
        t0 = perf_counter()
        val = fn()
        stages[name] = perf_counter() - t0
        stage_stats[name] = stats_delta(before, asdict(fabric.stats))
        return val

    snap_onto = None
    if workload.get("snap_radius_m") is not None:
        d = workload["search_box_deg"]
        search = box(pt.x - d, pt.y - d, pt.x + d, pt.y + d)
        nearby = timed(
            "select_nearby_rivers",
            lambda: pp.select_rivers(fabric=fabric, target=search, level=workload["river_level"]),
        )
        snap_onto = nearby
        snapped = timed(
            "snap",
            lambda: pp.snap(target=pt, onto=nearby, radius=workload["snap_radius_m"]),
        )
        del snapped
    else:
        stages["select_nearby_rivers"] = 0.0
        stages["snap"] = 0.0

    delineation = timed(
        "delineate",
        lambda: pp.delineate(
            fabric=fabric,
            target=pt,
            level=workload["catchment_level"],
            snap_onto=snap_onto,
            radius=workload["snap_radius_m"] if workload.get("snap_radius_m") is not None else 100.0,
            refine=workload["refine"],
            merge=workload["merge"],
        ),
    )
    river_target = delineation if is_rc1 else delineation.geometry
    assert river_target is not None
    watershed_rivers = timed(
        "select_watershed_rivers",
        lambda: pp.select_rivers(fabric=fabric, target=river_target, level=workload["river_level"]),
    )

    def do_export() -> None:
        bundle = pp.QGISBundle()
        bundle.add_result(delineation)
        bundle.add_vector("rivers", watershed_rivers)
        bundle.add_vector("requested_point", pt, crs="EPSG:4326")
        bundle.write(bundle_dir)

    timed("qgis_export", do_export)
    metrics = {
        "stages_s": stages,
        "stage_stats": stage_stats,
        "subbasins_count": len(delineation.subbasins),
        "rivers_count": len(watershed_rivers.rivers),
        "nodes_count": len(watershed_rivers.nodes),
        "coverage_status": delineation.coverage.status,
        "gpkg": gpkg_metrics(bundle_dir),
    }
    artifacts = {
        "delineation": delineation,
        "rivers": watershed_rivers,
        "bundle_dir": bundle_dir,
    }
    return metrics, artifacts


def run_batch_workflow(
    fabric: pp.HydroFabric,
    workload: dict[str, Any],
    n_jobs: int,
) -> dict[str, Any]:
    targets_cfg = workload["targets"]
    d = workload["search_box_deg"]
    stages: dict[str, float] = {}
    stage_stats: dict[str, dict[str, int]] = {}

    before = asdict(fabric.stats)
    t0 = perf_counter()
    nearby_list = []
    for entry in targets_cfg:
        lon, lat = entry["lon"], entry["lat"]
        net = pp.select_rivers(
            fabric=fabric,
            target=box(lon - d, lat - d, lon + d, lat + d),
            level=workload["river_level"],
        )
        nearby_list.extend(net.rivers)
    # Deduplicate rivers by ID while keeping deterministic order for snap_onto
    seen_ids: set[int] = set()
    unique_rivers = []
    for river in nearby_list:
        if river.id not in seen_ids:
            seen_ids.add(river.id)
            unique_rivers.append(river)
    stages["select_nearby_rivers"] = perf_counter() - t0
    stage_stats["select_nearby_rivers"] = stats_delta(before, asdict(fabric.stats))

    target_dict = {entry["name"]: Point(entry["lon"], entry["lat"]) for entry in targets_cfg}
    before = asdict(fabric.stats)
    t1 = perf_counter()
    batch_res = pp.delineate(
        fabric=fabric,
        target=target_dict,
        level=workload["catchment_level"],
        snap_onto=unique_rivers,
        radius=workload["snap_radius_m"],
        refine=workload["refine"],
        merge=workload["merge"],
        n_jobs=n_jobs,
    )
    stages["delineate_batch"] = perf_counter() - t1
    stage_stats["delineate_batch"] = stats_delta(before, asdict(fabric.stats))

    assert not batch_res.issues, f"Batch issues: {batch_res.issues}"
    counts = {
        t.name: len(r.subbasins) for t, r in zip(batch_res.targets, batch_res.results, strict=True) if r is not None
    }
    return {
        "n_jobs": n_jobs,
        "stages_s": stages,
        "stage_stats": stage_stats,
        "nearby_rivers_count": len(unique_rivers),
        "target_count": len(batch_res.targets),
        "subbasin_counts": counts,
    }


def save_witness(
    witness_dir: Path,
    workload: dict[str, Any],
    artifacts: dict[str, Any],
) -> None:
    if witness_dir.exists():
        shutil.rmtree(witness_dir)
    witness_dir.mkdir(parents=True)
    delineation = artifacts["delineation"]
    rivers = artifacts["rivers"]
    bundle_dir: Path = artifacts["bundle_dir"]
    shutil.copytree(bundle_dir, witness_dir / "qgis_bundle")

    sub_ids = [u.id for u in delineation.subbasins]
    attr_items = [[u.id, dict(u.attributes.items())] for u in delineation.subbasins]
    attr_sha = hashlib.sha256(json.dumps(attr_items, sort_keys=True, default=repr).encode()).hexdigest()
    if delineation.geometry is not None:
        (witness_dir / "watershed.wkb").write_bytes(delineation.geometry.wkb)

    river_rows = [
        {
            "id": r.id,
            "wkb_sha256": hashlib.sha256(r.geometry.wkb).hexdigest(),
        }
        for r in rivers.rivers
    ]
    coverage = {
        "status": delineation.coverage.status,
        "declared_completeness": delineation.coverage.declared_completeness,
        "cuts_column": delineation.coverage.cuts_column,
        "cut_counts": dict(delineation.coverage.cut_counts) if delineation.coverage.cut_counts is not None else None,
        "unverified_unit_ids": (
            list(delineation.coverage.unverified_unit_ids)
            if delineation.coverage.unverified_unit_ids is not None
            else None
        ),
        "reason": delineation.coverage.reason,
    }
    summary: dict[str, Any] = {
        "workload": workload["name"],
        "subbasin_ids": sub_ids,
        "subbasin_attributes_sha256": attr_sha,
        "target_xy": [delineation.target.x, delineation.target.y] if hasattr(delineation.target, "x") else None,
        "coverage": coverage,
        "river_ids": [r.id for r in rivers.rivers],
        "river_rows": river_rows,
        "node_ids": [n.id for n in rivers.nodes],
        "relationship_rows": rivers.relationships.num_rows,
        "node_relationship_rows": (
            rivers.node_relationships.num_rows if rivers.node_relationships is not None else None
        ),
    }
    if delineation.outlet_cell is not None:
        summary["outlet_cell"] = {
            "row": delineation.outlet_cell.row,
            "col": delineation.outlet_cell.col,
            "crs": str(delineation.outlet_cell.grid.crs),
        }
    if delineation.rasters is not None:
        dw = delineation.rasters.direction.window
        np.save(witness_dir / "direction.npy", dw.direction)
        np.save(witness_dir / "direction_valid.npy", dw.direction_valid)
        np.save(witness_dir / "accumulation.npy", dw.accumulation)
        np.save(witness_dir / "accumulation_valid.npy", dw.accumulation_valid)
        np.save(witness_dir / "mask.npy", delineation.rasters.direction.mask)
    (witness_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")


def check_default_cache(dataset_cfg: dict[str, Any], opts: dict[str, str] | None) -> dict[str, Any]:
    """Check default HydroFabric(source) cache resolution separately from controlled cache=True runs."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        with pp.HydroFabric(dataset_cfg["url"], storage_options=opts, cache_dir=tmp_path / "remote") as f:
            remote_cache_active = bool(f._source.cache)
        local_dir = tmp_path / "local-bundle"
        local_dir.mkdir()
        local_err: str | None = None
        try:
            pp.HydroFabric(local_dir, offline=True)
        except Exception as exc:
            local_err = f"{type(exc).__name__}: {exc}"
    return {
        "package_version": version("pourpoint"),
        "remote_default_cache_active": remote_cache_active,
        "local_offline_default_error": local_err,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workloads", type=Path, required=True)
    parser.add_argument("--workload", required=True)
    parser.add_argument(
        "--mode",
        choices=[
            "cold",
            "warm_online",
            "warm_offline",
            "batch_cold",
            "batch_warm_offline",
            "alloc",
            "profile",
            "witness",
            "default_cache",
        ],
        required=True,
    )
    parser.add_argument("--cache-dir", type=Path, required=True)
    parser.add_argument("--scratch-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--n-jobs", type=int, default=1)
    args = parser.parse_args()

    spec = json.loads(args.workloads.read_text())
    workload = next(w for w in spec["workloads"] if w["name"] == args.workload)
    dataset_cfg = spec["datasets"][workload["dataset"]]
    opts = load_storage_options(dataset_cfg["aws_profile"])
    pkg_ver = version("pourpoint")
    is_rc1 = pkg_ver != "0.5.0"

    if args.mode == "default_cache":
        out = check_default_cache(dataset_cfg, opts)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(out, indent=2) + "\n")
        return

    if args.mode in ("cold", "batch_cold"):
        if args.cache_dir.exists():
            shutil.rmtree(args.cache_dir)
        args.cache_dir.mkdir(parents=True)

    offline = args.mode in ("warm_offline", "batch_warm_offline", "alloc", "profile", "witness")
    bundle_dir = args.scratch_dir / f"bundle-{args.workload}-{args.mode}"

    if args.mode == "alloc":
        tracemalloc.start()

    profiler = cProfile.Profile() if args.mode == "profile" else None
    if profiler is not None:
        profiler.enable()

    t_open_0 = perf_counter()
    with pp.HydroFabric(
        dataset_cfg["url"],
        cache=True,
        cache_dir=args.cache_dir,
        offline=offline,
        storage_options=opts,
    ) as fabric:
        open_s = perf_counter() - t_open_0
        open_stats = asdict(fabric.stats)

        if args.mode in ("batch_cold", "batch_warm_offline"):
            run_res = run_batch_workflow(fabric, workload, args.n_jobs)
            result: dict[str, Any] = {
                "workload": args.workload,
                "mode": args.mode,
                "package_version": pkg_ver,
                "open_s": open_s,
                "open_stats": open_stats,
                "run": run_res,
                "total_s": open_s + sum(run_res["stages_s"].values()),
                "cumulative_stats": asdict(fabric.stats),
            }
        elif args.mode in ("warm_online", "warm_offline"):
            reopen_metrics, _ = run_single_workflow(fabric, workload, bundle_dir, is_rc1=is_rc1)
            reopen_total_s = open_s + sum(reopen_metrics["stages_s"].values())
            repeats_list: list[dict[str, Any]] = []
            for rep_idx in range(workload.get("repeats", 3)):
                m, _ = run_single_workflow(
                    fabric,
                    workload,
                    args.scratch_dir / f"bundle-{args.workload}-{args.mode}-rep{rep_idx}",
                    is_rc1=is_rc1,
                )
                m["total_s"] = sum(m["stages_s"].values())
                repeats_list.append(m)
                shutil.rmtree(args.scratch_dir / f"bundle-{args.workload}-{args.mode}-rep{rep_idx}", ignore_errors=True)
            repeat_totals = [r["total_s"] for r in repeats_list]
            stage_names = list(reopen_metrics["stages_s"])
            repeat_stage_medians = {s: median(r["stages_s"][s] for r in repeats_list) for s in stage_names}
            result = {
                "workload": args.workload,
                "mode": args.mode,
                "package_version": pkg_ver,
                "reopen": {
                    "open_s": open_s,
                    "open_stats": open_stats,
                    "total_s": reopen_total_s,
                    **reopen_metrics,
                },
                "same_reader_repeats": {
                    "count": len(repeats_list),
                    "totals_s": repeat_totals,
                    "median_total_s": median(repeat_totals),
                    "min_total_s": min(repeat_totals),
                    "max_total_s": max(repeat_totals),
                    "median_stages_s": repeat_stage_medians,
                },
                "cumulative_stats": asdict(fabric.stats),
            }
            if offline:
                assert fabric.stats.requests == 0, f"Offline mode made requests: {fabric.stats}"
        elif args.mode == "witness":
            metrics, artifacts = run_single_workflow(fabric, workload, bundle_dir, is_rc1=is_rc1)
            witness_dir = args.scratch_dir / "witnesses" / ("0.6.0rc1" if is_rc1 else "0.5.0") / args.workload
            save_witness(witness_dir, workload, artifacts)
            result = {
                "workload": args.workload,
                "mode": args.mode,
                "package_version": pkg_ver,
                "witness_dir": str(witness_dir),
                **metrics,
            }
        else:
            metrics, _ = run_single_workflow(fabric, workload, bundle_dir, is_rc1=is_rc1)
            result = {
                "workload": args.workload,
                "mode": args.mode,
                "package_version": pkg_ver,
                "open_s": open_s,
                "open_stats": open_stats,
                "total_s": open_s + sum(metrics["stages_s"].values()),
                **metrics,
                "cumulative_stats": asdict(fabric.stats),
            }

    if profiler is not None:
        profiler.disable()
        ps = pstats.Stats(profiler)
        top_funcs = []
        for func_key, stat in sorted(ps.stats.items(), key=lambda kv: kv[1][3], reverse=True)[:35]:
            filename, lineno, funcname = func_key
            top_funcs.append(
                {
                    "file": _normalize_profile_path(filename),
                    "line": lineno,
                    "func": funcname,
                    "ncalls": stat[1],
                    "tottime_s": round(stat[2], 6),
                    "cumtime_s": round(stat[3], 6),
                }
            )
        result["profile_top_cumtime"] = top_funcs

    if args.mode == "alloc":
        current_b, peak_b = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        result["tracemalloc_current_bytes"] = current_b
        result["tracemalloc_peak_bytes"] = peak_b
        result["tracemalloc_peak_mib"] = round(peak_b / (1024 * 1024), 2)

    shutil.rmtree(bundle_dir, ignore_errors=True)
    rss = peak_rss_bytes()
    result["peak_rss_bytes"] = rss
    result["peak_rss_mib"] = round(rss / (1024 * 1024), 2)
    result["cache_disk"] = cache_disk_stats(args.cache_dir)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
