from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from app.config import APP_VERSION, mock_tools_enabled
from app.models.schemas import HealthResponse, ProjectResults, RunOptions, RunResponse, UploadResponse
from app.pipeline.runner import TERMINAL_STATUSES, job_manager, project_results
from app.security import ensure_within_directory, validate_project_id
from app.services.projects import (
    cleanup_project,
    create_project,
    project_files,
    project_root,
    raw_fastq_names,
    save_uploads,
)
from app.services.samples import detect_samples
from app.services.tools import check_tools

router = APIRouter(prefix="/api")

EVENT_POLL_SECONDS = 0.1


def _require_idle(project_id: str, action: str) -> None:
    """A run owns its project's files until it ends."""
    if job_manager.active_job(project_id):
        raise HTTPException(status_code=409, detail=f"An analysis is still running. Wait for it or cancel it, then {action}.")


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    return HealthResponse(version=APP_VERSION)


@router.get("/tools")
def tools() -> dict:
    items = check_tools()
    required_missing = [tool.name for tool in items if tool.required and not tool.available]
    return {
        "tools": [tool.model_dump() for tool in items],
        "required_missing": required_missing,
        "mock_mode": mock_tools_enabled(),
    }


@router.post("/projects")
def create_new_project() -> dict:
    project_id = f"rq_{uuid.uuid4().hex[:12]}"
    create_project(project_id)
    return {"project_id": project_id}


def _project_reads(project_id: str, warnings: list[str]) -> UploadResponse:
    # Samples are detected over the whole project, not the last batch, so adding
    # R1 and then R2 gives one pair (REA-R1-14).
    root = project_root(project_id)
    return UploadResponse(
        project_id=project_id,
        files=project_files(project_id),
        samples=detect_samples(raw_fastq_names(root), root / "raw"),
        warnings=warnings,
    )


@router.get("/projects/{project_id}/files", response_model=UploadResponse)
def list_files(project_id: str) -> UploadResponse:
    if not project_root(project_id).exists():
        raise HTTPException(status_code=404, detail="Project not found.")
    return _project_reads(project_id, [])


@router.post("/projects/{project_id}/files", response_model=UploadResponse)
async def upload_files(project_id: str, files: list[UploadFile] = File(...)) -> UploadResponse:
    try:
        validate_project_id(project_id)
        _require_idle(project_id, "add files")
        _, warnings = await save_uploads(project_id, files)
        return await asyncio.to_thread(_project_reads, project_id, warnings)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/projects/{project_id}/run", response_model=RunResponse)
async def run_project(project_id: str, options: RunOptions) -> RunResponse:
    try:
        validate_project_id(project_id)
        create_project(project_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _require_idle(project_id, "run again")
    job_id = f"job_{uuid.uuid4().hex[:12]}"
    job_manager.create_job(job_id, project_id, options)
    return RunResponse(job_id=job_id, project_id=project_id, status="queued")


@router.get("/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    status = job_manager.jobs.get(job_id)
    if not status:
        raise HTTPException(status_code=404, detail="Job not found.")
    return status.model_dump()


@router.get("/jobs/{job_id}/events")
async def job_events(job_id: str) -> StreamingResponse:
    if job_id not in job_manager.jobs:
        raise HTTPException(status_code=404, detail="Job not found.")

    async def event_stream():
        # Every client reads the job's own list by position, so an event is sent
        # once to each of them and a finished job is replayed and closed (RQ-28).
        sent = 0
        idle = 0.0
        while job_id in job_manager.jobs:
            events = job_manager.jobs[job_id].events
            while sent < len(events):
                event = events[sent]
                sent += 1
                idle = 0.0
                yield f"data: {event.model_dump_json()}\n\n"
                if event.status in TERMINAL_STATUSES:
                    return
            await asyncio.sleep(EVENT_POLL_SECONDS)
            idle += EVENT_POLL_SECONDS
            if idle >= 15:
                idle = 0.0
                yield "event: ping\ndata: {}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str) -> dict:
    if job_id not in job_manager.jobs:
        raise HTTPException(status_code=404, detail="Job not found.")
    job_manager.cancel(job_id)
    return {"status": "cancelling"}


@router.get("/projects/{project_id}/results", response_model=ProjectResults)
def results(project_id: str) -> dict:
    try:
        return project_results(project_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Project not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/projects/{project_id}/download")
def download_reproducibility(project_id: str) -> FileResponse:
    root = project_root(project_id)
    path = ensure_within_directory(root, root / "reproducibility.zip")
    if not path.exists():
        raise HTTPException(status_code=404, detail="Reproducibility ZIP is not available yet.")
    return FileResponse(path, filename=f"{project_id}_readqraft_reproducibility.zip")


@router.get("/projects/{project_id}/reports/{folder}/{filename}")
def report_file(project_id: str, folder: str, filename: str) -> FileResponse:
    if folder not in {"reports", "multiqc", "qc_raw", "qc_trimmed"}:
        raise HTTPException(status_code=400, detail="Unsupported report folder.")
    root = project_root(project_id)
    path = ensure_within_directory(root, root / folder / Path(filename).name)
    if not path.exists() or path.suffix.lower() != ".html":
        raise HTTPException(status_code=404, detail="Report not found.")
    return FileResponse(path, media_type="text/html")


@router.get("/projects/{project_id}/files/{folder}/{filename}")
def project_file(project_id: str, folder: str, filename: str) -> FileResponse:
    if folder not in {"reproducibility", "logs", "trimmed"}:
        raise HTTPException(status_code=400, detail="Unsupported file folder.")
    root = project_root(project_id)
    path = ensure_within_directory(root, root / folder / Path(filename).name)
    if not path.exists():
        raise HTTPException(status_code=404, detail="File not found.")
    # Sent as an attachment: a link that opens in place replaces the whole app.
    # Trimmed reads are sent as plain bytes so that no browser unpacks the .gz.
    media_type = "application/octet-stream" if folder == "trimmed" else None
    return FileResponse(path, filename=path.name, media_type=media_type)


@router.delete("/projects/{project_id}")
def cleanup(project_id: str) -> dict:
    _require_idle(project_id, "remove the files")
    cleanup_project(project_id)
    return {"status": "deleted"}
