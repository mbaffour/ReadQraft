from __future__ import annotations

import asyncio
import gzip
import json
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from app import __version__
from app.config import APP_VERSION, mock_tools_enabled, tool_environment
from app.models.schemas import DetectedSample, JobEvent, JobStatus, QualityEncoding, RunOptions, SampleStatus
from app.pipeline.commands import (
    cutadapt_command,
    describe_trimming,
    fastp_adapter_problem,
    fastp_command,
    fastp_quality_problem,
    fastqc_command,
    ignored_by_cutadapt,
    multiqc_command,
)
from app.security import ensure_within_directory
from app.services.projects import (
    clear_generated_outputs,
    create_project,
    project_root,
    raw_fastq_names,
    read_project_state,
    write_project_state,
)
from app.services.fastq import FastqInspection, inspect_project_reads, library_encoding, mates_problem
from app.services.samples import as_single_end, detect_samples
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


class ToolError(RuntimeError):
    """A tool that exited with an error, with the end of its output."""

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


@dataclass
class Run:
    """The state of one pipeline run."""

    manager: JobManager
    job_id: str
    project_id: str
    root: Path
    options: RunOptions
    command_log: list[dict[str, Any]] = field(default_factory=list)
    use_mock: bool = False
    tools: dict[str, Any] = field(default_factory=dict)
    engine: str = "fastp"
    # Options per sample: the quality encoding can differ between libraries.
    sample_options: dict[str, RunOptions] = field(default_factory=dict)
    # Why a sample is not in the results, and anything else worth saying about one.
    skipped: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    notes: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    last_detail: str = ""
    # True once the outputs of an earlier run have been removed.
    cleared: bool = False
    no_multiqc_report: bool = False

    async def emit(self, step: str, message: str, progress: int, sample_id: str | None = None, level: str = "info", detail: str | None = None) -> None:
        if level == "warning":
            self.warnings.append(message)
        await _emit(self.manager, self.job_id, "running", step, message, progress, sample_id, level, detail)

    async def drop(self, sample: DetectedSample, reason: str, step: str, progress: int, failed: bool = False, detail: str = "") -> None:
        """Leave one sample out, visibly, and carry on with the others (REA-R1-24)."""
        (self.failed if failed else self.skipped)[sample.sample_id] = reason
        self.last_detail = detail or self.last_detail
        verb = "Failed" if failed else "Skipping"
        await self.emit(step, f"{verb} {sample.sample_id}: {reason}", progress, sample.sample_id, "warning", detail or None)

    def remaining(self, samples: list[DetectedSample]) -> list[DetectedSample]:
        left = [s for s in samples if s.sample_id not in self.skipped and s.sample_id not in self.failed]
        if not left:
            reasons = " ".join(f"{name}: {reason}" for name, reason in {**self.skipped, **self.failed}.items())
            raise ToolError(f"No analysable samples. {reasons}", self.last_detail)
        return left


async def run_pipeline(manager: JobManager, job_id: str, project_id: str, options: RunOptions) -> None:
    root = create_project(project_id)
    run = Run(manager=manager, job_id=job_id, project_id=project_id, root=root, options=options)
    try:
        await _run_steps(run)
    except asyncio.CancelledError:
        _record_stopped_run(run, "cancelled", "The analysis was cancelled.")
        # The bar stays where the run stopped: it did not reach 100 %.
        await _emit(manager, job_id, "cancelled", "Cancelled", "Analysis was cancelled.", manager.jobs[job_id].progress, level="warning")
    except Exception as exc:
        _record_stopped_run(run, "failed", str(exc))
        await _emit(manager, job_id, "failed", "Failed", str(exc), manager.jobs[job_id].progress, level="error", detail=getattr(exc, "detail", "") or None)


