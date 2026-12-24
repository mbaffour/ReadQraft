from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from app.models.schemas import DetectedSample, SampleStatus
from app.services.fastq import READ_NAME_LIMIT, FastqInspection, inspect_fastq, mates_problem, names_mismatch

# A mate marker is one of, in this order of preference (REA-R1-03):
#   1. an explicit R1/R2 token, taking the LAST one in the name, so that in
#      WT_R1_R2.fastq.gz "R1" is the replicate and "R2" is the mate;
#   2. the word forward/reverse;
#   3. a bare 1/2 at the very end of the stem (SRA style: Rep_1.fastq.gz), or
#      just before a chunk index when the matching 2/1 file is there as well.
# A bare digit in the middle of a name - run-1_reads.fastq.gz - is NOT a mate
# marker (RQ-9).
# When 2 or 3 follows an R1/R2 (WT_R1_2.fastq.gz), the name alone does not say
# which of the two is the mate, and the reads are asked (REA-V1-02).
EXPLICIT_PATTERN = re.compile(r"(?<=[._-])[Rr](?P<mate>[12])(?=[._-]|$)")
WORD_PATTERN = re.compile(r"forward|reverse", re.IGNORECASE)
BARE_PATTERN = re.compile(r"(?<=[._-])(?P<mate>[12])(?=(?:[._-]\d{3})?$)")
# bcl2fastq appends a three-digit chunk index (_001). It is only a chunk index
# directly after a mate marker: in Phage_001.fastq.gz it is the sample's own
# number, and dropping it merged whole libraries (REA-R1-02).
CHUNK_PATTERN = re.compile(r"[._-](?P<chunk>\d{3})$")

FASTQ_SUFFIXES = [".fastq.gz", ".fq.gz", ".fastq", ".fq"]


@dataclass(frozen=True)
class ParsedName:
    """What a FASTQ file name says about the sample it belongs to."""

    filename: str
    sample: str
    mate: str | None = None  # "r1", "r2", or None for a single-end name
    chunk: str | None = None
    # The name with the mate blanked out. Two files share a template only if
    # their names are identical apart from the mate.
    template: str = ""


@dataclass
class _Group:
    sample: str
    chunk: str | None
    files: dict[str, str] = field(default_factory=dict)  # "r1"/"r2"/"single" -> filename


def split_fastq_suffix(name: str) -> tuple[str, str]:
    lower = name.lower()
    for suffix in FASTQ_SUFFIXES:
        if lower.endswith(suffix):
            return name[: -len(suffix)], name[-len(suffix) :]
    return name, ""


def _mate_readings(stem: str) -> list[tuple[str, str, str]]:
    """Every way to split a stem into (before, marker, after), most preferred first."""
    readings = []
    for pattern in (EXPLICIT_PATTERN, WORD_PATTERN, BARE_PATTERN):
        matches = [match for match in pattern.finditer(stem) if match.start() > 0]
        if matches:
            last = matches[-1]
            readings.append((stem[: last.start()], last.group(0), stem[last.end() :]))
    return readings


def split_mate(stem: str) -> tuple[str, str, str] | None:
    """Split a stem into (before, marker, after) around its mate marker."""
    return next(iter(_mate_readings(stem)), None)


def _later_marker(stem: str) -> tuple[str, str, str] | None:
    """The 1/2 or forward/reverse that follows an R1/R2, as in WT_R1_2."""
    readings = _mate_readings(stem)
    if len(readings) > 1 and EXPLICIT_PATTERN.search(stem) and len(readings[1][0]) > len(readings[0][0]):
        return readings[1]
    return None


def mate_of(marker: str) -> str:
    marker = marker.lower()
    if marker in {"forward", "reverse"}:
        return "r1" if marker == "forward" else "r2"
    return f"r{marker[-1]}"


def _blank_mate(marker: str) -> str:
    """The marker with only the mate removed: R1 and R2 both give 'R#'."""
    if marker[-1] in "12":
        return marker[:-1] + "#"
    return "WORD" if marker.isupper() else "Word" if marker[0].isupper() else "word"


def _clean(sample: str) -> str:
    return sample.strip("_.-")


