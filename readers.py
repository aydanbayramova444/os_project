"""The two reader implementations, one function per (test, method).

Both readers do exactly the same logical work on the same data and return
the same checksum, so the only difference is HOW the bytes reach Python:

  read  -> open(..., buffering=0) + readinto()/seek()/read():
           every call is a system call, the kernel copies bytes from the
           page cache into our user-space buffer.
  mmap  -> mmap.mmap(): the file is mapped into our address space; we just
           index memory and the OS faults pages in on demand (zero-copy).
"""
import mmap
import os
import random
import struct
import time

from common import RECORD_SIZE, VALUE_WORD, WORDS_PER_RECORD

READ_BUF = 1024 * 1024          # 1 MiB user-space buffer for read()
_U64 = struct.Struct("<Q")


# ---------------------------------------------------------------- helpers
def _sum_values(words) -> int:
    """Sum the 'value' field of every record in a uint64 memoryview."""
    return sum(words[VALUE_WORD::WORDS_PER_RECORD])


def _hot_region(size: int):
    """5% of the file, taken from the middle, aligned to records."""
    length = max(RECORD_SIZE, (size // 20) // RECORD_SIZE * RECORD_SIZE)
    start = (size // 2) // RECORD_SIZE * RECORD_SIZE
    start = min(start, size - length)
    return start, length


def _sparse_offsets(size: int, count: int, seed: int = 42):
    n_records = size // RECORD_SIZE
    rnd = random.Random(seed)
    return [rnd.randrange(n_records) * RECORD_SIZE for _ in range(count)]


# ------------------------------------------------- test 1: sequential scan
def seq_read(path, size, **_):
    total = calls = 0
    buf = bytearray(READ_BUF)
    view = memoryview(buf)
    with open(path, "rb", buffering=0) as f:
        while True:
            n = f.readinto(buf)          # syscall + copy kernel -> user buffer
            calls += 1
            if not n:
                break
            with view[:n].cast("Q") as words:
                total += _sum_values(words)
    return {"checksum": total, "syscalls": calls}


def seq_mmap(path, size, **_):
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        with memoryview(mm) as raw, raw.cast("Q") as words:
            total = _sum_values(words)   # plain memory access, pages fault in
    return {"checksum": total, "syscalls": 1}


# ---------------------------------------- test 2: repeated hot-region scan
def hot_read(path, size, passes=5, **_):
    start, length = _hot_region(size)
    buf = bytearray(READ_BUF)
    view = memoryview(buf)
    pass_times, calls, total = [], 0, 0
    with open(path, "rb", buffering=0) as f:
        for _ in range(passes):
            t0 = time.perf_counter()
            f.seek(start)
            calls += 1
            left, s = length, 0
            while left:
                n = f.readinto(view[:min(READ_BUF, left)])
                calls += 1
                with view[:n].cast("Q") as words:
                    s += _sum_values(words)
                left -= n
            pass_times.append(time.perf_counter() - t0)
            total += s
    return {"checksum": total, "syscalls": calls, "pass_times": pass_times,
            "region_bytes": length}


def hot_mmap(path, size, passes=5, **_):
    start, length = _hot_region(size)
    pass_times, total = [], 0
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        with memoryview(mm) as raw:
            for _ in range(passes):
                t0 = time.perf_counter()
                with raw[start:start + length].cast("Q") as words:
                    total += _sum_values(words)
                pass_times.append(time.perf_counter() - t0)
    return {"checksum": total, "syscalls": 1, "pass_times": pass_times,
            "region_bytes": length}


# ----------------------------------------- test 3: sparse random lookups
def sparse_read(path, size, lookups=100_000, **_):
    total = 0
    with open(path, "rb", buffering=0) as f:
        for off in _sparse_offsets(size, lookups):
            f.seek(off + 8)              # 1 syscall
            total += _U64.unpack(f.read(8))[0]   # 1 more syscall + copy
    return {"checksum": total, "syscalls": 2 * lookups, "lookups": lookups}


def sparse_mmap(path, size, lookups=100_000, **_):
    total = 0
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        for off in _sparse_offsets(size, lookups):
            total += _U64.unpack_from(mm, off + 8)[0]   # touches 1 page
    return {"checksum": total, "syscalls": 1, "lookups": lookups}


TESTS = {
    "sequential": {"read": seq_read, "mmap": seq_mmap},
    "hot": {"read": hot_read, "mmap": hot_mmap},
    "sparse": {"read": sparse_read, "mmap": sparse_mmap},
}
