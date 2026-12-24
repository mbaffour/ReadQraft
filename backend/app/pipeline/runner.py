from __future__ import annotations

import asyncio
import gzip
import json
import os
import platform
import re
import signal
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import __version__
from app.config import APP_VERSION, mock_tools_enabled, tool_environment
from app.models.schemas import DetectedSample, JobEvent, JobStatus, QualityEncoding, RunOptions, SampleStatus
from app.pipeline.commands import (
    cutadapt_command,
    describe_trimming,
    fastp_adapter_problem,
    fastp_command,
    fastqc_command,
    multiqc_command,
)
from app.security import ensure_within_directory
from app.services.projects import create_project, project_root, read_project_state, write_project_state
from app.services.fastq import inspect_project_reads
from app.services.samples import detect_samples
from app.services.tools import missing_required_tools, tools_by_name
from app.utils.checksums import sha256_file


MOCK_BANNER = "MOCK RUN - NOT A REAL ANALYSIS"
MOCK_EXPLANATION = (
    "ReadQraft was started with READQRAFT_ALLOW_MOCK_TOOLS=1 (development mock mode). "
    "No sequencing tool was executed, no reads were processed, and every number below is a "
    "placeholder. Do not cite, publish, or submit any part of this output."
)


# Completed jobs are kept so the UI can re-read them, but not forever (RQ-28).
MAX_RETAINED_JOBS = 50
TERMINAL_STATUSES = {"complete", "failed", "cancelled"}


class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[str, JobStatus] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.cancelled: set[str] = set()
        self.processes: dict[str, asyncio.subprocess.Process] = {}

    def create_job(self, job_id: str, project_id: str, options: RunOptions) -> JobStatus:
        self._evict_finished()
        status = JobStatus(job_id=job_id, project_id=project_id, status="queued", progress=0, current_step="Queued")
        self.jobs[job_id] = status
        self.tasks[job_id] = asyncio.create_task(run_pipeline(self, job_id, project_id, options))
        return status

    def _evict_finished(self) -> None:
        finished = [job_id for job_id, status in self.jobs.items() if status.status in TERMINAL_STATUSES]
        while len(self.jobs) - len(finished) + len(finished) > MAX_RETAINED_JOBS and finished:
            job_id = finished.pop(0)
            self.forget(job_id)

    def forget(self, job_id: str) -> None:
        self.jobs.pop(job_id, None)
        self.tasks.pop(job_id, None)
        self.processes.pop(job_id, None)
        self.cancelled.discard(job_id)

    def is_cancelled(self, job_id: str) -> bool:
        return job_id in self.cancelled

    def active_job(self, project_id: str) -> JobStatus | None:
        for status in self.jobs.values():
            if status.project_id == project_id and status.status not in TERMINAL_STATUSES:
                return status
        return None

    def register_process(self, job_id: str, proc: asyncio.subprocess.Process) -> None:
        self.processes[job_id] = proc

    def release_process(self, job_id: str) -> None:
        self.processes.pop(job_id, None)

    async def emit(self, event: JobEvent) -> None:
        status = self.jobs[event.job_id]
        status.status = event.status
        status.progress = event.progress
        status.current_step = event.step
        status.events.append(event)

    def cancel(self, job_id: str) -> None:
        """Stop the job *and* the tool it is running.

        Cancelling the task alone only abandoned the await: the worker thread
        kept running the tool to completion, writing into trimmed/ long after
        the UI said the run had been cancelled (RQ-7).
        """
        if job_id in self.cancelled:
            # A second cancel would interrupt the clean-up of the first.
            return
        self.cancelled.add(job_id)
        proc = self.processes.get(job_id)
        if proc is not None:
            _signal_process(proc)
        task = self.tasks.get(job_id)
        if task:
            task.cancel()

    async def shutdown(self) -> None:
        """Stop every running job when the app quits, so no tool outlives it (REA-R1-35)."""
        active = [job_id for job_id, status in self.jobs.items() if status.status not in TERMINAL_STATUSES]
        for job_id in active:
            self.cancel(job_id)
        tasks = [self.tasks[job_id] for job_id in active if job_id in self.tasks]
        if tasks:
            await asyncio.wait(tasks, timeout=TERMINATE_GRACE_SECONDS + 3)


job_manager = JobManager()