def _template(parts: tuple[str, str, str], suffix: str) -> str:
    before, marker, after = parts
    return f"{before}{_blank_mate(marker)}{after}{suffix}"


def _ask_the_reads(filenames: list[str], raw_dir: Path) -> tuple[set[str], set[str]]:
    """Files whose mate marker is the one after R1/R2, and files the reads cannot settle.

    WT_R1_1, WT_R1_2, WT_R2_1 and WT_R2_2 are two replicates called R1 and R2, or
    the mates R1 and R2 of two libraries. Mates have the same read names.
    """
    first: dict[tuple[str, str], str] = {}  # (template, mate) -> file, by the R1/R2
    later: dict[tuple[str, str], str] = {}  # the same, by the marker after it
    keys: dict[str, tuple[str, str]] = {}
    for filename in filenames:
        stem, suffix = split_fastq_suffix(Path(filename).name)
        parts, other = split_mate(stem), _later_marker(stem)
        if parts and other:
            keys[filename] = (_template(parts, suffix), mate_of(parts[1]))
            first[keys[filename]] = filename
            later[(_template(other, suffix), mate_of(other[1]))] = filename

    inspected: dict[str, FastqInspection] = {}

    def reads(filename: str) -> FastqInspection:
        if filename not in inspected:
            inspected[filename] = inspect_fastq(raw_dir / filename, READ_NAME_LIMIT)
        return inspected[filename]

    use_later: set[str] = set()
    unclear: set[str] = set()
    for (template, mate), r1 in later.items():
        r2 = later.get((template, "r2"))
        if mate != "r1" or not r2 or not (reads(r1).ok and reads(r2).ok) or names_mismatch(reads(r1), reads(r2)):
            continue
        rivals = [(name, first.get((keys[name][0], "r2" if keys[name][1] == "r1" else "r1"))) for name in (r1, r2)]
        if any(rival and reads(rival).ok and not mates_problem(reads(name), reads(rival)) for name, rival in rivals):
            unclear |= {r1, r2}
        else:
            use_later |= {r1, r2}
    return use_later, unclear


def _parse(filename: str, stems: set[str], use_later: bool = False) -> ParsedName:
    stem, suffix = split_fastq_suffix(Path(filename).name)
    parts = _later_marker(stem) if use_later else split_mate(stem)
    if parts:
        before, marker, after = parts
        chunk_match = CHUNK_PATTERN.fullmatch(after)
        if marker in {"1", "2"} and chunk_match:
            # Plate_1_001 may be plate 1, sample 001. Read it as a mate only if
            # its partner exists.
            partner = f"{before}{'2' if marker == '1' else '1'}{after}"
            if partner not in stems:
                parts = None
        if parts:
            sample = _clean(before.rstrip("._-") + ("" if chunk_match else after))
            return ParsedName(
                filename=filename,
                sample=sample or _clean(stem) or stem,
                mate=mate_of(marker),
                chunk=chunk_match.group("chunk") if chunk_match else None,
                template=_template(parts, suffix),
            )
    return ParsedName(filename=filename, sample=_clean(stem) or stem, template=stem + suffix)


def _group(filenames: list[str], use_later: set[str]) -> list[_Group]:
    """Put every file in exactly one group; never overwrite a slot."""
    stems = {split_fastq_suffix(Path(name).name)[0] for name in filenames}
    parsed = [_parse(name, stems, name in use_later) for name in sorted(filenames)]

    # Files of one library: same sample name, same chunk.
    families: dict[tuple[str, str | None, bool], list[ParsedName]] = {}
    for item in parsed:
        families.setdefault((item.sample, item.chunk, item.mate is None), []).append(item)

    groups: list[_Group] = []
    for (sample, chunk, single), members in families.items():
        if single:
            groups.extend(_Group(sample, None, {"single": item.filename}) for item in members)
            continue
        mates = [item.mate for item in members]
        if len(set(mates)) == len(mates):
            groups.append(_Group(sample, chunk, {str(item.mate): item.filename for item in members}))
            continue
        # Two R1 files claim the same sample (A_R1.fastq.gz and A.R1.fastq.gz):
        # only names identical apart from the mate are paired.
        by_template: dict[str, _Group] = {}
        for item in members:
            template = item.template
            while str(item.mate) in by_template.setdefault(template, _Group(sample, chunk)).files:
                template += "+"
            by_template[template].files[str(item.mate)] = item.filename
        groups.extend(by_template.values())
    return groups


