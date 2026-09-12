from __future__ import annotations

from pathlib import Path

from app.models.schemas import DetectedSample, QualityEncoding, RunOptions, SampleStatus

# Illumina TruSeq / Nextera-compatible universal adapter stems. Cutadapt cannot
# auto-detect adapters, so these are what "auto-detect adapters" means on the
# Cutadapt path (RQ-4).
ILLUMINA_ADAPTER_R1 = "AGATCGGAAGAGCACACGTCTGAACTCCAGTCA"
ILLUMINA_ADAPTER_R2 = "AGATCGGAAGAGCGTCGTGTAGGGAAAGAGTGT"

# fastp's own documented defaults for the read-level quality *filter*. They are
# passed explicitly so the recorded argv fully describes the run instead of
# depending on the fastp version's built-in defaults.
FASTP_FILTER_QUALITY = 15
FASTP_FILTER_UNQUALIFIED_PERCENT = 40


def fastqc_command(input_file: Path, output_dir: Path, threads: int, executable: list[str] | None = None) -> list[str]:
    return [*(executable or ["fastqc"]), str(input_file), "-o", str(output_dir), "--threads", str(threads)]


def adapter_pair(options: RunOptions, engine: str) -> tuple[str | None, str | None]:
    """The adapter sequences that will actually be passed to the engine."""
    if options.adapter_sequence:
        return options.adapter_sequence, options.adapter_sequence
    if engine == "cutadapt" and options.auto_detect_adapters:
        return ILLUMINA_ADAPTER_R1, ILLUMINA_ADAPTER_R2
    return None, None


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
        # Sliding-window 3' quality trimming - the same thing Cutadapt's -q does,
        # so the "Phred quality threshold" control means one thing on every
        # platform (RQ-2, RQ-3).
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
    adapter_r1, adapter_r2 = adapter_pair(options, "fastp")
    if paired:
        cmd.extend(["-I", str(raw / sample.r2_file), "-O", str(trimmed / f"{base}_R2.trimmed.fastq.gz")])
        if options.auto_detect_adapters and not adapter_r1:
            cmd.append("--detect_adapter_for_pe")
    if adapter_r1:
        cmd.extend(["--adapter_sequence", adapter_r1])
        if paired and adapter_r2:
            cmd.extend(["--adapter_sequence_r2", adapter_r2])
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
    adapter_r1, adapter_r2 = adapter_pair(options, "cutadapt")
    if adapter_r1:
        cmd.extend(["-a", adapter_r1])
    if paired:
        cmd.extend(["-p", str(trimmed / f"{base}_R2.trimmed.fastq.gz")])
        if adapter_r2:
            cmd.extend(["-A", adapter_r2])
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


def describe_trimming(cmd: list[str]) -> str:
    """Describe what a trimming command line actually does.

    The methods paragraph is rendered from this, i.e. from the argv that was
    executed, so it can never drift away from the run (RQ-2).
    """
    engine = "cutadapt" if any(Path(part).name.split(".")[0] == "cutadapt" for part in cmd[:3]) else "fastp"
    parts: list[str] = []
    if engine == "fastp":
        if "--detect_adapter_for_pe" in cmd:
            parts.append("adapters were detected automatically from overlapping read pairs (--detect_adapter_for_pe)")
        adapter = _flag_value(cmd, "--adapter_sequence")
        if adapter:
            parts.append(f"the adapter sequence {adapter} was removed (--adapter_sequence)")
        if "--adapter_sequence_r2" in cmd:
            parts.append(f"the same sequence was removed from read 2 (--adapter_sequence_r2 {_flag_value(cmd, '--adapter_sequence_r2')})")
        if "--cut_right" in cmd:
            parts.append(
                "3' ends were quality-trimmed with a sliding window "
                f"(--cut_right --cut_right_window_size {_flag_value(cmd, '--cut_right_window_size')} "
                f"--cut_right_mean_quality {_flag_value(cmd, '--cut_right_mean_quality')})"
            )
        if "--qualified_quality_phred" in cmd:
            parts.append(
                "reads with more than "
                f"{_flag_value(cmd, '--unqualified_percent_limit')}% of bases below Q"
                f"{_flag_value(cmd, '--qualified_quality_phred')} were discarded "
                "(--qualified_quality_phred / --unqualified_percent_limit)"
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
            parts.append("quality scores were read as phred+64 (--phred64)")
        length = _flag_value(cmd, "--length_required")
        if length:
            parts.append(f"reads shorter than {length} bp after trimming were discarded (--length_required {length})")
    else:
        adapter = _flag_value(cmd, "-a")
        if adapter:
            parts.append(f"the 3' adapter {adapter} was removed (-a)")
        if "-A" in cmd:
            parts.append(f"the 3' adapter {_flag_value(cmd, '-A')} was removed from read 2 (-A)")
        if not adapter:
            parts.append("no adapter removal was performed (no adapter sequence was supplied)")
        quality = _flag_value(cmd, "-q")
        if quality:
            parts.append(f"3' ends were quality-trimmed at Q{quality} using cutadapt's running-sum algorithm (-q {quality})")
        if "--quality-base" in cmd:
            parts.append(f"quality scores were read as phred+{_flag_value(cmd, '--quality-base')} (--quality-base)")
        minimum = _flag_value(cmd, "-m")
        if minimum:
            parts.append(f"read pairs with either mate shorter than {minimum} bp after trimming were discarded (-m {minimum})")
    return "; ".join(parts)
