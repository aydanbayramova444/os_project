"""Create the synthetic binary datasets (small / medium / large).

    python3 gen_data.py                 # small=1MiB, medium=1GiB, large=4GiB
    python3 gen_data.py --large-gb 8    # bigger large file
    python3 gen_data.py --only small    # just one file
"""
import argparse
import os
import time
from array import array

from common import (DATA_DIR, DEFAULT_SIZES, GiB, RECORD_SIZE,
                    WORDS_PER_RECORD, dataset_path, value_for)

CHUNK_RECORDS = 8192  # 8 MiB written per step


def generate(path: str, size: int) -> None:
    n_records = size // RECORD_SIZE
    template = bytearray(os.urandom(RECORD_SIZE)) * CHUNK_RECORDS
    words = memoryview(template).cast("Q")
    t0 = time.perf_counter()
    with open(path, "wb") as f:
        for start in range(0, n_records, CHUNK_RECORDS):
            n = min(CHUNK_RECORDS, n_records - start)
            ids = range(start, start + n)
            words[0:n * WORDS_PER_RECORD:WORDS_PER_RECORD] = array("Q", ids)
            words[1:n * WORDS_PER_RECORD:WORDS_PER_RECORD] = array("Q", (value_for(i) for i in ids))
            f.write(template[:n * RECORD_SIZE])
            if start and start % (CHUNK_RECORDS * 128) == 0:
                print(f"  {start * RECORD_SIZE / GiB:6.2f} GiB ...", flush=True)
    dt = time.perf_counter() - t0
    print(f"  done: {size:,} bytes, {n_records:,} records in {dt:.1f}s")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--large-gb", type=float, default=DEFAULT_SIZES["large"] / GiB)
    ap.add_argument("--medium-gb", type=float, default=DEFAULT_SIZES["medium"] / GiB)
    ap.add_argument("--only", choices=list(DEFAULT_SIZES))
    args = ap.parse_args()

    sizes = dict(DEFAULT_SIZES)
    sizes["large"] = int(args.large_gb * GiB) // RECORD_SIZE * RECORD_SIZE
    sizes["medium"] = int(args.medium_gb * GiB) // RECORD_SIZE * RECORD_SIZE

    os.makedirs(DATA_DIR, exist_ok=True)
    for name, size in sizes.items():
        if args.only and name != args.only:
            continue
        path = dataset_path(name)
        if os.path.exists(path) and os.path.getsize(path) == size:
            print(f"{name}: already exists ({size:,} bytes), skipping")
            continue
        print(f"{name}: writing {path}")
        generate(path, size)


if __name__ == "__main__":
    main()
