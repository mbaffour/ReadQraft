"""Real (if bounded) FASTQ validation and quality-encoding detection.

The old "Checking FASTQ integrity" step only listed the directory: a truncated
.fastq.gz sailed through it and failed opaquely inside fastp later (RQ-19).
Nothing anywhere looked at the quality encoding either, so a phred+64 file was
silently mis-scored (RQ-13).
"""
from __future__ import annotations

import gzip
import re
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from app.models.schemas import QualityEncoding

# Number of records read per file. Enough to catch a malformed or mis-encoded
# file without decompressing a multi-gigabyte FASTQ during a UI step.
DEFAULT_RECORD_LIMIT = 10_000

# Read names kept per file for the mate check.
READ_NAME_LIMIT = 1_000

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
    # False when the characters seen fit both encodings and phred+33 is only the default.
    encoding_certain: bool = False
    # True when the whole file was read, so records_checked is its read count.
    complete: bool = False
    read_names: list[str] = field(default_factory=list)


def _has_gzip_magic(path: Path) -> bool:
    with path.open("rb") as handle:
        return handle.read(2) == b"\x1f\x8b"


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
        if path.suffix.lower() != ".gz" and _has_gzip_magic(path):
            result.ok = False
            result.error = f"{path.name} is gzip-compressed but its name does not end in .gz. Rename it to {path.name}.gz."
            return result
        with _open(path) as handle:
            while result.records_checked < record_limit:
                header = handle.readline()
                if not header:
                    result.complete = True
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
                if len(result.read_names) < READ_NAME_LIMIT:
                    result.read_names.append(header[1:].split(maxsplit=1)[0] if header[1:].strip() else "")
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
    result.encoding_certain = result.encoding == QualityEncoding.phred64 or (
        min_ord is not None and min_ord <= PHRED33_ONLY_MAX
    )
    return result


def inspect_project_reads(paths: list[Path], record_limit: int = DEFAULT_RECORD_LIMIT) -> list[FastqInspection]:
    return [inspect_fastq(path, record_limit) for path in paths]


_MATE_SUFFIX = re.compile(r"[/._:-](?:[Rr]?[123]|[FfRr]|fwd|rev|forward|reverse)$", re.IGNORECASE)


def same_template(name1: str, name2: str) -> bool:
    """Do two read names (without comments) come from one sequenced fragment?

    The rule cutadapt applies - identical, or identical up to a final 1/2/3 as in
    x/1 and x/2 or SRR1.7.1 and SRR1.7.2 - and, more leniently, any mate suffix
    such as .F/.R, so that true mates are never refused.
    """
    if name1 == name2:
        return True
    if name1[:-1] == name2[:-1] and name1[-1:] in set("123") and name2[-1:] in set("123"):
        return True
    short1, short2 = _MATE_SUFFIX.sub("", name1), _MATE_SUFFIX.sub("", name2)
    return bool(short1) and short1 == short2 and short1 != name1 and short2 != name2


def names_mismatch(r1: FastqInspection, r2: FastqInspection) -> tuple[int, str, str] | None:
    """The first record whose name differs between two files: (number, name in r1, name in r2)."""
    for index, (name1, name2) in enumerate(zip(r1.read_names, r2.read_names), start=1):
        if not same_template(name1, name2):
            return index, name1, name2
    return None


def mates_problem(r1: FastqInspection, r2: FastqInspection) -> str | None:
    """Why two files cannot be the two mates of one library, or None (REA-R1-04).

    fastp pairs reads by position and never compares names, so files that are not
    mates would be trimmed as if they were.
    """
    mismatch = names_mismatch(r1, r2)
    if mismatch:
        index, name1, name2 = mismatch
        return (
            f"{r1.path.name} and {r2.path.name} are not mates of the same library: read {index} is called "
            f"{name1} in one and {name2} in the other. If they are separate single-end libraries, rename them "
            "so that they do not end in _1/_2 or _R1/_R2 (for example rep1, rep2) and add them again."
        )
    if (r1.complete or r2.complete) and r1.records_checked != r2.records_checked:
        shorter, longer = sorted([r1, r2], key=lambda item: item.records_checked)
        return (
            f"{r1.path.name} and {r2.path.name} do not have the same number of reads: {shorter.path.name} has "
            f"{shorter.records_checked}, {longer.path.name} has more. One of them may be incomplete."
        )
    return None


def library_encoding(files: list[FastqInspection]) -> tuple[QualityEncoding, str | None]:
    """The quality encoding of one sample, or the reason its files disagree (REA-R1-06)."""
    certain = {item.encoding for item in files if item.encoding_certain}
    if len(certain) > 1:
        described = " and ".join(f"{item.path.name} looks like {item.encoding.value}" for item in files)
        return QualityEncoding.phred33, (
            f"The two mates use different quality encodings: {described}. "
            "Set the quality encoding in Advanced Mode if you know which is right."
        )
    return (certain.pop() if certain else QualityEncoding.phred33), None
