"""Verify logical, geometric, and QGIS export parity between v0.5.0 and 0.6.0rc1."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.ipc as ipc
import shapely
from pyproj import Geod

GEOD = Geod(ellps="WGS84")


def decode_gpkg_geom(blob: bytes) -> shapely.Geometry:
    """Decode a standard GeoPackage geometry BLOB (skipping header + envelope)."""
    flags = blob[3]
    env_ind = (flags >> 1) & 0b111
    env_sizes = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
    offset = 8 + env_sizes[env_ind]
    return shapely.from_wkb(blob[offset:])


def read_collective_arrow(db: sqlite3.Connection, layer_name: str, kind: str) -> pa.Table | None:
    streams: dict[int, bytearray] = {}
    for stream_id, payload in db.execute(
        "SELECT stream_id, payload FROM source_arrow WHERE layer_name = ? AND kind = ? ORDER BY stream_id, part",
        (layer_name, kind),
    ):
        streams.setdefault(stream_id, bytearray()).extend(payload)
    if not streams:
        return None
    tables = [ipc.open_stream(bytes(buf)).read_all() for _, buf in sorted(streams.items())]
    return tables[0] if len(tables) == 1 else pa.concat_tables(tables)


def read_v050_feature_arrow(db: sqlite3.Connection, layer_name: str) -> pa.Table | None:
    rows = db.execute(
        "SELECT kind, stream_id, payload FROM source_arrow WHERE layer_name = ? AND kind LIKE 'feature:%' ORDER BY stream_id, part",
        (layer_name,),
    ).fetchall()
    if not rows:
        return None
    by_fid: dict[int, bytearray] = {}
    for kind, _sid, payload in rows:
        fid = int(kind.split(":", 1)[1])
        by_fid.setdefault(fid, bytearray()).extend(payload)
    tables = [ipc.open_stream(bytes(by_fid[fid])).read_all() for fid in sorted(by_fid)]
    return pa.concat_tables(tables)


def compare_geometry(a: shapely.Geometry, b: shapely.Geometry) -> dict[str, Any]:
    sym = a.symmetric_difference(b)
    union = a.union(b)
    union_area = union.area
    return {
        "valid_v050": bool(a.is_valid),
        "valid_rc1": bool(b.is_valid),
        "equals": bool(a.equals(b)),
        "equals_exact_1e12": bool(a.equals_exact(b, 1e-12)),
        "area_v050_deg2": a.area,
        "area_rc1_deg2": b.area,
        "sym_diff_deg2": sym.area,
        "relative_sym_diff": (sym.area / union_area) if union_area > 0 else 0.0,
        "hausdorff_deg": a.hausdorff_distance(b),
    }


def compare_workload(w_v050: Path, w_rc1: Path) -> dict[str, Any]:
    s0 = json.loads((w_v050 / "summary.json").read_text())
    s1 = json.loads((w_rc1 / "summary.json").read_text())

    snap_delta_m = 0.0
    if s0["target_xy"] is not None and s1["target_xy"] is not None:
        _, _, snap_delta_m = GEOD.inv(s0["target_xy"][0], s0["target_xy"][1], s1["target_xy"][0], s1["target_xy"][1])

    wkb0 = (w_v050 / "watershed.wkb").read_bytes()
    wkb1 = (w_rc1 / "watershed.wkb").read_bytes()
    geom_cmp = compare_geometry(shapely.from_wkb(wkb0), shapely.from_wkb(wkb1))

    # Compare river WKB hashes by sorted river ID
    rivers0 = sorted((r["id"], r["wkb_sha256"]) for r in s0["river_rows"])
    rivers1 = sorted((r["id"], r["wkb_sha256"]) for r in s1["river_rows"])

    # Compare QGIS GeoPackage exports
    g0 = w_v050 / "qgis_bundle/vectors.gpkg"
    g1 = w_rc1 / "qgis_bundle/vectors.gpkg"
    with sqlite3.connect(g0) as db0, sqlite3.connect(g1) as db1:
        feat_layers0 = [
            r[0]
            for r in db0.execute("SELECT table_name FROM gpkg_contents WHERE data_type='features' ORDER BY table_name")
        ]
        feat_layers1 = [
            r[0]
            for r in db1.execute("SELECT table_name FROM gpkg_contents WHERE data_type='features' ORDER BY table_name")
        ]
        row_counts0 = {t: db0.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in feat_layers0}
        row_counts1 = {t: db1.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in feat_layers1}
        rc_conn0 = db0.execute("SELECT COUNT(*) FROM river_connections").fetchone()[0]
        rc_conn1 = db1.execute("SELECT COUNT(*) FROM river_connections").fetchone()[0]
        cov0 = [json.loads(r) for (r,) in db0.execute("SELECT coverage FROM result_metadata ORDER BY target_index")]
        cov1 = [json.loads(r) for (r,) in db1.execute("SELECT coverage FROM result_metadata ORDER BY target_index")]

        # Lossless Arrow provenance round-trip comparison for subbasins (layer_0)
        arrow0 = read_v050_feature_arrow(db0, "layer_0")
        arrow1 = read_collective_arrow(db1, "layer_0", "features")
        if arrow0 is not None and arrow1 is not None:
            arrow_match = arrow0.num_rows == arrow1.num_rows and arrow0["id"].to_pylist() == arrow1["id"].to_pylist()
        else:
            arrow_match = arrow0 is None and arrow1 is None

    with (
        zipfile.ZipFile(w_v050 / "qgis_bundle/watershed.qgz") as z0,
        zipfile.ZipFile(w_rc1 / "qgis_bundle/watershed.qgz") as z1,
    ):
        qgs_ok = "watershed.qgs" in z0.namelist() and "watershed.qgs" in z1.namelist()

    result: dict[str, Any] = {
        "workload": s0["workload"],
        "subbasin_ids_exact_order": s0["subbasin_ids"] == s1["subbasin_ids"],
        "subbasin_ids_same_set": set(s0["subbasin_ids"]) == set(s1["subbasin_ids"]),
        "subbasin_count": len(s1["subbasin_ids"]),
        "subbasin_attributes_match": s0["subbasin_attributes_sha256"] == s1["subbasin_attributes_sha256"],
        "snap_delta_m": snap_delta_m,
        "coverage_exact_match": s0["coverage"] == s1["coverage"],
        "geometry": geom_cmp,
        "river_ids_match": sorted(s0["river_ids"]) == sorted(s1["river_ids"]),
        "river_geometries_match": rivers0 == rivers1,
        "node_ids_match": sorted(s0["node_ids"]) == sorted(s1["node_ids"]),
        "relationship_rows_match": s0["relationship_rows"] == s1["relationship_rows"],
        "qgis": {
            "qgz_present": qgs_ok,
            "feature_layers_v050": feat_layers0,
            "feature_layers_rc1": feat_layers1,
            "row_counts_v050": row_counts0,
            "row_counts_rc1": row_counts1,
            "river_connections_match": rc_conn0 == rc_conn1,
            "result_metadata_coverage_match": cov0 == cov1,
            "layer0_source_arrow_id_order_match": arrow_match,
            "gpkg_bytes_v050": g0.stat().st_size,
            "gpkg_bytes_rc1": g1.stat().st_size,
        },
    }

    if "outlet_cell" in s0 or "outlet_cell" in s1:
        result["outlet_cell_match"] = s0.get("outlet_cell") == s1.get("outlet_cell")
        d0 = np.load(w_v050 / "direction.npy")
        d1 = np.load(w_rc1 / "direction.npy")
        dv0 = np.load(w_v050 / "direction_valid.npy")
        dv1 = np.load(w_rc1 / "direction_valid.npy")
        a0 = np.load(w_v050 / "accumulation.npy")
        a1 = np.load(w_rc1 / "accumulation.npy")
        av0 = np.load(w_v050 / "accumulation_valid.npy")
        av1 = np.load(w_rc1 / "accumulation_valid.npy")
        m0 = np.load(w_v050 / "mask.npy")
        m1 = np.load(w_rc1 / "mask.npy")
        result["rasters"] = {
            "shape": list(d1.shape),
            "direction_equal": bool(np.array_equal(d0, d1)),
            "direction_valid_equal": bool(np.array_equal(dv0, dv1)),
            "accumulation_equal": bool(np.array_equal(a0, a1)),
            "accumulation_valid_equal": bool(np.array_equal(av0, av1)),
            "mask_equal": bool(np.array_equal(m0, m1)),
            "geotiffs_v050": sorted(p.name for p in (w_v050 / "qgis_bundle").glob("*.tif")),
            "geotiffs_rc1": sorted(p.name for p in (w_rc1 / "qgis_bundle").glob("*.tif")),
        }

    # Include non-sensitive hash of summary IDs solely for audit traceability
    result["subbasin_ids_sha256"] = hashlib.sha256(json.dumps(s1["subbasin_ids"]).encode()).hexdigest()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--witness-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    v050_dir = args.witness_root / "0.5.0"
    rc1_dir = args.witness_root / "0.6.0rc1"
    workloads = sorted(p.name for p in rc1_dir.iterdir() if p.is_dir())
    reports = [compare_workload(v050_dir / name, rc1_dir / name) for name in workloads]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({"workloads": reports}, indent=2) + "\n")


if __name__ == "__main__":
    main()
