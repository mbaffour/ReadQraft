from __future__ import annotations

import asyncio
import gzip
import json
import platform
import shutil
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import __version__
from app.config import APP_VERSION, mock_tools_enabled, tool_environment
from app.models.schemas import DetectedSample, JobEvent, JobStatus, RunOptions, SampleStatus
from app.pipeline.commands import cutadapt_command, describe_trimming, fastp_command, fastqc_command, multiqc_command
from app.security import ensure_within_directory
from app.services.projects import create_project, project_root, read_project_state, write_project_state
from app.services.samples import detect_samples
from app.services.tools import missing_required_tools, tools_by_name
from app.utils.checksums import sha256_file


MOCK_BANNER = "MOCK RUN - NOT A REAL ANALYSIS"
MOCK_EXPLANATION = (
    "ReadQraft was started with READQRAFT_ALLOW_MOCK_TOOLS=1 (development mock mode). "
    "No sequencing tool was executed, no reads were processed, and every number below is a "
    "placeholder. Do not cite, publish, or submit any part of this output."
)


class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[str, JobStatus] = {}
        self.queues: dict[str, asyncio.Queue[JobEvent]] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.cancelled: set[str] = set()

    def create_job(self, job_id: str, project_id: str, options: RunOptions) -> JobStatus:
        status = JobStatus(job_id=job_id, project_id=project_id, status="queued", progress=0, current_step="Queued")
        self.jobs[job_id] = status
        self.queues[job_id] = asyncio.Queue()
        self.tasks[job_id] = asyncio.create_task(run_pipeline(self, job_id, project_id, options))
        return status

    async def emit(self, event: JobEvent) -> None:
        status = self.jobs[event.job_id]
        status.status = event.status
        status.progress = event.progress
        status.current_step = event.step
        status.events.append(event)
        await self.queues[event.job_id].put(event)

    def cancel(self, job_id: str) -> None:
        self.cancelled.add(job_id)
        task = self.tasks.get(job_id)
        if task:
            task.cancel()


job_manager = JobManager()


