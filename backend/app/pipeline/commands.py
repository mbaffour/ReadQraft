from __future__ import annotations

from pathlib import Path

from app.models.schemas import DetectedSample, QualityEncoding, RunOptions, SampleStatus

# The adapters removed by "auto-detect adapters" on the Cutadapt path. Cutadapt
# cannot auto-detect, so the two common Illumina kits are given and it removes
# whichever matches best (RQ-4, REA-R1-09). Source: Illumina Adapter Sequences.
ILLUMINA_ADAPTER_R1 = "AGATCGGAAGAGCACACGTCTGAACTCCAGTCA"
ILLUMINA_ADAPTER_R2 = "AGATCGGAAGAGCGTCGTGTAGGGAAAGAGTGT"
# Nextera and Illumina DNA Prep: the same transposase sequence on both mates.
NEXTERA_ADAPTER = "CTGTCTCTTATACACATCT"
# The part that the TruSeq R1 and R2 adapters have in common.
ILLUMINA_SHARED_STEM = "AGATCGGAAGAGC"

# fastp's own documented defaults for the read-level quality *filter*. They are
# passed explicitly so the recorded argv fully describes the run instead of
# depending on the fastp version's built-in defaults.
FASTP_FILTER_QUALITY = 15
FASTP_FILTER_UNQUALIFIED_PERCENT = 40


# fastp exits on a --cut_right_mean_quality outside this range (v1.3.6,
# src/options.cpp). Cutadapt has no such limit (REA-V1-01).
FASTP_QUALITY_MIN = 1
FASTP_QUALITY_MAX = 30

# fastp's default N filter (--n_base_limit), which is not passed but does apply.
FASTP_N_BASE_LIMIT = 5


def fastqc_command(input_files: Path | list[Path], output_dir: Path, threads: int, executable: list[str] | None = None) -> list[str]:
    """One FastQC call for all files: --threads is the number of files it reads at once."""
    files = input_files if isinstance(input_files, list) else [input_files]
    return [
        *(executable or ["fastqc"]),
        *[str(path) for path in files],
        "-o",
        str(output_dir),
        "--threads",
        str(max(1, min(threads, len(files)))),
    ]


def read2_adapter(options: RunOptions) -> str | None:
    """The read 2 adapter that goes with a typed read 1 adapter (REA-R1-10)."""
    if options.adapter_sequence_r2:
        return options.adapter_sequence_r2
    r1 = options.adapter_sequence
    if r1 and len(r1) > len(ILLUMINA_SHARED_STEM) and (
        ILLUMINA_ADAPTER_R1.startswith(r1) or r1.startswith(ILLUMINA_ADAPTER_R1)
    ):
        # The TruSeq read 1 adapter runs past the shared stem, so it cannot match
        # read 2. Use its partner.
        return ILLUMINA_ADAPTER_R2
    return r1


def adapters(options: RunOptions, engine: str) -> tuple[list[str], list[str]]:
    """The read 1 and read 2 adapters that will actually be passed to the engine."""
    if options.adapter_sequence:
        return [options.adapter_sequence], [read2_adapter(options) or options.adapter_sequence]
    if engine == "cutadapt" and options.auto_detect_adapters:
        return [ILLUMINA_ADAPTER_R1, NEXTERA_ADAPTER], [ILLUMINA_ADAPTER_R2, NEXTERA_ADAPTER]
    return [], []


def fastp_adapter_problem(options: RunOptions) -> str | None:
    """fastp exits on any adapter character other than A, C, G or T (REA-R1-18)."""
    if any("N" in (value or "") for value in (options.adapter_sequence, options.adapter_sequence_r2)):
        return (
            "fastp does not accept N in an adapter sequence. Remove the N bases, "
            "or choose Cutadapt as the trimming engine."
        )
    return None


def fastp_quality_problem(options: RunOptions) -> str | None:
    """fastp exits on a sliding-window quality outside 1 to 30 (REA-V1-01)."""
    if FASTP_QUALITY_MIN <= options.phred_quality_threshold <= FASTP_QUALITY_MAX:
        return None
    return (
        f"fastp only accepts a quality threshold from {FASTP_QUALITY_MIN} to {FASTP_QUALITY_MAX}, "
        f"not {options.phred_quality_threshold}. Change it, or choose Cutadapt as the trimming engine."
    )


def ignored_by_cutadapt(options: RunOptions) -> str | None:
    """fastp-only settings that a Cutadapt run does not apply (REA-R1-22)."""
    names = []
    if options.poly_g_trimming:
        names.append("poly-G trimming")
    if options.poly_x_trimming:
        names.append("poly-X trimming")
    if not names:
        return None
    return f"Cutadapt runs do not apply {' or '.join(names)}: these are fastp settings. They were ignored."


