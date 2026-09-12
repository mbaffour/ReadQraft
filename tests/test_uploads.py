"""RQ-5: a filename collision must not wedge the project."""
from __future__ import annotations

import io

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.projects import plan_uploads, project_root


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("READQRAFT_DATA_DIR", str(tmp_path / "projects"))
    with TestClient(app) as test_client:
        yield test_client


def _files(names):
    return [("files", (name, io.BytesIO(b"@r\nACGT\n+\nIIII\n"), "application/gzip")) for name in names]


def test_plan_uploads_renames_instead_of_failing():
    plan, warnings = plan_uploads(["Ctrl_R1.fastq.gz", "Phage A_R1.fastq.gz", "Phage_A_R1.fastq.gz"], set())
    assert [name for _, name in plan] == ["Ctrl_R1.fastq.gz", "Phage_A_R1.fastq.gz", "Phage_A_R1_1.fastq.gz"]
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
        "Phage_A_R1_1.fastq.gz",
    ]
    assert any("already in use" in warning for warning in payload["warnings"])
    # project.json is written, so the project is usable.
    assert (project_root(project_id) / "project.json").exists()

    # A second upload of the same names still works.
    again = client.post(f"/api/projects/{project_id}/files", files=_files(["Ctrl_R1.fastq.gz"]))
    assert again.status_code == 200
    assert again.json()["files"][0]["filename"] == "Ctrl_R1_1.fastq.gz"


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
