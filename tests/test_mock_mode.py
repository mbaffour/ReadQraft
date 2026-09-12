"""RQ-1 / RQ-22: mock mode must be explicit and every output must be marked."""
from __future__ import annotations

import asyncio
import gzip
import json
from pathlib import Path

from app.models.schemas import JobStatus, RunOptions, ToolStatus
from app.pipeline import runner as runner_module
from app.pipeline.runner import MOCK_BANNER, JobManager, project_results, run_pipeline
from app.services.projects import create_project


def _tools(available: bool) -> dict[str, ToolStatus]:
    return {
        name: ToolStatus(name=name, available=available, version="9.9.9" if available else None, required=True)
        for name in ["fastqc", "fastp", "multiqc", "cutadapt"]
    }


def _prepare_project(tmp_path: Path, monkeypatch) -> str:
    monkeypatch.setenv("READQRAFT_DATA_DIR", str(tmp_path / "projects"))
    project_id = "rq_testproject"
    root = create_project(project_id)
    for name in ["S1_R1.fastq.gz", "S1_R2.fastq.gz"]:
        with gzip.open(root / "raw" / name, "wt") as handle:
            handle.write("@r1\nACGT\n+\nIIII\n")
    return project_id


def _run(project_id: str, options: RunOptions) -> list:
    async def main():
        manager = JobManager()
        job_id = "job_test"
        manager.jobs[job_id] = JobStatus(job_id=job_id, project_id=project_id, status="queued", progress=0, current_step="Queued")
        manager.queues[job_id] = asyncio.Queue()
        await run_pipeline(manager, job_id, project_id, options)
        return manager.jobs[job_id].events

    return asyncio.run(main())


def test_mock_mode_is_off_by_default(monkeypatch):
    monkeypatch.delenv("READQRAFT_ALLOW_MOCK_TOOLS", raising=False)
    from app.config import mock_tools_enabled

    assert mock_tools_enabled() is False


def test_missing_required_tool_fails_the_run(tmp_path, monkeypatch):
    project_id = _prepare_project(tmp_path, monkeypatch)
    monkeypatch.delenv("READQRAFT_ALLOW_MOCK_TOOLS", raising=False)
    monkeypatch.setattr(runner_module, "tools_by_name", lambda: _tools(False))

    events = _run(project_id, RunOptions())
    assert events[-1].status == "failed"
    message = events[-1].message
    assert "required tool" in message.lower()
    assert "fastqc" in message and "multiqc" in message and "fastp or cutadapt" in message
    # No fabricated substitute output.
    assert not list((tmp_path / "projects" / project_id / "trimmed").iterdir())


def test_mock_run_is_marked_everywhere(tmp_path, monkeypatch):
    project_id = _prepare_project(tmp_path, monkeypatch)
    monkeypatch.setenv("READQRAFT_ALLOW_MOCK_TOOLS", "1")
    monkeypatch.setattr(runner_module, "tools_by_name", lambda: _tools(False))

    events = _run(project_id, RunOptions())
    assert events[-1].status == "complete"
    assert any(MOCK_BANNER in event.message for event in events)

    results = project_results(project_id)
    assert results["mock_mode"] is True
    assert MOCK_BANNER in results["methods_text"]

    root = tmp_path / "projects" / project_id
    repro = root / "reproducibility"
    assert (repro / "MOCK-RUN-DO-NOT-CITE.txt").exists()
    assert MOCK_BANNER in (repro / "commands.txt").read_text()
    assert (repro / "commands.txt").read_text().count("# NOT EXECUTED: ") >= 1
    assert MOCK_BANNER in (repro / "methods.txt").read_text()
    assert MOCK_BANNER in (repro / "session_info.txt").read_text()
    assert json.loads((repro / "manifest.json").read_text())["mock_mode"] is True

    trimmed = sorted(p.name for p in (root / "trimmed").iterdir())
    assert trimmed == ["S1_R1.MOCK.fastq.gz", "S1_R2.MOCK.fastq.gz"]
    for path in (root / "trimmed").iterdir():
        # Valid gzip, not a zero-byte file that breaks downstream tools.
        with gzip.open(path, "rb") as handle:
            assert handle.read() == b""


def test_mock_run_does_not_invent_read_counts(tmp_path, monkeypatch):
    project_id = _prepare_project(tmp_path, monkeypatch)
    monkeypatch.setenv("READQRAFT_ALLOW_MOCK_TOOLS", "1")
    monkeypatch.setattr(runner_module, "tools_by_name", lambda: _tools(False))
    _run(project_id, RunOptions())

    rows = project_results(project_id)["samples"]
    assert rows and all(row["reads_before"] is None and row["reads_after"] is None for row in rows)


