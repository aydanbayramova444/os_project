"""Benchmark runner: read() vs mmap() on every test and dataset.

    python3 bench.py                                  # all tests, all datasets
    python3 bench.py --tests sparse --datasets large  # one live demo case
    python3 bench.py --cold                           # drop OS page cache before
                                                      # every run (asks for sudo)
Results go to results/results.json, results/results.csv and results/report.html.
"""
import argparse
import csv
import json
import os
import statistics
import subprocess
import sys
import time

from common import RESULTS_DIR, dataset_path
from readers import TESTS

HERE = os.path.dirname(os.path.abspath(__file__))
METHODS = ["read", "mmap"]
DATASETS = ["small", "medium", "large"]


def drop_caches() -> None:
    """Empty the OS page cache so the next run must go to disk (cold)."""
    if sys.platform == "darwin":
        cmd = ["sudo", "purge"]
    else:
        cmd = ["sudo", "sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"]
    subprocess.run(cmd, check=True)
    time.sleep(0.5)


def run_worker(test: str, method: str, dataset: str) -> dict:
    proc = subprocess.run(
        [sys.executable, os.path.join(HERE, "worker.py"), test, method, dataset],
        capture_output=True, text=True, cwd=HERE,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr)
    return json.loads(proc.stdout)


def throughput(r: dict) -> tuple[float, str]:
    if r["test"] == "sequential":
        return r["file_bytes"] / r["wall_s"] / 2**20, "MiB/s"
    if r["test"] == "hot":
        return r["region_bytes"] * len(r["pass_times"]) / r["wall_s"] / 2**20, "MiB/s"
    return r["lookups"] / r["wall_s"], "lookups/s"


def fmt_bytes(n: float) -> str:
    for unit in ["B", "KiB", "MiB", "GiB"]:
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tests", nargs="+", default=list(TESTS), choices=list(TESTS))
    ap.add_argument("--datasets", nargs="+", default=DATASETS, choices=DATASETS)
    ap.add_argument("--repeat", type=int, default=3, help="runs per case, median is kept")
    ap.add_argument("--cold", action="store_true", help="drop page cache before every run")
    args = ap.parse_args()

    datasets = [d for d in args.datasets if os.path.exists(dataset_path(d))]
    missing = set(args.datasets) - set(datasets)
    if missing:
        print(f"! missing datasets {sorted(missing)} - run gen_data.py first")
    if not datasets:
        sys.exit(1)

    mode = "cold" if args.cold else "warm"
    print(f"mode={mode}  repeat={args.repeat}\n")
    header = f"{'test':<11}{'dataset':<8}{'method':<6}{'time':>10}{'throughput':>22}" \
             f"{'minor flt':>11}{'major flt':>10}{'syscalls':>10}{'peak RSS':>12}"
    print(header)
    print("-" * len(header))

    results = []
    for test in args.tests:
        for dataset in datasets:
            case = {}
            for method in METHODS:
                runs = []
                for _ in range(args.repeat):
                    if args.cold:
                        drop_caches()
                    runs.append(run_worker(test, method, dataset))
                runs.sort(key=lambda r: r["wall_s"])
                best = dict(runs[len(runs) // 2])            # median run
                best["mode"] = mode
                best["all_wall_s"] = [r["wall_s"] for r in runs]
                best["throughput"], best["throughput_unit"] = throughput(best)
                case[method] = best
                results.append(best)
                print(f"{test:<11}{dataset:<8}{method:<6}"
                      f"{best['wall_s'] * 1000:>8.1f}ms"
                      f"{best['throughput']:>12,.0f} {best['throughput_unit']:<9}"
                      f"{best['minor_faults']:>11,}{best['major_faults']:>10,}"
                      f"{best['syscalls']:>10,}{fmt_bytes(best['peak_rss_bytes']):>12}")
            ok = case["read"]["checksum"] == case["mmap"]["checksum"]
            speedup = case["read"]["wall_s"] / case["mmap"]["wall_s"]
            print(f"{'':<25}checksum {'OK' if ok else 'MISMATCH!'}   "
                  f"mmap is {speedup:.2f}x {'faster' if speedup >= 1 else 'slower'}\n")
            if not ok:
                sys.exit("checksums differ - readers are not doing the same work")

    os.makedirs(RESULTS_DIR, exist_ok=True)
    with open(os.path.join(RESULTS_DIR, "results.json"), "w") as f:
        json.dump(results, f, indent=2)
    cols = ["test", "dataset", "method", "mode", "file_bytes", "wall_s", "throughput",
            "throughput_unit", "cpu_user_s", "cpu_sys_s", "minor_faults", "major_faults",
            "block_inputs", "syscalls", "rss_start_bytes", "peak_rss_bytes", "checksum"]
    with open(os.path.join(RESULTS_DIR, "results.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(results)

    import report
    out = report.build(results)
    print(f"saved results/results.csv, results/results.json and {os.path.relpath(out, HERE)}")


if __name__ == "__main__":
    main()
