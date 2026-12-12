import os, re, uuid
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, HttpUrl, Field

app = FastAPI(title="Oriant Twitch Highlights Worker", version="0.1.0")
WORKER_API_SECRET = os.getenv("WORKER_API_SECRET", "")

class JobRequest(BaseModel):
    vod_url: HttpUrl
    target_percent: int = Field(ge=20, le=30)
    quality: str = "1080p"

@app.get("/health")
def health():
    return {"ok": True, "service": "twitch-highlights-worker", "pipeline": "scaffold"}

@app.post("/jobs", status_code=503)
def create_job(payload: JobRequest, x_worker_secret: str = Header(default="")):
    if not WORKER_API_SECRET or x_worker_secret != WORKER_API_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")
    # Deliberately fail closed until the download, highlight-selection and HF storage
    # credentials are configured. Do not claim a job has started when it has not.
    raise HTTPException(
        status_code=503,
        detail="Video processing is not configured yet. Add Twitch access and Hugging Face storage before accepting jobs."
    )