async def _run_steps(run: Run) -> None:
    root, options = run.root, run.options
    step = "Validating FASTQ files"
    await run.emit(step, "Validating FASTQ files [reading the first records of each file]", 5)
    raw_files = raw_fastq_names(root)
    if not raw_files:
        raise RuntimeError("No FASTQ files were uploaded.")
    samples = await asyncio.to_thread(detect_samples, raw_files, root / "raw")
    if options.unpaired_as_single_end:
        samples = [as_single_end(sample) for sample in samples]

    run.use_mock = mock_tools_enabled()
    # Mock mode is never inferred from a missing tool. It is only ever on when a
    # developer explicitly sets READQRAFT_ALLOW_MOCK_TOOLS=1, and then it is on for
    # the whole run so the output can be marked as fabricated from end to end.
    if run.use_mock:
        await run.emit(step, f"{MOCK_BANNER}. {MOCK_EXPLANATION}", 6, level="warning")
    await _check_samples(run, samples, step)
    runnable = run.remaining(samples)

    # Probing starts several programs, one of them a JVM: never on the event loop.
    run.tools = await asyncio.to_thread(tools_by_name)
    engine = _select_trimming_engine(options.trimming_engine, run.tools)
    if not run.use_mock:
        missing = missing_required_tools(run.tools)
        if missing:
            raise RuntimeError(
                "Cannot run the analysis: required tool(s) not found: "
                + ", ".join(missing)
                + ". Install the missing tool(s) and run again. ReadQraft will not "
                "substitute placeholder output for a real analysis."
            )
        problem = fastp_adapter_problem(options) or fastp_quality_problem(options)
        if engine == "fastp" and problem:
            raise RuntimeError(problem)
    run.engine = engine or options.trimming_engine.lower()

    # Nothing has been written yet, so a run refused above leaves the previous
    # results alone. From here on they are replaced, never mixed (REA-R1-05).
    await asyncio.to_thread(clear_generated_outputs, root)
    run.cleared = True
    state = read_project_state(run.project_id)
    for key in ["results", "reproducibility_zip", "error", "samples"]:
        state.pop(key, None)
    state["status"] = "running"
    write_project_state(run.project_id, state)

    await run.emit("Detecting read pairing", f"Detected {len(samples)} sample(s), {len(runnable)} to analyse.", 12)
    if engine and options.trimming_engine.lower() != engine:
        await run.emit(
            "Detecting read pairing",
            f"{options.trimming_engine} is not available on this computer, so {engine} is used instead. "
            "The methods text and the command log record the engine that actually ran.",
            14,
            level="warning",
        )
    if run.engine == "cutadapt" and ignored_by_cutadapt(options):
        await run.emit("Detecting read pairing", str(ignored_by_cutadapt(options)), 14, level="warning")

    step = "Running raw FastQC"
    await run.emit(step, "Running raw FastQC [quality check before trimming]", 22)
    reads = [(sample, root / "raw" / name) for sample in runnable for name in (sample.r1_file, sample.r2_file) if name]
    for sample, error in (await _fastqc_pass(run, reads, root / "qc_raw", step, 22, 42)).items():
        await run.drop(next(s for s in runnable if s.sample_id == sample), str(error), step, 42, failed=True, detail=error.detail)
    runnable = run.remaining(samples)

    step = f"Running {run.engine}"
    await run.emit(step, f"Running {run.engine} [adapter and quality trimming]", 42)
    for index, sample in enumerate(runnable):
        progress = 42 + 20 * index // len(runnable)
        await run.emit(step, f"Trimming sample {index + 1} of {len(runnable)}: {sample.sample_id}", progress, sample.sample_id)
        try:
            await _trim(run, sample, step, progress)
        except ToolError as exc:
            await run.drop(sample, str(exc), step, progress, failed=True, detail=exc.detail)
    runnable = run.remaining(samples)

    step = "Running post-trim FastQC"
    await run.emit(step, "Running post-trim FastQC [quality check after trimming]", 62)
    # Only the files this run wrote, never whatever is in trimmed/.
    paths = mock_trimmed_paths if run.use_mock else trimmed_paths
    trimmed = [(sample, path) for sample in runnable for path in paths(root, sample)]
    for sample_id, error in (await _fastqc_pass(run, trimmed, root / "qc_trimmed", step, 62, 76)).items():
        # The reads are trimmed; only their second quality check is missing.
        note = f"Post-trim FastQC did not finish for {sample_id}: {error}"
        run.notes.setdefault(sample_id, []).append("Post-trim FastQC did not finish.")
        await run.emit(step, note, 76, sample_id, "warning", error.detail)

    step = "Running MultiQC"
    await run.emit(step, "Running MultiQC [combining reports]", 76)
    combined = root / "multiqc" / "multiqc_report.html"
    try:
        await _execute(run, multiqc_command(root, _exe(run.tools, "multiqc")), None, outputs=[combined])
    except ToolError as exc:
        # The reads are trimmed and checked; only the overview is missing (REA-V1-03).
        run.no_multiqc_report = True
        await run.emit(step, f"There is no combined report; the separate reports are listed in the results. {exc}", 78, level="warning", detail=exc.detail)
    if run.use_mock:
        combined.write_text(
            "<html><body><h1>" + MOCK_BANNER + "</h1><p>" + MOCK_EXPLANATION + "</p></body></html>",
            encoding="utf-8",
        )
    elif not run.no_multiqc_report and not combined.exists():
        # MultiQC exits normally when it recognises none of the reports.
        run.no_multiqc_report = True
        await run.emit(step, "MultiQC found no reports it could combine, so there is no combined report. The separate reports are listed in the results.", 78, level="warning")
    if not options.keep_intermediate_files and not run.use_mock:
        removed = await asyncio.to_thread(_remove_intermediate_files, root)
        await run.emit(step, f"Removed {removed} intermediate FastQC archive(s); the HTML reports were kept.", 80)

    await run.emit("Generating reproducibility package", "Saving logs, commands, versions, checksums, and methods text.", 88)
    results = _build_results(run, samples)
    # Hashing and zipping a whole project can take minutes on real data; both
    # used to run inside the event loop, freezing the UI and the SSE stream.
    await asyncio.to_thread(_write_reproducibility, run, samples, results)
    zip_path = await asyncio.to_thread(_zip_reproducibility, root)
    state = read_project_state(run.project_id)
    state.update({"status": "complete", "samples": [s.model_dump() for s in samples], "results": results, "reproducibility_zip": zip_path.name, "mock_mode": run.use_mock})
    write_project_state(run.project_id, state)
    left_out = len(run.skipped) + len(run.failed)
    message = "Analysis complete."
    if left_out:
        message = f"Analysis complete for {len(runnable)} of {len(samples)} samples. {left_out} left out; see the warnings."
    await _emit(run.manager, run.job_id, "complete", "Complete", message, 100)


