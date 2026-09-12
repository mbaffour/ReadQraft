from __future__ import annotations

import re
from pathlib import Path

from app.models.schemas import DetectedSample, SampleStatus

# A mate marker is either an explicit R1/R2, or a bare 1/2 that sits at the end
# of the stem (SRA style: Rep_1.fastq.gz) or is followed only by a bcl2fastq
# chunk index (SampleA_L001_R1_001). A bare digit in the middle of a name -
# run-1_reads.fastq.gz - is NOT a mate marker (RQ-9).
MATE_PATTERN = re.compile(
    r"^(?P<base>.+?)[._-](?:[Rr](?P<explicit>[12])|(?P<bare>[12]))(?P<rest>(?:[._-].*)?)$"
)
WORD_PATTERN = re.compile(r"^(?P<base>.+?)[._-]?(?P<word>forward|reverse)(?P<rest>.*)$", re.IGNORECASE)
# bcl2fastq appends a three-digit chunk index (_001) after the mate marker.
CHUNK_PATTERN = re.compile(r"[._-]\d{3}$")

FASTQ_SUFFIXES = [".fastq.gz", ".fq.gz", ".fastq", ".fq"]


def _strip_fastq_suffix(name: str) -> str:
    lower = name.lower()
    for suffix in FASTQ_SUFFIXES:
        if lower.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _clean(sample: str) -> str:
    # Drop a trailing bcl2fastq chunk index so SampleA_L001_R1_001 becomes
    # SampleA_L001 rather than SampleA_L001001 (RQ-25). The lane token is kept:
    # ReadQraft does not merge lanes, so L001 and L002 stay separate samples.
    sample = CHUNK_PATTERN.sub("", sample)
    return sample.strip("_.-")


def _sample_key(filename: str) -> tuple[str, str | None]:
    stem = _strip_fastq_suffix(Path(filename).name)

    match = MATE_PATTERN.match(stem)
    if match:
        rest = match.group("rest") or ""
        if match.group("explicit"):
            mate = f"r{match.group('explicit')}"
        elif rest == "" or CHUNK_PATTERN.fullmatch(rest):
            mate = f"r{match.group('bare')}"
        else:
            mate = None
        if mate:
            sample = _clean(match.group("base") + rest)
            return sample or _clean(stem) or stem, mate

    match = WORD_PATTERN.match(stem)
    if match:
        mate = "r1" if match.group("word").lower() == "forward" else "r2"
        sample = _clean(match.group("base") + match.group("rest"))
        return sample or _clean(stem) or stem, mate

    return _clean(stem) or stem, None


def detect_samples(filenames: list[str]) -> list[DetectedSample]:
    grouped: dict[str, dict[str, str | None]] = {}
    warnings: dict[str, list[str]] = {}
    for filename in sorted(filenames):
        sample_id, mate = _sample_key(filename)
        grouped.setdefault(sample_id, {"r1": None, "r2": None, "single": None})
        warnings.setdefault(sample_id, [])
        if mate == "r1":
            if grouped[sample_id]["r1"]:
                warnings[sample_id].append("Duplicate R1 candidate detected.")
            grouped[sample_id]["r1"] = filename
        elif mate == "r2":
            if grouped[sample_id]["r2"]:
                warnings[sample_id].append("Duplicate R2 candidate detected.")
            grouped[sample_id]["r2"] = filename
        else:
            grouped[sample_id]["single"] = filename

    samples: list[DetectedSample] = []
    for sample_id, mates in grouped.items():
        if mates["r1"] and mates["r2"]:
            status = SampleStatus.paired
        elif mates["r1"] or mates["r2"]:
            status = SampleStatus.incomplete
            missing = "R2" if mates["r1"] else "R1"
            present = "R1" if mates["r1"] else "R2"
            warnings[sample_id].append(
                f"{missing} file missing [paired-end reads require both forward and reverse files]. "
                f"This sample will be skipped. Add the matching {missing} file, or rename the "
                f"{present} file without a mate marker to analyse it as single-end."
            )
        else:
            status = SampleStatus.single
        samples.append(
            DetectedSample(
                sample_id=sample_id,
                r1_file=mates["r1"] or mates["single"],
                r2_file=mates["r2"],
                status=status,
                warnings=warnings[sample_id],
            )
        )
    return samples