def test_incomplete_sample_is_skipped_not_a_hard_block(tmp_path, monkeypatch):
    """RQ-9: one unpaired file must not stop the samples that are fine."""
    project_id = _prepare_project(tmp_path, monkeypatch)
    monkeypatch.setenv("READQRAFT_ALLOW_MOCK_TOOLS", "1")
    monkeypatch.setattr(runner_module, "tools_by_name", lambda: _tools(False))
    root = tmp_path / "projects" / project_id
    with gzip.open(root / "raw" / "Orphan_R1.fastq.gz", "wt") as handle:
        handle.write("@r1\nACGT\n+\nIIII\n")

    events = _run(project_id, RunOptions())
    assert events[-1].status == "complete"
    assert any(event.level == "warning" and "Skipping Orphan" in event.message for event in events)
    assert (root / "trimmed" / "S1_R1.MOCK.fastq.gz").exists()
    assert not (root / "trimmed" / "Orphan.MOCK.fastq.gz").exists()


def test_run_fails_when_no_sample_is_analysable(tmp_path, monkeypatch):
    monkeypatch.setenv("READQRAFT_DATA_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("READQRAFT_ALLOW_MOCK_TOOLS", "1")
    monkeypatch.setattr(runner_module, "tools_by_name", lambda: _tools(False))
    project_id = "rq_orphanonly"
    root = create_project(project_id)
    with gzip.open(root / "raw" / "Orphan_R1.fastq.gz", "wt") as handle:
        handle.write("@r1\nACGT\n+\nIIII\n")

    events = _run(project_id, RunOptions())
    assert events[-1].status == "failed"
    assert "No analysable samples" in events[-1].message


def test_a_truncated_fastq_fails_the_validation_step(tmp_path, monkeypatch):
    """RQ-19: the step that says it validates must actually validate."""
    project_id = _prepare_project(tmp_path, monkeypatch)
    monkeypatch.setenv("READQRAFT_ALLOW_MOCK_TOOLS", "1")
    monkeypatch.setattr(runner_module, "tools_by_name", lambda: _tools(False))
    (tmp_path / "projects" / project_id / "raw" / "S1_R1.fastq.gz").write_bytes(b"\x1f\x8b\x08\x00garbage")

    events = _run(project_id, RunOptions())
    assert events[-1].status == "failed"
    assert "S1_R1.fastq.gz" in events[-1].message


def test_phred64_reads_produce_a_warning(tmp_path, monkeypatch):
    """RQ-13."""
    project_id = _prepare_project(tmp_path, monkeypatch)
    monkeypatch.setenv("READQRAFT_ALLOW_MOCK_TOOLS", "1")
    monkeypatch.setattr(runner_module, "tools_by_name", lambda: _tools(False))
    root = tmp_path / "projects" / project_id
    for name in ["S1_R1.fastq.gz", "S1_R2.fastq.gz"]:
        with gzip.open(root / "raw" / name, "wt") as handle:
            handle.write("@r1\nACGTACGT\n+\nhhhhhhhh\n")

    events = _run(project_id, RunOptions())
    assert any("phred+64" in event.message for event in events)


def test_checksums_skip_read_files_by_default(tmp_path, monkeypatch):
    """RQ-10 / RQ-16."""
    project_id = _prepare_project(tmp_path, monkeypatch)
    monkeypatch.setenv("READQRAFT_ALLOW_MOCK_TOOLS", "1")
    monkeypatch.setattr(runner_module, "tools_by_name", lambda: _tools(False))
    _run(project_id, RunOptions())
    text = (tmp_path / "projects" / project_id / "reproducibility" / "checksums.tsv").read_text()
    assert "raw/S1_R1.fastq.gz" not in text
    assert "reproducibility/manifest.json" in text

    _run(project_id, RunOptions(checksum_read_files=True))
    text = (tmp_path / "projects" / project_id / "reproducibility" / "checksums.tsv").read_text()
    assert "raw/S1_R1.fastq.gz" in text


def test_methods_and_checksums_can_be_turned_off(tmp_path, monkeypatch):
    """RQ-16: the option checkboxes are read by the backend."""
    project_id = _prepare_project(tmp_path, monkeypatch)
    monkeypatch.setenv("READQRAFT_ALLOW_MOCK_TOOLS", "1")
    monkeypatch.setattr(runner_module, "tools_by_name", lambda: _tools(False))
    _run(project_id, RunOptions(generate_methods_text=False, generate_checksums=False))
    repro = tmp_path / "projects" / project_id / "reproducibility"
    assert not (repro / "methods.txt").exists()
    assert not (repro / "checksums.tsv").exists()
    results = project_results(project_id)
    assert results["methods_text"] is None
    assert "methods_text" not in results["downloads"]
