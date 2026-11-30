"""HTTPS endpoint that receives Apple Health exports.

The iPhone Health Auto Export app POSTs each metrics export to /ingest as a
multipart body. We strip the MIME envelope and write the inner CSV to disk.

A second automation (data type "Workouts", format JSON) POSTs to
/ingest/workouts; the workout list is written to ``workouts_*.json`` with GPS
routes dropped. /ingest also recognises a Workouts JSON body, so pointing the
workouts automation at the old URL works too.
"""
import json
import os
import pathlib
from datetime import datetime

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request

load_dotenv(os.environ.get("DOTENV_PATH", "/opt/health/.env"))

TOKEN = os.getenv("HEALTH_TOKEN")
DATA_DIR = pathlib.Path(os.getenv("DATA_DIR", "/opt/health/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI()


@app.get("/health")
def health_check():
    return {"status": "ok"}


def extract_csv(body: bytes) -> bytes:
    """Strip a multipart/form-data envelope when present.

    Health Auto Export sends data as multipart even though only one part is
    used. The CSV sits between the first blank line and the closing boundary
    (`--Boundary-...--`).
    """
    if body.startswith(b"--Boundary"):
        parts = body.split(b"\r\n\r\n", 1)
        if len(parts) == 2:
            csv_and_tail = parts[1]
            lines = csv_and_tail.rsplit(b"\r\n--", 1)
            return lines[0].strip()
    return body


def extract_workouts(body: bytes) -> list | None:
    """Return the ``workouts`` list of a Health Auto Export JSON body, else None."""
    payload = extract_csv(body).strip()
    if not payload.startswith(b"{"):
        return None
    try:
        doc = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    data = doc.get("data", doc)
    workouts = data.get("workouts") if isinstance(data, dict) else None
    return workouts if isinstance(workouts, list) else None


def save_workouts(workouts: list) -> dict:
    slim = [{k: v for k, v in w.items() if k != "route"} for w in workouts if isinstance(w, dict)]
    if not slim:
        return {"status": "empty", "workouts": 0}
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dest = DATA_DIR / f"workouts_{timestamp}.json"
    dest.write_text(json.dumps({"data": {"workouts": slim}}), encoding="utf-8")
    return {"status": "saved", "file": dest.name, "workouts": len(slim), "bytes": dest.stat().st_size}


def _authorize(authorization: str) -> None:
    if authorization != f"Bearer {TOKEN}":
        raise HTTPException(status_code=401, detail="Unauthorized")


@app.post("/ingest/workouts")
async def ingest_workouts(request: Request, authorization: str = Header(...)):
    _authorize(authorization)
    workouts = extract_workouts(await request.body())
    if workouts is None:
        raise HTTPException(status_code=400, detail="Expected Health Auto Export JSON with data.workouts")
    return save_workouts(workouts)


@app.post("/ingest")
async def ingest(request: Request, authorization: str = Header(...)):
    _authorize(authorization)

    body = await request.body()
    workouts = extract_workouts(body)
    if workouts is not None:
        return save_workouts(workouts)
    csv_data = extract_csv(body)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = DATA_DIR / f"health_{timestamp}.csv"
    dest.write_bytes(csv_data)

    return {"status": "saved", "file": dest.name, "bytes": len(csv_data)}
