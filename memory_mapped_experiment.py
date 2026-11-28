"""
Memory-Mapped File Performance Analysis: mmap() vs read() experiment
Python 3.9+, standard library only. Works on macOS, Linux and Windows.

    python memory_mapped_experiment.py              # default, fast (16, 64, 256 MB), ~10 s
    python memory_mapped_experiment.py --quick      # very fast check (1, 16, 64 MB)
    python memory_mapped_experiment.py --full       # paper-like sizes (1 MB, 1 GB, 4 GB), slow
    python memory_mapped_experiment.py --sizes 1 1024 8192
    python memory_mapped_experiment.py --cold       # empty OS page cache before every
                                                    # run (macOS/Linux, asks for sudo)

What is measured (each run in a FRESH process, so counters are not mixed):
    elapsed time, startup time (time until the first byte is available),
    throughput, minor/major page faults, resident memory (RSS) and virtual
    size (VSZ) while the data is in use, user/kernel CPU time, number of
    system calls, and a checksum that must be identical for read() and mmap()
    (proof that both did the same work).

Tests (from the paper):
    1. sequential  - scan the whole file
    2. hot-region  - scan the same 5% region 10 times (first pass = cold,
                     later passes = warm, served from the page cache)
    3. sparse      - read randomly chosen 4 KiB blocks covering 1%, 10%, 50%
                     of the file (low -> high access density)
Extra:
    4. address space - maps the biggest file, touches it step by step and
                     records VSZ vs RSS (lazy loading) plus the real layout
                     of the process: code, heap, shared libraries, mapped file,
                     stack (macOS: vmmap, Linux: /proc/self/smaps,
                     Windows: VirtualQuery + QueryWorkingSetEx)

Outputs:
    experiment_results.csv   every measurement
    comparison_table.md      final read() vs mmap() comparison table
    address_space.txt        process address-space diagram
    index.html               interactive report (open it or deploy to Vercel)
"""

import argparse
import csv
import json
import mmap
import os
import platform
import random
import re
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# ----------------------------------------------------------------- settings
HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "mmap_test_data"
OUTPUT_CSV = HERE / "experiment_results.csv"
OUTPUT_TABLE = HERE / "comparison_table.md"
OUTPUT_LAYOUT = HERE / "address_space.txt"
OUTPUT_HTML = HERE / "index.html"

DEFAULT_SIZES_MB = [16, 64, 256]  # fast default
QUICK_SIZES_MB = [1, 16, 64]      # a few seconds
FULL_SIZES_MB = [1, 1024, 4096]   # paper: 1 MB, 1 GB, 64 GB (scaled to a laptop)

RECORD_SIZE = 1024                # 1 MB = 1,024 records, 1 GB = 1,048,576 records
WORDS_PER_RECORD = RECORD_SIZE // 8
CHUNK_SIZE = 1024 * 1024          # 1 MiB buffer for read()
PAGE_BLOCK = 4096                 # 4 KiB = one OS page, unit of sparse access
HOT_REGION_PERCENT = 5
HOT_REPEATS = 10
SPARSE_DENSITIES = [1, 10, 50]    # percent of the file that is read
LAYOUT_STEPS = [1, 10, 50, 100]   # percent of the mapped file touched step by step
RANDOM_SEED = 42

SYSTEM = platform.system()
MB = 1024 * 1024


# ------------------------------------------------------------------ dataset
def value_for(record_id: int) -> int:
    return (record_id * 2654435761) % 1000


def make_dataset(path: Path, size_bytes: int) -> None:
    """Write fixed-size records: [id: uint64][value: uint64][payload...].
    Written chunk by chunk, so the whole file is never held in RAM."""
    if path.exists() and path.stat().st_size == size_bytes:
        return
    DATA_DIR.mkdir(exist_ok=True)
    from array import array

    records_per_chunk = CHUNK_SIZE // RECORD_SIZE * 8          # 8 MiB per write
    template = bytearray(os.urandom(RECORD_SIZE)) * records_per_chunk
    words = memoryview(template).cast("Q")
    n_records = size_bytes // RECORD_SIZE
    with path.open("wb") as f:
        for start in range(0, n_records, records_per_chunk):
            n = min(records_per_chunk, n_records - start)
            ids = range(start, start + n)
            end = n * WORDS_PER_RECORD
            words[0:end:WORDS_PER_RECORD] = array("Q", ids)
            words[1:end:WORDS_PER_RECORD] = array("Q", (value_for(i) for i in ids))
            f.write(template[:n * RECORD_SIZE])


def checksum(buffer) -> int:
    """Sum the 'value' field of every record in the buffer.
    Cheap on purpose: a heavy hash (SHA-256) would hide the I/O difference."""
    with memoryview(buffer).cast("Q") as words:
        return sum(words[1::WORDS_PER_RECORD])


# ------------------------------------------------- memory: current RSS / VSZ
_mach = None


def _mach_task_info():
    """macOS: current resident and virtual size via task_info()."""
    global _mach
    import ctypes
    if _mach is None:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")

        class TimeValue(ctypes.Structure):
            _fields_ = [("seconds", ctypes.c_int), ("microseconds", ctypes.c_int)]

        class MachTaskBasicInfo(ctypes.Structure):
            _fields_ = [("virtual_size", ctypes.c_uint64),
                        ("resident_size", ctypes.c_uint64),
                        ("resident_size_max", ctypes.c_uint64),
                        ("user_time", TimeValue),
                        ("system_time", TimeValue),
                        ("policy", ctypes.c_int),
                        ("suspend_count", ctypes.c_int)]

        task = ctypes.c_uint.in_dll(lib, "mach_task_self_").value
        _mach = (lib, MachTaskBasicInfo, task)
    lib, Info, task = _mach
    info = Info()
    count = ctypes.c_uint(ctypes.sizeof(Info) // 4)
    MACH_TASK_BASIC_INFO = 20
    if lib.task_info(task, MACH_TASK_BASIC_INFO, ctypes.byref(info), ctypes.byref(count)) != 0:
        return None, None
    return info.resident_size, info.virtual_size


def _windows_counters():
    import ctypes
    from ctypes import wintypes

    class PMC(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t)]

    k32 = _win_api()[1]
    k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
    k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    c = PMC()
    c.cb = ctypes.sizeof(c)
    # GetCurrentProcess() returns a pseudo-handle (-1); it must be passed as a
    # pointer-sized HANDLE, otherwise the call fails on 64-bit Windows.
    if not k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb):
        return None
    return c


# Windows: walk the address space with VirtualQuery()
MEM_COMMIT, MEM_RESERVE, MEM_FREE = 0x1000, 0x2000, 0x10000
MEM_PRIVATE, MEM_MAPPED, MEM_IMAGE = 0x20000, 0x40000, 0x1000000
_win = None


def _win_api():
    global _win
    if _win is None:
        import ctypes
        from ctypes import wintypes

        class MBI(ctypes.Structure):          # MEMORY_BASIC_INFORMATION (64-bit)
            _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                        ("AllocationProtect", wintypes.DWORD), ("PartitionId", wintypes.WORD),
                        ("RegionSize", ctypes.c_size_t), ("State", wintypes.DWORD),
                        ("Protect", wintypes.DWORD), ("Type", wintypes.DWORD)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.VirtualQuery.argtypes = [ctypes.c_void_p, ctypes.POINTER(MBI), ctypes.c_size_t]
        k32.VirtualQuery.restype = ctypes.c_size_t
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.GetProcessHeap.restype = wintypes.HANDLE
        k32.K32GetMappedFileNameW.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                              wintypes.LPWSTR, wintypes.DWORD]
        k32.K32QueryWorkingSetEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        _win = (ctypes, k32, MBI)
    return _win


def _windows_walk():
    """Yield (base, size, state, type, allocation_base) for every region."""
    ctypes, k32, MBI = _win_api()
    mbi = MBI()
    addr, limit = 0, 0x7FFFFFFFFFFF
    while addr < limit and k32.VirtualQuery(ctypes.c_void_p(addr), ctypes.byref(mbi),
                                            ctypes.sizeof(mbi)):
        base = mbi.BaseAddress or 0
        yield base, mbi.RegionSize, mbi.State, mbi.Type, mbi.AllocationBase or 0
        if mbi.RegionSize == 0:
            break
        addr = base + mbi.RegionSize


def _windows_vsz():
    """Reserved + committed virtual memory of the process (like VSZ)."""
    try:
        return sum(size for _, size, state, _, _ in _windows_walk() if state != MEM_FREE)
    except Exception:
        return None


