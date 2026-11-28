"""Orchestrate v0.5.0 vs 0.6.0rc1 benchmarks, parity verification, allocations, and profiling."""

from __future__ import annotations

import argparse
import configparser
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
WORKER = HERE / "worker.py"
COMPARE = HERE / "compare_outputs.py"


def sysctl_value(key: str) -> str:
    if sys.platform != "darwin":
        return ""
    return subprocess.check_output(["sysctl", "-n", key], text=True).strip()


def package_versions(python_exe: Path) -> dict[str, str]:
    code = (
        "import json; from importlib.metadata import version; "
        "pkgs = ['pourpoint', 'numpy', 'pyarrow', 'shapely', 'pyproj', 'rasterio', 'obstore', 'fsspec']; "
        "print(json.dumps({p: version(p) for p in pkgs}))"
    )
    out = subprocess.check_output([str(python_exe), "-c", code], text=True)
    return json.loads(out)


def verify_live_manifests(spec: dict[str, Any], python_exe: Path) -> dict[str, str]:
    cfg = configparser.ConfigParser()
    cfg.read(Path.home() / ".aws/config")
    cred = configparser.ConfigParser()
    cred.read(Path.home() / ".aws/credentials")
    verified: dict[str, str] = {}
    for name, ds in spec["datasets"].items():
        profile = ds["aws_profile"]
        env = dict(os.environ)
        code = (
            "import hashlib, json, configparser; from pathlib import Path; "
            "import obstore; from pourpoint.storage import Source; "
            f"url = {ds['url']!r}; profile = {profile!r}; "
            "opts = None\n"
            "if profile:\n"
            "    cfg = configparser.ConfigParser(); cfg.read(Path.home() / '.aws/config')\n"
            "    cred = configparser.ConfigParser(); cred.read(Path.home() / '.aws/credentials')\n"
            "    opts = {'endpoint': cfg[f'profile {profile}']['endpoint_url'], 'region': cfg[f'profile {profile}']['region'], "
            "'access_key_id': cred[profile]['aws_access_key_id'], 'secret_access_key': cred[profile]['aws_secret_access_key']}\n"
            "with Source(url, storage_options=opts, cache=False) as s:\n"
            "    raw = obstore.get(s._store, 'manifest.json').bytes()\n"
            "    print(hashlib.sha256(bytes(raw)).hexdigest())\n"
        )
        actual = subprocess.check_output([str(python_exe), "-c", code], text=True, env=env).strip()
        expected = ds["expected_manifest_sha256"]
        if actual != expected:
            raise RuntimeError(f"{name}: manifest SHA-256 mismatch: expected {expected}, got {actual}")
        verified[name] = actual
    return verified


