"""RQ-19 / RQ-13: the validation step validates, and detects the quality encoding."""
from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from app.models.schemas import QualityEncoding
from app.services.fastq import detect_encoding, inspect_fastq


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
