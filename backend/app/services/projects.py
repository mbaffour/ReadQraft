from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from pathlib import Path

from fastapi import UploadFile

from app.config import data_root
from app.models.schemas import UploadedFileInfo
from app.security import (
    ensure_within_directory,
    is_fastq_filename,
    sanitize_filename,
    validate_project_id,
)
from app.services.samples import split_fastq_suffix, split_mate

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


GENERATED_DIRS = [folder for folder in PROJECT_DIRS if folder != "raw"]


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


def raw_fastq_names(root: Path) -> list[str]:
    """Every read file in the project, whichever upload it arrived in."""
    raw = root / "raw"
    if not raw.exists():
        return []
    return sorted(path.name for path in raw.iterdir() if path.is_file() and is_fastq_filename(path.name))


def _taken_key(name: str) -> str:
    # Case is ignored because macOS and Windows disks ignore it: writing
    # sample.fastq.gz there replaces Sample.fastq.gz (REA-R1-17). The extension is
    # ignored because FastQC names its report after the stem alone.
    return split_fastq_suffix(name)[0].casefold()


def _name_parts(name: str) -> tuple[str, str, str, str]:
    """(before the mate marker, marker, after it, extension)."""
    stem, suffix = split_fastq_suffix(name)
    before, marker, after = split_mate(stem) or (stem, "", "")
    return before, marker, after, suffix


def _copy_name(name: str, copy: int) -> str:
    """name, or a copy of it whose suffix cannot be read as a mate marker.

    reads_1.fastq.gz used to be the second reads.fastq.gz, and was then taken for
    R1 of "reads" (REA-R1-25).
    """
    if copy == 1:
        return name
    before, marker, after, suffix = _name_parts(name)
    if not marker:
        return f"{before}_copy{copy}{suffix}"
    separator = before[-1] if before[-1] in "._-" else ""
    return f"{before.rstrip('._-')}_copy{copy}{separator or '_'}{marker}{after}{suffix}"


def plan_uploads(filenames: list[str], existing: set[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """Resolve the whole batch before a single byte is written (RQ-5).

    Sanitisation maps 'Phage A_R1.fastq.gz' and 'Phage_A_R1.fastq.gz' onto the
    same name. Rather than failing half-way through - which used to leave files
    on disk, no project.json, and a project that could never be uploaded to
    again - collisions are resolved up front by renaming, and the user is told.
    The two mates of a renamed library always get the same new name.
    """
    originals = [original or "upload.fastq.gz" for original in filenames]
    safe_names = [sanitize_filename(original) for original in originals]
    for safe_name in safe_names:
        if not is_fastq_filename(safe_name):
            raise ValueError(
                f"Unsupported file extension: {safe_name}. "
                "ReadQraft accepts .fastq, .fq, .fastq.gz and .fq.gz files."
            )

    def library(name: str) -> tuple[str, str]:
        before, _, after, _ = _name_parts(name)
        return before.casefold(), after.casefold()

    # Files whose sanitised names are one library are planned together, unless two
    # of them want the same name; then each original library is planned by itself.
    by_library: dict[tuple[str, str], list[int]] = {}
    for index, safe_name in enumerate(safe_names):
        by_library.setdefault(library(safe_name), []).append(index)
    units: list[list[int]] = []
    for members in by_library.values():
        keys = [_taken_key(safe_names[index]) for index in members]
        if len(set(keys)) == len(keys):
            units.append(members)
            continue
        separate: dict[object, list[int]] = {}
        for index in members:
            before, _, after, suffix = _name_parts(Path(originals[index]).name)
            key: object = (before, after, suffix.casefold())
            unit = separate.setdefault(key, [])
            if _taken_key(safe_names[index]) in {_taken_key(safe_names[other]) for other in unit}:
                separate[index] = [index]
            else:
                unit.append(index)
        units.extend(separate.values())

    taken = {_taken_key(name) for name in existing}
    final: dict[int, str] = {}
    for unit in sorted(units, key=min):
        for copy in range(1, 1000):
            names = {index: _copy_name(safe_names[index], copy) for index in unit}
            if not any(_taken_key(name) in taken for name in names.values()):
                break
        else:
            raise ValueError(f"Too many files named {safe_names[unit[0]]}. Rename the file and try again.")
        final.update(names)
        taken.update(_taken_key(name) for name in names.values())

    warnings: list[str] = []
    for index, original in enumerate(originals):
        if final[index] != safe_names[index]:
            warnings.append(
                f"{original} was saved as {final[index]}: the name {safe_names[index]} was already in use "
                "in this project (capital letters and the file extension are ignored). "
                "Remove the files and start over if that is not what you wanted."
            )
        elif final[index] != original:
            warnings.append(f"{original} was saved as {final[index]}.")
    return [(original, final[index]) for index, original in enumerate(originals)], warnings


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
            # Hashed while it is copied: a second read of a multi-GB file is slow.
            digest = hashlib.sha256()
            with destination.open("wb") as out:
                while chunk := await upload.read(1024 * 1024):
                    size += len(chunk)
                    out.write(chunk)
                    digest.update(chunk)
            if size == 0:
                warnings.append(f"{final_name} is empty.")
            uploaded.append(UploadedFileInfo(filename=final_name, size_bytes=size, sha256=digest.hexdigest()))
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


def project_files(project_id: str) -> list[UploadedFileInfo]:
    """The recorded size and hash of every uploaded file still in the project."""
    present = set(raw_fastq_names(project_root(project_id)))
    recorded = {item["filename"]: item for item in read_project_state(project_id).get("files", [])}
    return [UploadedFileInfo(**recorded[name]) for name in sorted(present) if name in recorded]


def clear_generated_outputs(root: Path) -> None:
    """Remove everything an earlier run wrote. The uploaded reads are kept.

    Leftovers used to be reported as part of the new run: another engine's read
    counts, reports of samples that are no longer there (REA-R1-05).
    """
    try:
        for folder in GENERATED_DIRS:
            path = ensure_within_directory(root, root / folder)
            if path.exists():
                shutil.rmtree(path)
            path.mkdir()
        (root / "reproducibility.zip").unlink(missing_ok=True)
    except OSError as exc:
        raise RuntimeError(
            f"The files of the previous run could not be removed ({exc}). Close any report that is still open and run again."
        ) from exc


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
