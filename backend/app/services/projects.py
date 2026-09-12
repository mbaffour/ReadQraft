from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path

from fastapi import UploadFile

from app.config import data_root
from app.models.schemas import UploadedFileInfo
from app.security import (
    FASTQ_EXTENSIONS,
    ensure_within_directory,
    is_fastq_filename,
    sanitize_filename,
    validate_project_id,
)
from app.utils.checksums import sha256_file

PROJECT_DIRS = [
    "raw",
    "qc_raw",
    "trimmed",
    "qc_trimmed",
    "multiqc",
    "logs",
    "reports",
    "reproducibility",
]


def new_project_id() -> str:
    return f"rq_{uuid.uuid4().hex[:12]}"


def project_root(project_id: str) -> Path:
    validate_project_id(project_id)
    root = data_root() / project_id
    return ensure_within_directory(data_root(), root)


def create_project(project_id: str | None = None) -> Path:
    pid = validate_project_id(project_id or new_project_id())
    root = project_root(pid)
    root.mkdir(parents=True, exist_ok=True)
    for folder in PROJECT_DIRS:
        (root / folder).mkdir(exist_ok=True)
    return root


def _split_extension(name: str) -> tuple[str, str]:
    lower = name.lower()
    for ext in sorted(FASTQ_EXTENSIONS, key=len, reverse=True):
        if lower.endswith(ext):
            return name[: -len(ext)], name[-len(ext) :]
    return name, ""


def _unique_name(name: str, taken: set[str]) -> str:
    """Return ``name`` or, if it is taken, ``name`` with a _1/_2/... suffix."""
    if name not in taken:
        return name
    stem, ext = _split_extension(name)
    for index in range(1, 1000):
        candidate = f"{stem}_{index}{ext}"
        if candidate not in taken:
            return candidate
    raise ValueError(f"Too many files named {name}. Rename the file and try again.")


def plan_uploads(filenames: list[str], existing: set[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """Resolve the whole batch before a single byte is written (RQ-5).

    Sanitisation maps 'Phage A_R1.fastq.gz' and 'Phage_A_R1.fastq.gz' onto the
    same name. Rather than failing half-way through - which used to leave files
    on disk, no project.json, and a project that could never be uploaded to
    again - collisions are resolved up front by renaming, and the user is told.
    """
    taken = set(existing)
    plan: list[tuple[str, str]] = []
    warnings: list[str] = []
    for original in filenames:
        safe_name = sanitize_filename(original or "upload.fastq.gz")
        if not is_fastq_filename(safe_name):
            raise ValueError(
                f"Unsupported file extension: {safe_name}. "
                "ReadQraft accepts .fastq, .fq, .fastq.gz and .fq.gz files."
            )
        final_name = _unique_name(safe_name, taken)
        if final_name != safe_name:
            warnings.append(
                f"{original} was saved as {final_name}: the name {safe_name} was already in use "
                "in this project. Remove the files and start over if that is not what you wanted."
            )
        elif final_name != (original or ""):
            warnings.append(f"{original} was saved as {final_name}.")
        taken.add(final_name)
        plan.append((original or "upload.fastq.gz", final_name))
    return plan, warnings


async def save_uploads(project_id: str, files: list[UploadFile]) -> tuple[list[UploadedFileInfo], list[str]]:
    root = create_project(project_id)
    raw_dir = root / "raw"
    existing = {path.name for path in raw_dir.iterdir() if path.is_file()}
    # Validate and de-duplicate the whole batch first; this raises before any
    # file is written.
    plan, warnings = plan_uploads([upload.filename for upload in files], existing)

    uploaded: list[UploadedFileInfo] = []
    written: list[Path] = []
    try:
        for upload, (_, final_name) in zip(files, plan):
            destination = ensure_within_directory(raw_dir, raw_dir / final_name)
            written.append(destination)
            size = 0
            with destination.open("wb") as out:
                while chunk := await upload.read(1024 * 1024):
                    size += len(chunk)
                    out.write(chunk)
            if size == 0:
                warnings.append(f"{final_name} is empty.")
            # Hashing a multi-GB FASTQ must not block the event loop (RQ-10).
            checksum = await asyncio.to_thread(sha256_file, destination)
            uploaded.append(UploadedFileInfo(filename=final_name, size_bytes=size, sha256=checksum))
    except Exception:
        # Leave the project exactly as it was before this request.
        for path in written:
            path.unlink(missing_ok=True)
        raise

    state = read_project_state(project_id)
    state["project_id"] = project_id
    state["files"] = [*state.get("files", []), *[item.model_dump() for item in uploaded]]
    write_project_state(project_id, state)
    return uploaded, warnings


def write_project_state(project_id: str, state: dict) -> None:
    root = create_project(project_id)
    state_path = ensure_within_directory(root, root / "project.json")
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def read_project_state(project_id: str) -> dict:
    path = project_root(project_id) / "project.json"
    if not path.exists():
        return {"project_id": project_id}
    return json.loads(path.read_text(encoding="utf-8"))


def cleanup_project(project_id: str) -> None:
    root = project_root(project_id)
    if root.exists():
        shutil.rmtree(root)