async def _check_samples(run: Run, samples: list[DetectedSample], step: str) -> None:
    """Validate every sample by itself and set aside the ones that cannot be run."""
    for sample in samples:
        if sample.status == SampleStatus.incomplete:
            await run.drop(sample, " ".join(sample.warnings), step, 6)
        elif sample.warnings:
            run.notes.setdefault(sample.sample_id, []).extend(sample.warnings)
            await run.emit(step, " ".join(sample.warnings), 6, sample.sample_id, "warning")

    candidates = [sample for sample in samples if sample.sample_id not in run.skipped]
    names = [name for sample in candidates for name in (sample.r1_file, sample.r2_file) if name]
    inspected = await asyncio.to_thread(inspect_project_reads, [run.root / "raw" / name for name in names])
    by_name: dict[str, FastqInspection] = {item.path.name: item for item in inspected}
    for sample in candidates:
        files = [by_name[name] for name in (sample.r1_file, sample.r2_file) if name]
        reason = " ".join(item.error for item in files if item.error) or None
        if not reason and len(files) == 2:
            reason = mates_problem(*files)
        encoding = run.options.quality_encoding
        if not reason and encoding == QualityEncoding.auto:
            encoding, reason = library_encoding(files)
        if reason:
            await run.drop(sample, reason, step, 8)
            continue
        run.sample_options[sample.sample_id] = run.options.model_copy(update={"quality_encoding": encoding})
        if encoding == QualityEncoding.phred64 and run.options.quality_encoding == QualityEncoding.auto:
            await run.emit(
                step,
                f"The reads of {sample.sample_id} look like phred+64 (pre-2011 Illumina), so the trimmer is told to "
                "read them that way. If that is wrong, set the quality encoding in Advanced Mode.",
                8,
                sample.sample_id,
                "warning",
            )


# Enough for any real project, short enough for the Windows command-line limit.
FASTQC_BATCH = 64