def _windows_resident(start: int, size: int):
    """How many bytes of [start, start+size) are in the working set (= RSS)."""
    ctypes, k32, _ = _win_api()

    class WSEX(ctypes.Structure):            # PSAPI_WORKING_SET_EX_INFORMATION
        _fields_ = [("VirtualAddress", ctypes.c_void_p), ("Attributes", ctypes.c_size_t)]

    pages = size // PAGE_BLOCK
    info = (WSEX * pages)()
    for i in range(pages):
        info[i].VirtualAddress = start + i * PAGE_BLOCK
    if not k32.K32QueryWorkingSetEx(k32.GetCurrentProcess(), ctypes.cast(info, ctypes.c_void_p), ctypes.sizeof(info)):
        return None
    return sum(1 for e in info if e.Attributes & 1) * PAGE_BLOCK   # bit 0 = Valid


def _windows_regions(mapped_path: Path):
    ctypes, k32, _ = _win_api()
    proc = k32.GetCurrentProcess()
    target = str(mapped_path.resolve())[2:].lower()        # drop "C:"
    exe = Path(sys.executable).name.lower()
    heap_base = k32.GetProcessHeap() or 0
    names = {}
    code, libs, heap, stack, mapped = [], [], [], [], []
    for base, size, state, typ, alloc in _windows_walk():
        if state == MEM_FREE:
            continue
        item = [base, base + size, size, None]
        if typ in (MEM_IMAGE, MEM_MAPPED):
            if alloc not in names:
                buf = ctypes.create_unicode_buffer(1024)
                k32.K32GetMappedFileNameW(proc, ctypes.c_void_p(alloc), buf, 1024)
                names[alloc] = buf.value.lower()
            name = names[alloc]
            if typ == MEM_MAPPED and name.endswith(target):
                mapped.append(item)
            elif typ == MEM_IMAGE:
                (code if name.endswith("\\" + exe) else libs).append(item)
        elif typ == MEM_PRIVATE and alloc == heap_base:
            heap.append(item)
    for m in mapped:
        m[3] = _windows_resident(m[0], m[2])
    try:
        lo, hi = ctypes.c_size_t(), ctypes.c_size_t()
        k32.GetCurrentThreadStackLimits(ctypes.byref(lo), ctypes.byref(hi))
        stack.append([lo.value, hi.value, hi.value - lo.value, None])
    except Exception:
        pass
    return [tuple(i) for i in code], [tuple(i) for i in libs], [tuple(i) for i in heap], \
           [tuple(i) for i in stack], [tuple(i) for i in mapped]


def mem_now():
    """(current RSS bytes, current VSZ bytes) of this process. None if unknown."""
    try:
        if SYSTEM == "Linux":
            with open("/proc/self/statm", encoding="ascii") as f:
                size, resident = map(int, f.read().split()[:2])
            page = os.sysconf("SC_PAGE_SIZE")
            return resident * page, size * page
        if SYSTEM == "Darwin":
            return _mach_task_info()
        if SYSTEM == "Windows":
            c = _windows_counters()
            return (c.WorkingSetSize, _windows_vsz()) if c else (None, None)
    except Exception:
        pass
    return None, None


def get_counters() -> dict:
    """CPU time and page-fault counters of this process."""
    cpu = os.times()
    out = {"cpu_user": cpu.user, "cpu_sys": cpu.system, "minor": None, "major": None}
    if SYSTEM == "Windows":
        c = _windows_counters()
        if c:
            out["minor"] = c.PageFaultCount       # Windows: total faults, not split
        return out
    import resource
    u = resource.getrusage(resource.RUSAGE_SELF)
    out["minor"], out["major"] = u.ru_minflt, u.ru_majflt
    return out


def diff(a, b):
    return None if a is None or b is None else max(0, b - a)


def to_mb(n):
    return None if n is None else round(n / MB, 2)


