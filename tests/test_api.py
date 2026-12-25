import gzip
import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.schemas import JobEvent, JobStatus
from app.pipeline.runner import job_manager
from app.services.projects import create_project, project_root


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("READQRAFT_DATA_DIR", str(tmp_path / "projects"))
    monkeypatch.delenv("READQRAFT_API_TOKEN", raising=False)
    with TestClient(app) as test_client:
        yield test_client


def test_health_endpoint():
    client = TestClient(app)
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["app"] == "ReadQraft"


# REA-R1-37
@pytest.mark.parametrize(
    "path", ["download", "results", "files", "reports/multiqc/x.html", "files/logs/x.json"]
)
def test_a_malformed_project_id_is_a_400(client, path):
    assert client.get(f"/api/projects/-bad/{path}").status_code == 400
    assert client.delete("/api/projects/-bad").status_code == 400


def test_unknown_project_files_is_a_404(client):
    assert client.get("/api/projects/rq_nothere/files").status_code == 404


# REA-R1-12 / REA-R1-13
def test_files_are_sent_as_downloads_and_reports_open_in_place(client):
    root = create_project("rq_files")
    (root / "reproducibility" / "methods.txt").write_text("text")
    (root / "trimmed" / "A.trimmed.fastq.gz").write_bytes(b"reads")
    (root / "multiqc" / "multiqc_report.html").write_text("<html>")
    for path, name in [("files/reproducibility/methods.txt", "methods.txt"), ("files/trimmed/A.trimmed.fastq.gz", "A.trimmed.fastq.gz")]:
        response = client.get(f"/api/projects/rq_files/{path}")
        assert response.status_code == 200
        assert response.headers["content-disposition"] == f'attachment; filename="{name}"'
    report = client.get("/api/projects/rq_files/reports/multiqc/multiqc_report.html")
    assert "content-disposition" not in report.headers
    # Raw reads and anything outside the project stay closed.
    assert client.get("/api/projects/rq_files/files/raw/A.fastq.gz").status_code == 400
    assert client.get("/api/projects/rq_files/files/trimmed/..%2f..%2fproject.json").status_code == 404


def test_trimmed_files_need_the_token(client, monkeypatch):
    monkeypatch.setenv("READQRAFT_API_TOKEN", "s3cret")
    url = "/api/projects/rq_files/files/trimmed/A.trimmed.fastq.gz"
    assert client.get(url).status_code == 401


# REA-R1-05: a run owns its project until it ends.
def test_a_project_with_a_running_job_cannot_be_changed(client):
    create_project("rq_busy")
    job_manager.jobs["job_busy"] = JobStatus(job_id="job_busy", project_id="rq_busy", status="running", progress=10, current_step="x")
    try:
        files = [("files", ("a.fastq.gz", b"x", "application/gzip"))]
        assert client.post("/api/projects/rq_busy/run", json={}).status_code == 409
        assert client.post("/api/projects/rq_busy/files", files=files).status_code == 409
        response = client.delete("/api/projects/rq_busy")
        assert response.status_code == 409 and "still running" in response.json()["detail"]
        assert project_root("rq_busy").exists()
    finally:
        job_manager.forget("job_busy")


# REA-R1-37: every client gets every event once.
def test_each_event_is_streamed_once_to_each_client(client):
    status = JobStatus(job_id="job_s", project_id="rq_s", status="complete", progress=100, current_step="Complete")
    for index, state in enumerate(["running", "running", "complete"]):
        status.events.append(JobEvent(job_id="job_s", status=state, step=str(index), message=str(index), progress=index))
    job_manager.jobs["job_s"] = status
    try:
        for _ in range(2):
            with client.stream("GET", "/api/jobs/job_s/events") as response:
                lines = [line for line in response.iter_lines() if line.startswith("data:")]
            assert [json.loads(line[5:])["step"] for line in lines] == ["0", "1", "2"]
    finally:
        job_manager.forget("job_s")


def test_a_live_run_streams_each_event_once(client, monkeypatch):
    monkeypatch.setenv("READQRAFT_ALLOW_MOCK_TOOLS", "1")
    project_id = client.post("/api/projects").json()["project_id"]
    data = gzip.compress(b"@r1\nACGT\n+\nII#I\n")
    client.post(f"/api/projects/{project_id}/files", files=[("files", ("A.fastq.gz", data, "application/gzip"))])
    job_id = client.post(f"/api/projects/{project_id}/run", json={}).json()["job_id"]
    with client.stream("GET", f"/api/jobs/{job_id}/events") as response:
        lines = [json.loads(line[5:]) for line in response.iter_lines() if line.startswith("data:")]
    assert lines[-1]["status"] == "complete"
    assert lines == client.get(f"/api/jobs/{job_id}").json()["events"]
