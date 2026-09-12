"""RQ-24: the local API requires a per-launch token and no longer trusts `null`."""
from __future__ import annotations

import io

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("READQRAFT_DATA_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("READQRAFT_API_TOKEN", "s3cret-token")
    with TestClient(app) as test_client:
        yield test_client


def test_health_stays_open(client):
    assert client.get("/api/health").status_code == 200


def test_api_requires_the_token(client):
    assert client.post("/api/projects").status_code == 401
    assert client.get("/api/tools").status_code == 401


def test_multipart_upload_cannot_bypass_the_token(client):
    """POST .../files is a CORS-simple request, so it needs the token too."""
    response = client.post(
        "/api/projects/rq_abc/files",
        files=[("files", ("x_R1.fastq.gz", io.BytesIO(b"@r\nA\n+\nI\n"), "application/gzip"))],
    )
    assert response.status_code == 401


def test_header_token_is_accepted(client):
    response = client.post("/api/projects", headers={"X-ReadQraft-Token": "s3cret-token"})
    assert response.status_code == 200


def test_query_token_is_accepted_for_streams_and_downloads(client):
    assert client.get("/api/tools?token=s3cret-token").status_code == 200


def test_wrong_token_is_rejected(client):
    assert client.get("/api/tools", headers={"X-ReadQraft-Token": "nope"}).status_code == 401


def test_no_token_configured_keeps_dev_mode_working(tmp_path, monkeypatch):
    monkeypatch.setenv("READQRAFT_DATA_DIR", str(tmp_path / "projects"))
    monkeypatch.delenv("READQRAFT_API_TOKEN", raising=False)
    with TestClient(app) as test_client:
        assert test_client.get("/api/tools").status_code == 200


def test_null_origin_is_not_allowed(tmp_path, monkeypatch):
    monkeypatch.setenv("READQRAFT_DATA_DIR", str(tmp_path / "projects"))
    monkeypatch.delenv("READQRAFT_API_TOKEN", raising=False)
    with TestClient(app) as test_client:
        response = test_client.get("/api/health", headers={"Origin": "null"})
        assert "access-control-allow-origin" not in {key.lower() for key in response.headers}