async def _fastqc_pass(run: Run, reads: list[tuple[DetectedSample, Path]], out_dir: Path, step: str, start: int, end: int) -> dict[str, ToolError]:
    """FastQC over all files at once, several in parallel (REA-R1-29).

    Returns the error of every sample with a file FastQC could not finish.
    """
    errors: dict[str, ToolError] = {}
    total = len(reads)
    reported = 0

    async def report() -> None:
        nonlocal reported
        done = len(list(out_dir.glob("*_fastqc.html")))
        if done > reported:
            reported = done
            await run.emit(step, f"FastQC finished {done} of {total} files", start + (end - start) * min(done, total) // total)

    def command(paths: list[Path]) -> list[str]:
        return fastqc_command(paths, out_dir, run.options.threads, _exe(run.tools, "fastqc"))

    for offset in range(0, total, FASTQC_BATCH):
        batch = reads[offset : offset + FASTQC_BATCH]
        try:
            await _execute(run, command([path for _, path in batch]), batch[0][0].sample_id if total == 1 else None, on_wait=report)
        except ToolError as batch_error:
            # One unreadable file fails the whole command. Find out which.
            for sample, path in batch:
                if (out_dir / fastqc_report_name(path)).exists():
                    continue
                if len(batch) == 1:
                    errors[sample.sample_id] = batch_error
                    continue
                try:
                    await _execute(run, command([path]), sample.sample_id)
                except ToolError as exc:
                    errors[sample.sample_id] = exc
    return errors


def fastqc_report_name(path: Path) -> str:
    """The name FastQC gives its report: the file name without .gz and .fastq/.fq."""
    name = re.sub(r"\.gz$", "", path.name)
    return re.sub(r"\.(fastq|fq)$", "", name) + "_fastqc.html"


async def _trim(run: Run, sample: DetectedSample, step: str, progress: int) -> None:
    root, options = run.root, run.sample_options[sample.sample_id]
    outputs = trimmed_paths(root, sample)
    if run.engine == "cutadapt":
        # MultiQC's cutadapt module parses the text report, so write it to
        # a log file instead of leaving it in stdout only (RQ-14).
        log_path = root / "reports" / f"{sample.sample_id}.cutadapt.log"
        command = cutadapt_command(sample, root, options, _exe(run.tools, "cutadapt"))
        await _execute(run, command, sample.sample_id, outputs=outputs, stdout_path=log_path, step="trimming")
        if not run.use_mock:
            _write_cutadapt_summary(root, sample, run.command_log)
    else:
        command = fastp_command(sample, root, options, _exe(run.tools, "fastp"))
        await _execute(run, command, sample.sample_id, outputs=outputs, step="trimming")
        # fastp drops surplus reads of one mate with only a warning on stderr.
        for line in run.command_log[-1].get("stderr", "").splitlines():
            if line.strip().lower().startswith("warning"):
                run.notes.setdefault(sample.sample_id, []).append(f"fastp: {line.strip()}")
                await run.emit(step, f"{sample.sample_id}: fastp: {line.strip()}", progress, sample.sample_id, "warning")
    if run.use_mock:
        _write_mock_trimmed_files(root, sample)


async def _execute(run: Run, cmd: list[str], sample_id: str | None, **kwargs: Any) -> None:
    await _run_or_mock(run.manager, run.job_id, cmd, run.root, run.command_log, run.use_mock, sample_id, **kwargs)


def _record_stopped_run(run: Run, status: str, error: str) -> None:
    """Leave a truthful record of a run that failed or was cancelled (REA-R1-26)."""
    try:
        state = read_project_state(run.project_id)
        if run.cleared:
            _write_command_log(run)
        elif "results" in state:
            # Refused before anything was replaced: the earlier results still stand.
            return
        state.update({"status": status, "error": error})
        write_project_state(run.project_id, state)
    except OSError:  # pragma: no cover - a full disk must not hide the real error
        pass


async def _emit(
    manager: JobManager,
    job_id: str,
    status: str,
    step: str,
    message: str,
    progress: int,
    sample_id: str | None = None,
    level: str = "info",
    detail: str | None = None,
) -> None:
    await manager.emit(
        JobEvent(job_id=job_id, status=status, step=step, message=message, progress=progress, sample_id=sample_id, level=level, detail=detail)
    )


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
POLL_SECONDS = 1.0
DETAIL_LINES = 20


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
    on_wait: Callable[[], Awaitable[None]] | None = None,
    step: str | None = None,
) -> None:
    started = datetime.now(timezone.utc).isoformat()
    entry: dict[str, Any] = {"command": cmd, "sample_id": sample_id, "started_at": started, "mock": use_mock}
    if step:
        entry["step"] = step
    if stdout_path is not None:
        entry["stdout_file"] = str(stdout_path)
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
    output = asyncio.ensure_future(proc.communicate())
    try:
        while True:
            finished, _ = await asyncio.wait({output}, timeout=POLL_SECONDS if on_wait else None)
            if on_wait:
                await on_wait()
            if finished:
                break
        stdout_bytes, stderr_bytes = output.result()
    except asyncio.CancelledError:
        await _stop_process(proc)
        _remove_partial_outputs(outputs)
        done, _ = await asyncio.wait({output}, timeout=1)
        text = output.result()[1].decode("utf-8", errors="replace") if done else ""
        output.cancel()
        entry.update({"return_code": proc.returncode, "cancelled": True, "stdout": "", "stderr": text, "finished_at": datetime.now(timezone.utc).isoformat()})
        command_log.append(entry)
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
        lines = (stderr.strip() or stdout.strip() or "no output").splitlines()
        raise ToolError(
            f"{_tool_name(cmd)} failed for {sample_id or 'project'} "
            f"[returned exit code {proc.returncode}]: {lines[-1]}",
            "\n".join(lines[-DETAIL_LINES:]),
        )


