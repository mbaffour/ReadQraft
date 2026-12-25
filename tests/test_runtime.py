"""RQ-7 / RQ-10 / RQ-28: cancellation, blocking I/O and job bookkeeping."""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app, lifespan
from app.models.schemas import JobStatus, RunOptions
from app.pipeline.runner import (
    MAX_RETAINED_JOBS,
    JobManager,
    job_manager,
    parse_cutadapt_report,
)
from app.pipeline import runner as runner_module

SLOW_SCRIPT = (
    "import sys, time, pathlib\n"
    "pathlib.Path(sys.argv[1]).write_text('RUNNING')\n"
    "time.sleep(30)\n"
    "pathlib.Path(sys.argv[1]).write_text('STILL-RUNNING')\n"
)


def test_cancel_terminates_the_running_tool(tmp_path):
    marker = tmp_path / "marker.txt"
    output = tmp_path / "partial.trimmed.fastq.gz"
    output.write_bytes(b"partial")

    async def main():
        manager = JobManager()
        job_id = "job_cancel"
        manager.jobs[job_id] = JobStatus(job_id=job_id, project_id="rq_x", status="running", progress=0, current_step="Running")
        task = asyncio.create_task(
            runner_module._run_or_mock(
                manager,
                job_id,
                [sys.executable, "-c", SLOW_SCRIPT, str(marker)],
                tmp_path,
                [],
                False,
                "S1",
                outputs=[output],
            )
        )
        manager.tasks[job_id] = task
        for _ in range(200):
            if marker.exists() and job_id in manager.processes:
                break
            await asyncio.sleep(0.02)
        proc = manager.processes[job_id]
        manager.cancel(job_id)
        with pytest.raises(asyncio.CancelledError):
            await task
        await proc.wait()
        return proc.returncode

    returncode = asyncio.run(main())
    assert returncode is not None and returncode != 0
    # The tool really stopped: it never reached its second write.
    assert marker.read_text() == "RUNNING"
    # And the partial output was cleaned up rather than left for the next run.
    assert not output.exists()


def test_failed_command_reports_the_tool_output(tmp_path):
    async def main():
        manager = JobManager()
        job_id = "job_fail"
        manager.jobs[job_id] = JobStatus(job_id=job_id, project_id="rq_x", status="running", progress=0, current_step="Running")
        await runner_module._run_or_mock(
            manager,
            job_id,
            [sys.executable, "-c", "import sys; sys.stderr.write('adapter file not found\\n'); sys.exit(3)"],
            tmp_path,
            [],
            False,
            "S1",
        )

    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(main())
    assert "exit code 3" in str(excinfo.value)
    assert "adapter file not found" in str(excinfo.value)


# RQ-10: read counts come from cutadapt's own report, not from re-reading FASTQ.
def test_parse_cutadapt_report_paired():
    report = (
        "=== Summary ===\n"
        "Total read pairs processed:              1,234\n"
        "Pairs written (passing filters):           987 (80.0%)\n"
    )
    assert parse_cutadapt_report(report) == (1234, 987)


def test_parse_cutadapt_report_single_end():
    report = "Total reads processed:                   50\nReads written (passing filters):         49 (98.0%)\n"
    assert parse_cutadapt_report(report) == (50, 49)


def test_parse_cutadapt_report_unparsable():
    assert parse_cutadapt_report("") == (None, None)


# RQ-28: bookkeeping does not grow without bound.
def test_job_manager_evicts_finished_jobs():
    async def main():
        manager = JobManager()
        for index in range(MAX_RETAINED_JOBS + 10):
            job_id = f"job_{index}"
            manager.jobs[job_id] = JobStatus(job_id=job_id, project_id="rq_x", status="complete", progress=100, current_step="Complete")
            manager._evict_finished()
        return manager

    manager = asyncio.run(main())
    assert len(manager.jobs) <= MAX_RETAINED_JOBS


# RQ-28: reconnecting to a finished job replays and closes.
def test_sse_replay_of_a_finished_job_terminates(tmp_path, monkeypatch):
    monkeypatch.setenv("READQRAFT_DATA_DIR", str(tmp_path / "projects"))
    job_id = "job_done"
    status = JobStatus(job_id=job_id, project_id="rq_done", status="complete", progress=100, current_step="Complete")
    status.events.append(
        runner_module.JobEvent(job_id=job_id, status="complete", step="Complete", message="Analysis complete.", progress=100)
    )
    job_manager.jobs[job_id] = status
    try:
        with TestClient(app) as client:
            with client.stream("GET", f"/api/jobs/{job_id}/events") as response:
                body = "".join(response.iter_text())
        assert "Analysis complete." in body
    finally:
        job_manager.forget(job_id)


