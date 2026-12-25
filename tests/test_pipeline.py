"""Whole runs through the pipeline, with stub FastQC/fastp/MultiQC and the real Cutadapt.

The stubs only test the plumbing. Anything said here about trimmed bases comes
from the real Cutadapt on seeded synthetic reads whose true insert length is known.
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import importlib.util
import json
import random
import shlex
import sys
import zipfile
from pathlib import Path

import pytest

from app.models.schemas import JobStatus, RunOptions, ToolStatus
from app.pipeline import runner as runner_module
from app.pipeline.runner import JobManager, project_results, run_pipeline
from app.services.fastq import inspect_fastq
from app.services.projects import create_project, read_project_state, write_project_state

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


# REA-R1-04
def test_files_that_are_not_mates_are_not_trimmed_as_a_pair(project):
    _single(project / "raw" / "rep_1.fastq.gz", n=20, prefix="runA")
    _single(project / "raw" / "rep_2.fastq.gz", n=20, prefix="runB")
    _single(project / "raw" / "Good.fastq.gz", n=20)
    events, results = _run(project)
    assert events[-1].status == "complete" and "1 of 2 samples" in events[-1].message
    rows = _rows(results)
    assert rows["rep"]["outcome"] == "skipped" and "not mates of the same library" in rows["rep"]["note"]
    assert rows["Good"]["outcome"] == "trimmed"
    assert _names(project / "trimmed") == ["Good.trimmed.fastq.gz"]
    assert "Not analysed: rep." in results["methods_text"]


# REA-R1-05
@needs_cutadapt
def test_a_rerun_reports_only_the_engine_that_ran(project):
    _add_pair(project, "A")
    _single(project / "raw" / "B.fastq.gz", n=30)
    _, first = _run(project, trimming_engine="fastp")
    assert _rows(first)["A"]["reads_after"] == 180
    (project / "raw" / "B.fastq.gz").unlink()

    events, second = _run(project, trimming_engine="cutadapt")
    assert events[-1].status == "complete"
    written = len(_reads(project / "trimmed" / "A_R1.trimmed.fastq.gz"))
    assert _rows(second)["A"]["reads_after"] == written != 180
    assert not [report for report in second["reports"] if "fastp" in report["name"]]
    assert _names(project / "trimmed") == ["A_R1.trimmed.fastq.gz", "A_R2.trimmed.fastq.gz"]
    assert not [name for name in _names(project / "qc_trimmed") if name.startswith("B")]


def test_a_failed_rerun_leaves_nothing_of_the_old_run_to_mistake_for_the_new(project, monkeypatch):
    _single(project / "raw" / "A.fastq.gz", n=20)
    _run(project)
    assert (project / "reproducibility.zip").exists()

    def broken():
        tools = _tools()
        tools["fastp"].invocation = [sys.executable, "-c", "import sys; print('first\\nlast', file=sys.stderr); sys.exit(4)"]
        return tools

    monkeypatch.setattr(runner_module, "tools_by_name", broken)
    events, results = _run(project)
    assert events[-1].status == "failed" and events[-1].progress < 100
    assert results["status"] == "failed" and "exit code 4" in results["error"]
    assert results["samples"] == [] and results["trimmed_files"] == []
    assert not (project / "reproducibility.zip").exists()
    # REA-R1-26: what ran, with return codes and output, is kept and offered.
    assert events[-1].detail == "first\nlast"
    log = json.loads((project / "logs" / "commands.json").read_text())
    assert log[-1]["return_code"] == 4 and "last" in log[-1]["stderr"]
    assert "command_log" in results["downloads"]
    assert "# returned exit code 4:" in (project / "reproducibility" / "commands.txt").read_text()


def test_a_run_refused_before_it_starts_keeps_the_earlier_results(project):
    _single(project / "raw" / "A.fastq.gz", n=20)
    _run(project)
    events, results = _run(project, adapter_sequence="ACGTNNN")  # REA-R1-18: fastp exits on N
    assert events[-1].status == "failed" and "does not accept N" in events[-1].message
    assert results["status"] == "complete" and results["trimmed_files"]


# REA-V1-01: fastp exits on a threshold outside 1 to 30, the stub does too.
@pytest.mark.parametrize("threshold", [0, 31, 40])
def test_a_quality_threshold_fastp_refuses_keeps_the_earlier_results(project, threshold):
    _single(project / "raw" / "A.fastq.gz", n=20)
    _run(project)
    before = {path.name: path.read_bytes() for path in (project / "trimmed").iterdir()}
    events, results = _run(project, phred_quality_threshold=threshold)
    assert events[-1].status == "failed" and "from 1 to 30" in events[-1].message
    assert results["status"] == "complete" and results["trimmed_files"]
    assert {path.name: path.read_bytes() for path in (project / "trimmed").iterdir()} == before
    assert (project / "reproducibility.zip").exists()


@pytest.mark.parametrize("threshold", [1, 30])
def test_fastp_runs_at_the_ends_of_its_quality_range(project, threshold):
    _single(project / "raw" / "A.fastq.gz", n=20)
    events, _ = _run(project, phred_quality_threshold=threshold)
    assert events[-1].status == "complete"


@needs_cutadapt
@pytest.mark.parametrize("threshold", [0, 40])
def test_cutadapt_takes_the_whole_quality_range(project, monkeypatch, threshold):
    # Also when fastp was asked for and Cutadapt stands in for it.
    monkeypatch.setattr(runner_module, "tools_by_name", lambda: _tools(fastp=False))
    _single(project / "raw" / "A.fastq.gz", n=20)
    events, _ = _run(project, phred_quality_threshold=threshold, minimum_read_length=1)
    assert events[-1].status == "complete"


# REA-V2-01
@needs_cutadapt
def test_threshold_0_trims_no_quality_and_the_methods_text_says_so(project):
    # The reads of _pairs end in bases below Q20.
    _single(project / "raw" / "A.fastq.gz", n=50)
    raw = {name: (sequence, quality) for name, sequence, quality in _reads(project / "raw" / "A.fastq.gz")}
    options = {"trimming_engine": "cutadapt", "auto_detect_adapters": False, "minimum_read_length": 1}

    text = _run(project, phred_quality_threshold=0, **options)[1]["methods_text"]
    assert {name: (sequence, quality) for name, sequence, quality in _reads(project / "trimmed" / "A.trimmed.fastq.gz")} == raw
    assert "no quality trimming was performed (-q 0)" in text and "dapter and quality trimming" not in text

    text = _run(project, phred_quality_threshold=20, **options)[1]["methods_text"]
    assert sum(len(sequence) for _, sequence, _ in _reads(project / "trimmed" / "A.trimmed.fastq.gz")) < 50 * 150
    assert "Adapter and quality trimming were performed using cutadapt" in text and "quality-trimmed at Q20" in text


# REA-R1-06
@needs_cutadapt
def test_quality_encoding_is_decided_per_sample(project):
    _add_pair(project, "New", offset=33)
    _add_pair(project, "Old", offset=64)
    events, results = _run(project, trimming_engine="cutadapt")
    rows = _rows(results)
    # The same reads and qualities, only encoded differently: the same outcome.
    assert rows["New"]["reads_after"] == rows["Old"]["reads_after"] > 150
    assert (rows["New"]["output_encoding"], rows["Old"]["output_encoding"]) == ("phred+33", "phred+64")
    notes = [event for event in events if "phred+64" in event.message]
    assert [event.sample_id for event in notes] == ["Old"]
    # REA-R1-23: the text says what encoding the trimmed files are in.
    assert "left in that encoding" in results["methods_text"]


def test_mates_with_different_encodings_are_set_aside(project):
    raw = project / "raw"
    _add_pair(project, "Mix", n=20)
    _pairs(raw / "Mix_R1.fastq.gz", raw / "x.tmp", n=20, offset=64)
    (raw / "x.tmp").unlink()
    events, _ = _run(project)
    assert events[-1].status == "failed" and "different quality encodings" in events[-1].message


# REA-R1-07
def test_methods_text_covers_every_layout(project):
    _add_pair(project, "P1", n=20)
    _add_pair(project, "P2", n=20)
    _single(project / "raw" / "S1.fastq.gz", n=20)
    text = _run(project)[1]["methods_text"]
    assert "For the paired-end samples P1, P2: " in text
    single = text.split("For the single-end sample S1: ")[1].split("Trimmed reads were")[0]
    assert "pair" not in single and "detected automatically" in single
    assert "FastQC (version 0.12.1)" in text and "MultiQC (version 1.35)" in text and "fastp (version 1.3.6)" in text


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


# REA-R1-11
@needs_cutadapt
def test_both_engines_count_in_the_same_unit(project):
    _add_pair(project, "P", n=50)
    _single(project / "raw" / "S.fastq.gz", n=40)
    for engine in ("fastp", "cutadapt"):
        rows = _rows(_run(project, trimming_engine=engine)[1])
        assert (rows["P"]["reads_before"], rows["P"]["unit"]) == (50, "read pairs")
        assert (rows["S"]["reads_before"], rows["S"]["unit"]) == (40, "reads")
        assert rows["P"]["reads_after"] == len(_reads(project / "trimmed" / "P_R1.trimmed.fastq.gz"))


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


# REA-R1-19
def test_a_lone_r1_file_can_be_run_as_single_end(project):
    _single(project / "raw" / "A_S1_L001_R1_001.fastq.gz", n=20)
    assert _run(project)[0][-1].status == "failed"  # skipping stays the default
    events, results = _run(project, unpaired_as_single_end=True)
    assert events[-1].status == "complete"
    row = _rows(results)["A_S1_L001"]
    assert (row["status"], row["reads_before"], row["unit"]) == ("single-end", 20, "reads")
    assert "analysed as single-end, as requested" in row["note"]


# REA-R1-24
def test_one_empty_file_does_not_stop_the_others(project):
    _single(project / "raw" / "Good.fastq.gz", n=20)
    with gzip.open(project / "raw" / "NTC.fastq.gz", "wb"):
        pass
    events, results = _run(project)
    assert events[-1].status == "complete"
    rows = _rows(results)
    assert rows["Good"]["reads_after"] == 18
    assert rows["NTC"]["outcome"] == "skipped" and "contains no FASTQ records" in rows["NTC"]["note"]
    assert any(event.level == "warning" and "NTC" in event.message for event in events)


def test_a_file_damaged_past_the_first_records_fails_only_its_sample(project, monkeypatch):
    _single(project / "raw" / "Good.fastq.gz", n=20)
    bad = project / "raw" / "Bad.fastq.gz"
    _single(bad, n=400)
    bad.write_bytes(bad.read_bytes()[:-2000])
    # As if the damage were past the 10,000 records that are read up front.
    monkeypatch.setattr(runner_module, "inspect_project_reads", lambda paths: [inspect_fastq(p, record_limit=20) for p in paths])
    events, results = _run(project)
    assert events[-1].status == "complete"
    rows = _rows(results)
    assert rows["Good"]["outcome"] == "trimmed"
    assert rows["Bad"]["outcome"] == "failed" and "exit code 1" in rows["Bad"]["note"]


# REA-R1-27
def test_commands_can_be_pasted(project):
    _single(project / "raw" / "A.fastq.gz", n=20)
    _run(project)
    recorded = json.loads((project / "logs" / "commands.json").read_text())
    lines = (project / "reproducibility" / "commands.txt").read_text().splitlines()
    assert " " in str(project)
    if sys.platform != "win32":
        assert [shlex.split(line) for line in lines] == [entry["command"] for entry in recorded]


@needs_cutadapt
def test_the_cutadapt_line_records_where_its_report_went(project):
    _single(project / "raw" / "A.fastq.gz", n=20)
    _run(project, trimming_engine="cutadapt")
    line = next(l for l in (project / "reproducibility" / "commands.txt").read_text().splitlines() if "cutadapt" in l and ">" in l)
    assert "A.cutadapt.log" in line.split(" > ")[1]


# REA-R1-28
def test_checksums_include_the_hashes_taken_at_upload(project):
    _single(project / "raw" / "A.fastq.gz", n=20)
    data = (project / "raw" / "A.fastq.gz").read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    write_project_state(project.name, {"files": [{"filename": "A.fastq.gz", "size_bytes": len(data), "sha256": digest}]})
    _run(project)
    text = (project / "reproducibility" / "checksums.tsv").read_text()
    assert f"raw/A.fastq.gz\t{digest}\t{len(data)}" in text
    assert "trimmed/ was not hashed" in text and "raw/ and trimmed/ were not hashed" not in text


# REA-R1-29 / REA-R1-34
def test_fastqc_runs_once_per_pass_and_progress_names_the_sample(project):
    for name in "ABC":
        _single(project / "raw" / f"{name}.fastq.gz", n=20)
    events, _ = _run(project)
    log = json.loads((project / "logs" / "commands.json").read_text())
    assert len([entry for entry in log if "fastqc.py" in " ".join(entry["command"][:2])]) == 2
    trimming = [event for event in events if event.message.startswith("Trimming sample")]
    assert [event.message for event in trimming] == [f"Trimming sample {i} of 3: {n}" for i, n in enumerate("ABC", 1)]
    progress = [event.progress for event in events]
    assert progress == sorted(progress) and trimming[0].progress < trimming[-1].progress


# REA-R1-22
@needs_cutadapt
def test_cutadapt_says_which_settings_it_ignored(project):
    _single(project / "raw" / "A.fastq.gz", n=20)
    events, results = _run(project, trimming_engine="cutadapt", poly_x_trimming=True)
    assert any(event.level == "warning" and "poly-X trimming" in event.message for event in events)
    assert any("poly-X trimming" in warning for warning in results["warnings"])


def test_no_state_of_the_old_run_survives_in_project_json(project):
    _single(project / "raw" / "A.fastq.gz", n=20)
    _run(project)
    (project / "raw" / "A.fastq.gz").rename(project / "raw" / "B.fastq.gz")
    _run(project)
    assert [row["sample_id"] for row in read_project_state(project.name)["results"]["samples"]] == ["B"]


def test_multiqc_without_a_report_is_not_claimed(project, monkeypatch):
    def silent():
        tools = _tools()
        tools["multiqc"].invocation = [sys.executable, "-c", "pass"]
        return tools

    monkeypatch.setattr(runner_module, "tools_by_name", silent)
    _single(project / "raw" / "A.fastq.gz", n=20)
    events, results = _run(project)
    assert events[-1].status == "complete"
    assert any("no combined report" in warning for warning in results["warnings"])
    assert "aggregated using MultiQC" not in results["methods_text"]
    assert "MultiQC: summarize" not in results["methods_text"]


# REA-V1-03
def test_a_failing_multiqc_does_not_hide_the_trimmed_reads(project, monkeypatch):
    def broken():
        tools = _tools()
        # Fails after it has started writing its report.
        script = "import sys; open(sys.argv[3] + '/multiqc_report.html', 'w').write('half'); print('first\\nboom', file=sys.stderr); sys.exit(1)"
        tools["multiqc"].invocation = [sys.executable, "-c", script]
        return tools

    _single(project / "raw" / "A.fastq.gz", n=20)
    monkeypatch.setattr(runner_module, "tools_by_name", broken)
    events, results = _run(project)
    assert events[-1].status == results["status"] == "complete"
    assert [item["name"] for item in results["trimmed_files"]] == ["A.trimmed.fastq.gz"]
    assert _rows(results)["A"]["reads_after"] == 18
    # The failure is said, with the tool's own output, and nothing is claimed or left of its report.
    warning = next(event for event in events if event.level == "warning")
    assert "exit code 1" in warning.message and "boom" in warning.message and warning.detail == "first\nboom"
    assert warning.message in results["warnings"]
    assert "MultiQC" not in results["methods_text"]
    assert not [report for report in results["reports"] if "multiqc" in report["name"]]
    assert "# returned exit code 1:" in (project / "reproducibility" / "commands.txt").read_text()
    assert "reproducibility_zip" in results["downloads"]


# REA-V3-01: two single-end libraries with renumbered reads are not one pair.
def _renumbered_single_end(root):
    for number in (1, 2):
        rng = random.Random(number)
        with gzip.open(root / "raw" / f"WT_R1_{number}.fastq.gz", "wt") as out:
            for index in range(1, 51):
                out.write(f"@{index} 1:N:0:1\n{''.join(rng.choice('ACGT') for _ in range(120))}\n+\n{'I' * 120}\n")


@needs_cutadapt
@pytest.mark.parametrize("engine", ["fastp", "cutadapt"])
def test_two_single_end_files_with_the_same_read_names_stay_two_samples(project, engine):
    _renumbered_single_end(project)
    events, results = _run(project, trimming_engine=engine, unpaired_as_single_end=True)
    assert events[-1].status == "complete"
    assert {name: (row["reads_before"], row["unit"]) for name, row in _rows(results).items()} == {
        "WT_1": (50, "reads"),
        "WT_2": (50, "reads"),
    }


def test_two_files_with_a_missing_mate_are_not_run_as_a_pair(project):
    _renumbered_single_end(project)
    events, results = _run(project)
    assert events[-1].status == "failed"
    assert not (project / "trimmed").exists() or not _names(project / "trimmed")