def _tool_name(cmd: list[str]) -> str:
    return cmd[2] if len(cmd) > 2 and cmd[1] == "-m" else Path(cmd[0]).name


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


def _read_counts(run: Run, sample: DetectedSample) -> tuple[int | None, int | None]:
    """Reads (single-end) or read pairs (paired-end) before and after trimming.

    Only the report of the engine that ran is read. fastp counts R1 and R2 reads
    together and cutadapt counts pairs; both are reported as pairs (REA-R1-11).
    """
    root = run.root
    if run.engine == "cutadapt":
        path = root / "logs" / f"{sample.sample_id}.cutadapt_summary.json"
    else:
        path = root / "reports" / f"{sample.sample_id}.fastp.json"
    if run.use_mock or not path.exists():
        return None, None
    summary = json.loads(path.read_text(encoding="utf-8")).get("summary", {})
    before = summary.get("before_filtering", {}).get("total_reads")
    after = summary.get("after_filtering", {}).get("total_reads")
    if run.engine == "fastp" and sample.status == SampleStatus.paired:
        # Both mates are kept or dropped together, so the total is always even.
        before = before // 2 if before is not None else None
        after = after // 2 if after is not None else None
    return before, after


def _output_encoding(run: Run, sample: DetectedSample) -> str:
    """fastp --phred64 converts to phred+33; cutadapt keeps phred+64 (REA-R1-23)."""
    if run.sample_options[sample.sample_id].quality_encoding == QualityEncoding.phred64 and run.engine == "cutadapt":
        return "phred+64"
    return "phred+33"


def _build_results(run: Run, samples: list[DetectedSample]) -> dict[str, Any]:
    rows = []
    for sample in samples:
        unit = "read pairs" if sample.status == SampleStatus.paired else "reads"
        row: dict[str, Any] = {
            "sample_id": sample.sample_id,
            "status": sample.status,
            "outcome": "trimmed",
            "unit": unit,
            "reads_before": None,
            "reads_after": None,
            "retention_percent": None,
            "output_encoding": None,
            "note": " ".join(run.notes.get(sample.sample_id, [])) or None,
        }
        reason = run.skipped.get(sample.sample_id) or run.failed.get(sample.sample_id)
        if reason:
            row.update({"outcome": "failed" if sample.sample_id in run.failed else "skipped", "note": reason})
        else:
            before, after = _read_counts(run, sample)
            retention = round((after / before) * 100, 2) if before and after is not None else None
            row.update({"reads_before": before, "reads_after": after, "retention_percent": retention})
            if run.use_mock:
                row["outcome"] = "mock"
            else:
                row["output_encoding"] = _output_encoding(run, sample)
            if after == 0:
                row["note"] = " ".join(filter(None, [row["note"], f"No {unit} passed the filters."]))
        rows.append(row)
    methods = _methods_text(run, samples) if run.options.generate_methods_text else None
    return {
        "samples": rows,
        "methods_text": methods,
        "mock_mode": run.use_mock,
        "commands": run.command_log,
        "trimming_engine_used": run.engine,
        "warnings": run.warnings,
    }