def fastp_command(sample: DetectedSample, root: Path, options: RunOptions, executable: list[str] | None = None) -> list[str]:
    raw = root / "raw"
    trimmed = root / "trimmed"
    reports = root / "reports"
    base = sample.sample_id
    paired = sample.status == SampleStatus.paired and bool(sample.r2_file)
    r1_output = trimmed / (f"{base}_R1.trimmed.fastq.gz" if paired else f"{base}.trimmed.fastq.gz")
    cmd = [
        *(executable or ["fastp"]),
        "-i",
        str(raw / sample.r1_file),
        "-o",
        str(r1_output),
        # Quality trimming, not filtering (RQ-2, RQ-3). It cuts from the first
        # window whose mean is too low, so it removes more than cutadapt -q does
        # when quality dips in the middle of a read (REA-R1-21).
        "--cut_right",
        "--cut_right_window_size",
        str(options.quality_trim_window),
        "--cut_right_mean_quality",
        str(options.phred_quality_threshold),
        # fastp's read-level quality filter, pinned to fastp's own defaults so it
        # does not silently track the trimming slider.
        "--qualified_quality_phred",
        str(FASTP_FILTER_QUALITY),
        "--unqualified_percent_limit",
        str(FASTP_FILTER_UNQUALIFIED_PERCENT),
        "--length_required",
        str(options.minimum_read_length),
        "--html",
        str(reports / f"{base}.fastp.html"),
        "--json",
        str(reports / f"{base}.fastp.json"),
        "--thread",
        str(options.threads),
    ]
    adapters_r1, adapters_r2 = adapters(options, "fastp")
    if paired:
        cmd.extend(["-I", str(raw / sample.r2_file), "-O", str(trimmed / f"{base}_R2.trimmed.fastq.gz")])
    if adapters_r1:
        cmd.extend(["--adapter_sequence", adapters_r1[0]])
        if paired:
            cmd.extend(["--adapter_sequence_r2", adapters_r2[0]])
    elif not options.auto_detect_adapters:
        # fastp trims adapters by default; without this flag "off" did nothing (REA-R1-08).
        cmd.append("--disable_adapter_trimming")
    elif paired:
        cmd.append("--detect_adapter_for_pe")
    # None means "let fastp decide from the instrument signature" (RQ-12).
    if options.poly_g_trimming is True:
        cmd.append("--trim_poly_g")
    elif options.poly_g_trimming is False:
        cmd.append("--disable_trim_poly_g")
    if options.poly_x_trimming:
        cmd.append("--trim_poly_x")
    if options.quality_encoding == QualityEncoding.phred64:
        cmd.append("--phred64")
    return cmd


def cutadapt_command(sample: DetectedSample, root: Path, options: RunOptions, executable: list[str] | None = None) -> list[str]:
    raw = root / "raw"
    trimmed = root / "trimmed"
    base = sample.sample_id
    paired = sample.status == SampleStatus.paired and bool(sample.r2_file)
    r1_output = trimmed / (f"{base}_R1.trimmed.fastq.gz" if paired else f"{base}.trimmed.fastq.gz")
    cmd = [
        *(executable or ["cutadapt"]),
        "-q",
        str(options.phred_quality_threshold),
        "-m",
        str(options.minimum_read_length),
        "-j",
        str(options.threads),
        "--report",
        "full",
    ]
    if options.quality_encoding == QualityEncoding.phred64:
        cmd.extend(["--quality-base", "64"])
    cmd.extend(["-o", str(r1_output)])
    adapters_r1, adapters_r2 = adapters(options, "cutadapt")
    for adapter in adapters_r1:
        cmd.extend(["-a", adapter])
    if paired:
        cmd.extend(["-p", str(trimmed / f"{base}_R2.trimmed.fastq.gz")])
        for adapter in adapters_r2:
            cmd.extend(["-A", adapter])
        cmd.extend([str(raw / sample.r1_file), str(raw / sample.r2_file)])
    else:
        cmd.append(str(raw / sample.r1_file))
    return cmd


def multiqc_command(root: Path, executable: list[str] | None = None) -> list[str]:
    return [*(executable or ["multiqc"]), str(root), "-o", str(root / "multiqc"), "--force"]


def _flag_value(cmd: list[str], flag: str) -> str | None:
    try:
        index = cmd.index(flag)
    except ValueError:
        return None
    return cmd[index + 1] if index + 1 < len(cmd) else None


def _flag_values(cmd: list[str], flag: str) -> list[str]:
    return [cmd[index + 1] for index, part in enumerate(cmd[:-1]) if part == flag]


def command_engine(cmd: list[str]) -> str:
    """fastp or cutadapt, from the argv: either `cutadapt ...` or `python -m cutadapt ...`."""
    program = cmd[2] if len(cmd) > 2 and cmd[1] == "-m" else cmd[0]
    # A developer stub is run as `python cutadapt.py`.
    names = {Path(program).name.split(".")[0], Path(cmd[1]).name.split(".")[0] if len(cmd) > 1 else ""}
    return "cutadapt" if "cutadapt" in names else "fastp"


def _either(items: list[str]) -> str:
    return " or ".join(items)


