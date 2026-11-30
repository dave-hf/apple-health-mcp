"""Tests for the ingest service: CSV path unchanged, Workouts JSON stored."""
import importlib
import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from .conftest import FIXTURES, REPO_ROOT

AUTH = {"Authorization": "Bearer test-token"}


@pytest.fixture
def ingest(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HEALTH_TOKEN", "test-token")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    sys.path.insert(0, str(REPO_ROOT / "ingest"))
    try:
        main = importlib.reload(sys.modules["main"]) if "main" in sys.modules else importlib.import_module("main")
    finally:
        sys.path.remove(str(REPO_ROOT / "ingest"))
    return TestClient(main.app), tmp_path


def _multipart(payload: bytes, ctype: str) -> bytes:
    return (
        b"--Boundary-ABC\r\nContent-Disposition: form-data; name=\"file\"; filename=\"x\"\r\n"
        + f"Content-Type: {ctype}\r\n\r\n".encode()
        + payload
        + b"\r\n--Boundary-ABC--\r\n"
    )


def test_workouts_endpoint_stores_json_without_routes(ingest):
    client, data_dir = ingest
    body = (FIXTURES / "hae_workouts.json").read_bytes()
    r = client.post("/ingest/workouts", content=body, headers={**AUTH, "Content-Type": "application/json"})
    assert r.status_code == 200
    assert r.json()["workouts"] == 3
    [saved] = data_dir.glob("workouts_*.json")
    stored = json.loads(saved.read_text())["data"]["workouts"]
    assert len(stored) == 3
    assert all("route" not in w for w in stored)
    assert len(stored[2]["heartRateData"]) == 30
    assert not list(data_dir.glob("health_*.csv"))


def test_workouts_endpoint_accepts_multipart_envelope(ingest):
    client, data_dir = ingest
    body = _multipart((FIXTURES / "hae_workouts.json").read_bytes(), "application/json")
    r = client.post("/ingest/workouts", content=body, headers=AUTH)
    assert r.status_code == 200 and r.json()["workouts"] == 3


def test_workouts_json_posted_to_legacy_ingest_url_is_routed(ingest):
    client, data_dir = ingest
    r = client.post("/ingest", content=(FIXTURES / "hae_workouts.json").read_bytes(), headers=AUTH)
    assert r.status_code == 200
    assert len(list(data_dir.glob("workouts_*.json"))) == 1
    assert not list(data_dir.glob("health_*.csv"))


def test_csv_ingest_unchanged(ingest):
    client, data_dir = ingest
    csv = (FIXTURES / "sample_clean.csv").read_bytes()
    r = client.post("/ingest", content=_multipart(csv, "text/csv"), headers=AUTH)
    assert r.status_code == 200 and r.json()["status"] == "saved"
    [saved] = data_dir.glob("health_*.csv")
    assert saved.read_bytes() == csv.strip()


def test_auth_and_validation(ingest):
    client, data_dir = ingest
    body = (FIXTURES / "hae_workouts.json").read_bytes()
    assert client.post("/ingest/workouts", content=body, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.post("/ingest/workouts", content=b"Date/Time,x\n", headers=AUTH).status_code == 400
    r = client.post("/ingest/workouts", content=b'{"data": {"workouts": []}}', headers=AUTH)
    assert r.json() == {"status": "empty", "workouts": 0}
    assert not os.listdir(data_dir)