def _trimming_descriptions(command_log: list[dict[str, Any]]) -> list[tuple[str, list[str]]]:
    """What was done, and to which samples, from the argv of every trimming command."""
    grouped: dict[str, list[str]] = {}
    for entry in command_log:
        if entry.get("step") == "trimming" and entry.get("return_code") == 0:
            grouped.setdefault(describe_trimming(entry["command"]), []).append(str(entry["sample_id"]))
    return list(grouped.items())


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


def _citations(engine_used: str, multiqc: bool = True) -> str:
    names = ["fastqc", engine_used if engine_used in TOOL_CITATIONS else "fastp", *(["multiqc"] if multiqc else [])]
    seen: list[str] = []
    for name in names:
        if name not in seen:
            seen.append(name)
    lines = [TOOL_CITATIONS[name] for name in seen]
    lines.append(
        "ReadQraft " + (APP_VERSION or __version__) + ". https://github.com/mbaffour/ReadQraft (see CITATION.cff)."
    )
    return "\n\nReferences:\n" + "\n".join(f"- {line}" for line in lines)


def _version_number(text: str | None) -> str:
    """'FastQC v0.12.1' and 'multiqc, version 1.35' -> 'version 0.12.1', 'version 1.35'."""
    if not text:
        return "version not recorded"
    match = re.search(r"\d+(?:\.\d+)+\S*", text)
    return f"version {match.group(0)}" if match else text


def _methods_text(run: Run, samples: list[DetectedSample]) -> str:
    if run.use_mock:
        return (
            f"{MOCK_BANNER}. {MOCK_EXPLANATION} "
            "No methods paragraph is generated for a mock run, because nothing was run."
        )

    def version(name: str) -> str:
        value = run.tools.get(name)
        return _version_number(value.version if value else None)

    # The trimming sentences are rendered from the argv that was actually executed,
    # so the methods paragraph cannot describe a run that did not happen (RQ-2).
    groups = _trimming_descriptions(run.command_log)
    # Cutadapt at threshold 0 does not quality-trim (REA-V2-01).
    untrimmed = any("no quality trimming" in description for description, _ in groups)
    work = "Read trimming was" if untrimmed else "Adapter and quality trimming were"
    layouts = {sample.sample_id: sample.status.value for sample in samples}
    if len(groups) == 1:
        trimming = f"as follows: {groups[0][0]}. "
    else:
        # Paired-end and single-end samples, or phred+33 and phred+64 ones, are
        # trimmed by different commands: describe each (REA-R1-07).
        trimming = "as follows. " + "".join(
            f"For the {layouts[names[0]]} sample{'s' if len(names) > 1 else ''} {', '.join(names)}: {description}. "
            for description, names in groups
        )
    omitted = [name for name in [*run.skipped, *run.failed]]
    not_analysed = f"Not analysed: {', '.join(omitted)}. " if omitted else ""
    unchecked = [name for name, notes in run.notes.items() if any("Post-trim FastQC" in note for note in notes)]
    exception = f" (not completed for {', '.join(unchecked)})" if unchecked else ""
    combined = f", and QC summaries were aggregated using MultiQC ({version('multiqc')})"
    if run.no_multiqc_report:
        combined = ""
    return (
        f"Raw FASTQ reads were assessed using FastQC ({version('fastqc')}). "
        f"{work} performed using {run.engine} ({version(run.engine)}), "
        f"{trimming}"
        f"{not_analysed}"
        f"Trimmed reads were reassessed using FastQC{exception}{combined}. "
        "Tool versions, the full command lines, logs, and file checksums were recorded for reproducibility "
        "and are included in the ReadQraft reproducibility package."
        + _citations(run.engine, multiqc=not run.no_multiqc_report)
    )


