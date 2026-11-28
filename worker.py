"""Runs ONE (test, method, dataset) measurement in a fresh process and prints
the result as JSON. bench.py starts a new worker for every measurement so
page-fault counts and peak RSS are not polluted by earlier runs.

    python3 worker.py sequential mmap medium
"""
import json
import os
import resource
import sys
import time

from common import dataset_path
from readers import TESTS

# macOS reports ru_maxrss in bytes, Linux in kilobytes.
RSS_UNIT = 1 if sys.platform == "darwin" else 1024


def main() -> None:
    test, method, dataset = sys.argv[1:4]
    path = dataset_path(dataset)
    size = os.path.getsize(path)
    fn = TESTS[test][method]

    before = resource.getrusage(resource.RUSAGE_SELF)
    t0 = time.perf_counter()
    out = fn(path, size)
    wall = time.perf_counter() - t0
    after = resource.getrusage(resource.RUSAGE_SELF)

    out.update({
        "test": test,
        "method": method,
        "dataset": dataset,
        "file_bytes": size,
        "wall_s": wall,
        "cpu_user_s": after.ru_utime - before.ru_utime,
        "cpu_sys_s": after.ru_stime - before.ru_stime,
        "minor_faults": after.ru_minflt - before.ru_minflt,
        "major_faults": after.ru_majflt - before.ru_majflt,
        "block_inputs": after.ru_inblock - before.ru_inblock,
        "rss_start_bytes": before.ru_maxrss * RSS_UNIT,
        "peak_rss_bytes": after.ru_maxrss * RSS_UNIT,
    })
    print(json.dumps(out))


if __name__ == "__main__":
    main()