# ---------------------------------------------------------- access patterns
def hot_region(size: int):
    """5% of the file taken from the middle, aligned to records."""
    length = max(RECORD_SIZE, size * HOT_REGION_PERCENT // 100 // RECORD_SIZE * RECORD_SIZE)
    start = min(size // 2 // RECORD_SIZE * RECORD_SIZE, size - length)
    return start, length


def sparse_offsets(size: int, density: int):
    """Random 4 KiB blocks (no repeats) covering `density` percent of the file."""
    total_blocks = max(1, size // PAGE_BLOCK)
    count = max(1, min(total_blocks, total_blocks * density // 100))
    rnd = random.Random(RANDOM_SEED)
    return [b * PAGE_BLOCK for b in rnd.sample(range(total_blocks), count)]


# --------------------------------------------------------- read() versions
# Every function measures memory (`mem`) at the end of the work, while its
# buffer / mapping is still alive: that is the memory the method really uses.
def read_sequential(path: Path, size: int, density: int) -> dict:
    t0 = time.perf_counter()
    first = None
    total = calls = 0
    buf = bytearray(CHUNK_SIZE)
    view = memoryview(buf)
    with open(path, "rb", buffering=0) as f:          # unbuffered: 1 call = 1 syscall
        while True:
            n = f.readinto(buf)                       # kernel copies into our buffer
            calls += 1
            if not n:
                break
            if first is None:
                first = time.perf_counter() - t0
            total += checksum(view[:n])
        mem = mem_now()
    return {"startup": first, "checksum": total, "syscalls": calls, "mem": mem}


def read_hot_region(path: Path, size: int, density: int) -> dict:
    start, length = hot_region(size)
    t0 = time.perf_counter()
    first = None
    total = calls = 0
    passes = []
    buf = bytearray(CHUNK_SIZE)
    view = memoryview(buf)
    with open(path, "rb", buffering=0) as f:
        for _ in range(HOT_REPEATS):
            p0 = time.perf_counter()
            f.seek(start)
            calls += 1
            left = length
            while left:
                n = f.readinto(view[:min(CHUNK_SIZE, left)])
                calls += 1
                if first is None:
                    first = time.perf_counter() - t0
                total += checksum(view[:n])
                left -= n
            passes.append(time.perf_counter() - p0)
        mem = mem_now()
    return {"startup": first, "checksum": total, "syscalls": calls, "mem": mem,
            "pass_times": passes, "bytes_touched": length * HOT_REPEATS}


def read_sparse(path: Path, size: int, density: int) -> dict:
    offsets = sparse_offsets(size, density)
    t0 = time.perf_counter()
    first = None
    total = calls = 0
    buf = bytearray(PAGE_BLOCK)
    with open(path, "rb", buffering=0) as f:
        for off in offsets:
            f.seek(off)                               # syscall 1
            n = f.readinto(buf)                       # syscall 2 + copy
            calls += 2
            if first is None:
                first = time.perf_counter() - t0
            total += checksum(memoryview(buf)[:n])
        mem = mem_now()
    return {"startup": first, "checksum": total, "syscalls": calls, "mem": mem,
            "bytes_touched": len(offsets) * PAGE_BLOCK}


# ---------------------------------------------------------- mmap() versions
def mmap_sequential(path: Path, size: int, density: int) -> dict:
    t0 = time.perf_counter()
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        with memoryview(mm) as view:
            _ = view[0]                               # first page fault
            first = time.perf_counter() - t0
            total = 0
            for off in range(0, size, CHUNK_SIZE):    # same 1 MiB steps as read()
                total += checksum(view[off:off + CHUNK_SIZE])
        mem = mem_now()
    return {"startup": first, "checksum": total, "syscalls": 1, "mem": mem}


def mmap_hot_region(path: Path, size: int, density: int) -> dict:
    start, length = hot_region(size)
    t0 = time.perf_counter()
    first = None
    total = 0
    passes = []
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        with memoryview(mm) as view:
            for _ in range(HOT_REPEATS):
                p0 = time.perf_counter()
                for off in range(start, start + length, CHUNK_SIZE):
                    with view[off:min(off + CHUNK_SIZE, start + length)] as part:
                        if first is None:
                            _ = part[0]
                            first = time.perf_counter() - t0
                        total += checksum(part)
                passes.append(time.perf_counter() - p0)
        mem = mem_now()
    return {"startup": first, "checksum": total, "syscalls": 1, "mem": mem,
            "pass_times": passes, "bytes_touched": length * HOT_REPEATS}


def mmap_sparse(path: Path, size: int, density: int) -> dict:
    offsets = sparse_offsets(size, density)
    t0 = time.perf_counter()
    first = None
    total = 0
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        with memoryview(mm) as view:
            for off in offsets:
                with view[off:off + PAGE_BLOCK] as block:   # touching it faults 1 page
                    if first is None:
                        _ = block[0]
                        first = time.perf_counter() - t0
                    total += checksum(block)
        mem = mem_now()
    return {"startup": first, "checksum": total, "syscalls": 1, "mem": mem,
            "bytes_touched": len(offsets) * PAGE_BLOCK}


TESTS = {
    ("sequential", "read"): read_sequential,
    ("sequential", "mmap"): mmap_sequential,
    ("hot-region", "read"): read_hot_region,
    ("hot-region", "mmap"): mmap_hot_region,
    ("sparse", "read"): read_sparse,
    ("sparse", "mmap"): mmap_sparse,
}


# ----------------------------------------------------- worker (child proc)
def worker(pattern: str, method: str, size_mb: int, density: int) -> None:
    path = DATA_DIR / f"dataset_{size_mb}MB.bin"
    size = path.stat().st_size
    rss0, vsz0 = mem_now()
    before = get_counters()
    t0 = time.perf_counter()
    r = TESTS[(pattern, method)](path, size, density)
    elapsed = time.perf_counter() - t0
    after = get_counters()
    rss1, vsz1 = r["mem"]

    touched = r.get("bytes_touched", size)
    passes = r.get("pass_times")
    print(json.dumps({
        "file_MB": size_mb,
        "pattern": pattern,
        "density_percent": density if pattern == "sparse" else "",
        "method": method,
        "startup_ms": round((r["startup"] or elapsed) * 1000, 3),
        "elapsed_s": round(elapsed, 5),
        "throughput_MBps": round(touched / elapsed / MB, 1),
        "minor_faults": diff(before["minor"], after["minor"]),
        "major_faults": diff(before["major"], after["major"]),
        "rss_before_MB": to_mb(rss0),
        "rss_during_MB": to_mb(rss1),
        "rss_growth_MB": to_mb(diff(rss0, rss1)),
        "vsz_growth_MB": to_mb(diff(vsz0, vsz1)),
        "cpu_user_ms": round((after["cpu_user"] - before["cpu_user"]) * 1000, 1),
        "cpu_kernel_ms": round((after["cpu_sys"] - before["cpu_sys"]) * 1000, 1),
        "syscalls": r["syscalls"],
        "hot_cold_pass_ms": round(passes[0] * 1000, 2) if passes else "",
        "hot_warm_pass_ms": round(statistics.mean(passes[1:]) * 1000, 2) if passes else "",
        "pass_times_ms": [round(p * 1000, 3) for p in passes] if passes else "",
        "checksum": r["checksum"],
    }))


# ------------------------------------------- address space (child process)
_SIZE_RE = re.compile(r"([\d.]+)([KMGT]?)")


def _parse_size(text: str) -> int:
    m = _SIZE_RE.fullmatch(text.strip())
    if not m:
        return 0
    mult = {"": 1, "K": 1024, "M": MB, "G": 1024 * MB, "T": 1024 ** 4}[m.group(2)]
    return int(float(m.group(1)) * mult)


def _group(kind, label, items):
    if not items:
        return None
    return {"kind": kind, "label": label,
            "start": min(i[0] for i in items), "end": max(i[1] for i in items),
            "size": sum(i[2] for i in items),
            "resident": None if any(i[3] is None for i in items) else sum(i[3] for i in items),
            "regions": len(items)}


def read_regions(mapped_path: Path) -> list:
    """Real memory regions of this process, grouped like the textbook diagram."""
    target = str(mapped_path.resolve())
    code, libs, heap, stack, mapped = [], [], [], [], []

    if SYSTEM == "Darwin":
        out = subprocess.run(["vmmap", "-wide", str(os.getpid())],
                             capture_output=True, text=True).stdout
        line_re = re.compile(r"^(?P<name>\S.*?)\s+(?P<a>[0-9a-f]+)-(?P<b>[0-9a-f]+)\s+"
                             r"\[\s*(?P<v>[\d.]+[KMGT]?)\s+(?P<r>[\d.]+[KMGT]?)")
        for line in out.splitlines():
            m = line_re.match(line)
            if not m:
                continue
            name = m.group("name").strip()
            a, b = int(m.group("a"), 16), int(m.group("b"), 16)
            item = (a, b, _parse_size(m.group("v")), _parse_size(m.group("r")))
            detail = re.search(r"SM=\S+\s+(.*)$", line)
            detail = detail.group(1).strip() if detail else ""
            if name == "mapped file" and detail == target:
                mapped.append(item)
            elif name == "__TEXT":
                (libs if (".dylib" in detail or "/System/Library" in detail
                          or "lib-dynload" in detail) else code).append(item)
            elif name.startswith("MALLOC"):
                heap.append(item)
            elif name.startswith("Stack") and "Guard" not in name and not stack:
                stack.append(item)                    # main thread stack

    elif SYSTEM == "Linux":
        exe = os.path.realpath(sys.executable)
        head_re = re.compile(r"^([0-9a-f]+)-([0-9a-f]+)\s+(\S+)\s+\S+\s+\S+\s+\d+\s*(.*)$")
        current = None
        with open("/proc/self/smaps", encoding="utf-8", errors="replace") as f:
            for line in f:
                m = head_re.match(line)
                if m:
                    a, b = int(m.group(1), 16), int(m.group(2), 16)
                    current = [a, b, b - a, 0, m.group(3), m.group(4).strip()]
                    p, perms = current[5], current[4]
                    if p == target:
                        mapped.append(current)
                    elif p == "[heap]":
                        heap.append(current)
                    elif p == "[stack]":
                        stack.append(current)
                    elif "x" in perms and p == exe:
                        code.append(current)
                    elif "x" in perms and ".so" in p:
                        libs.append(current)
                elif line.startswith("Rss:") and current is not None:
                    current[3] = int(line.split()[1]) * 1024
        code, libs, heap, stack, mapped = ([tuple(i[:4]) for i in g]
                                           for g in (code, libs, heap, stack, mapped))
    elif SYSTEM == "Windows":
        try:
            code, libs, heap, stack, mapped = _windows_regions(mapped_path)
        except Exception:
            return []
    else:
        return []

    groups = [
        _group("stack", "Stack", stack),
        _group("mapped", f"Memory-mapped file ({mapped_path.name})", mapped),
        _group("libs", "Shared libraries", libs),
        _group("heap", "Heap (dynamic allocation)", heap),
        _group("code", "Code segment (Python executable)", code[:1] if SYSTEM == "Darwin" else code),
    ]
    return sorted([g for g in groups if g], key=lambda g: g["start"], reverse=True)


def layout_worker(size_mb: int) -> None:
    """Map the file, touch it step by step and record VSZ / RSS + layout."""
    path = DATA_DIR / f"dataset_{size_mb}MB.bin"
    size = path.stat().st_size
    steps, regions = [], []
    base_rss, base_vsz = mem_now()

    def record(label, touched):
        rss, vsz = mem_now()
        steps.append({"label": label, "touched_MB": round(touched / MB, 2),
                      "rss_growth_MB": to_mb(diff(base_rss, rss)),
                      "vsz_growth_MB": to_mb(diff(base_vsz, vsz))})

    record("Before mmap()", 0)
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        record("After mmap()", 0)
        with memoryview(mm) as view:
            prev = 0
            for pct in LAYOUT_STEPS:
                end = size * pct // 100 // PAGE_BLOCK * PAGE_BLOCK or PAGE_BLOCK
                with view[prev:end:PAGE_BLOCK] as pages:      # 1 byte per page
                    sum(pages)
                prev = end
                record(f"Touched {pct}%", end)
                if pct == 10:
                    regions = read_regions(path)               # snapshot at 10%
    print(json.dumps({"file_MB": size_mb, "file_bytes": size, "steps": steps,
                      "regions": regions, "snapshot_touched_percent": 10}))


def human(n) -> str:
    if n is None:
        return "n/a"
    return f"{n / MB:,.1f} MB" if n >= MB else f"{n / 1024:,.0f} KB"


def layout_diagram(layout: dict) -> str:
    """ASCII version of the process address-space diagram."""
    if not layout.get("regions"):
        return "Address-space layout is not available on this OS.\n"
    w = 74
    lines = ["HIGH MEMORY ADDRESS", "+" + "-" * (w - 2) + "+"]
    for g in layout["regions"]:
        title = g["label"] + (f"  [{g['regions']} regions]" if g["regions"] > 1 else "")
        rng = f"0x{g['start']:012x} - 0x{g['end']:012x}"
        mem = f"virtual {human(g['size'])} | resident {human(g['resident'])}"
        for text in (title, rng, mem):
            lines.append("| " + text.ljust(w - 4) + " |")
        if g["kind"] == "mapped" and g["size"] and g["resident"] is not None:
            share = g["resident"] / g["size"]
            bar_w = w - 30
            filled = round(bar_w * share)
            lines.append("| " + f"resident [{'#' * filled}{'.' * (bar_w - filled)}] {share:5.1%}".ljust(w - 4) + " |")
            lines.append("| " + "(# = resident pages, . = non-resident: reserved, not loaded)".ljust(w - 4) + " |")
        lines.append("+" + "-" * (w - 2) + "+")
    lines.append("LOW MEMORY ADDRESS")
    lines.append(f"Snapshot taken after touching {layout['snapshot_touched_percent']}% "
                 f"of the {layout['file_MB']} MB mapped file.")
    lines.append("")
    lines.append("Lazy loading (growth since process start):")
    lines.append(f"  {'step':<16}{'touched':>12}{'VSZ growth':>14}{'RSS growth':>14}")
    for s in layout["steps"]:
        vsz = "n/a" if s["vsz_growth_MB"] is None else f"{s['vsz_growth_MB']:,.1f} MB"
        rss = "n/a" if s["rss_growth_MB"] is None else f"{s['rss_growth_MB']:,.1f} MB"
        lines.append(f"  {s['label']:<16}{s['touched_MB']:>9,.1f} MB{vsz:>14}{rss:>14}")
    return "\n".join(lines) + "\n"


# ------------------------------------------------- final comparison table
def case_label(row) -> str:
    return row["pattern"] + (f" {row['density_percent']}%" if row["pattern"] == "sparse" else "")


def build_comparison(results: list) -> list:
    table = []
    by_key = {}
    for r in results:
        by_key.setdefault((r["file_MB"], case_label(r)), {})[r["method"]] = r
    for (size_mb, label), pair in by_key.items():
        rd, mm = pair["read"], pair["mmap"]
        speed = rd["elapsed_s"] / mm["elapsed_s"] if mm["elapsed_s"] else 0
        table.append({
            "file_MB": size_mb, "test": label,
            "read_ms": round(rd["elapsed_s"] * 1000, 2), "mmap_ms": round(mm["elapsed_s"] * 1000, 2),
            "speedup": round(speed, 2),
            "winner": "mmap" if speed > 1.05 else "read" if speed < 0.95 else "tie",
            "read_syscalls": rd["syscalls"], "mmap_syscalls": mm["syscalls"],
            "read_faults": rd["minor_faults"], "mmap_faults": mm["minor_faults"],
            "read_rss_MB": rd["rss_growth_MB"], "mmap_rss_MB": mm["rss_growth_MB"],
            "checksum_ok": rd["checksum"] == mm["checksum"],
        })
    return table


def conclusions(table: list) -> list:
    out = []
    by_test = {}
    for t in table:
        by_test.setdefault(t["test"].split()[0], []).append(t["speedup"])
    for test, sp in by_test.items():
        out.append(f"{test}: mmap is on average {statistics.mean(sp):.2f}x the speed of read() "
                   f"(range {min(sp):.2f}x - {max(sp):.2f}x).")
    best = max(table, key=lambda t: t["speedup"])
    out.append(f"Biggest win for mmap: {best['test']} on {best['file_MB']} MB "
               f"({best['speedup']:.2f}x faster).")
    losses = [t for t in table if t["winner"] == "read"]
    if losses:
        out.append("read() was faster in: " + ", ".join(f"{t['test']} @ {t['file_MB']} MB"
                                                       for t in losses) +
                   " - mapping a file has a fixed setup cost that small reads do not pay.")
    big = max(table, key=lambda t: t["read_syscalls"])
    out.append(f"System calls: read() needed up to {big['read_syscalls']:,} calls "
               f"({big['test']} @ {big['file_MB']} MB); mmap needed 1 (the map itself).")
    rss = [t for t in table if t["mmap_rss_MB"] is not None and t["read_rss_MB"] is not None]
    if rss:
        t = max(rss, key=lambda t: t["mmap_rss_MB"])
        out.append(f"Memory trade-off: mmap pages count in RSS ({t['mmap_rss_MB']:,.1f} MB for "
                   f"{t['test']} @ {t['file_MB']} MB) while read() only keeps its "
                   f"{CHUNK_SIZE // MB} MiB buffer ({t['read_rss_MB']:,.1f} MB).")
    if all(t["checksum_ok"] for t in table):
        out.append("All checksums match: both methods processed exactly the same data.")
    return out


def table_markdown(table: list, notes: list) -> str:
    head = ("| File | Test | read() | mmap() | Speed-up | Winner | Syscalls read / mmap "
            "| Minor faults read / mmap | RSS growth read / mmap | Checksum |\n"
            "|---:|---|---:|---:|---:|:---:|---:|---:|---:|:---:|\n")
    rows = "".join(
        f"| {t['file_MB']} MB | {t['test']} | {t['read_ms']} ms | {t['mmap_ms']} ms "
        f"| {t['speedup']}x | {t['winner']} | {t['read_syscalls']:,} / {t['mmap_syscalls']:,} "
        f"| {t['read_faults']} / {t['mmap_faults']} | {t['read_rss_MB']} / {t['mmap_rss_MB']} MB "
        f"| {'OK' if t['checksum_ok'] else 'MISMATCH'} |\n" for t in table)
    return ("# Final comparison: read() vs mmap()\n\n" + head + rows +
            "\n## Conclusions\n\n" + "".join(f"- {n}\n" for n in notes))


# ------------------------------------------------------- runner (parent)
def drop_page_cache() -> None:
    if SYSTEM == "Darwin":
        subprocess.run(["sudo", "purge"], check=True)
    elif SYSTEM == "Linux":
        subprocess.run(["sudo", "sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"], check=True)
    else:
        raise SystemExit("--cold is not supported on Windows (use RAMMap 'Empty Standby List').")
    time.sleep(0.5)


def run_child(*args) -> dict:
    proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), *map(str, args)],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr)
    return json.loads(proc.stdout)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--quick", action="store_true", help="tiny sizes, a few seconds")
    ap.add_argument("--full", action="store_true", help="paper-like sizes: 1 MB, 1 GB, 4 GB (slow)")
    ap.add_argument("--sizes", type=int, nargs="+", help="file sizes in MB")
    ap.add_argument("--repeat", type=int, default=3, help="runs per case; median is kept")
    ap.add_argument("--cold", action="store_true", help="drop page cache before every run")
    ap.add_argument("--worker", nargs=4, help=argparse.SUPPRESS)
    ap.add_argument("--worker-layout", type=int, help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.worker:
        pattern, method, size_mb, density = args.worker
        worker(pattern, method, int(size_mb), int(density))
        return
    if args.worker_layout:
        layout_worker(args.worker_layout)
        return

    sizes = args.sizes or (FULL_SIZES_MB if args.full else
                           QUICK_SIZES_MB if args.quick else DEFAULT_SIZES_MB)
    started = time.perf_counter()
    mode = "cold" if args.cold else "warm"
    print(f"{SYSTEM} | Python {platform.python_version()} | mode={mode} | repeat={args.repeat}")

    results = []
    for size_mb in sizes:
        path = DATA_DIR / f"dataset_{size_mb}MB.bin"
        print(f"\nCreating/checking {path.name} ({size_mb} MB) ...", flush=True)
        make_dataset(path, size_mb * MB)

        cases = [("sequential", 0), ("hot-region", 0)]
        cases += [("sparse", d) for d in SPARSE_DENSITIES]

        for pattern, density in cases:
            rows = {}
            for method in ("read", "mmap"):
                runs = []
                for _ in range(args.repeat):
                    if args.cold:
                        drop_page_cache()
                    runs.append(run_child("--worker", pattern, method, size_mb, density))
                runs.sort(key=lambda r: r["elapsed_s"])
                row = runs[len(runs) // 2]               # median run
                row["mode"] = mode
                rows[method] = row
                results.append(row)

            r, m = rows["read"], rows["mmap"]
            same = r["checksum"] == m["checksum"]
            speed = r["elapsed_s"] / m["elapsed_s"]
            label = case_label(r)
            print(f"  {label:<14} read {r['elapsed_s'] * 1000:9.1f} ms | "
                  f"mmap {m['elapsed_s'] * 1000:9.1f} ms | "
                  f"mmap {speed:5.2f}x {'faster' if speed >= 1 else 'slower'} | "
                  f"syscalls {r['syscalls']}/{m['syscalls']} | "
                  f"RSS +{r['rss_growth_MB']}/+{m['rss_growth_MB']} MB | "
                  f"checksum {'OK' if same else 'MISMATCH'}", flush=True)
            if pattern == "hot-region":
                print(f"  {'':<14} cold pass: read {r['hot_cold_pass_ms']} ms, "
                      f"mmap {m['hot_cold_pass_ms']} ms | warm pass avg: "
                      f"read {r['hot_warm_pass_ms']} ms, mmap {m['hot_warm_pass_ms']} ms")
            if not same:
                raise SystemExit("Checksums differ: read() and mmap() did not do the same work.")

    # 1) raw measurements
    fields = [k for k in results[0] if k != "pass_times_ms"]
    with OUTPUT_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(results)

    # 2) process address-space diagram + lazy loading
    print(f"\nAddress space: mapping {max(sizes)} MB file and touching it step by step ...")
    layout = run_child("--worker-layout", max(sizes))
    diagram = layout_diagram(layout)
    OUTPUT_LAYOUT.write_text(diagram, encoding="utf-8")
    print(diagram)

    # 3) final comparison table
    table = build_comparison(results)
    notes = conclusions(table)
    OUTPUT_TABLE.write_text(table_markdown(table, notes), encoding="utf-8")
    print("Conclusions:")
    for n in notes:
        print("  - " + n)

    # 4) interactive report
    data = {
        "meta": {"system": f"{SYSTEM} {platform.release()}", "machine": platform.machine(),
                 "python": platform.python_version(), "mode": mode, "repeat": args.repeat,
                 "sizes": sizes, "date": datetime.now().strftime("%d %b %Y, %H:%M")},
        "rows": results, "table": table, "notes": notes, "layout": layout,
    }
    OUTPUT_HTML.write_text(HTML_TEMPLATE.replace("__DATA__", json.dumps(data)), encoding="utf-8")

    print(f"\nDone in {time.perf_counter() - started:.1f} s.")
    print(f"Saved: {OUTPUT_CSV.name}, {OUTPUT_TABLE.name}, {OUTPUT_LAYOUT.name}, {OUTPUT_HTML.name}")
    print("Open index.html in a browser (or deploy it) to see the report.")


# ------------------------------------------------------------ HTML report
HTML_TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>mmap vs read()</title>
<meta name="description" content="Memory-mapped file performance analysis: mmap() vs read()">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;700&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#f6f5f2;--bg2:#efede8;--card:#ffffff;--fg:#16161a;--muted:#6a6a73;--faint:#9a9aa3;--line:#e4e2dc;
  --read:#e0782f;--read-soft:#fbe7d8;--mmap:#3b5bdb;--mmap-soft:#dfe5fb;--good:#1d8a52;--bad:#c2410c;
  --hero1:#0f1220;--hero2:#1b2140;--hero-fg:#f2f3f8;--hero-muted:#a8adc6;--shadow:0 1px 2px rgba(0,0,0,.04),0 8px 24px rgba(20,20,40,.06);
}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){
  --bg:#0d0e12;--bg2:#14161c;--card:#171920;--fg:#ececf1;--muted:#9a9cab;--faint:#6d7080;--line:#262934;
  --read:#ff9a52;--read-soft:#3a2516;--mmap:#7c93ff;--mmap-soft:#1d2546;--good:#4ade80;--bad:#fb923c;
  --hero1:#08090d;--hero2:#151a33;--shadow:0 1px 2px rgba(0,0,0,.3),0 8px 24px rgba(0,0,0,.3)}}
:root[data-theme="dark"]{
  --bg:#0d0e12;--bg2:#14161c;--card:#171920;--fg:#ececf1;--muted:#9a9cab;--faint:#6d7080;--line:#262934;
  --read:#ff9a52;--read-soft:#3a2516;--mmap:#7c93ff;--mmap-soft:#1d2546;--good:#4ade80;--bad:#fb923c;
  --hero1:#08090d;--hero2:#151a33;--shadow:0 1px 2px rgba(0,0,0,.3),0 8px 24px rgba(0,0,0,.3)}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.6 Inter,-apple-system,system-ui,sans-serif;-webkit-font-smoothing:antialiased}
.mono{font-family:"JetBrains Mono",ui-monospace,Menlo,monospace}
.wrap{max-width:1120px;margin:0 auto;padding:0 16px}
a{color:inherit}

/* nav */
nav{position:sticky;top:0;z-index:10;background:color-mix(in srgb,var(--bg) 82%,transparent);backdrop-filter:blur(12px);border-bottom:1px solid var(--line)}
nav .wrap{display:flex;align-items:center;gap:22px;height:56px;overflow-x:auto;white-space:nowrap}
nav .brand{font-weight:800;letter-spacing:-.02em;display:flex;align-items:center;gap:8px}
nav .brand i{width:10px;height:10px;border-radius:3px;background:linear-gradient(135deg,var(--read),var(--mmap))}
nav a{text-decoration:none;color:var(--muted);font-size:14px;font-weight:500}
nav a:hover{color:var(--fg)}
nav .sp{flex:1}
#theme{border:1px solid var(--line);background:var(--card);color:var(--fg);border-radius:8px;padding:5px 10px;cursor:pointer;font:inherit;font-size:13px}

/* hero */
.hero{background:radial-gradient(1200px 500px at 80% -10%,#3b5bdb55,transparent 60%),radial-gradient(900px 400px at 0% 120%,#e0782f40,transparent 60%),linear-gradient(160deg,var(--hero1),var(--hero2));color:var(--hero-fg);padding:72px 0 64px;position:relative;overflow:hidden}
.hero:after{content:"";position:absolute;inset:0;background-image:linear-gradient(#ffffff08 1px,transparent 1px),linear-gradient(90deg,#ffffff08 1px,transparent 1px);background-size:32px 32px;mask-image:linear-gradient(to bottom,#000,transparent 85%);pointer-events:none}
.hero .wrap{position:relative;z-index:1}
.eyebrow{display:inline-flex;gap:8px;align-items:center;font-size:12px;letter-spacing:.12em;text-transform:uppercase;color:var(--hero-muted);border:1px solid #ffffff22;border-radius:999px;padding:5px 12px}
.hero h1{font-size:clamp(34px,6vw,64px);line-height:1.05;letter-spacing:-.035em;margin:18px 0 14px;font-weight:800}
.hero h1 .r{color:#ff9a52}.hero h1 .m{color:#8ea2ff}
.hero p.lead{max-width:680px;color:var(--hero-muted);font-size:17px;margin:0 0 26px}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chip{font-size:12.5px;padding:5px 11px;border-radius:8px;background:#ffffff12;border:1px solid #ffffff1c;color:#dfe2f0}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:14px;margin-top:40px}
.stat{background:#ffffff0d;border:1px solid #ffffff1a;border-radius:14px;padding:18px 18px 16px}
.stat .v{font-size:38px;font-weight:800;letter-spacing:-.03em;line-height:1.1}
.stat .k{color:var(--hero-muted);font-size:13px;margin-top:4px}

/* sections */
section{padding:56px 0 8px}
.sec-head{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-bottom:18px}
.sec-head .n{font-size:12px;font-weight:700;letter-spacing:.14em;color:var(--mmap);text-transform:uppercase}
h2{font-size:clamp(24px,3.4vw,32px);letter-spacing:-.025em;margin:4px 0 6px;line-height:1.15}
.desc{color:var(--muted);max-width:720px;margin:0}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:22px;box-shadow:var(--shadow)}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,460px),1fr));gap:16px}
.legend{display:flex;gap:16px;flex-wrap:wrap;font-size:13px;color:var(--muted)}
.legend span{display:inline-flex;align-items:center;gap:6px}
.sw{width:12px;height:12px;border-radius:4px;display:inline-block}
.seg{display:inline-flex;flex-wrap:wrap;gap:4px;background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:4px}
.seg button{border:0;background:transparent;color:var(--muted);font:inherit;font-size:13px;font-weight:500;padding:6px 12px;border-radius:7px;cursor:pointer}
.seg button.on{background:var(--card);color:var(--fg);box-shadow:0 1px 3px rgba(0,0,0,.12)}
.controls{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:18px}

/* bars */
.case{display:grid;grid-template-columns:130px 1fr 74px;gap:14px;align-items:center;padding:12px 0;border-top:1px solid var(--line)}
.case:first-child{border-top:0}
.case .name{font-weight:600;font-size:14px}
.case .name small{display:block;color:var(--faint);font-weight:400;font-size:12px}
.bars{display:flex;flex-direction:column;gap:6px}
.bar{display:flex;align-items:center;gap:8px;font-size:12.5px}
.bar .t{height:16px;border-radius:5px;min-width:3px;transition:width .5s cubic-bezier(.2,.8,.2,1)}
.bar .lbl{color:var(--muted);white-space:nowrap}
.pill{font-size:12.5px;font-weight:700;text-align:center;padding:4px 8px;border-radius:999px}
.pill.win{background:color-mix(in srgb,var(--good) 15%,transparent);color:var(--good)}
.pill.lose{background:color-mix(in srgb,var(--bad) 15%,transparent);color:var(--bad)}
.pill.tie{background:var(--bg2);color:var(--muted)}

/* svg charts */
svg{display:block;width:100%;height:auto}
svg text{fill:var(--muted);font-size:11px;font-family:Inter,system-ui,sans-serif}
.note{color:var(--muted);font-size:13px;margin:10px 0 0}

/* address space */
.as{display:grid;grid-template-columns:minmax(0,1.25fr) minmax(0,1fr);gap:16px}
@media(max-width:860px){.as{grid-template-columns:1fr}}
.mem{display:flex;flex-direction:column;gap:0}
.addr{font-size:11.5px;color:var(--faint);letter-spacing:.06em;text-transform:uppercase;font-weight:600;padding:4px 0}
.blk{border:1.5px solid var(--line);border-radius:12px;padding:14px 16px;margin:6px 0;background:var(--bg2);position:relative}
.blk .h{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;font-weight:600;font-size:14px}
.blk .r{font-size:11.5px;color:var(--muted)}
.blk .s{font-size:12.5px;color:var(--muted);margin-top:4px}
.blk.mapped{border-color:var(--mmap);background:var(--mmap-soft)}
.blk.stack{border-style:dashed}
.res{height:12px;border-radius:999px;background:repeating-linear-gradient(45deg,transparent 0 5px,color-mix(in srgb,var(--mmap) 22%,transparent) 5px 7px);border:1px solid color-mix(in srgb,var(--mmap) 45%,transparent);margin-top:10px;overflow:hidden}
.res i{display:block;height:100%;background:var(--mmap)}
.gap{text-align:center;color:var(--faint);font-size:16px;line-height:1}
.kv{display:grid;grid-template-columns:auto 1fr;gap:6px 14px;font-size:13.5px}
.kv b{font-weight:600}

/* table */
.tablewrap{overflow-x:auto;border-radius:12px;border:1px solid var(--line)}
table{border-collapse:collapse;width:100%;font-size:13.5px;background:var(--card)}
th,td{padding:10px 12px;text-align:right;white-space:nowrap;border-bottom:1px solid var(--line)}
th{background:var(--bg2);color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.05em;position:sticky;top:0}
td:nth-child(-n+2),th:nth-child(-n+2){text-align:left}
tr:last-child td{border-bottom:0}
tbody tr:hover td{background:var(--bg2)}
.badge{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:700}
.badge.mmap{background:var(--mmap-soft);color:var(--mmap)}.badge.read{background:var(--read-soft);color:var(--read)}.badge.tie{background:var(--bg2);color:var(--muted)}
.ok{color:var(--good);font-weight:700}

/* conclusions */
.concl{display:grid;gap:10px;counter-reset:c}
.concl div{display:flex;gap:14px;align-items:flex-start;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.concl div:before{counter-increment:c;content:counter(c);flex:none;width:26px;height:26px;border-radius:8px;background:linear-gradient(135deg,var(--read),var(--mmap));color:#fff;font-weight:700;font-size:13px;display:grid;place-items:center}
pre{background:var(--hero1);color:#dfe2f0;border-radius:12px;padding:16px;overflow-x:auto;font-size:13px;margin:0}
footer{padding:48px 0 60px;color:var(--faint);font-size:13px;text-align:center}
@media(max-width:560px){.case{grid-template-columns:1fr 64px}.case .name{grid-column:1/-1}.hero{padding:52px 0 44px}}
</style></head>
<body>
<nav><div class="wrap">
  <div class="brand"><i></i>mmap&nbsp;vs&nbsp;read()</div>
  <a href="#bench">Benchmark</a><a href="#hot">Hot region</a><a href="#lazy">Lazy loading</a>
  <a href="#layout">Address space</a><a href="#table">Comparison</a><a href="#method">Method</a>
  <span class="sp"></span><button id="theme" aria-label="Toggle theme">◐ Theme</button>
</div></nav>

<header class="hero"><div class="wrap">
  <span class="eyebrow">Operating Systems · Performance Analysis</span>
  <h1>Memory-mapped files<br>vs <span class="r">read()</span> &amp; <span class="m">mmap()</span></h1>
  <p class="lead">Conventional I/O copies every byte from the kernel's page cache into a user-space buffer, one system call at a time.
  Memory mapping hands the file to the virtual memory manager and lets the program read it like an array. We measured both on identical data.</p>
  <div class="chips" id="chips"></div>
  <div class="stats" id="stats"></div>
</div></header>

<main class="wrap">

<section id="bench">
  <div class="sec-head"><div><div class="n">01 · Benchmark</div><h2>Three access patterns, two methods</h2>
  <p class="desc">Each bar is the median of several runs, every run in a fresh process. Speed-up = read() time ÷ mmap() time.</p></div>
  <div class="legend"><span><i class="sw" style="background:var(--read)"></i>read() + buffer copy</span><span><i class="sw" style="background:var(--mmap)"></i>mmap() zero-copy</span></div></div>
  <div class="card">
    <div class="controls"><div class="seg" id="sizeSeg"></div><div class="seg" id="metricSeg"></div></div>
    <div id="cases"></div>
    <p class="note" id="metricNote"></p>
  </div>
</section>

<section id="hot">
  <div class="sec-head"><div><div class="n">02 · Hot region</div><h2>Cold first pass, warm afterwards</h2>
  <p class="desc">The same 5% of the file is scanned 10 times. Pass 1 has to fault pages in; later passes are served straight from RAM.
  mmap() reads the page cache directly, read() still copies every pass.</p></div></div>
  <div class="grid2">
    <div class="card"><div id="hotChart"></div><p class="note" id="hotNote"></p></div>
    <div class="card"><div id="hotBars"></div></div>
  </div>
</section>

<section id="lazy">
  <div class="sec-head"><div><div class="n">03 · Lazy loading</div><h2>Virtual size jumps, resident memory follows</h2>
  <p class="desc">Right after <span class="mono">mmap()</span> the whole file is reserved in the address space (VSZ), but almost nothing is in RAM (RSS).
  Pages become resident only when they are touched — each first touch is a page fault.</p></div>
  <div class="legend"><span><i class="sw" style="background:var(--mmap-soft);border:1px solid var(--mmap)"></i>VSZ growth</span><span><i class="sw" style="background:var(--mmap)"></i>RSS growth</span></div></div>
  <div class="card"><div id="lazyChart"></div><p class="note" id="lazyNote"></p></div>
</section>

<section id="layout">
  <div class="sec-head"><div><div class="n">04 · Address space</div><h2>Where the mapped file lives</h2>
  <p class="desc">The real memory map of the test process, read from the operating system, with the file mapped and 10% of it touched.
  The striped part of the mapped region is reserved but not yet loaded.</p></div></div>
  <div class="as">
    <div class="card"><div class="mem" id="mem"></div></div>
    <div class="card" id="memSide"></div>
  </div>
</section>

<section id="table">
  <div class="sec-head"><div><div class="n">05 · Results</div><h2>Final comparison table</h2>
  <p class="desc">Every test case, side by side. The winner is the method more than 5% faster.</p></div></div>
  <div class="tablewrap"><table id="tbl"></table></div>
  <h2 style="font-size:22px;margin:34px 0 14px">Conclusions</h2>
  <div class="concl" id="concl"></div>
</section>

<section id="method">
  <div class="sec-head"><div><div class="n">06 · Method</div><h2>How it was measured</h2></div></div>
  <div class="grid2">
    <div class="card"><div class="kv" id="method-kv"></div></div>
    <div class="card"><p class="desc" style="margin-bottom:12px">Reproduce on your machine (Python 3.9+, no packages):</p>
<pre class="mono">python memory_mapped_experiment.py          # ~10 s
python memory_mapped_experiment.py --full   # 1 MB, 1 GB, 4 GB
python memory_mapped_experiment.py --cold   # empty page cache first</pre>
    <p class="note">--cold empties the OS page cache before every run (sudo), so the first access must go to disk and major page faults appear.</p></div>
  </div>
</section>
</main>
<footer>Memory-Mapped File Performance Analysis · generated <span id="gen"></span></footer>

<script>
const D = __DATA__;
const $ = s => document.querySelector(s);
const fmtN = v => v==null||v===""?"–":v>=1e6?(v/1e6).toFixed(1)+"M":v>=1e4?(v/1e3).toFixed(1)+"k":Math.round(v).toLocaleString();
const fmtMs = v => v==null?"–":v>=1000?(v/1000).toFixed(2)+" s":v>=10?v.toFixed(1)+" ms":v.toFixed(2)+" ms";
const fmtMB = v => v==null?"n/a":v>=1024?(v/1024).toFixed(2)+" GB":v>=10?v.toFixed(0)+" MB":v>=1?v.toFixed(1)+" MB":v>0?Math.round(v*1024)+" KB":"0 MB";
const fmtSize = mb => mb>=1024?(mb/1024)+" GB":mb+" MB";
const label = r => r.pattern==="sparse"?`sparse ${r.density_percent}%`:r.pattern;
const sizes = D.meta.sizes;
const get = (size, lbl, m) => D.rows.find(r=>r.file_MB===size&&label(r)===lbl&&r.method===m);
const cases = [...new Set(D.rows.map(label))];
const CASE_INFO = {"sequential":"whole file, in order","hot-region":"5% region × 10 passes","sparse 1%":"random 4 KiB blocks","sparse 10%":"random 4 KiB blocks","sparse 50%":"random 4 KiB blocks"};

/* theme toggle */
(function(){const root=document.documentElement;let t=null;try{t=localStorage.getItem("theme")}catch(e){}
 if(t)root.dataset.theme=t;
 $("#theme").onclick=()=>{const dark=root.dataset.theme?root.dataset.theme==="dark":matchMedia("(prefers-color-scheme: dark)").matches;
  root.dataset.theme=dark?"light":"dark";try{localStorage.setItem("theme",root.dataset.theme)}catch(e){}}})();

/* hero */
$("#chips").innerHTML=[D.meta.system+" · "+D.meta.machine,"Python "+D.meta.python,D.meta.mode+" page cache","median of "+D.meta.repeat+" runs","files: "+sizes.map(fmtSize).join(" · ")].map(c=>`<span class="chip">${c}</span>`).join("");
const big=Math.max(...sizes), T=D.table.filter(t=>t.file_MB===big);
const best=D.table.reduce((a,b)=>b.speedup>a.speedup?b:a);
const sysMax=D.table.reduce((a,b)=>b.read_syscalls>a.read_syscalls?b:a);
const geo=Math.exp(T.reduce((s,t)=>s+Math.log(t.speedup),0)/T.length);
$("#stats").innerHTML=[
 [best.speedup.toFixed(2)+"×",`best mmap speed-up · ${best.test} @ ${fmtSize(best.file_MB)}`],
 [geo.toFixed(2)+"×",`average speed-up on the ${fmtSize(big)} file`],
 [fmtN(sysMax.read_syscalls)+" → 1",`system calls, read() vs mmap() · ${sysMax.test}`],
 [D.table.every(t=>t.checksum_ok)?"100%":"✗","checksums identical · same work done"]
].map(([v,k])=>`<div class="stat"><div class="v">${v}</div><div class="k">${k}</div></div>`).join("");

/* 01 benchmark */
const METRICS={
 time:{label:"Time",get:r=>r.elapsed_s*1000,fmt:fmtMs,better:"Lower is better."},
 thr:{label:"Throughput",get:r=>r.throughput_MBps,fmt:v=>fmtN(v)+" MB/s",better:"Higher is better."},
 sys:{label:"System calls",get:r=>r.syscalls,fmt:fmtN,better:"Lower is better · log scale.",log:true},
 flt:{label:"Page faults",get:r=>r.minor_faults,fmt:fmtN,better:"Minor page faults during the test · log scale. mmap faults pages in on first touch.",log:true},
 rss:{label:"RSS growth",get:r=>r.rss_growth_MB,fmt:fmtMB,better:"Resident memory added while the data was in use. mmap pages count in RSS; read() only holds its buffer."},
 start:{label:"Startup",get:r=>r.startup_ms,fmt:fmtMs,better:"Time until the first byte was available."},
};
let curSize=big, curMetric="time";
function seg(el,items,cur,on){el.innerHTML=items.map(([k,l])=>`<button class="${k==cur?"on":""}" data-k="${k}">${l}</button>`).join("");
 el.querySelectorAll("button").forEach(b=>b.onclick=()=>on(b.dataset.k))}
function drawBench(){
 seg($("#sizeSeg"),sizes.map(s=>[s,fmtSize(s)]),curSize,k=>{curSize=+k;drawBench()});
 seg($("#metricSeg"),Object.entries(METRICS).map(([k,m])=>[k,m.label]),curMetric,k=>{curMetric=k;drawBench()});
 const M=METRICS[curMetric], tf=M.log?(v=>Math.log10(1+(v||0))):(v=>v||0);
 const vals=cases.flatMap(c=>["read","mmap"].map(m=>{const r=get(curSize,c,m);return r?tf(M.get(r)):0}));
 const max=Math.max(...vals,1e-9);
 $("#cases").innerHTML=cases.map(c=>{
  const rr=get(curSize,c,"read"), mm=get(curSize,c,"mmap"); if(!rr||!mm)return "";
  const sp=rr.elapsed_s/mm.elapsed_s, cls=sp>1.05?"win":sp<.95?"lose":"tie";
  const bar=(r,m)=>`<div class="bar"><div class="t" style="width:${Math.max(.6,tf(M.get(r))/max*78)}%;background:var(--${m})"></div><span class="lbl">${M.fmt(M.get(r))}</span></div>`;
  return `<div class="case"><div class="name">${c}<small>${CASE_INFO[c]||""}</small></div>
   <div class="bars">${bar(rr,"read")}${bar(mm,"mmap")}</div>
   <div class="pill ${cls}" title="read() time ÷ mmap() time">${sp.toFixed(2)}×</div></div>`}).join("");
 $("#metricNote").textContent=M.better+" Pill = mmap speed-up (green: mmap faster, orange: read() faster).";
}
drawBench();

/* 02 hot region */
(function(){
 const rr=get(big,"hot-region","read"), mm=get(big,"hot-region","mmap");
 if(!rr||!rr.pass_times_ms){$("#hot").remove();return}
 const a=rr.pass_times_ms,b=mm.pass_times_ms,n=a.length,W=560,H=260,pl=52,pr=14,pt=14,pb=30,max=Math.max(...a,...b)*1.1;
 const X=i=>pl+(W-pl-pr)*i/(n-1),Y=v=>H-pb-(H-pb-pt)*v/max;
 let s=`<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Time per pass">`;
 for(let k=0;k<=4;k++){const v=max*k/4;s+=`<line x1="${pl}" x2="${W-pr}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--line)"/><text x="${pl-8}" y="${Y(v)+4}" text-anchor="end">${fmtMs(v)}</text>`}
 [["read",a],["mmap",b]].forEach(([m,p])=>{
  s+=`<path d="M${X(0)},${H-pb} ${p.map((v,i)=>`L${X(i)},${Y(v)}`).join(" ")} L${X(n-1)},${H-pb}Z" fill="var(--${m})" opacity=".08"/>`;
  s+=`<polyline fill="none" stroke="var(--${m})" stroke-width="2.5" stroke-linejoin="round" points="${p.map((v,i)=>X(i)+","+Y(v)).join(" ")}"/>`;
  p.forEach((v,i)=>s+=`<circle cx="${X(i)}" cy="${Y(v)}" r="${i?3.5:5}" fill="var(--card)" stroke="var(--${m})" stroke-width="2"><title>${m} pass ${i+1}: ${fmtMs(v)}</title></circle>`)});
 a.forEach((_,i)=>s+=`<text x="${X(i)}" y="${H-10}" text-anchor="middle">${i?i+1:"1 · cold"}</text>`);
 $("#hotChart").innerHTML=s+"</svg>";
 $("#hotNote").textContent=`${fmtSize(big)} file · region ${fmtMB(rr.file_MB*0.05)} · time per pass`;
 const rows=sizes.map(sz=>{const r=get(sz,"hot-region","read"),m=get(sz,"hot-region","mmap");return {sz,r,m}}).filter(x=>x.r);
 const mx=Math.max(...rows.flatMap(x=>[x.r.hot_cold_pass_ms,x.m.hot_cold_pass_ms,x.r.hot_warm_pass_ms,x.m.hot_warm_pass_ms]));
 const b2=(v,m,soft)=>`<div class="bar"><div class="t" style="width:${Math.max(.6,v/mx*70)}%;background:var(--${m});${soft?"opacity:.45":""}"></div><span class="lbl">${fmtMs(v)}</span></div>`;
 $("#hotBars").innerHTML=`<div class="legend" style="margin-bottom:8px"><span><i class="sw" style="background:var(--fg);opacity:.45"></i>cold pass 1</span><span><i class="sw" style="background:var(--fg)"></i>warm pass avg</span></div>`+
  rows.map(x=>`<div class="case" style="grid-template-columns:90px 1fr"><div class="name">${fmtSize(x.sz)}<small>${(x.r.hot_warm_pass_ms/x.m.hot_warm_pass_ms).toFixed(1)}× warm speed-up</small></div>
  <div class="bars">${b2(x.r.hot_cold_pass_ms,"read",1)}${b2(x.r.hot_warm_pass_ms,"read")}${b2(x.m.hot_cold_pass_ms,"mmap",1)}${b2(x.m.hot_warm_pass_ms,"mmap")}</div></div>`).join("");
})();

/* 03 lazy loading */
(function(){
 const L=D.layout, st=L.steps; if(!st||!st.length){$("#lazy").remove();return}
 const W=760,H=290,pl=64,pr=14,pt=22,pb=44,n=st.length,max=Math.max(...st.flatMap(s=>[s.vsz_growth_MB||0,s.rss_growth_MB||0]))*1.12||1;
 const gw=(W-pl-pr)/n,bw=Math.min(40,gw/3.2),Y=v=>H-pb-(H-pb-pt)*v/max;
 let s=`<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="VSZ vs RSS">`;
 for(let k=0;k<=4;k++){const v=max*k/4;s+=`<line x1="${pl}" x2="${W-pr}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--line)"/><text x="${pl-8}" y="${Y(v)+4}" text-anchor="end">${fmtMB(v)}</text>`}
 st.forEach((p,i)=>{const cx=pl+gw*i+gw/2;
  [["vsz_growth_MB",-bw-2,"var(--mmap-soft)","var(--mmap)"],["rss_growth_MB",2,"var(--mmap)","none"]].forEach(([k,dx,f,str])=>{
   const v=p[k]||0,y=Y(v);s+=`<rect x="${cx+dx}" y="${y}" width="${bw}" height="${Math.max(1,H-pb-y)}" rx="4" fill="${f}" stroke="${str}"><title>${p.label}: ${k.split("_")[0].toUpperCase()} +${fmtMB(v)}</title></rect>`;
   s+=`<text x="${cx+dx+bw/2}" y="${y-6}" text-anchor="middle">${fmtMB(v)}</text>`});
  s+=`<text x="${cx}" y="${H-24}" text-anchor="middle" style="font-weight:600;fill:var(--fg)">${p.label}</text><text x="${cx}" y="${H-9}" text-anchor="middle">${fmtMB(p.touched_MB)} touched</text>`});
 $("#lazyChart").innerHTML=s+"</svg>";
 $("#lazyNote").textContent=`${fmtSize(L.file_MB)} file mapped with mmap(). Growth measured from process start.`;
})();

/* 04 address space */
(function(){
 const L=D.layout, R=L.regions||[];
 if(!R.length){$("#mem").innerHTML=`<p class="desc">Address-space layout is not available on this operating system.</p>`;$("#memSide").remove();return}
 const hex=v=>"0x"+v.toString(16).padStart(12,"0");
 let h=`<div class="addr">▲ High memory address</div>`;
 R.forEach((g,i)=>{
  const share=g.size?g.resident/g.size:0;
  h+=`<div class="blk ${g.kind}"><div class="h"><span>${g.label}</span><span class="mono r">${fmtMB(g.size/1048576)}</span></div>
   <div class="mono r">${hex(g.start)} – ${hex(g.end)}${g.regions>1?` · ${g.regions} regions`:""}</div>
   <div class="s">resident ${g.resident==null?"n/a":fmtMB(g.resident/1048576)}</div>
   ${g.kind==="mapped"&&g.resident!=null?`<div class="res"><i style="width:${(share*100).toFixed(1)}%"></i></div><div class="s"><b style="color:var(--mmap)">${(share*100).toFixed(1)}% resident</b> · ${(100-share*100).toFixed(1)}% reserved, not loaded</div>`:""}</div>`;
  if(i<R.length-1)h+=`<div class="gap">⋮</div>`});
 $("#mem").innerHTML=h+`<div class="addr">▼ Low memory address</div>`;
 const m=R.find(g=>g.kind==="mapped");
 $("#memSide").innerHTML=`<h3 style="margin:0 0 12px;font-size:17px">Reading the diagram</h3>
  <div class="kv">
   <b>Mapped file</b><span>${m?`${fmtMB(m.size/1048576)} of virtual addresses reserved for the file, only ${m.resident==null?"part":fmtMB(m.resident/1048576)} backed by physical frames.`:"–"}</span>
   <b>Resident pages</b><span>Pages already loaded into the page cache and mapped into the process.</span>
   <b>Non-resident</b><span>Valid addresses with no physical frame yet — touching one triggers a page fault.</span>
   <b>VSZ vs RSS</b><span>VSZ counts the whole mapping; RSS counts only resident pages.</span>
   <b>Source</b><span class="mono" style="font-size:12.5px">${D.meta.system.startsWith("Darwin")?"vmmap &lt;pid&gt;":D.meta.system.startsWith("Windows")?"VirtualQuery() + QueryWorkingSetEx()":"/proc/self/smaps"}</span>
  </div>
  <p class="note">On modern systems (e.g. macOS on Apple Silicon) the real order of regions can differ from the textbook picture — the addresses on the left are measured, not drawn.</p>`;
})();

/* 05 table + conclusions */
$("#tbl").innerHTML=`<thead><tr><th>File</th><th>Test</th><th>read()</th><th>mmap()</th><th>Speed-up</th><th>Winner</th><th>Syscalls r / m</th><th>Faults r / m</th><th>RSS r / m</th><th>Check</th></tr></thead><tbody>`+
 D.table.map(t=>`<tr><td>${fmtSize(t.file_MB)}</td><td>${t.test}</td><td class="mono">${fmtMs(t.read_ms)}</td><td class="mono">${fmtMs(t.mmap_ms)}</td>
 <td class="mono"><b>${t.speedup.toFixed(2)}×</b></td><td><span class="badge ${t.winner}">${t.winner}</span></td>
 <td class="mono">${fmtN(t.read_syscalls)} / ${fmtN(t.mmap_syscalls)}</td><td class="mono">${fmtN(t.read_faults)} / ${fmtN(t.mmap_faults)}</td>
 <td class="mono">${fmtMB(t.read_rss_MB)} / ${fmtMB(t.mmap_rss_MB)}</td><td class="${t.checksum_ok?"ok":""}">${t.checksum_ok?"✓":"✗"}</td></tr>`).join("")+"</tbody>";
$("#concl").innerHTML=D.notes.map(n=>`<div>${n}</div>`).join("");

/* 06 method */
$("#method-kv").innerHTML=[
 ["Dataset","Fixed 1024-byte records (id, value, payload). 1 MB = 1,024 records, 1 GB = 1,048,576 records."],
 ["read()","Unbuffered file, 1 MiB reusable buffer, readinto() — every call is a system call plus a kernel→user copy."],
 ["mmap()","Read-only mapping of the whole file, accessed through a memoryview — no copies, pages faulted in on demand."],
 ["Isolation","Every measurement runs in a new process, so page faults and RSS are not shared between runs."],
 ["Correctness","Both methods compute the same checksum over the same records; any mismatch stops the experiment."],
 ["Counters","Faults: getrusage() (macOS/Linux), GetProcessMemoryInfo() (Windows, total faults). RSS & VSZ: task_info() / /proc/self/statm / working set + VirtualQuery(). CPU: os.times()."],
].map(([k,v])=>`<b>${k}</b><span>${v}</span>`).join("");
$("#gen").textContent=D.meta.date;
</script>
</body></html>
"""


if __name__ == "__main__":
    main()
