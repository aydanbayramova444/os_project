# Final comparison: read() vs mmap()

| File | Test | read() | mmap() | Speed-up | Winner | Syscalls read / mmap | Minor faults read / mmap | RSS growth read / mmap | Checksum |
|---:|---|---:|---:|---:|:---:|---:|---:|---:|:---:|
| 1 MB | sequential | 0.2 ms | 0.12 ms | 1.67x | mmap | 2 / 1 | 65 / 64 | 1.08 / 1.06 MB | OK |
| 1 MB | hot-region | 0.14 ms | 0.09 ms | 1.56x | mmap | 20 / 1 | 65 / 4 | 1.08 / 0.12 MB | OK |
| 1 MB | sparse 1% | 0.06 ms | 0.09 ms | 0.67x | read | 4 / 1 | 0 / 2 | 0.06 / 0.09 MB | OK |
| 1 MB | sparse 10% | 0.11 ms | 0.12 ms | 0.92x | read | 50 / 1 | 0 / 19 | 0.06 / 0.36 MB | OK |
| 1 MB | sparse 50% | 0.29 ms | 0.19 ms | 1.53x | mmap | 256 / 1 | 0 / 59 | 0.06 / 0.98 MB | OK |
| 16 MB | sequential | 1.56 ms | 1.07 ms | 1.46x | mmap | 17 / 1 | 65 / 1024 | 1.08 / 16.06 MB | OK |
| 16 MB | hot-region | 0.49 ms | 0.19 ms | 2.58x | mmap | 20 / 1 | 65 / 52 | 1.08 / 0.88 MB | OK |
| 16 MB | sparse 1% | 0.15 ms | 1.71 ms | 0.09x | read | 80 / 1 | 0 / 38 | 0.06 / 0.66 MB | OK |
| 16 MB | sparse 10% | 0.82 ms | 0.66 ms | 1.24x | mmap | 818 / 1 | 8 / 349 | 0.19 / 5.52 MB | OK |
| 16 MB | sparse 50% | 3.7 ms | 2.13 ms | 1.74x | mmap | 4,096 / 1 | 9 / 970 | 0.2 / 15.22 MB | OK |
| 64 MB | sequential | 5.1 ms | 4.49 ms | 1.14x | mmap | 65 / 1 | 65 / 4096 | 1.08 / 64.06 MB | OK |
| 64 MB | hot-region | 1.69 ms | 0.58 ms | 2.91x | mmap | 50 / 1 | 65 / 205 | 1.08 / 3.27 MB | OK |
| 64 MB | sparse 1% | 0.38 ms | 2.15 ms | 0.18x | read | 326 / 1 | 0 / 161 | 0.06 / 2.58 MB | OK |
| 64 MB | sparse 10% | 3.18 ms | 2.61 ms | 1.22x | mmap | 3,276 / 1 | 35 / 1462 | 0.61 / 22.91 MB | OK |
| 64 MB | sparse 50% | 14.52 ms | 10.27 ms | 1.41x | mmap | 16,384 / 1 | 34 / 3896 | 0.59 / 60.94 MB | OK |

## Conclusions

- sequential: mmap is on average 1.42x the speed of read() (range 1.14x - 1.67x).
- hot-region: mmap is on average 2.35x the speed of read() (range 1.56x - 2.91x).
- sparse: mmap is on average 1.00x the speed of read() (range 0.09x - 1.74x).
- Biggest win for mmap: hot-region on 64 MB (2.91x faster).
- read() was faster in: sparse 1% @ 1 MB, sparse 10% @ 1 MB, sparse 1% @ 16 MB, sparse 1% @ 64 MB - mapping a file has a fixed setup cost that small reads do not pay.
- System calls: read() needed up to 16,384 calls (sparse 50% @ 64 MB); mmap needed 1 (the map itself).
- Memory trade-off: mmap pages count in RSS (64.1 MB for sequential @ 64 MB) while read() only keeps its 1 MiB buffer (1.1 MB).
- All checksums match: both methods processed exactly the same data.