def _suffix(group: _Group) -> str:
    return split_fastq_suffix(next(iter(group.files.values())))[1].lower()


def _output_names(sample_id: str, group: _Group) -> set[str]:
    if "r1" in group.files and "r2" in group.files:
        return {f"{sample_id}_R1".casefold(), f"{sample_id}_R2".casefold()}
    return {sample_id.casefold()}


def _assign_ids(groups: list[_Group]) -> list[tuple[str, list[str]]]:
    """A unique id per group. Ids name the output files, so they must also be
    unique on a case-insensitive disk (REA-R1-17)."""
    shared: dict[str, list[str]] = {}  # sample name -> file extension of each group
    for group in groups:
        shared.setdefault(group.sample.casefold(), []).append(_suffix(group))

    ids: set[str] = set()
    outputs: set[str] = set()
    assigned: list[tuple[str, list[str]]] = []
    for group in groups:
        siblings = shared[group.sample.casefold()]
        base = f"{group.sample}_{group.chunk}" if group.chunk and len(siblings) > 1 else group.sample
        candidates = [base]
        if _suffix(group) != siblings[0]:
            candidates.append(base + _suffix(group).replace(".", "_"))
        candidates.extend(f"{base}_set{index}" for index in range(2, len(groups) + 3))
        sample_id = next(
            name
            for name in candidates
            if name.casefold() not in ids and not (_output_names(name, group) & outputs)
        )
        ids.add(sample_id.casefold())
        outputs |= _output_names(sample_id, group)
        notes = []
        if sample_id != group.sample:
            notes.append(
                f"More than one library is called {group.sample}. They are kept separate; "
                f"{sample_id} is {' and '.join(sorted(group.files.values()))}."
            )
        assigned.append((sample_id, notes))
    return assigned


def detect_samples(filenames: list[str], raw_dir: Path | None = None) -> list[DetectedSample]:
    """Group file names into samples. Every input file is in exactly one sample.

    With raw_dir, names that can be read in two ways are settled by the reads.
    """
    use_later, unclear = _ask_the_reads(filenames, raw_dir) if raw_dir else (set(), set())
    groups = _group(filenames, use_later)
    samples: list[DetectedSample] = []
    for group, (sample_id, warnings) in zip(groups, _assign_ids(groups)):
        r1, r2, single = (group.files.get(slot) for slot in ("r1", "r2", "single"))
        if single:
            status = SampleStatus.single
        elif r1 and r2:
            status = SampleStatus.paired
            if r1 in unclear or r2 in unclear:
                warnings.append(
                    f"The names of {r1} and {r2} can be read in two ways, and their read names fit both. They are "
                    "analysed as a pair. If they are different samples, rename the files so that R1 or R2 is the "
                    "last part of the name and stands for the mate (for example rep1_R1, rep1_R2) and add them again."
                )
        else:
            status = SampleStatus.incomplete
            missing, present = ("R2", "R1") if r1 else ("R1", "R2")
            warnings.append(
                f"{missing} file missing [paired-end reads require both forward and reverse files]. "
                f"This sample will be skipped. Add the matching {missing} file, or, if this is a single-end "
                f"library, tick 'Analyse files without a mate as single-end' to run the {present} file alone."
            )
        samples.append(
            DetectedSample(sample_id=sample_id, r1_file=r1 or single, r2_file=r2, status=status, warnings=warnings)
        )
    return samples


def as_single_end(sample: DetectedSample) -> DetectedSample:
    """A sample whose mate is missing, run on the one file there is (REA-R1-19)."""
    if sample.status != SampleStatus.incomplete:
        return sample
    return DetectedSample(
        sample_id=sample.sample_id,
        r1_file=sample.r1_file or sample.r2_file,
        status=SampleStatus.single,
        warnings=[f"{sample.r1_file or sample.r2_file} has no mate and is analysed as single-end, as requested."],
    )