async def run_pipeline(manager: JobManager, job_id: str, project_id: str, options: RunOptions) -> None:
    root = create_project(project_id)
    command_log: list[dict[str, Any]] = []
    try:
        await _emit(manager, job_id, "running", "Validating FASTQ files", "Validating FASTQ files [reading the first records of each file]", 5)
        raw_files = sorted(p.name for p in (root / "raw").iterdir() if p.is_file())
        if not raw_files:
            raise RuntimeError("No FASTQ files were uploaded.")
        samples = detect_samples(raw_files)
        runnable = [sample for sample in samples if sample.status != SampleStatus.incomplete]
        skipped = [sample for sample in samples if sample.status == SampleStatus.incomplete]
        if not runnable:
            raise RuntimeError(
                "No analysable samples. "
                + " ".join(f"{sample.sample_id}: {' '.join(sample.warnings)}" for sample in skipped)
            )

        inspections = await asyncio.to_thread(
            inspect_project_reads, [root / "raw" / name for name in raw_files]
        )
        broken = [item for item in inspections if not item.ok]
        if broken:
            raise RuntimeError(" ".join(item.error for item in broken if item.error))
        options, encoding_note = _resolve_quality_encoding(options, inspections)
        if encoding_note:
            await _emit(manager, job_id, "running", "Validating FASTQ files", encoding_note, 8, level="warning")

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
                "Validating FASTQ files",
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
            if trimming_engine == "fastp" and fastp_adapter_problem(options):
                raise RuntimeError(str(fastp_adapter_problem(options)))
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
                    await _run_or_mock(manager, job_id, fastqc_command(root / "raw" / filename, root / "qc_raw", options.threads, _exe(tools, "fastqc")), root, command_log, use_mock, sample.sample_id)

        if not trimming_engine and not use_mock:  # pragma: no cover - guarded above
            raise RuntimeError("No supported trimming engine found [ReadQraft requires fastp or Cutadapt].")
        engine_label = trimming_engine or options.trimming_engine
        if trimming_engine and options.trimming_engine.lower() != trimming_engine:
            await _emit(
                manager,
                job_id,
                "running",
                f"Running {engine_label}",
                f"{options.trimming_engine} is not available on this computer, so {engine_label} was used instead. "
                "The methods text and the command log record the engine that actually ran.",
                40,
                level="warning",
            )
        await _emit(manager, job_id, "running", f"Running {engine_label}", f"Running {engine_label} [adapter and quality trimming]", 42)
        for sample in runnable:
            outputs = trimmed_paths(root, sample)
            if engine_label == "cutadapt":
                # MultiQC's cutadapt module parses the text report, so write it to
                # a log file instead of leaving it in stdout only (RQ-14).
                log_path = root / "reports" / f"{sample.sample_id}.cutadapt.log"
                await _run_or_mock(
                    manager,
                    job_id,
                    cutadapt_command(sample, root, options, _exe(tools, "cutadapt")),
                    root,
                    command_log,
                    use_mock,
                    sample.sample_id,
                    outputs=outputs,
                    stdout_path=log_path,
                )
                if not use_mock:
                    _write_cutadapt_summary(root, sample, command_log)
            else:
                await _run_or_mock(
                    manager,
                    job_id,
                    fastp_command(sample, root, options, _exe(tools, "fastp")),
                    root,
                    command_log,
                    use_mock,
                    sample.sample_id,
                    outputs=outputs,
                )
            if use_mock:
                _write_mock_trimmed_files(root, sample)

        await _emit(manager, job_id, "running", "Running post-trim FastQC", "Running post-trim FastQC [quality check after trimming]", 62)
        for fastq in sorted((root / "trimmed").glob("*.fastq.gz")):
            await _run_or_mock(manager, job_id, fastqc_command(fastq, root / "qc_trimmed", options.threads, _exe(tools, "fastqc")), root, command_log, use_mock, fastq.stem)

        await _emit(manager, job_id, "running", "Running MultiQC", "Running MultiQC [combining reports]", 76)
        await _run_or_mock(manager, job_id, multiqc_command(root, _exe(tools, "multiqc")), root, command_log, use_mock, None)
        if use_mock:
            (root / "multiqc" / "multiqc_report.html").write_text(
                "<html><body><h1>" + MOCK_BANNER + "</h1><p>" + MOCK_EXPLANATION + "</p></body></html>",
                encoding="utf-8",
            )

        if not options.keep_intermediate_files and not use_mock:
            removed = await asyncio.to_thread(_remove_intermediate_files, root)
            await _emit(
                manager,
                job_id,
                "running",
                "Running MultiQC",
                f"Removed {removed} intermediate FastQC archive(s); the HTML reports were kept.",
                80,
            )

        await _emit(manager, job_id, "running", "Generating reproducibility package", "Saving logs, commands, versions, checksums, and methods text.", 88)
        results = _build_results(root, samples, options, command_log, tools, use_mock, engine_label)
        # Hashing and zipping a whole project can take minutes on real data; both
        # used to run inside the event loop, freezing the UI and the SSE stream.
        await asyncio.to_thread(_write_reproducibility, root, project_id, samples, options, command_log, tools, results, use_mock)
        zip_path = await asyncio.to_thread(_zip_reproducibility, root)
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


