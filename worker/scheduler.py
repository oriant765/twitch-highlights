import os
import sys

import httpx
import psycopg
from huggingface_hub import batch_bucket_files

DATABASE_URL = os.getenv("DATABASE_URL", "")
WORKER_URL = os.getenv("WORKER_URL", "https://twitch-highlights-worker-production.up.railway.app").rstrip("/")
WORKER_API_SECRET = os.getenv("WORKER_API_SECRET", "")
HF_TOKEN = os.getenv("HF_TOKEN", "")
HF_BUCKET = os.getenv("HF_BUCKET", "oriant765/twitch-highlights-vods")


def bucket_path(uri):
    prefix = f"hf://buckets/{HF_BUCKET}/"
    if not uri or not uri.startswith(prefix):
        raise ValueError(f"Unexpected storage URI for configured bucket: {uri}")
    return uri[len(prefix):]


def delete_bucket_paths(paths):
    paths = sorted(set(path for path in paths if path))
    if paths:
        batch_bucket_files(HF_BUCKET, delete=paths, token=HF_TOKEN)


def cleanup_expired():
    """Delete source/intermediate files 3 hours after processing; keep final videos and segments for 2 days."""
    if not HF_TOKEN:
        raise RuntimeError("HF_TOKEN is required for storage retention cleanup")

    deleted_sources = 0
    deleted_outputs = 0
    deleted_segments = 0
    with psycopg.connect(DATABASE_URL, connect_timeout=10) as conn:
        conn.execute("""ALTER TABLE twitch_highlights.jobs
            ADD COLUMN IF NOT EXISTS streamer_name text,
            ADD COLUMN IF NOT EXISTS completed_at timestamptz,
            ADD COLUMN IF NOT EXISTS source_deleted_at timestamptz,
            ADD COLUMN IF NOT EXISTS output_deleted_at timestamptz""")
        conn.execute("""UPDATE twitch_highlights.jobs SET completed_at = updated_at
            WHERE status = 'completed' AND completed_at IS NULL""")
        source_jobs = conn.execute(
            """SELECT id, source_storage_uri FROM twitch_highlights.jobs
               WHERE status = 'completed'
                 AND source_storage_uri IS NOT NULL
                 AND source_deleted_at IS NULL
                 AND COALESCE(completed_at, updated_at) <= now() - interval '3 hours'
               ORDER BY COALESCE(completed_at, updated_at)
               LIMIT 50"""
        ).fetchall()

        for job_id, source_uri in source_jobs:
            job_id = str(job_id)
            assets = conn.execute(
                """SELECT storage_uri FROM twitch_highlights.assets
                   WHERE job_id = %s AND asset_type <> 'final_video'""",
                (job_id,)
            ).fetchall()
            chunks = conn.execute(
                """SELECT storage_uri FROM twitch_highlights.transcription_chunks
                   WHERE job_id = %s AND storage_uri IS NOT NULL""",
                (job_id,)
            ).fetchall()
            paths = [bucket_path(source_uri)]
            paths.extend(bucket_path(row[0]) for row in assets if row[0])
            paths.extend(bucket_path(row[0]) for row in chunks if row[0])
            delete_bucket_paths(paths)

            conn.execute(
                """UPDATE twitch_highlights.jobs
                   SET source_storage_uri = NULL, source_deleted_at = now()
                   WHERE id = %s""",
                (job_id,)
            )
            conn.execute(
                "DELETE FROM twitch_highlights.assets WHERE job_id = %s AND asset_type <> 'final_video'",
                (job_id,)
            )
            # Keep completed transcription rows intact for project history.
            # storage_uri is NOT NULL; the referenced source audio object is deleted above.
            deleted_sources += 1

        # Segment files have their own 2-day lifetime, independent of source cleanup.
        # Create the table defensively so the scheduler can run before the segment
        # worker has initialized its schema on a fresh environment.
        conn.execute("""CREATE TABLE IF NOT EXISTS twitch_highlights.segment_jobs (
            id uuid PRIMARY KEY,
            source_job_id uuid NOT NULL REFERENCES twitch_highlights.jobs(id) ON DELETE CASCADE,
            status text NOT NULL DEFAULT 'queued',
            segments jsonb NOT NULL DEFAULT '[]'::jsonb,
            error_message text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )""")
        segment_jobs = conn.execute(
            """SELECT id, segments FROM twitch_highlights.segment_jobs
               WHERE status = 'completed'
                 AND updated_at <= now() - interval '2 days'
               ORDER BY updated_at
               LIMIT 50"""
        ).fetchall()

        deleted_segments = 0
        for segment_job_id, segments in segment_jobs:
            paths = []
            for segment in (segments or []):
                uri = segment.get("storage_uri") if isinstance(segment, dict) else None
                if uri:
                    paths.append(bucket_path(uri))
            delete_bucket_paths(paths)
            conn.execute(
                """UPDATE twitch_highlights.segment_jobs
                   SET status = 'expired', segments = '[]'::jsonb,
                       error_message = 'Срок хранения сегментов истёк (2 дня).',
                       updated_at = now()
                   WHERE id = %s""",
                (segment_job_id,)
            )
            deleted_segments += 1

        output_jobs = conn.execute(
            """SELECT id, output_storage_uri FROM twitch_highlights.jobs
               WHERE status = 'completed'
                 AND output_storage_uri IS NOT NULL
                 AND output_deleted_at IS NULL
                 AND COALESCE(completed_at, updated_at) <= now() - interval '2 days'
               ORDER BY COALESCE(completed_at, updated_at)
               LIMIT 50"""
        ).fetchall()

        for job_id, output_uri in output_jobs:
            job_id = str(job_id)
            delete_bucket_paths([bucket_path(output_uri)])
            conn.execute(
                """UPDATE twitch_highlights.jobs
                   SET output_storage_uri = NULL, output_deleted_at = now()
                   WHERE id = %s""",
                (job_id,)
            )
            conn.execute(
                "DELETE FROM twitch_highlights.assets WHERE job_id = %s AND asset_type = 'final_video'",
                (job_id,)
            )
            deleted_outputs += 1

    print(f"Retention cleanup (source: 3h, highlights/segments: 2d): source/intermediate folders removed={deleted_sources}, final videos removed={deleted_outputs}, segment jobs expired={deleted_segments}")
    return deleted_sources, deleted_outputs, deleted_segments


def main():
    if not DATABASE_URL or not WORKER_API_SECRET:
        raise RuntimeError("DATABASE_URL and WORKER_API_SECRET are required")

    cleanup_expired()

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