def shell_line(entry: dict[str, Any]) -> str:
    """A command as it can be pasted into a terminal, paths with spaces included."""
    parts = list(entry["command"])
    redirect = entry.get("stdout_file")
    if os.name == "nt":  # pragma: no cover - Windows only
        return subprocess.list2cmdline(parts) + (f" > {subprocess.list2cmdline([redirect])}" if redirect else "")
    return shlex.join(parts) + (f" > {shlex.quote(redirect)}" if redirect else "")


def _write_command_log(run: Run) -> None:
    lines = [f"# {MOCK_BANNER}", f"# {MOCK_EXPLANATION}"] if run.use_mock else []
    for entry in run.command_log:
        if entry.get("cancelled"):
            lines.append("# cancelled before it finished:")
        elif entry.get("return_code") not in (0, None):
            lines.append(f"# returned exit code {entry['return_code']}:")
        lines.append(("# NOT EXECUTED: " if run.use_mock else "") + shell_line(entry))
    (run.root / "reproducibility" / "commands.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (run.root / "logs" / "commands.json").write_text(json.dumps(run.command_log, indent=2), encoding="utf-8")


def _write_reproducibility(run: Run, samples: list[DetectedSample], results: dict[str, Any]) -> None:
    root, options = run.root, run.options
    repro = root / "reproducibility"
    _write_command_log(run)
    if run.use_mock:
        (repro / "MOCK-RUN-DO-NOT-CITE.txt").write_text(f"{MOCK_BANNER}\n\n{MOCK_EXPLANATION}\n", encoding="utf-8")
    (repro / "tool_versions.txt").write_text("\n".join(f"{name}\t{tool.version or 'not available'}\t{tool.path or ''}" for name, tool in run.tools.items()) + "\n", encoding="utf-8")
    manifest = {
        "project_id": run.project_id,
        "app": "ReadQraft",
        "app_version": APP_VERSION or __version__,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "platform": platform.platform(),
        "mock_mode": run.use_mock,
        "options": options.model_dump(),
        "samples": [sample.model_dump() for sample in samples],
        "results": results,
    }
    (repro / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    if results.get("methods_text"):
        (repro / "methods.txt").write_text(results["methods_text"] + "\n", encoding="utf-8")
    session_lines = [
        f"OS/platform: {platform.platform()}",
        f"Python: {platform.python_version()}",
        f"ReadQraft: {APP_VERSION}",
        f"Mock mode: {'YES - ' + MOCK_BANNER if run.use_mock else 'no'}",
    ]
    (repro / "session_info.txt").write_text("\n".join(session_lines) + "\n", encoding="utf-8")
    if options.generate_checksums:
        _write_checksums(run)


def _write_checksums(run: Run) -> None:
    root = run.root
    lines = ["path\tsha256\tsize_bytes"]
    folders = ["reports", "logs", "multiqc", "reproducibility"]
    if run.options.checksum_read_files:
        # Reading 60 GB of FASTQ again is only done on request (RQ-10, RQ-16).
        folders = ["raw", "trimmed", *folders]
    else:
        # The hashes of the raw reads were taken while they were copied in (REA-R1-28).
        present = set(raw_fastq_names(root))
        for item in read_project_state(run.project_id).get("files", []):
            if item["filename"] in present:
                lines.append(f"raw/{item['filename']}\t{item['sha256']}\t{item['size_bytes']}")
    for folder in folders:
        for path in sorted((root / folder).rglob("*")):
            if path.is_file() and path.name != "checksums.tsv":
                lines.append(f"{path.relative_to(root).as_posix()}\t{sha256_file(path)}\t{path.stat().st_size}")
    if not run.options.checksum_read_files:
        lines.append(
            "# raw/ hashes were taken when the files were added to the project. "
            "trimmed/ was not hashed; tick 'checksum read files' to hash both now."
        )
    (root / "reproducibility" / "checksums.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")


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
        "warnings": results.get("warnings", []),
        "error": state.get("error"),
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