def _resolve_quality_encoding(options: RunOptions, inspections: list[Any]) -> tuple[RunOptions, str | None]:
    """Turn quality_encoding="auto" into the encoding actually seen in the reads."""
    if options.quality_encoding != QualityEncoding.auto:
        return options, None
    detected = {item.encoding for item in inspections}
    if QualityEncoding.phred64 in detected:
        note = (
            "These reads look like phred+64 (pre-2011 Illumina). ReadQraft is passing the phred+64 flag "
            "to the trimmer. If that is wrong, set the quality encoding explicitly in Advanced Mode."
        )
        return options.model_copy(update={"quality_encoding": QualityEncoding.phred64}), note
    return options.model_copy(update={"quality_encoding": QualityEncoding.phred33}), None


def _remove_intermediate_files(root: Path) -> int:
    """Drop the FastQC .zip archives once MultiQC has read them (RQ-16)."""
    removed = 0
    for folder in ["qc_raw", "qc_trimmed"]:
        for path in (root / folder).glob("*.zip"):
            path.unlink(missing_ok=True)
            removed += 1
    return removed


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


TERMINATE_GRACE_SECONDS = 5


async def _run_or_mock(
    manager: JobManager,
    job_id: str,
    cmd: list[str],
    root: Path,
    command_log: list[dict[str, Any]],
    use_mock: bool,
    sample_id: str | None,
    outputs: list[Path] | None = None,
    stdout_path: Path | None = None,
) -> None:
    started = datetime.now(timezone.utc).isoformat()
    entry: dict[str, Any] = {"command": cmd, "sample_id": sample_id, "started_at": started, "mock": use_mock}
    if use_mock:
        entry.update({"return_code": 0, "stdout": "Development mock mode: command was not executed.", "stderr": "", "finished_at": datetime.now(timezone.utc).isoformat()})
        command_log.append(entry)
        return

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(root),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=tool_environment(),
        # Its own process group, so that stopping a wrapper script or launcher
        # (FastQC is a Perl script that starts Java) also stops what it started.
        start_new_session=os.name == "posix",
    )
    manager.register_process(job_id, proc)
    try:
        stdout_bytes, stderr_bytes = await proc.communicate()
    except asyncio.CancelledError:
        await _stop_process(proc)
        _remove_partial_outputs(outputs)
        raise
    finally:
        manager.release_process(job_id)

    stdout = stdout_bytes.decode("utf-8", errors="replace")
    stderr = stderr_bytes.decode("utf-8", errors="replace")
    entry.update({"return_code": proc.returncode, "stdout": stdout, "stderr": stderr, "finished_at": datetime.now(timezone.utc).isoformat()})
    command_log.append(entry)
    if stdout_path is not None and stdout:
        stdout_path.write_text(stdout, encoding="utf-8")
    if proc.returncode != 0:
        _remove_partial_outputs(outputs)
        detail = (stderr.strip() or stdout.strip() or "no output").splitlines()[-1]
        raise RuntimeError(
            f"{Path(cmd[0]).name} failed for {sample_id or 'project'} "
            f"[returned exit code {proc.returncode}]: {detail}"
        )


def _signal_process(proc: asyncio.subprocess.Process, force: bool = False) -> None:
    """Signal a tool and everything it started."""
    if proc.returncode is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
        else:  # pragma: no cover - Windows only
            # Windows has no process groups to signal; taskkill /T walks the tree.
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, check=False)
    except (ProcessLookupError, PermissionError):
        # Already gone. macOS answers "not permitted" for a group whose only
        # member has exited but has not been reaped yet.
        pass


async def _stop_process(proc: asyncio.subprocess.Process) -> None:
    """Terminate, then kill if the tool does not stop in time."""
    if proc.returncode is not None:
        return
    _signal_process(proc)
    try:
        await asyncio.wait_for(proc.wait(), timeout=TERMINATE_GRACE_SECONDS)
    except asyncio.TimeoutError:
        _signal_process(proc, force=True)
        await proc.wait()