def run_worker(
    python_exe: Path,
    workloads_path: Path,
    workload_name: str,
    mode: str,
    cache_dir: Path,
    scratch_dir: Path,
    output_path: Path,
    *,
    n_jobs: int = 1,
    timeout_s: int = 900,
) -> dict[str, Any]:
    cmd = [
        str(python_exe),
        str(WORKER),
        "--workloads",
        str(workloads_path),
        "--workload",
        workload_name,
        "--mode",
        mode,
        "--cache-dir",
        str(cache_dir),
        "--scratch-dir",
        str(scratch_dir),
        "--output",
        str(output_path),
        "--n-jobs",
        str(n_jobs),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
    if proc.returncode != 0:
        return {
            "status": "failed",
            "returncode": proc.returncode,
            "error": (proc.stderr or proc.stdout)[-1500:],
        }
    return {"status": "passed", **json.loads(output_path.read_text())}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workloads", type=Path, default=HERE / "workloads.json")
    parser.add_argument("--v050-python", type=Path, required=True)
    parser.add_argument("--rc1-python", type=Path, required=True)
    parser.add_argument("--v050-repo", type=Path, required=True)
    parser.add_argument("--rc1-repo", type=Path, required=True)
    parser.add_argument("--scratch-dir", type=Path, required=True)
    parser.add_argument("--results-dir", type=Path, default=HERE / "results")
    parser.add_argument("--only", nargs="*", help="Optional subset of workload names")
    args = parser.parse_args()

    spec = json.loads(args.workloads.read_text())
    args.results_dir.mkdir(parents=True, exist_ok=True)
    args.scratch_dir.mkdir(parents=True, exist_ok=True)

    verified_manifests = verify_live_manifests(spec, args.rc1_python)
    v050_sha = subprocess.check_output(["git", "-C", str(args.v050_repo), "rev-parse", "HEAD"], text=True).strip()
    rc1_sha = subprocess.check_output(["git", "-C", str(args.rc1_repo), "rev-parse", "HEAD"], text=True).strip()

    mem_bytes_raw = sysctl_value("hw.memsize")
    mem_bytes = int(mem_bytes_raw) if mem_bytes_raw else 0
    env_doc = {
        "revisions": {"v0.5.0": v050_sha, "0.6.0rc1": rc1_sha},
        "packages": {
            "v0.5.0": package_versions(args.v050_python),
            "0.6.0rc1": package_versions(args.rc1_python),
        },
        "machine": {
            "platform": platform.platform(),
            "python": sys.version,
            "cpu": sysctl_value("machdep.cpu.brand_string") or platform.processor(),
            "cpu_count": os.cpu_count(),
            "physical_ram_bytes": mem_bytes,
            "physical_ram_gib": round(mem_bytes / (1024**3), 2) if mem_bytes else None,
            "laptop_target_envelope_gib": 16,
            "rss_native_unit": "bytes" if sys.platform == "darwin" else "KiB",
            "rss_reported_unit": "bytes and MiB (1024^2)",
        },
        "verified_manifests": verified_manifests,
        "workloads_sha256": hashlib.sha256(args.workloads.read_bytes()).hexdigest(),
    }
    (args.results_dir / "environment.json").write_text(json.dumps(env_doc, indent=2) + "\n")

    timings: dict[str, Any] = {"default_cache": {}, "workloads": {}}
    allocations: dict[str, Any] = {"workloads": {}}
    profiles: dict[str, Any] = {"workloads": {}}

    # Check default HydroFabric(source) cache behavior once per dataset and revision
    for ds_name in ("grit", "tdx", "merit"):
        sample_wl = next(w["name"] for w in spec["workloads"] if w["dataset"] == ds_name)
        timings["default_cache"][ds_name] = {
            "v0.5.0": run_worker(
                args.v050_python,
                args.workloads,
                sample_wl,
                "default_cache",
                args.scratch_dir / "tmp-cache",
                args.scratch_dir,
                args.scratch_dir / f"default-{ds_name}-v050.json",
            ),
            "0.6.0rc1": run_worker(
                args.rc1_python,
                args.workloads,
                sample_wl,
                "default_cache",
                args.scratch_dir / "tmp-cache",
                args.scratch_dir,
                args.scratch_dir / f"default-{ds_name}-rc1.json",
            ),
        }

    selected = [w for w in spec["workloads"] if not args.only or w["name"] in args.only]
    revs = [("v0.5.0", args.v050_python), ("0.6.0rc1", args.rc1_python)]

    def checkpoint() -> None:
        (args.results_dir / "timings.json").write_text(json.dumps(timings, indent=2) + "\n")
        (args.results_dir / "allocations.json").write_text(json.dumps(allocations, indent=2) + "\n")
        (args.results_dir / "profiles.json").write_text(json.dumps(profiles, indent=2) + "\n")

    for wl in selected:
        name = wl["name"]
        print(f"=== Running workload: {name} ===", flush=True)
        timings["workloads"][name] = {"suite": wl["suite"], "dataset": wl["dataset"], "category": wl["category"]}

        if wl["category"] == "batch":
            for rev_label, py_exe in revs:
                rev_res: dict[str, Any] = {}
                base_cache = args.scratch_dir / "caches" / rev_label / f"{name}-n1"
                for n_jobs in wl["n_jobs_list"]:
                    cdir = base_cache if n_jobs == 1 else args.scratch_dir / "caches" / rev_label / f"{name}-n{n_jobs}"
                    rev_res[f"cold_n{n_jobs}"] = run_worker(
                        py_exe,
                        args.workloads,
                        name,
                        "batch_cold",
                        cdir,
                        args.scratch_dir,
                        args.scratch_dir / f"{name}-{rev_label}-cold-n{n_jobs}.json",
                        n_jobs=n_jobs,
                    )
                for n_jobs in wl["n_jobs_list"]:
                    rev_res[f"warm_offline_n{n_jobs}"] = run_worker(
                        py_exe,
                        args.workloads,
                        name,
                        "batch_warm_offline",
                        base_cache,
                        args.scratch_dir,
                        args.scratch_dir / f"{name}-{rev_label}-warm-n{n_jobs}.json",
                        n_jobs=n_jobs,
                    )
                timings["workloads"][name][rev_label] = rev_res
            checkpoint()
            continue

        allocations["workloads"][name] = {}
        for rev_label, py_exe in revs:
            cdir = args.scratch_dir / "caches" / rev_label / name
            rev_res = {}
            for mode in ("cold", "warm_online", "warm_offline"):
                print(f"  [{rev_label}] {name} {mode}", flush=True)
                rev_res[mode] = run_worker(
                    py_exe,
                    args.workloads,
                    name,
                    mode,
                    cdir,
                    args.scratch_dir,
                    args.scratch_dir / f"{name}-{rev_label}-{mode}.json",
                )
            timings["workloads"][name][rev_label] = rev_res

            print(f"  [{rev_label}] {name} alloc", flush=True)
            allocations["workloads"][name][rev_label] = run_worker(
                py_exe,
                args.workloads,
                name,
                "alloc",
                cdir,
                args.scratch_dir,
                args.scratch_dir / f"{name}-{rev_label}-alloc.json",
            )

            print(f"  [{rev_label}] {name} witness", flush=True)
            w_res = run_worker(
                py_exe,
                args.workloads,
                name,
                "witness",
                cdir,
                args.scratch_dir,
                args.scratch_dir / f"{name}-{rev_label}-witness.json",
            )
            if w_res["status"] != "passed":
                rev_res["witness_error"] = w_res

            if rev_label == "0.6.0rc1":
                print(f"  [{rev_label}] {name} profile", flush=True)
                profiles["workloads"][name] = run_worker(
                    py_exe,
                    args.workloads,
                    name,
                    "profile",
                    cdir,
                    args.scratch_dir,
                    args.scratch_dir / f"{name}-{rev_label}-profile.json",
                )
        checkpoint()

    # Run parity comparison across all saved single-target witnesses
    witness_root = args.scratch_dir / "witnesses"
    if witness_root.exists():
        subprocess.run(
            [
                str(args.rc1_python),
                str(COMPARE),
                "--witness-root",
                str(witness_root),
                "--output",
                str(args.results_dir / "parity.json"),
            ],
            check=True,
        )
    # Clean temporary witness bundles/WKBs after generating parity.json
    shutil.rmtree(witness_root, ignore_errors=True)
    print("Benchmark suite complete. Results saved to:", args.results_dir)


if __name__ == "__main__":
    main()
