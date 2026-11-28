"""Shared layout of the binary dataset.

Every record is 1024 bytes:
    bytes 0..7    record id     (uint64, little endian)
    bytes 8..15   record value  (uint64, little endian)
    bytes 16..    filler payload
So 1 MiB = 1,024 records and 64 GiB = 67,108,864 records, as in the paper.
"""
import os

RECORD_SIZE = 1024
WORDS_PER_RECORD = RECORD_SIZE // 8   # record seen as 128 uint64 words
VALUE_WORD = 1                        # the value is word #1 of every record

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
RESULTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results")

MiB = 1024 ** 2
GiB = 1024 ** 3

# name -> size in bytes. "large" is 64 GiB in the paper; 4 GiB by default here
# so it fits on a laptop. Override with --large-gb.
DEFAULT_SIZES = {
    "small": 1 * MiB,
    "medium": 1 * GiB,
    "large": 4 * GiB,
}


def value_for(record_id: int) -> int:
    return (record_id * 2654435761) % 1000


def dataset_path(name: str) -> str:
    return os.path.join(DATA_DIR, f"{name}.bin")