def _remove_partial_outputs(outputs: list[Path] | None) -> None:
    for path in outputs or []:
        try:
            path.unlink(missing_ok=True)
        except OSError:  # pragma: no cover - best effort
            pass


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


CUTADAPT_BEFORE_RE = re.compile(r"Total read(?:s| pairs) processed:\s+([\d,]+)")
CUTADAPT_AFTER_RE = re.compile(r"(?:Reads|Pairs) written \(passing filters\):\s+([\d,]+)")


def parse_cutadapt_report(report: str) -> tuple[int | None, int | None]:
    """Read counts straight out of cutadapt's own report.

    The previous implementation decompressed and line-counted every raw and
    trimmed FASTQ to recover numbers cutadapt had already printed (RQ-10).
    """
    before = CUTADAPT_BEFORE_RE.search(report)
    after = CUTADAPT_AFTER_RE.search(report)
    return (
        int(before.group(1).replace(",", "")) if before else None,
        int(after.group(1).replace(",", "")) if after else None,
    )


def _write_cutadapt_summary(root: Path, sample: DetectedSample, command_log: list[dict[str, Any]]) -> None:
    report = ""
    for entry in reversed(command_log):
        if entry.get("sample_id") == sample.sample_id and entry.get("stdout"):
            report = entry["stdout"]
            break
    before, after = parse_cutadapt_report(report)
    summary = {
        "summary": {
            "before_filtering": {"total_reads": before},
            "after_filtering": {"total_reads": after},
        },
        "engine": "cutadapt",
        "source": "cutadapt --report full",
    }
    (root / "logs" / f"{sample.sample_id}.cutadapt_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")


def trimmed_paths(root: Path, sample: DetectedSample) -> list[Path]:
    if sample.status == SampleStatus.paired and sample.r2_file:
        return [root / "trimmed" / f"{sample.sample_id}_R1.trimmed.fastq.gz", root / "trimmed" / f"{sample.sample_id}_R2.trimmed.fastq.gz"]
    return [root / "trimmed" / f"{sample.sample_id}.trimmed.fastq.gz"]


def _build_results(root: Path, samples: list[DetectedSample], options: RunOptions, command_log: list[dict[str, Any]], tools: dict[str, Any], use_mock: bool, engine_used: str) -> dict[str, Any]:
    sample_rows = []
    for sample in samples:
        fastp_json = root / "reports" / f"{sample.sample_id}.fastp.json"
        cutadapt_json = root / "logs" / f"{sample.sample_id}.cutadapt_summary.json"
        before = after = retention = None
        summary_path = fastp_json if fastp_json.exists() else cutadapt_json
        if summary_path.exists():
            parsed = json.loads(summary_path.read_text(encoding="utf-8"))
            before = parsed.get("summary", {}).get("before_filtering", {}).get("total_reads")
            after = parsed.get("summary", {}).get("after_filtering", {}).get("total_reads")
            retention = round((after / before) * 100, 2) if before else None
        sample_rows.append({"sample_id": sample.sample_id, "status": sample.status, "reads_before": before, "reads_after": after, "retention_percent": retention})
    methods = _methods_text(command_log, tools, engine_used, use_mock) if options.generate_methods_text else None
    return {"samples": sample_rows, "methods_text": methods, "mock_mode": use_mock, "commands": command_log, "trimming_engine_used": engine_used}


def _trimming_command(command_log: list[dict[str, Any]], engine_used: str) -> list[str] | None:
    for entry in command_log:
        cmd = entry.get("command") or []
        if any(Path(part).name.split(".")[0] == engine_used for part in cmd[:3]):
            return cmd
    return None


# A methods paragraph that names four tools and cites none is not much use in a
# manuscript (RQ-27). Keep in step with CITATION.cff.
TOOL_CITATIONS = {
    "fastqc": (
        "Andrews S (2010). FastQC: a quality control tool for high throughput sequence data. "
        "https://www.bioinformatics.babraham.ac.uk/projects/fastqc/"
    ),
    "fastp": (
        "Chen S, Zhou Y, Chen Y, Gu J (2018). fastp: an ultra-fast all-in-one FASTQ preprocessor. "
        "Bioinformatics 34(17):i884-i890. doi:10.1093/bioinformatics/bty560"
    ),
    "cutadapt": (
        "Martin M (2011). Cutadapt removes adapter sequences from high-throughput sequencing reads. "
        "EMBnet.journal 17(1):10-12. doi:10.14806/ej.17.1.200"
    ),
    "multiqc": (
        "Ewels P, Magnusson M, Lundin S, Kaller M (2016). MultiQC: summarize analysis results for "
        "multiple tools and samples in a single report. Bioinformatics 32(19):3047-3048. "
        "doi:10.1093/bioinformatics/btw354"
    ),
}