def describe_trimming(cmd: list[str]) -> str:
    """Describe what a trimming command line actually does.

    The methods paragraph is rendered from this, i.e. from the argv that was
    executed, so it can never drift away from the run (RQ-2).
    """
    if command_engine(cmd) == "cutadapt":
        return "; ".join(_describe_cutadapt(cmd))
    return "; ".join(_describe_fastp(cmd))


def _describe_fastp(cmd: list[str]) -> list[str]:
    paired = "-I" in cmd
    parts: list[str] = []
    r1, r2 = _flag_value(cmd, "--adapter_sequence"), _flag_value(cmd, "--adapter_sequence_r2")
    if "--disable_adapter_trimming" in cmd:
        parts.append("adapter trimming was turned off (--disable_adapter_trimming)")
    elif paired:
        # Overlap trimming is always on for paired data; the flags only decide what
        # happens to pairs that do not overlap (fastp README, "adapters").
        parts.append("adapters were trimmed by fastp's overlap analysis of each read pair")
        if r1:
            parts.append(
                f"where no overlap was found, the adapter {r1} was trimmed from read 1 (--adapter_sequence) "
                f"and {r2 or r1} from read 2 (--adapter_sequence_r2)"
            )
        elif "--detect_adapter_for_pe" in cmd:
            parts.append(
                "adapter sequences were also detected automatically from the reads and trimmed (--detect_adapter_for_pe)"
            )
    elif r1:
        parts.append(f"the adapter {r1} was trimmed (--adapter_sequence)")
    else:
        parts.append("the adapter sequence was detected automatically from the reads by fastp and trimmed (fastp's default for single-end data)")
    if "--cut_right" in cmd:
        parts.append(
            f"reads were scanned from the 5' end with a {_flag_value(cmd, '--cut_right_window_size')} bp sliding window and "
            "cut from the first window with a mean quality below "
            f"Q{_flag_value(cmd, '--cut_right_mean_quality')} to the 3' end "
            f"(--cut_right --cut_right_window_size {_flag_value(cmd, '--cut_right_window_size')} "
            f"--cut_right_mean_quality {_flag_value(cmd, '--cut_right_mean_quality')})"
        )
    subject = "read pairs in which either read had" if paired else "reads with"
    if "--qualified_quality_phred" in cmd:
        parts.append(
            f"{subject} more than {_flag_value(cmd, '--unqualified_percent_limit')}% of bases below Q"
            f"{_flag_value(cmd, '--qualified_quality_phred')} (--qualified_quality_phred / --unqualified_percent_limit) "
            f"or more than {FASTP_N_BASE_LIMIT} N bases (fastp's default) were discarded"
        )
    if "--trim_poly_g" in cmd:
        parts.append("poly-G tail trimming was forced on (--trim_poly_g)")
    elif "--disable_trim_poly_g" in cmd:
        parts.append("poly-G tail trimming was disabled (--disable_trim_poly_g)")
    else:
        parts.append("poly-G tail trimming was left to fastp's automatic two-colour instrument detection")
    if "--trim_poly_x" in cmd:
        parts.append("poly-X tail trimming was enabled (--trim_poly_x)")
    if "--phred64" in cmd:
        parts.append("quality scores were read as phred+64 and written as phred+33 (--phred64)")
    length = _flag_value(cmd, "--length_required")
    if length:
        parts.append(
            f"{'read pairs with either read' if paired else 'reads'} shorter than {length} bp after trimming "
            f"were discarded (--length_required {length})"
        )
    return parts


def _describe_cutadapt(cmd: list[str]) -> list[str]:
    paired = "-p" in cmd
    parts: list[str] = []
    quality = _flag_value(cmd, "-q")
    if quality == "0":
        parts.append("no quality trimming was performed (-q 0)")
    elif quality:
        parts.append(f"3' ends were quality-trimmed at Q{quality} using cutadapt's running-sum algorithm (-q {quality})")
    r1, r2 = _flag_values(cmd, "-a"), _flag_values(cmd, "-A")
    if r1:
        best = ", whichever matched best," if len(r1) > 1 else ""
        where = " from read 1" if paired else ""
        parts.append(f"the 3' adapter {_either(r1)}{best} was removed{where} (-a)")
    if r2:
        best = ", whichever matched best," if len(r2) > 1 else ""
        parts.append(f"the 3' adapter {_either(r2)}{best} was removed from read 2 (-A)")
    if not r1 and not r2:
        parts.append("no adapter removal was performed (no adapter sequence was supplied)")
    base = _flag_value(cmd, "--quality-base")
    if base:
        parts.append(f"quality scores were read as phred+{base} and left in that encoding in the trimmed files (--quality-base {base})")
    minimum = _flag_value(cmd, "-m")
    if minimum:
        parts.append(
            f"{'read pairs with either read' if paired else 'reads'} shorter than {minimum} bp after trimming "
            f"were discarded (-m {minimum})"
        )
    return parts
