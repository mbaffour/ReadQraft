from pathlib import Path

import pytest
from pydantic import ValidationError

from app.models.schemas import DetectedSample, QualityEncoding, RunOptions, SampleStatus
from app.pipeline.commands import (
    NEXTERA_ADAPTER,
    ILLUMINA_ADAPTER_R1,
    ILLUMINA_ADAPTER_R2,
    cutadapt_command,
    describe_trimming,
    fastp_adapter_problem,
    fastp_quality_problem,
    fastp_command,
    fastqc_command,
    ignored_by_cutadapt,
    multiqc_command,
)

PAIRED = DetectedSample(sample_id="S1", r1_file="S1_R1.fastq.gz", r2_file="S1_R2.fastq.gz", status=SampleStatus.paired)
SINGLE = DetectedSample(sample_id="S1", r1_file="S1.fastq.gz", status=SampleStatus.single)


def _value(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def test_fastqc_command_uses_argument_array():
    cmd = fastqc_command(Path("input.fastq.gz"), Path("qc"), 4)
    # --threads is the number of files read at once, so one file needs one.
    assert cmd == ["fastqc", "input.fastq.gz", "-o", "qc", "--threads", "1"]


def test_fastp_paired_command():
    cmd = fastp_command(PAIRED, Path("/project"), RunOptions())
    assert "--detect_adapter_for_pe" in cmd
    assert "-I" in cmd
    assert str(Path("/project") / "trimmed" / "S1_R2.trimmed.fastq.gz") in cmd


def test_multiqc_command():
    root = Path("/project")
    assert multiqc_command(root) == ["multiqc", str(root), "-o", str(root / "multiqc"), "--force"]


def test_cutadapt_paired_command():
    cmd = cutadapt_command(PAIRED, Path("/project"), RunOptions(adapter_sequence="AGATCGGA"))
    assert cmd[0] == "cutadapt"
    assert "-p" in cmd
    assert _value(cmd, "-a") == "AGATCGGA"
    assert _value(cmd, "-A") == "AGATCGGA"
    assert str(Path("/project") / "trimmed" / "S1_R2.trimmed.fastq.gz") in cmd


# RQ-2: the fastp path must really quality-trim.
def test_fastp_applies_sliding_window_quality_trimming():
    cmd = fastp_command(PAIRED, Path("/project"), RunOptions(phred_quality_threshold=25, quality_trim_window=6))
    assert "--cut_right" in cmd
    assert _value(cmd, "--cut_right_window_size") == "6"
    assert _value(cmd, "--cut_right_mean_quality") == "25"
    # The read-level filter is pinned and no longer tracks the trimming slider.
    assert _value(cmd, "--qualified_quality_phred") == "15"
    assert _value(cmd, "--unqualified_percent_limit") == "40"


# RQ-3: the same control trims 3' ends on both engines.
def test_quality_threshold_means_trimming_on_both_engines():
    options = RunOptions(phred_quality_threshold=30)
    assert _value(fastp_command(PAIRED, Path("/p"), options), "--cut_right_mean_quality") == "30"
    assert _value(cutadapt_command(PAIRED, Path("/p"), options), "-q") == "30"


# RQ-4: Simple Mode on the Cutadapt path must still remove adapters.
def test_cutadapt_uses_illumina_adapters_when_auto_detect_is_on():
    cmd = cutadapt_command(PAIRED, Path("/p"), RunOptions())
    assert _value(cmd, "-a") == ILLUMINA_ADAPTER_R1
    assert _value(cmd, "-A") == ILLUMINA_ADAPTER_R2


def test_cutadapt_single_end_gets_one_adapter():
    cmd = cutadapt_command(SINGLE, Path("/p"), RunOptions())
    assert _value(cmd, "-a") == ILLUMINA_ADAPTER_R1
    assert "-A" not in cmd and "-p" not in cmd


def test_cutadapt_without_auto_detect_and_without_adapter_removes_nothing():
    cmd = cutadapt_command(PAIRED, Path("/p"), RunOptions(auto_detect_adapters=False))
    assert "-a" not in cmd
    assert "no adapter removal was performed" in describe_trimming(cmd)


# RQ-12: poly-G trimming is auto by default.
@pytest.mark.parametrize(
    "value,expected_flag,absent_flag",
    [(None, None, "--trim_poly_g"), (True, "--trim_poly_g", None), (False, "--disable_trim_poly_g", None)],
)
def test_poly_g_tristate(value, expected_flag, absent_flag):
    cmd = fastp_command(PAIRED, Path("/p"), RunOptions(poly_g_trimming=value))
    if expected_flag:
        assert expected_flag in cmd
    if absent_flag:
        assert absent_flag not in cmd
    assert RunOptions().poly_g_trimming is None


# RQ-13: phred+64 reaches both engines.
def test_phred64_flags():
    options = RunOptions(quality_encoding=QualityEncoding.phred64)
    assert "--phred64" in fastp_command(PAIRED, Path("/p"), options)
    cmd = cutadapt_command(PAIRED, Path("/p"), options)
    assert _value(cmd, "--quality-base") == "64"


# RQ-15: adapter validation.
@pytest.mark.parametrize("bad", ["ACGTR", "ACGU", "ACG", "A" * 101, "ACGT; rm -rf /", "-o/tmp/x"])
def test_adapter_validation_rejects(bad):
    with pytest.raises(ValidationError):
        RunOptions(adapter_sequence=bad)


@pytest.mark.parametrize("good", ["ACGTN", "acgtn", ILLUMINA_ADAPTER_R1])
def test_adapter_validation_accepts(good):
    # Upper-cased, because fastp rejects lower-case adapters (REA-R1-18).
    assert RunOptions(adapter_sequence=good).adapter_sequence == good.upper()


# RQ-2: the methods sentence is derived from the argv itself.
def test_describe_trimming_matches_the_argv():
    cmd = fastp_command(PAIRED, Path("/p"), RunOptions(phred_quality_threshold=22, quality_trim_window=5))
    text = describe_trimming(cmd)
    assert "--cut_right_window_size 5" in text
    assert "--cut_right_mean_quality 22" in text
    assert "automatic two-colour instrument detection" in text
    assert "50 bp" in text


def test_describe_trimming_reports_cutadapt_algorithm():
    text = describe_trimming(cutadapt_command(PAIRED, Path("/p"), RunOptions(phred_quality_threshold=18)))
    assert "running-sum" in text
    assert "Q18" in text
    assert ILLUMINA_ADAPTER_R1 in text


# REA-V2-01
def test_cutadapt_at_threshold_0_is_not_described_as_quality_trimming():
    text = describe_trimming(cutadapt_command(PAIRED, Path("/p"), RunOptions(phred_quality_threshold=0)))
    assert text.startswith("no quality trimming was performed (-q 0); ")
    assert "Q0" not in text and "running-sum" not in text


def _values(cmd, flag):
    return [cmd[i + 1] for i, part in enumerate(cmd) if part == flag]


# REA-R1-29
def test_fastqc_reads_all_files_in_one_command():
    files = [Path(f"{name}.fastq.gz") for name in "abc"]
    cmd = fastqc_command(files, Path("qc"), 8)
    assert cmd[1:4] == ["a.fastq.gz", "b.fastq.gz", "c.fastq.gz"]
    assert _value(cmd, "--threads") == "3"
    assert _value(fastqc_command(files, Path("qc"), 2), "--threads") == "2"


# REA-R1-08: fastp trims adapters unless it is told not to.
@pytest.mark.parametrize("sample", [PAIRED, SINGLE])
def test_auto_detect_off_turns_fastp_adapter_trimming_off(sample):
    cmd = fastp_command(sample, Path("/p"), RunOptions(auto_detect_adapters=False))
    assert "--disable_adapter_trimming" in cmd and "--detect_adapter_for_pe" not in cmd
    assert "adapter trimming was turned off" in describe_trimming(cmd)
    # Still on by default, and when a sequence is typed.
    assert "--disable_adapter_trimming" not in fastp_command(sample, Path("/p"), RunOptions())
    typed = RunOptions(auto_detect_adapters=False, adapter_sequence="ACGTACGT")
    assert "--disable_adapter_trimming" not in fastp_command(sample, Path("/p"), typed)


# REA-R1-09
def test_cutadapt_default_removes_truseq_and_nextera():
    cmd = cutadapt_command(PAIRED, Path("/p"), RunOptions())
    assert _values(cmd, "-a") == [ILLUMINA_ADAPTER_R1, NEXTERA_ADAPTER]
    assert _values(cmd, "-A") == [ILLUMINA_ADAPTER_R2, NEXTERA_ADAPTER]
    text = describe_trimming(cmd)
    assert text.count(NEXTERA_ADAPTER) == 2 and ILLUMINA_ADAPTER_R1 in text and ILLUMINA_ADAPTER_R2 in text


# REA-R1-10
@pytest.mark.parametrize(
    "r1,r2,expected",
    [
        (ILLUMINA_ADAPTER_R1, None, ILLUMINA_ADAPTER_R2),
        (ILLUMINA_ADAPTER_R1[:20], None, ILLUMINA_ADAPTER_R2),
        (ILLUMINA_ADAPTER_R1 + "CAC", None, ILLUMINA_ADAPTER_R2),
        (ILLUMINA_ADAPTER_R1[:13], None, ILLUMINA_ADAPTER_R1[:13]),  # shared by both mates
        (NEXTERA_ADAPTER, None, NEXTERA_ADAPTER),
        (ILLUMINA_ADAPTER_R1, "ACGTACGT", "ACGTACGT"),
    ],
)
def test_read_2_adapter(r1, r2, expected):
    options = RunOptions(adapter_sequence=r1, adapter_sequence_r2=r2)
    assert _values(cutadapt_command(PAIRED, Path("/p"), options), "-A") == [expected]
    assert _values(fastp_command(PAIRED, Path("/p"), options), "--adapter_sequence_r2") == [expected]
    assert "-A" not in cutadapt_command(SINGLE, Path("/p"), options)


def test_read_2_adapter_alone_is_refused():
    with pytest.raises(ValidationError, match="read 1 adapter"):
        RunOptions(adapter_sequence_r2="ACGTACGT")


# REA-R1-18 / REA-R1-22
def test_settings_an_engine_cannot_use():
    assert "does not accept N" in fastp_adapter_problem(RunOptions(adapter_sequence="ACGTNN"))
    assert fastp_adapter_problem(RunOptions(adapter_sequence="acgtaa")) is None
    assert "poly-G trimming or poly-X trimming" in ignored_by_cutadapt(RunOptions(poly_g_trimming=True, poly_x_trimming=True))
    assert ignored_by_cutadapt(RunOptions(poly_g_trimming=False)) is None


# REA-V1-01
def test_fastp_quality_range():
    for threshold in (1, 20, 30):
        assert fastp_quality_problem(RunOptions(phred_quality_threshold=threshold)) is None
    for threshold in (0, 31, 40):
        assert f"from 1 to 30, not {threshold}." in fastp_quality_problem(RunOptions(phred_quality_threshold=threshold))


# REA-R1-07
def test_single_end_is_never_described_as_pairs():
    for command in (fastp_command, cutadapt_command):
        assert "pair" not in describe_trimming(command(SINGLE, Path("/p"), RunOptions()))
        assert "read pairs with either read shorter than 50 bp" in describe_trimming(command(PAIRED, Path("/p"), RunOptions()))
    assert "detected automatically" in describe_trimming(fastp_command(SINGLE, Path("/p"), RunOptions()))
    assert "overlap analysis" in describe_trimming(fastp_command(PAIRED, Path("/p"), RunOptions()))


def test_engine_is_read_from_the_program_not_from_a_file_name():
    sample = DetectedSample(sample_id="cutadapt", r1_file="cutadapt.fastq.gz", status=SampleStatus.single)
    assert "sliding window" in describe_trimming(fastp_command(sample, Path("/p"), RunOptions()))
    module = cutadapt_command(sample, Path("/p"), RunOptions(), ["/usr/bin/python3", "-m", "cutadapt"])
    assert "running-sum" in describe_trimming(module)