def _citations(engine_used: str) -> str:
    names = ["fastqc", engine_used if engine_used in TOOL_CITATIONS else "fastp", "multiqc"]
    seen: list[str] = []
    for name in names:
        if name not in seen:
            seen.append(name)
    lines = [TOOL_CITATIONS[name] for name in seen]
    lines.append(
        "ReadQraft " + (APP_VERSION or __version__) + ". https://github.com/mbaffour/ReadQraft (see CITATION.cff)."
    )
    return "\n\nReferences:\n" + "\n".join(f"- {line}" for line in lines)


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
        + _citations(engine_used)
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
    methods_path = repro / "methods.txt"
    if results.get("methods_text"):
        methods_path.write_text(results["methods_text"] + "\n", encoding="utf-8")
    elif methods_path.exists():
        methods_path.unlink()
    session_lines = [
        f"OS/platform: {platform.platform()}",
        f"Python: {platform.python_version()}",
        f"ReadQraft: {APP_VERSION}",
        f"Mock mode: {'YES - ' + MOCK_BANNER if use_mock else 'no'}",
    ]
    (repro / "session_info.txt").write_text("\n".join(session_lines) + "\n", encoding="utf-8")
    (root / "logs" / "commands.json").write_text(json.dumps(command_log, indent=2), encoding="utf-8")

    checksums_path = repro / "checksums.tsv"
    if options.generate_checksums:
        # Read files are hashed only on request: hashing 60 GB of raw and trimmed
        # FASTQ used to happen on every run, unconditionally (RQ-10, RQ-16).
        folders = ["reports", "logs", "multiqc", "reproducibility"]
        if options.checksum_read_files:
            folders = ["raw", "trimmed", *folders]
        checksum_lines = ["path\tsha256\tsize_bytes"]
        for folder in folders:
            for path in sorted((root / folder).rglob("*")):
                if path.is_file() and path.name not in {"reproducibility.zip", "checksums.tsv"}:
                    rel = path.relative_to(root)
                    checksum_lines.append(f"{rel}\t{sha256_file(path)}\t{path.stat().st_size}")
        if not options.checksum_read_files:
            checksum_lines.append("# raw/ and trimmed/ were not hashed; tick 'checksum read files' to include them.")
        checksums_path.write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")
    elif checksums_path.exists():
        checksums_path.unlink()


def _zip_reproducibility(root: Path) -> Path:
    zip_path = ensure_within_directory(root, root / "reproducibility.zip")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for folder_name in ["reproducibility", "logs", "reports", "multiqc"]:
            folder = root / folder_name
            if folder.exists():
                for path in folder.rglob("*"):
                    if path.is_file():
                        archive.write(path, path.relative_to(root))
        # The FastQC reports, but not their .zip archives, which repeat them.
        for folder_name in ["qc_raw", "qc_trimmed"]:
            for path in sorted((root / folder_name).glob("*.html")):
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
    status = state.get("status", "unknown")
    trimmed = []
    if status == "complete":
        for path in sorted((root / "trimmed").glob("*.fastq.gz")):
            trimmed.append(
                {
                    "name": path.name,
                    "size_bytes": path.stat().st_size,
                    "url": f"/api/projects/{project_id}/files/trimmed/{path.name}",
                }
            )
    return {
        "project_id": project_id,
        "status": status,
        "mock_mode": bool(results.get("mock_mode", state.get("mock_mode", False))),
        "samples": results.get("samples", []),
        "reports": reports,
        "trimmed_files": trimmed,
        "project_path": str(root),
        "downloads": {
            name: f"/api/projects/{project_id}/files/reproducibility/{filename}"
            for name, filename in [
                ("methods_text", "methods.txt"),
                ("command_log", "commands.txt"),
                ("version_log", "tool_versions.txt"),
                ("checksums", "checksums.tsv"),
            ]
            if (root / "reproducibility" / filename).exists()
        }
        | ({"reproducibility_zip": f"/api/projects/{project_id}/download"} if (root / "reproducibility.zip").exists() else {}),
        "methods_text": methods_path.read_text(encoding="utf-8") if methods_path.exists() else None,
    }
