"""Whole runs through the pipeline, with stub FastQC/fastp/MultiQC and the real Cutadapt.

The stubs only test the plumbing. Anything said here about trimmed bases comes
from the real Cutadapt on seeded synthetic reads whose true insert length is known.
"""
from __future__ import annotations

import asyncio
import gzip
import importlib.util
import json
import random
import sys
import zipfile
from pathlib import Path

import pytest

from app.models.schemas import JobStatus, RunOptions, ToolStatus
from app.pipeline import runner as runner_module
from app.pipeline.runner import JobManager, project_results, run_pipeline
from app.services.fastq import inspect_fastq
from app.services.projects import create_project, read_project_state

STUBS = Path(__file__).parent / "stubs"
HAS_CUTADAPT = importlib.util.find_spec("cutadapt") is not None
needs_cutadapt = pytest.mark.skipif(not HAS_CUTADAPT, reason="Cutadapt is not installed (tests/requirements.txt)")

TRUSEQ = (
    "AGATCGGAAGAGCACACGTCTGAACTCCAGTCACATCACGATCTCGTATGCCGTCTTCTGCTTG",
    "AGATCGGAAGAGCGTCGTGTAGGGAAAGAGTGTAGATCTCGGTGGTCGCCGTATCATT",
)
NEXTERA = (
    "CTGTCTCTTATACACATCTCCGAGCCCACGAGACTAAGGCGAATCTCGTATGCCGTCTTCTGCTTG",
    "CTGTCTCTTATACACATCTGACGCTGCCGACGATAGAGTGTAGATCTCGGTGGTCGCCGTATCATT",
)


def _tools(fastp: bool = True) -> dict[str, ToolStatus]:
    tools = {
        name: ToolStatus(name=name, available=True, version=version, invocation=[sys.executable, str(STUBS / f"{name}.py")])
        for name, version in [("fastqc", "FastQC v0.12.1"), ("fastp", "fastp 1.3.6"), ("multiqc", "multiqc, version 1.35")]
    }
    tools["fastp"].available = fastp
    tools["cutadapt"] = ToolStatus(name="cutadapt", available=HAS_CUTADAPT, version="5.2", invocation=[sys.executable, "-m", "cutadapt"])
    return tools


@pytest.fixture()
def project(tmp_path, monkeypatch):
    # A space in the path, as in ~/Library/Application Support.
    monkeypatch.setenv("READQRAFT_DATA_DIR", str(tmp_path / "data dir"))
    monkeypatch.delenv("READQRAFT_ALLOW_MOCK_TOOLS", raising=False)
    monkeypatch.setattr(runner_module, "tools_by_name", _tools)
    return create_project("rq_pipeline")


def _pairs(path1, path2, n=200, adapters=TRUSEQ, offset=33, seed=1, prefix="r"):
    """Seeded 2x150 read pairs with 60-400 bp inserts; the insert length is in the name."""
    rng = random.Random(seed)
    genome = "".join(rng.choice("ACGT") for _ in range(20_000))
    complement = str.maketrans("ACGT", "TGCA")

    def quality():
        good = rng.randint(120, 150)
        return "".join(chr(offset + (rng.randint(30, 40) if i < good else rng.randint(2, 18))) for i in range(150))

    with gzip.open(path1, "wt") as out1, gzip.open(path2, "wt") as out2:
        for index in range(n):
            insert = rng.randint(60, 400)
            start = rng.randint(0, len(genome) - insert)
            forward = genome[start : start + insert]
            reverse = forward.translate(complement)[::-1]
            for out, read, adapter, mate in ((out1, forward, adapters[0], 1), (out2, reverse, adapters[1], 2)):
                sequence = (read + adapter + "G" * 100)[:150]
                out.write(f"@{prefix}{index}:{insert}: {mate}:N:0:1\n{sequence}\n+\n{quality()}\n")


def _single(path, **kwargs):
    other = path.with_name("unused.tmp")
    _pairs(path, other, **kwargs)
    other.unlink()


def _add_pair(root, name, **kwargs):
    _pairs(root / "raw" / f"{name}_R1.fastq.gz", root / "raw" / f"{name}_R2.fastq.gz", **kwargs)


def _run(root, **options):
    async def main():
        manager = JobManager()
        manager.jobs["job"] = JobStatus(job_id="job", project_id=root.name, status="queued", progress=0, current_step="Queued")
        await run_pipeline(manager, "job", root.name, RunOptions(threads=2, **options))
        return manager.jobs["job"].events

    events = asyncio.run(main())
    return events, project_results(root.name)


def _rows(results):
    return {row["sample_id"]: row for row in results["samples"]}


def _names(folder):
    return sorted(path.name for path in folder.iterdir())


def _reads(path):
    with gzip.open(path, "rt") as handle:
        lines = handle.read().splitlines()
    return [(lines[i], lines[i + 1], lines[i + 3]) for i in range(0, len(lines), 4)]


def _adapter_left(path, at_least=5):
    """Reads that still run at least this many bases past the end of their insert."""
    return sum(len(sequence) >= int(name.split(":")[1]) + at_least for name, sequence, _ in _reads(path))


# REA-R1-02, end to end
def test_numbered_samples_are_all_analysed(project):
    for number in ("001", "002", "003"):
        _single(project / "raw" / f"Phage_{number}.fastq.gz", n=20 + int(number), seed=int(number))
    events, results = _run(project)
    assert events[-1].status == "complete"
    assert {name: row["reads_before"] for name, row in _rows(results).items()} == {"Phage_001": 21, "Phage_002": 22, "Phage_003": 23}
    assert len(results["trimmed_files"]) == 3


# REA-R1-09 / REA-R1-10: known answers from the insert length of each read.
@needs_cutadapt
@pytest.mark.parametrize(
    "adapters,options",
    [
        (TRUSEQ, {}),
        (NEXTERA, {}),
        (TRUSEQ, {"adapter_sequence": "AGATCGGAAGAGCACACGTCTGAACTCCAGTCA"}),
        (TRUSEQ, {"adapter_sequence": "agatcggaagagc"}),
        (NEXTERA, {"adapter_sequence": NEXTERA[0][:19]}),
    ],
)
def test_no_adapter_is_left_in_either_mate(project, adapters, options):
    _add_pair(project, "A", n=600, adapters=adapters)
    _run(project, trimming_engine="cutadapt", **options)
    for mate in ("R1", "R2"):
        assert _adapter_left(project / "raw" / f"A_{mate}.fastq.gz") > 100  # the reads do contain adapter
        assert _adapter_left(project / "trimmed" / f"A_{mate}.trimmed.fastq.gz") == 0


# REA-R1-12
def test_reports_and_trimmed_files_can_be_found(project):
    _add_pair(project, "A", n=20)
    results = _run(project)[1]
    assert [item["name"] for item in results["trimmed_files"]] == ["A_R1.trimmed.fastq.gz", "A_R2.trimmed.fastq.gz"]
    assert all(item["size_bytes"] > 0 for item in results["trimmed_files"])
    assert results["project_path"] == str(project)
    with zipfile.ZipFile(project / "reproducibility.zip") as archive:
        names = archive.namelist()
    assert "qc_raw/A_R1_fastqc.html" in names and "qc_trimmed/A_R1.trimmed_fastqc.html" in names
