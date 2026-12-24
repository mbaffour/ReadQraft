"""RQ-5: a filename collision must not wedge the project."""
from __future__ import annotations

import io

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.schemas import SampleStatus
from app.services.projects import plan_uploads, project_root
from app.services.samples import detect_samples


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("READQRAFT_DATA_DIR", str(tmp_path / "projects"))
    with TestClient(app) as test_client:
        yield test_client


def _files(names):
    return [("files", (name, io.BytesIO(b"@r\nACGT\n+\nIIII\n"), "application/gzip")) for name in names]


def test_plan_uploads_renames_instead_of_failing():
    plan, warnings = plan_uploads(["Ctrl_R1.fastq.gz", "Phage A_R1.fastq.gz", "Phage_A_R1.fastq.gz"], set())
    assert [name for _, name in plan] == ["Ctrl_R1.fastq.gz", "Phage_A_R1.fastq.gz", "Phage_A_copy2_R1.fastq.gz"]
    assert any("already in use" in warning for warning in warnings)


def test_plan_uploads_rejects_bad_extensions_before_writing():
    with pytest.raises(ValueError) as excinfo:
        plan_uploads(["notes.txt"], set())
    assert "Unsupported file extension" in str(excinfo.value)


def test_colliding_upload_does_not_wedge_the_project(client):
    project_id = client.post("/api/projects").json()["project_id"]
    response = client.post(
        f"/api/projects/{project_id}/files",
        files=_files(["Ctrl_R1.fastq.gz", "Phage A_R1.fastq.gz", "Phage_A_R1.fastq.gz"]),
    )
    assert response.status_code == 200
    payload = response.json()
    assert sorted(item["filename"] for item in payload["files"]) == [
        "Ctrl_R1.fastq.gz",
        "Phage_A_R1.fastq.gz",
        "Phage_A_copy2_R1.fastq.gz",
    ]
    assert any("already in use" in warning for warning in payload["warnings"])
    # project.json is written, so the project is usable.
    assert (project_root(project_id) / "project.json").exists()

    # A second upload of the same names still works.
    again = client.post(f"/api/projects/{project_id}/files", files=_files(["Ctrl_R1.fastq.gz"]))
    assert again.status_code == 200
    assert "Ctrl_copy2_R1.fastq.gz" in [item["filename"] for item in again.json()["files"]]


def test_rejected_batch_leaves_nothing_behind(client):
    project_id = client.post("/api/projects").json()["project_id"]
    response = client.post(
        f"/api/projects/{project_id}/files",
        files=_files(["Good_R1.fastq.gz", "notes.txt"]),
    )
    assert response.status_code == 400
    assert not list((project_root(project_id) / "raw").iterdir())


def test_project_can_be_deleted_for_recovery(client):
    project_id = client.post("/api/projects").json()["project_id"]
    client.post(f"/api/projects/{project_id}/files", files=_files(["Ctrl_R1.fastq.gz"]))
    assert client.delete(f"/api/projects/{project_id}").status_code == 200
    assert not project_root(project_id).exists()


def _saved(names, existing=()):
    return [final for _, final in plan_uploads(list(names), set(existing))[0]]


# REA-R1-17: tested on the plan, because only some disks ignore case.
def test_names_differing_only_by_case_do_not_overwrite_each_other():
    assert _saved(["sample.fastq.gz"], {"Sample.fastq.gz"}) == ["sample_copy2.fastq.gz"]
    assert _saved(["Sample.fastq.gz", "sample.fastq.gz"]) == ["Sample.fastq.gz", "sample_copy2.fastq.gz"]


def test_same_stem_with_another_extension_is_a_collision():
    """FastQC would write reads_fastqc.html for both."""
    assert _saved(["reads.fastq.gz", "reads.fq"]) == ["reads.fastq.gz", "reads_copy2.fq"]


# REA-R1-25
def test_the_same_single_end_name_twice_gives_two_single_end_samples():
    first = _saved(["reads.fastq.gz"])
    second = _saved(["reads.fastq.gz"], set(first))
    samples = detect_samples([*first, *second])
    assert [s.status for s in samples] == [SampleStatus.single, SampleStatus.single]


@pytest.mark.parametrize(
    "names",
    [
        ["Phage A_R1.fastq.gz", "Phage A_R2.fastq.gz", "Phage_A_R1.fastq.gz", "Phage_A_R2.fastq.gz"],
        ["Phage A_R1.fastq.gz", "Phage_A_R1.fastq.gz", "Phage_A_R2.fastq.gz", "Phage A_R2.fastq.gz"],
        ["Phage_A_R2.fastq.gz", "Phage A_R1.fastq.gz", "Phage A_R2.fastq.gz", "Phage_A_R1.fastq.gz"],
    ],
)
def test_renaming_never_pairs_mates_of_different_libraries(names):
    saved = dict(plan_uploads(names, set())[0])
    original = {final: name for name, final in saved.items()}
    samples = detect_samples(list(original))
    assert [s.status for s in samples] == [SampleStatus.paired] * 2
    for sample in samples:
        assert original[sample.r1_file].replace("_R1", "") == original[sample.r2_file].replace("_R2", "")


def test_a_space_in_only_one_mate_still_pairs():
    assert _saved(["Phage A_R1.fastq.gz", "Phage_A_R2.fastq.gz"]) == ["Phage_A_R1.fastq.gz", "Phage_A_R2.fastq.gz"]


# REA-R1-14
def test_r1_then_r2_becomes_one_pair(client):
    project_id = client.post("/api/projects").json()["project_id"]
    client.post(f"/api/projects/{project_id}/files", files=_files(["PhageA_R1.fastq.gz"]))
    payload = client.post(f"/api/projects/{project_id}/files", files=_files(["PhageA_R2.fastq.gz"])).json()
    assert [s["status"] for s in payload["samples"]] == ["paired-end"]
    assert [f["filename"] for f in payload["files"]] == ["PhageA_R1.fastq.gz", "PhageA_R2.fastq.gz"]
    # The page asks for the same list when it is reloaded.
    assert client.get(f"/api/projects/{project_id}/files").json()["samples"] == payload["samples"]


def test_stored_hash_is_the_hash_of_the_file(client):
    import hashlib

    project_id = client.post("/api/projects").json()["project_id"]
    info = client.post(f"/api/projects/{project_id}/files", files=_files(["a.fastq.gz"])).json()["files"][0]
    data = (project_root(project_id) / "raw" / "a.fastq.gz").read_bytes()
    assert info["sha256"] == hashlib.sha256(data).hexdigest() and info["size_bytes"] == len(data)


# REA-V1-02: the sample table shows the pairs that the run will use.
def test_the_sample_table_pairs_by_the_reads_when_the_names_leave_it_open(client):
    files = []
    for replicate in (1, 2):
        data = "".join(f"@rep{replicate}:{i}\nACGT\n+\nII#I\n" for i in range(4)).encode()
        files += [("files", (f"WT_R{replicate}_{mate}.fastq", data)) for mate in (1, 2)]
    samples = client.post("/api/projects/rq_reps/files", files=files).json()["samples"]
    assert [(s["sample_id"], s["r1_file"], s["r2_file"]) for s in samples] == [
        ("WT_R1", "WT_R1_1.fastq", "WT_R1_2.fastq"),
        ("WT_R2", "WT_R2_1.fastq", "WT_R2_2.fastq"),
    ]
    assert client.get("/api/projects/rq_reps/files").json()["samples"] == samples