async def run_pipeline(manager: JobManager, job_id: str, project_id: str, options: RunOptions) -> None:
    root = create_project(project_id)
    command_log: list[dict[str, Any]] = []
    try:
        await _emit(manager, job_id, "running", "Checking FASTQ integrity", "Checking FASTQ integrity [making sure files look valid]", 5)
        raw_files = sorted(p.name for p in (root / "raw").iterdir() if p.is_file())
        samples = detect_samples(raw_files)
        if not raw_files:
            raise RuntimeError("No FASTQ files were uploaded.")
        runnable = [sample for sample in samples if sample.status != SampleStatus.incomplete]
        skipped = [sample for sample in samples if sample.status == SampleStatus.incomplete]
        if not runnable:
            raise RuntimeError(
                "No analysable samples. "
                + " ".join(f"{sample.sample_id}: {' '.join(sample.warnings)}" for sample in skipped)
            )

        tools = tools_by_name()
        trimming_engine = _select_trimming_engine(options.trimming_engine, tools)
        # Mock mode is never inferred from a missing tool. It is only ever on when a
        # developer explicitly sets READQRAFT_ALLOW_MOCK_TOOLS=1, and then it is on for
        # the whole run so the output can be marked as fabricated from end to end.
        use_mock = mock_tools_enabled()
        if use_mock:
            await _emit(
                manager,
                job_id,
                "running",
                "Checking FASTQ integrity",
                f"{MOCK_BANNER}. {MOCK_EXPLANATION}",
                6,
                level="warning",
            )
        else:
            missing = missing_required_tools(tools)
            if missing:
                raise RuntimeError(
                    "Cannot run the analysis: required tool(s) not found: "
                    + ", ".join(missing)
                    + ". Install the missing tool(s) and run again. ReadQraft will not "
                    "substitute placeholder output for a real analysis."
                )
        await _emit(manager, job_id, "running", "Detecting read pairing", f"Detected {len(samples)} sample(s).", 12)
        for sample in skipped:
            await _emit(
                manager,
                job_id,
                "running",
                "Detecting read pairing",
                f"Skipping {sample.sample_id}: {' '.join(sample.warnings)}",
                12,
                sample_id=sample.sample_id,
                level="warning",
            )

        await _emit(manager, job_id, "running", "Running raw FastQC", "Running raw FastQC [quality check before trimming]", 22)
        for sample in runnable:
            for filename in [sample.r1_file, sample.r2_file]:
                if filename:
                    await _run_or_mock(fastqc_command(root / "raw" / filename, root / "qc_raw", options.threads, _exe(tools, "fastqc")), root, command_log, use_mock, sample.sample_id)

        if not trimming_engine and not use_mock:  # pragma: no cover - guarded above
            raise RuntimeError("No supported trimming engine found [ReadQraft requires fastp or Cutadapt].")
        engine_label = trimming_engine or options.trimming_engine
        await _emit(manager, job_id, "running", f"Running {engine_label}", f"Running {engine_label} [adapter and quality trimming]", 42)
        for sample in runnable:
            if engine_label == "cutadapt":
                await _run_or_mock(cutadapt_command(sample, root, options, _exe(tools, "cutadapt")), root, command_log, use_mock, sample.sample_id)
                if not use_mock:
                    _write_cutadapt_summary(root, sample, options)
            else:
                await _run_or_mock(fastp_command(sample, root, options, _exe(tools, "fastp")), root, command_log, use_mock, sample.sample_id)
            if use_mock:
                _write_mock_trimmed_files(root, sample)

        await _emit(manager, job_id, "running", "Running post-trim FastQC", "Running post-trim FastQC [quality check after trimming]", 62)
        for fastq in sorted((root / "trimmed").glob("*.fastq.gz")):
            await _run_or_mock(fastqc_command(fastq, root / "qc_trimmed", options.threads, _exe(tools, "fastqc")), root, command_log, use_mock, fastq.stem)

        await _emit(manager, job_id, "running", "Running MultiQC", "Running MultiQC [combining reports]", 76)
        await _run_or_mock(multiqc_command(root, _exe(tools, "multiqc")), root, command_log, use_mock, None)
        if use_mock:
            (root / "multiqc" / "multiqc_report.html").write_text(
                "<html><body><h1>" + MOCK_BANNER + "</h1><p>" + MOCK_EXPLANATION + "</p></body></html>",
                encoding="utf-8",
            )

        await _emit(manager, job_id, "running", "Generating reproducibility package", "Saving logs, commands, versions, checksums, and methods text.", 88)
        results = _build_results(root, samples, options, command_log, tools, use_mock, engine_label)
        _write_reproducibility(root, project_id, samples, options, command_log, tools, results, use_mock)
        zip_path = _zip_reproducibility(root)
        state = read_project_state(project_id)
        state.update({"status": "complete", "samples": [s.model_dump() for s in samples], "results": results, "reproducibility_zip": zip_path.name, "mock_mode": use_mock})
        write_project_state(project_id, state)
        await _emit(manager, job_id, "complete", "Complete", "Analysis complete.", 100)
    except asyncio.CancelledError:
        await _emit(manager, job_id, "cancelled", "Cancelled", "Analysis was cancelled.", 100, level="warning")
    except Exception as exc:
        state = read_project_state(project_id)
        state.update({"status": "failed", "error": str(exc)})
        write_project_state(project_id, state)
        await _emit(manager, job_id, "failed", "Failed", str(exc), 100, level="error")


async def _emit(manager: JobManager, job_id: str, status: str, step: str, message: str, progress: int, sample_id: str | None = None, level: str = "info") -> None:
    await manager.emit(JobEvent(job_id=job_id, status=status, step=step, message=message, progress=progress, sample_id=sample_id, level=level))


def _select_trimming_engine(requested: str, tools: dict[str, Any]) -> str | None:
    normalized = requested.lower()
    if normalized == "fastp" and tools["fastp"].available:
        return "fastp"
    if normalized == "cutadapt" and tools["cutadapt"].available:
        return "cutadapt"
    if tools["fastp"].available:
        return "fastp"
    if tools["cutadapt"].available:
        return "cutadapt"
    return None


def _exe(tools: dict[str, Any], name: str) -> list[str] | None:
    """The argv prefix that check_tool() proved works for this tool."""
    tool = tools.get(name)
    return list(tool.invocation) if tool and tool.invocation else None


