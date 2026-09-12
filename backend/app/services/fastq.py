"""Real (if bounded) FASTQ validation and quality-encoding detection.

The old "Checking FASTQ integrity" step only listed the directory: a truncated
.fastq.gz sailed through it and failed opaquely inside fastp later (RQ-19).
Nothing anywhere looked at the quality encoding either, so a phred+64 file was
silently mis-scored (RQ-13).
"""
from __future__ import annotations

import gzip
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from app.models.schemas import QualityEncoding

# Number of records read per file. Enough to catch a malformed or mis-encoded
# file without decompressing a multi-gigabyte FASTQ during a UI step.
DEFAULT_RECORD_LIMIT = 10_000

# phred+33 runs '!'(33)..'~'(126) in practice but Illumina 1.8+ tops out near
# 'J'(74); phred+64 starts at '@'(64). A character below ';'(59) can only be
# phred+33, and a character above 'J' with no low characters means phred+64.
PHRED33_ONLY_MAX = 58
PHRED33_TYPICAL_MAX = 74


@dataclass
class FastqInspection:
    path: Path
    ok: bool = True
    error: str | None = None
    records_checked: int = 0
    encoding: QualityEncoding = QualityEncoding.phred33
    warnings: list[str] = field(default_factory=list)


def _open(path: Path):
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rt", encoding="ascii", errors="replace")
    return path.open("rt", encoding="ascii", errors="replace")


def detect_encoding(min_ord: int | None, max_ord: int | None) -> QualityEncoding:
    if min_ord is None or max_ord is None:
        return QualityEncoding.phred33
    if min_ord <= PHRED33_ONLY_MAX:
        return QualityEncoding.phred33
    if max_ord > PHRED33_TYPICAL_MAX:
        return QualityEncoding.phred64
    return QualityEncoding.phred33


def inspect_fastq(path: Path, record_limit: int = DEFAULT_RECORD_LIMIT) -> FastqInspection:
    result = FastqInspection(path=path)
    min_ord: int | None = None
    max_ord: int | None = None
    try:
        with _open(path) as handle:
            while result.records_checked < record_limit:
                header = handle.readline()
                if not header:
                    break
                sequence = handle.readline()
                plus = handle.readline()
                quality = handle.readline()
                if not header.startswith("@") or (plus and not plus.startswith("+")):
                    result.ok = False
                    result.error = (
                        f"{path.name} is not valid FASTQ: record {result.records_checked + 1} does not have "
                        "an '@' header line and a '+' separator line."
                    )
                    return result
                if not quality:
                    result.ok = False
                    result.error = (
                        f"{path.name} ends in the middle of a read (record {result.records_checked + 1}). "
                        "The file looks truncated - re-download or re-copy it."
                    )
                    return result
                sequence = sequence.rstrip("\n")
                quality = quality.rstrip("\n")
                if len(sequence) != len(quality):
                    result.ok = False
                    result.error = (
                        f"{path.name} is not valid FASTQ: record {result.records_checked + 1} has "
                        f"{len(sequence)} bases but {len(quality)} quality scores."
                    )
                    return result
                if quality:
                    values = [ord(char) for char in quality]
                    low, high = min(values), max(values)
                    min_ord = low if min_ord is None else min(min_ord, low)
                    max_ord = high if max_ord is None else max(max_ord, high)
                result.records_checked += 1
    except (OSError, EOFError, zlib.error, gzip.BadGzipFile) as exc:
        result.ok = False
        result.error = f"{path.name} could not be read: {exc}. If it is gzip-compressed, the file may be corrupt."
        return result

    if result.records_checked == 0:
        result.ok = False
        result.error = f"{path.name} contains no FASTQ records."
        return result
    result.encoding = detect_encoding(min_ord, max_ord)
    return result


def inspect_project_reads(paths: list[Path], record_limit: int = DEFAULT_RECORD_LIMIT) -> list[FastqInspection]:
    return [inspect_fastq(path, record_limit) for path in paths]
