import os
import sys

import httpx
import psycopg

DATABASE_URL = os.getenv("DATABASE_URL", "")
WORKER_URL = os.getenv("WORKER_URL", "https://twitch-highlights-worker-production.up.railway.app").rstrip("/")
WORKER_API_SECRET = os.getenv("WORKER_API_SECRET", "")


def main():
    if not DATABASE_URL or not WORKER_API_SECRET:
        raise RuntimeError("DATABASE_URL and WORKER_API_SECRET are required")
    with psycopg.connect(DATABASE_URL, connect_timeout=10) as conn:
        due = conn.execute(
            """SELECT EXISTS (
                 SELECT 1 FROM twitch_highlights.jobs
                 WHERE status = 'waiting_transcription'
                   AND transcription_next_at IS NOT NULL
                   AND transcription_next_at <= now()
               )"""
        ).fetchone()[0]
    if not due:
        print("No Groq transcription jobs are due; worker remains asleep.")
        return
    response = httpx.post(
        f"{WORKER_URL}/internal/resume-due",
        headers={"x-worker-secret": WORKER_API_SECRET},
        timeout=30
    )
    response.raise_for_status()
    print(f"Triggered worker resume: {response.text}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Scheduler failed: {exc}", file=sys.stderr)
        raise
