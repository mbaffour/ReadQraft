"""RQ-19 / RQ-13: the validation step validates, and detects the quality encoding."""
from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from app.models.schemas import QualityEncoding
from app.services.fastq import detect_encoding, inspect_fastq, library_encoding, mates_problem, same_template


def _write(path: Path, text: str, compress: bool = True) -> Path:
    if compress:
        with gzip.open(path, "wt") as handle:
            handle.write(text)
    else:
        path.write_text(text)
    return path


def test_valid_fastq_passes(tmp_path):
    result = inspect_fastq(_write(tmp_path / "ok.fastq.gz", "@r1\nACGT\n+\nIIII\n@r2\nACGT\n+\nIIII\n"))
    assert result.ok and result.records_checked == 2
    assert result.encoding == QualityEncoding.phred33


def test_truncated_record_is_caught(tmp_path):
    result = inspect_fastq(_write(tmp_path / "cut.fastq.gz", "@r1\nACGT\n+\nIIII\n@r2\nACGT\n+\n"))
    assert not result.ok
    assert "truncated" in result.error


def test_mismatched_sequence_and_quality_length(tmp_path):
    result = inspect_fastq(_write(tmp_path / "bad.fastq.gz", "@r1\nACGTACGT\n+\nIIII\n"))
    assert not result.ok
    assert "quality scores" in result.error


def test_not_fastq_at_all(tmp_path):
    result = inspect_fastq(_write(tmp_path / "nope.fastq.gz", ">contig1\nACGT\n"))
    assert not result.ok
    assert "not valid FASTQ" in result.error


def test_corrupt_gzip_is_caught(tmp_path):
    path = tmp_path / "broken.fastq.gz"
    path.write_bytes(b"\x1f\x8b\x08\x00 not really gzip at all")
    result = inspect_fastq(path)
    assert not result.ok
    assert "could not be read" in result.error


def test_empty_file_is_caught(tmp_path):
    result = inspect_fastq(_write(tmp_path / "empty.fastq.gz", ""))
    assert not result.ok
    assert "no FASTQ records" in result.error


def test_uncompressed_fastq_is_supported(tmp_path):
    result = inspect_fastq(_write(tmp_path / "plain.fastq", "@r1\nACGT\n+\nIIII\n", compress=False))
    assert result.ok


# RQ-13: phred+64 detection.
def test_phred64_is_detected(tmp_path):
    result = inspect_fastq(_write(tmp_path / "old.fastq.gz", "@r1\nACGTACGT\n+\nhhhhhhhh\n"))
    assert result.encoding == QualityEncoding.phred64


@pytest.mark.parametrize(
    "low,high,expected",
    [(33, 74, QualityEncoding.phred33), (35, 40, QualityEncoding.phred33), (64, 104, QualityEncoding.phred64), (None, None, QualityEncoding.phred33)],
)
def test_detect_encoding_rules(low, high, expected):
    assert detect_encoding(low, high) == expected


# REA-R1-37
def test_gzip_data_without_gz_in_the_name_says_so(tmp_path):
    path = tmp_path / "reads.fastq"
    path.write_bytes(gzip.compress(b"@r1\nACGT\n+\nIIII\n"))
    result = inspect_fastq(path)
    assert not result.ok and "gzip-compressed" in result.error and "reads.fastq.gz" in result.error


# REA-R1-04: names of true mates in every common style, and of files that are not mates.
MATES = [
    ("A00123:1:HX:1:1101:1000:2000", "A00123:1:HX:1:1101:1000:2000"),
    ("HWUSI-EAS100R:6:73:941:1973#0/1", "HWUSI-EAS100R:6:73:941:1973#0/2"),
    ("SRR001666.7", "SRR001666.7"),
    ("SRR001666.7.1", "SRR001666.7.2"),
    ("E7K1.F", "E7K1.R"),
    ("frag12_R1", "frag12_R2"),
    ("V300012345L1C001R0010000001/1", "V300012345L1C001R0010000001/2"),
]
NOT_MATES = [
    ("SRR001666.7", "SRR001667.7"),
    ("A00123:1:HX:1:1101:1000:2000", "A00123:1:HX:1:1101:1090:2000"),
    ("SRR1.7.1", "SRR1.8.2"),
]


@pytest.mark.parametrize("name1,name2", MATES)
def test_true_mates_are_accepted(name1, name2):
    assert same_template(name1, name2)


@pytest.mark.parametrize("name1,name2", NOT_MATES)
def test_other_reads_are_not_mates(name1, name2):
    assert not same_template(name1, name2)


def test_our_mate_rule_is_never_stricter_than_cutadapts():
    dnaio = pytest.importorskip("dnaio")
    for name1, name2 in [*MATES, *NOT_MATES]:
        for comment in ("", " 1:N:0:ACGT"):
            r1 = dnaio.SequenceRecord(name1 + comment, "A", "I")
            r2 = dnaio.SequenceRecord(name2 + comment.replace("1:", "2:"), "A", "I")
            if r1.is_mate(r2):
                assert same_template(name1, name2)
            if (name1, name2) in NOT_MATES:
                assert not r1.is_mate(r2)


def _pair(tmp_path, names1, names2, limit=10_000):
    paths = []
    for mate, names in (("R1", names1), ("R2", names2)):
        text = "".join(f"@{name} {mate[-1]}:N:0:1\nACGT\n+\nI#II\n" for name in names)
        paths.append(_write(tmp_path / f"x_{mate}.fastq.gz", text))
    return mates_problem(*[inspect_fastq(path, limit) for path in paths])


def test_mates_problem(tmp_path):
    names = [f"M1:{i}" for i in range(50)]
    assert _pair(tmp_path, names, names) is None
    message = _pair(tmp_path, names, [f"M2:{i}" for i in range(50)])
    assert "not mates of the same library" in message and "x_R1.fastq.gz" in message and "M2:0" in message
    # Lost sync part-way through is caught too.
    assert "read 11 is called" in _pair(tmp_path, names, names[:10] + names[11:] + ["M1:99"])
    assert "same number of reads" in _pair(tmp_path, names, names[:40])
    # Only the first records are read, so files that go on are not called unequal.
    assert _pair(tmp_path, names, names, limit=20) is None


# REA-R1-06
def test_library_encoding(tmp_path):
    def inspect(name, quality):
        return inspect_fastq(_write(tmp_path / name, f"@r\n{'A' * len(quality)}\n+\n{quality}\n"))

    old, new, unsure = inspect("a.fq.gz", "hhhB"), inspect("b.fq.gz", "II#5"), inspect("c.fq.gz", "IIII")
    assert library_encoding([old, old]) == (QualityEncoding.phred64, None)
    assert library_encoding([new, unsure]) == (QualityEncoding.phred33, None)
    assert library_encoding([unsure]) == (QualityEncoding.phred33, None)
    # Characters that fit both encodings follow the mate that is certain.
    assert library_encoding([old, unsure]) == (QualityEncoding.phred64, None)
    assert "different quality encodings" in library_encoding([old, new])[1]