def test_cancel_endpoint_is_reachable(tmp_path, monkeypatch):
    monkeypatch.setenv("READQRAFT_DATA_DIR", str(tmp_path / "projects"))
    with TestClient(app) as client:
        assert client.post("/api/jobs/unknown/cancel").status_code == 404


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# REA-R1-35
@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX; Windows uses taskkill /T")
def test_quitting_stops_the_tool_and_everything_it_started(tmp_path, monkeypatch):
    monkeypatch.setenv("READQRAFT_DATA_DIR", str(tmp_path / "projects"))
    marker = tmp_path / "pid"
    # A launcher that starts the real program, as FastQC's Perl script starts Java.
    child = f"import os,time,pathlib; pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep(60)"
    launcher = f"import subprocess,sys; subprocess.run([sys.executable, '-c', {child!r}])"

    async def main():
        manager = JobManager()
        manager.jobs["job"] = JobStatus(job_id="job", project_id="rq_x", status="running", progress=0, current_step="Running")
        manager.tasks["job"] = asyncio.create_task(
            runner_module._run_or_mock(manager, "job", [sys.executable, "-c", launcher], tmp_path, [], False, "S1")
        )
        for _ in range(300):
            if marker.exists() and marker.read_text():
                break
            await asyncio.sleep(0.02)
        await manager.shutdown()

    asyncio.run(main())
    pid = int(marker.read_text())
    for _ in range(100):
        if not _alive(pid):
            break
        time.sleep(0.02)
    assert not _alive(pid)


def _slow_project(tmp_path, monkeypatch, project_id):
    """A project with one sample, and tools that never finish."""
    import gzip

    from app.models.schemas import ToolStatus
    from app.services.projects import create_project

    monkeypatch.setenv("READQRAFT_DATA_DIR", str(tmp_path / "projects"))
    monkeypatch.delenv("READQRAFT_ALLOW_MOCK_TOOLS", raising=False)
    root = create_project(project_id)
    with gzip.open(root / "raw" / "A.fastq.gz", "wt") as handle:
        handle.write("@r1\nACGT\n+\nII#I\n")
    slow = [sys.executable, "-c", "import time; time.sleep(60)"]
    tools = {name: ToolStatus(name=name, available=True, version="1.0", invocation=slow) for name in ["fastqc", "fastp", "multiqc", "cutadapt"]}
    monkeypatch.setattr(runner_module, "tools_by_name", lambda: tools)
    return root, tools


async def _until_a_tool_runs(manager, job_id):
    for _ in range(500):
        if job_id in manager.processes:
            break
        await asyncio.sleep(0.02)
    assert job_id in manager.processes, manager.jobs[job_id].events


# REA-V1-04 / REA-R1-35
def test_the_app_stops_a_running_job_when_it_quits(tmp_path, monkeypatch):
    _slow_project(tmp_path, monkeypatch, "rq_quit")

    async def main():
        async with lifespan(app):
            job_manager.create_job("job_quit", "rq_quit", RunOptions())
            await _until_a_tool_runs(job_manager, "job_quit")
            proc = job_manager.processes["job_quit"]
        # Looked at here, because the end of the event loop would cancel the job as well.
        return job_manager.jobs["job_quit"].status, proc.returncode

    try:
        status, returncode = asyncio.run(main())
    finally:
        job_manager.forget("job_quit")
    assert status == "cancelled" and returncode is not None


# REA-V1-04 / REA-R1-30
def test_the_backend_answers_while_a_run_looks_up_the_tools(tmp_path, monkeypatch):
    _, tools = _slow_project(tmp_path, monkeypatch, "rq_lookup")
    looking, answered = threading.Event(), threading.Event()
    waited = []

    def lookup():
        looking.set()
        # Only the event loop can end this wait, and it cannot if the lookup is holding it.
        waited.append(answered.wait(timeout=5))
        return tools

    monkeypatch.setattr(runner_module, "tools_by_name", lookup)

    async def main():
        manager = JobManager()
        manager.create_job("job", "rq_lookup", RunOptions())
        while not looking.is_set():
            await asyncio.sleep(0.01)
        answered.set()
        await _until_a_tool_runs(manager, "job")
        manager.cancel("job")
        await manager.tasks["job"]

    asyncio.run(main())
    assert waited == [True]


def test_a_cancelled_run_keeps_its_progress_and_its_record(tmp_path, monkeypatch):
    """REA-R1-26 / REA-R1-32."""
    import json

    from app.services.projects import read_project_state

    root, _ = _slow_project(tmp_path, monkeypatch, "rq_cancel")

    async def main():
        manager = JobManager()
        manager.create_job("job", "rq_cancel", RunOptions())
        await _until_a_tool_runs(manager, "job")
        assert manager.active_job("rq_cancel") is not None
        manager.cancel("job")
        manager.cancel("job")  # a second click changes nothing
        await manager.tasks["job"]
        assert manager.active_job("rq_cancel") is None
        return manager.jobs["job"].events

    events = asyncio.run(main())
    assert events[-1].status == "cancelled" and events[-1].progress == 22
    assert read_project_state("rq_cancel")["status"] == "cancelled"
    assert json.loads((root / "logs" / "commands.json").read_text())[0]["cancelled"] is True
    assert "# cancelled before it finished:" in (root / "reproducibility" / "commands.txt").read_text()


# REA-R1-38
def test_the_token_is_not_logged(monkeypatch):
    from app import serve

    seen = {}
    monkeypatch.setattr(serve.uvicorn, "run", lambda app, **kwargs: seen.update(kwargs))
    monkeypatch.setattr(sys, "argv", ["serve"])
    serve.main()
    assert seen["access_log"] is False


# REA-R1-30
def test_tools_are_probed_side_by_side(monkeypatch):
    from app.models.schemas import ToolStatus
    from app.services import tools

    def slow(name):
        time.sleep(0.2)
        return ToolStatus(name=name, available=True)

    monkeypatch.setattr(tools, "check_tool", slow)
    started = time.perf_counter()
    assert [tool.name for tool in tools.check_tools()] == list(tools.TOOL_VERSION_ARGS)
    assert time.perf_counter() - started < 0.6