async def _run_or_mock(cmd: list[str], root: Path, command_log: list[dict[str, Any]], use_mock: bool, sample_id: str | None) -> None:
    started = datetime.now(timezone.utc).isoformat()
    entry: dict[str, Any] = {"command": cmd, "sample_id": sample_id, "started_at": started, "mock": use_mock}
    if use_mock:
        entry.update({"return_code": 0, "stdout": "Development mock mode: command was not executed.", "stderr": "", "finished_at": datetime.now(timezone.utc).isoformat()})
        command_log.append(entry)
        return
    proc = await asyncio.to_thread(subprocess.run, cmd, cwd=str(root), capture_output=True, text=True, check=False, env=tool_environment())
    entry.update({"return_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr, "finished_at": datetime.now(timezone.utc).isoformat()})
    command_log.append(entry)
    if proc.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed for {sample_id or 'project'} [returned exit code {proc.returncode}].")


def mock_trimmed_paths(root: Path, sample: DetectedSample) -> list[Path]:
    """Mock outputs are named *.MOCK.fastq.gz so they can never be mistaken for reads."""
    trimmed = root / "trimmed"
    if sample.status == SampleStatus.paired:
        return [trimmed / f"{sample.sample_id}_R1.MOCK.fastq.gz", trimmed / f"{sample.sample_id}_R2.MOCK.fastq.gz"]
    return [trimmed / f"{sample.sample_id}.MOCK.fastq.gz"]


def _write_mock_trimmed_files(root: Path, sample: DetectedSample) -> None:
    # A valid (empty) gzip member rather than a zero-byte file: downstream tools
    # report "0 reads" instead of "unexpected end of file".
    for path in mock_trimmed_paths(root, sample):
        with gzip.open(path, "wb"):
            pass
    (root / "reports" / f"{sample.sample_id}.MOCK.html").write_text(
        "<html><body><h1>" + MOCK_BANNER + "</h1><p>" + MOCK_EXPLANATION + "</p></body></html>",
        encoding="utf-8",
    )


def _write_cutadapt_summary(root: Path, sample: DetectedSample, options: RunOptions) -> None:
    before = sum(_count_fastq_reads(root / "raw" / filename) for filename in [sample.r1_file, sample.r2_file] if filename)
    after = sum(_count_fastq_reads(path) for path in _trimmed_paths(root, sample) if path.exists())
    summary = {
        "summary": {
            "before_filtering": {"total_reads": before},
            "after_filtering": {"total_reads": after},
        },
        "engine": "cutadapt",
        "qualified_quality_phred": options.phred_quality_threshold,
        "length_required": options.minimum_read_length,
    }
    (root / "reports" / f"{sample.sample_id}.cutadapt.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")


def _trimmed_paths(root: Path, sample: DetectedSample) -> list[Path]:
    if sample.status == SampleStatus.paired:
        return [root / "trimmed" / f"{sample.sample_id}_R1.trimmed.fastq.gz", root / "trimmed" / f"{sample.sample_id}_R2.trimmed.fastq.gz"]
    return [root / "trimmed" / f"{sample.sample_id}.trimmed.fastq.gz"]


def _count_fastq_reads(path: Path) -> int:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as handle:
        return sum(1 for _ in handle) // 4


def _build_results(root: Path, samples: list[DetectedSample], options: RunOptions, command_log: list[dict[str, Any]], tools: dict[str, Any], use_mock: bool, engine_used: str) -> dict[str, Any]:
    sample_rows = []
    for sample in samples:
        fastp_json = root / "reports" / f"{sample.sample_id}.fastp.json"
        cutadapt_json = root / "reports" / f"{sample.sample_id}.cutadapt.json"
        before = after = retention = None
        summary_path = fastp_json if fastp_json.exists() else cutadapt_json
        if summary_path.exists():
            parsed = json.loads(summary_path.read_text(encoding="utf-8"))
            before = parsed.get("summary", {}).get("before_filtering", {}).get("total_reads")
            after = parsed.get("summary", {}).get("after_filtering", {}).get("total_reads")
            retention = round((after / before) * 100, 2) if before else None
        sample_rows.append({"sample_id": sample.sample_id, "status": sample.status, "reads_before": before, "reads_after": after, "retention_percent": retention})
    methods = _methods_text(command_log, tools, engine_used, use_mock)
    return {"samples": sample_rows, "methods_text": methods, "mock_mode": use_mock, "commands": command_log, "trimming_engine_used": engine_used}


def _trimming_command(command_log: list[dict[str, Any]], engine_used: str) -> list[str] | None:
    for entry in command_log:
        cmd = entry.get("command") or []
        if any(Path(part).name.split(".")[0] == engine_used for part in cmd[:3]):
            return cmd
    return None


def _methods_text(command_log: list[dict[str, Any]], tools: dict[str, Any], engine_used: str, use_mock: bool = False) -> str:
    if use_mock:
        return (
            f"{MOCK_BANNER}. {MOCK_EXPLANATION} "
            "No methods paragraph is generated for a mock run, because nothing was run."
        )

    def version(name: str) -> str:
        value = tools.get(name)
        return value.version if value and value.version else "version not recorded"

    cmd = _trimming_command(command_log, engine_used)
    # The trimming sentence is rendered from the argv that was actually executed,
    # so the methods paragraph cannot describe a run that did not happen (RQ-2).
    description = describe_trimming(cmd) if cmd else "no trimming command was recorded"
    return (
        f"Raw FASTQ reads were assessed using FastQC ({version('fastqc')}). "
        f"Adapter and quality trimming were performed using {engine_used} ({version(engine_used)}), "
        f"as follows: {description}. "
        f"Trimmed reads were reassessed using FastQC, and QC summaries were aggregated using MultiQC ({version('multiqc')}). "
        "Tool versions, the full command lines, logs, and file checksums were recorded for reproducibility "
        "and are included in the ReadQraft reproducibility package."
    )


def _write_reproducibility(root: Path, project_id: str, samples: list[DetectedSample], options: RunOptions, command_log: list[dict[str, Any]], tools: dict[str, Any], results: dict[str, Any], use_mock: bool) -> None:
    repro = root / "reproducibility"
    repro.mkdir(exist_ok=True)
    if use_mock:
        header = f"# {MOCK_BANNER}\n# {MOCK_EXPLANATION}\n"
        prefix = "# NOT EXECUTED: "
    else:
        header = ""
        prefix = ""
    (repro / "commands.txt").write_text(
        header + "\n".join(prefix + " ".join(entry["command"]) for entry in command_log) + "\n",
        encoding="utf-8",
    )
    marker = repro / "MOCK-RUN-DO-NOT-CITE.txt"
    if use_mock:
        marker.write_text(f"{MOCK_BANNER}\n\n{MOCK_EXPLANATION}\n", encoding="utf-8")
    elif marker.exists():
        marker.unlink()
    (repro / "tool_versions.txt").write_text("\n".join(f"{name}\t{tool.version or 'not available'}\t{tool.path or ''}" for name, tool in tools.items()) + "\n", encoding="utf-8")
    checksum_lines = ["path\tsha256\tsize_bytes"]
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.name != "reproducibility.zip":
            rel = path.relative_to(root)
            checksum_lines.append(f"{rel}\t{sha256_file(path)}\t{path.stat().st_size}")
    (repro / "checksums.tsv").write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")
    manifest = {
        "project_id": project_id,
        "app": "ReadQraft",
        "app_version": APP_VERSION or __version__,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "platform": platform.platform(),
        "mock_mode": use_mock,
        "options": options.model_dump(),
        "samples": [sample.model_dump() for sample in samples],
        "results": results,
    }
    (repro / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (repro / "methods.txt").write_text(results["methods_text"] + "\n", encoding="utf-8")
    session_lines = [
        f"OS/platform: {platform.platform()}",
        f"Python: {platform.python_version()}",
        f"ReadQraft: {APP_VERSION}",
        f"Mock mode: {'YES - ' + MOCK_BANNER if use_mock else 'no'}",
    ]
    (repro / "session_info.txt").write_text("\n".join(session_lines) + "\n", encoding="utf-8")
    (root / "logs" / "commands.json").write_text(json.dumps(command_log, indent=2), encoding="utf-8")


def _zip_reproducibility(root: Path) -> Path:
    zip_path = ensure_within_directory(root, root / "reproducibility.zip")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for folder_name in ["reproducibility", "logs", "reports", "multiqc"]:
            folder = root / folder_name
            if folder.exists():
                for path in folder.rglob("*"):
                    if path.is_file():
                        archive.write(path, path.relative_to(root))
    return zip_path


def project_results(project_id: str) -> dict[str, Any]:
    root = project_root(project_id)
    state = read_project_state(project_id)
    results = state.get("results", {})
    reports = []
    for folder in ["reports", "multiqc", "qc_raw", "qc_trimmed"]:
        for path in sorted((root / folder).glob("*.html")):
            reports.append({"name": path.name, "url": f"/api/projects/{project_id}/reports/{folder}/{path.name}"})
    methods_path = root / "reproducibility" / "methods.txt"
    return {
        "project_id": project_id,
        "status": state.get("status", "unknown"),
        "mock_mode": bool(results.get("mock_mode", state.get("mock_mode", False))),
        "samples": results.get("samples", []),
        "reports": reports,
        "downloads": {
            "reproducibility_zip": f"/api/projects/{project_id}/download",
            "methods_text": f"/api/projects/{project_id}/files/reproducibility/methods.txt",
            "command_log": f"/api/projects/{project_id}/files/reproducibility/commands.txt",
            "version_log": f"/api/projects/{project_id}/files/reproducibility/tool_versions.txt",
        },
        "methods_text": methods_path.read_text(encoding="utf-8") if methods_path.exists() else None,
    }
