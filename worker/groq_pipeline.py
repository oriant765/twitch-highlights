import json
import logging
import math
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx

logger = logging.getLogger("twitch-highlights-groq")

GROQ_MODEL = (os.getenv("GROQ_MODEL") or "").strip() or "whisper-large-v3-turbo"
GROQ_KEY_COOLDOWN_SECONDS = 110 * 60
MAX_FILE_BYTES = 24_000_000
HOURLY_AUDIO_BUDGET = 6600
DAILY_AUDIO_BUDGET = 27000
CHUNK_TARGET_SECONDS = 650
CHUNK_OVERLAP_SECONDS = 1.5
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"


def _configured_groq_keys():
    """Load primary and numbered Groq keys, plus an optional delimited key list."""
    configured = []
    grouped = os.getenv("GROQ_API_KEYS", "")
    if grouped:
        configured.extend(re.split(r"[,;\\s]+", grouped.strip()))

    primary = os.getenv("GROQ_API_KEY", "").strip()
    if primary:
        configured.append(primary)

    numbered = []
    for name, value in os.environ.items():
        match = re.fullmatch(r"GROQ_API_KEY_(\\d+)", name)
        if match and value.strip():
            numbered.append((int(match.group(1)), value.strip()))
    configured.extend(value for _, value in sorted(numbered))

    unique = []
    seen = set()
    for key in configured:
        key = key.strip()
        if key and key not in seen:
            seen.add(key)
            unique.append(key)
    return unique


def _groq_key_hash(key):
    import hashlib
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _get_groq_key_cooldowns(db_fn):
    with db_fn() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS twitch_highlights.groq_key_cooldowns (
                   key_hash TEXT PRIMARY KEY,
                   cooldown_until TIMESTAMPTZ NOT NULL,
                   updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
               )"""
        )
        rows = conn.execute(
            """SELECT key_hash, EXTRACT(EPOCH FROM cooldown_until)
               FROM twitch_highlights.groq_key_cooldowns
               WHERE cooldown_until > now()"""
        ).fetchall()
    return {row[0]: float(row[1]) for row in rows}


def _cooldown_groq_key(key, db_fn):
    key_hash = _groq_key_hash(key)
    with db_fn() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS twitch_highlights.groq_key_cooldowns (
                   key_hash TEXT PRIMARY KEY,
                   cooldown_until TIMESTAMPTZ NOT NULL,
                   updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
               )"""
        )
        conn.execute(
            """INSERT INTO twitch_highlights.groq_key_cooldowns
                   (key_hash, cooldown_until, updated_at)
               VALUES (%s, to_timestamp(%s), now())
               ON CONFLICT (key_hash) DO UPDATE
               SET cooldown_until = GREATEST(
                       twitch_highlights.groq_key_cooldowns.cooldown_until,
                       EXCLUDED.cooldown_until
                   ),
                   updated_at = now()""",
            (key_hash, time.time() + GROQ_KEY_COOLDOWN_SECONDS)
        )


def _silence_midpoints(source: Path):
    proc = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-i", str(source), "-vn",
            "-af", "silencedetect=noise=-32dB:d=0.45",
            "-f", "null", "-"
        ],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    starts = []
    points = []
    for line in proc.stderr.splitlines():
        start_match = re.search(r"silence_start:\s*([0-9.]+)", line)
        end_match = re.search(r"silence_end:\s*([0-9.]+)", line)
        if start_match:
            starts.append(float(start_match.group(1)))
        elif end_match and starts:
            start = starts.pop(0)
            end = float(end_match.group(1))
            if end - start >= 0.45:
                points.append((start + end) / 2)
    return points


def prepare_groq_chunks(job_id, source: Path, duration: int, folder: Path, db_fn, upload_fn):
    if not _configured_groq_keys():
        raise RuntimeError("Ключи Groq не настроены в Railway (GROQ_API_KEY, GROQ_API_KEY_2 и далее)")

    with db_fn() as conn:
        existing = conn.execute(
            "SELECT count(*) FROM twitch_highlights.transcription_chunks WHERE job_id = %s",
            (job_id,)
        ).fetchone()[0]
    if existing:
        return existing

    silence_points = _silence_midpoints(source)
    core_ranges = []
    core_start = 0.0
    while core_start < duration:
        target = min(float(duration), core_start + CHUNK_TARGET_SECONDS)
        if target >= duration:
            core_end = float(duration)
        else:
            candidates = [
                point for point in silence_points
                if core_start + CHUNK_TARGET_SECONDS - 35 <= point <= core_start + CHUNK_TARGET_SECONDS + 35
                and point > core_start + 300
                and point < duration
            ]
            core_end = min(candidates, key=lambda point: abs(point - target)) if candidates else target
        if core_end <= core_start:
            raise RuntimeError("Не удалось разделить аудио на фрагменты")
        core_ranges.append((core_start, core_end))
        core_start = core_end

    for index, (core_start, core_end) in enumerate(core_ranges, 1):
        audio_start = max(0.0, core_start - CHUNK_OVERLAP_SECONDS)
        audio_end = min(float(duration), core_end + CHUNK_OVERLAP_SECONDS)
        audio_path = folder / f"groq_chunk_{index:04d}.mp3"
        seconds = audio_end - audio_start
        command = [
            "ffmpeg", "-y", "-ss", f"{audio_start:.3f}", "-i", str(source),
            "-t", f"{seconds:.3f}", "-vn", "-ac", "1", "-ar", "16000",
            "-c:a", "libmp3lame", "-b:a", "48k", "-write_xing", "0",
            str(audio_path)
        ]
        proc = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode:
            raise RuntimeError((proc.stderr or "Не удалось подготовить аудиофрагмент")[-2500:])
        if audio_path.stat().st_size > MAX_FILE_BYTES:
            audio_path.unlink(missing_ok=True)
            raise RuntimeError(f"Аудиофрагмент {index} превышает ограничение 24 МБ")
        remote_uri = f"hf://buckets/{os.getenv('HF_BUCKET', 'oriant765/twitch-highlights-vods')}/{job_id}/audio/chunk_{index:04d}.mp3"
        upload_fn(audio_path, remote_uri)
        with db_fn() as conn:
            conn.execute(
                """INSERT INTO twitch_highlights.transcription_chunks
                   (job_id, chunk_index, start_seconds, end_seconds, storage_uri, status, file_size_bytes)
                   VALUES (%s, %s, %s, %s, %s, 'pending', %s)
                   ON CONFLICT (job_id, chunk_index) DO NOTHING""",
                (job_id, index, int(audio_start), int(math.ceil(audio_end)), remote_uri, audio_path.stat().st_size)
            )
        audio_path.unlink(missing_ok=True)

    return len(core_ranges)


def _quota_resume_time(events, allowed_usage, window_seconds):
    used = sum(int(row[1]) for row in events)
    if used <= allowed_usage:
        return None
    # Use batch windows: after the cap is reached, wait until one hour after
    # the last request so the previous batch has fully left the rolling window.
    if events:
        return events[-1][0].timestamp() + window_seconds
    return time.time() + window_seconds


def _reserve_audio(job_id, chunk_id, audio_seconds, db_fn):
    with db_fn() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(74190521)")
        hour_events = conn.execute(
            """SELECT requested_at, audio_seconds FROM twitch_highlights.groq_usage_events
               WHERE requested_at > now() - interval '1 hour' ORDER BY requested_at"""
        ).fetchall()
        day_events = conn.execute(
            """SELECT requested_at, audio_seconds FROM twitch_highlights.groq_usage_events
               WHERE requested_at > now() - interval '24 hours' ORDER BY requested_at"""
        ).fetchall()
        hour_used = sum(int(row[1]) for row in hour_events)
        day_used = sum(int(row[1]) for row in day_events)
        due_times = []
        if hour_used + audio_seconds > HOURLY_AUDIO_BUDGET:
            due = _quota_resume_time(hour_events, HOURLY_AUDIO_BUDGET - audio_seconds, 3600)
            due_times.append(due or time.time() + 3600)
        if day_used + audio_seconds > DAILY_AUDIO_BUDGET:
            due = _quota_resume_time(day_events, DAILY_AUDIO_BUDGET - audio_seconds, 86400)
            due_times.append(due or time.time() + 86400)
        if due_times:
            resume_at = max(due_times)
            conn.execute(
                """UPDATE twitch_highlights.jobs
                   SET status = 'waiting_transcription',
                       transcription_next_at = to_timestamp(%s),
                       updated_at = now()
                   WHERE id = %s""",
                (resume_at, job_id)
            )
            return False, resume_at

        conn.execute(
            """INSERT INTO twitch_highlights.groq_usage_events(chunk_id, audio_seconds)
               VALUES (%s, %s)""",
            (chunk_id, audio_seconds)
        )
        conn.execute(
            "UPDATE twitch_highlights.transcription_chunks SET status = 'processing' WHERE id = %s",
            (chunk_id,)
        )
        return True, None


def _call_groq(audio_path: Path, db_fn, key: str, key_index: int, key_count: int):
    """Transcribe one chunk with its assigned key; one in-flight request per key."""
    with audio_path.open("rb") as audio:
        response = httpx.post(
            GROQ_URL,
            headers={"Authorization": f"Bearer {key}"},
            data={
                "model": GROQ_MODEL,
                "response_format": "verbose_json",
                "temperature": "0",
                "timestamp_granularities[]": "segment"
            },
            files={"file": (audio_path.name, audio, "audio/mpeg")},
            timeout=900
        )

    if response.status_code == 429:
        _cooldown_groq_key(key, db_fn)
        logger.warning(
            "Groq key %s/%s reached a rate limit; its chunk will be retried after cooldown (%s minutes)",
            key_index, key_count, GROQ_KEY_COOLDOWN_SECONDS // 60
        )
        raise RuntimeError("GROQ_KEY_RATE_LIMIT")
    if response.status_code >= 400:
        raise RuntimeError(f"Groq API {response.status_code}: {response.text[:1500]}")
    logger.info("Groq transcription request succeeded with key %s/%s", key_index, key_count)
    return response.json()


def _transcribe_groq_chunk(row, key, key_index, key_count, folder, db_fn, download_fn):
    chunk_id, chunk_index, start_seconds, end_seconds, storage_uri, _status = row
    audio_path = folder / f"resume_chunk_{chunk_index:04d}.mp3"
    download_fn(storage_uri, audio_path)
    try:
        result = _call_groq(audio_path, db_fn, key, key_index, key_count)
        local_segments = result.get("segments") or []
        segments = []
        for segment in local_segments:
            text = (segment.get("text") or "").strip()
            if not text:
                continue
            segments.append({
                "start": float(start_seconds) + float(segment.get("start", 0)),
                "end": float(start_seconds) + float(segment.get("end", 0)),
                "text": text
            })
        if not segments:
            raise RuntimeError(f"Groq не вернул распознанную речь для фрагмента {chunk_index}")
        with db_fn() as conn:
            conn.execute(
                """UPDATE twitch_highlights.transcription_chunks
                   SET status = 'completed', transcript = %s::jsonb, transcribed_at = now()
                   WHERE id = %s""",
                (json.dumps(segments, ensure_ascii=False), chunk_id)
            )
        time.sleep(3.1)  # Preserve the existing per-key request pacing.
        return chunk_index, True
    except RuntimeError as exc:
        if str(exc) == "GROQ_KEY_RATE_LIMIT":
            with db_fn() as conn:
                conn.execute(
                    "UPDATE twitch_highlights.transcription_chunks SET status = 'pending' WHERE id = %s",
                    (chunk_id,)
                )
            return chunk_index, False
        raise
    finally:
        audio_path.unlink(missing_ok=True)


def transcribe_pending_chunks(job_id, folder: Path, db_fn, download_fn):
    keys = _configured_groq_keys()
    if not keys:
        raise RuntimeError("Ключи Groq не настроены в Railway (GROQ_API_KEY, GROQ_API_KEY_2 и далее)")

    while True:
        with db_fn() as conn:
            rows = conn.execute(
                """SELECT id, chunk_index, start_seconds, end_seconds, storage_uri, status
                   FROM twitch_highlights.transcription_chunks
                   WHERE job_id = %s AND status <> 'completed'
                   ORDER BY chunk_index LIMIT %s""",
                (job_id, len(keys))
            ).fetchall()
        if not rows:
            break

        cooldowns = _get_groq_key_cooldowns(db_fn)
        now = time.time()
        available = [
            (index, key) for index, key in enumerate(keys, 1)
            if cooldowns.get(_groq_key_hash(key), 0) <= now
        ]
        if not available:
            next_available = min(
                cooldowns.get(_groq_key_hash(key), now) for key in keys
            )
            resume_at = max(now + 1, next_available)
            with db_fn() as conn:
                conn.execute(
                    """UPDATE twitch_highlights.jobs
                       SET status = 'waiting_transcription',
                           transcription_next_at = to_timestamp(%s),
                           updated_at = now()
                       WHERE id = %s""",
                    (resume_at, job_id)
                )
            logger.info(
                "All %s Groq keys are cooling down; job %s will resume at %s",
                len(keys), job_id, resume_at
            )
            return None

        batch = []
        for row, (key_index, key) in zip(rows, available):
            chunk_id, chunk_index, start_seconds, end_seconds, _uri, _status = row
            audio_seconds = max(1, int(end_seconds - start_seconds))
            reserved, resume_at = _reserve_audio(job_id, chunk_id, audio_seconds, db_fn)
            if not reserved:
                logger.info("Job %s is waiting for Groq audio quota until %s", job_id, resume_at)
                break
            batch.append((row, key, key_index))

        if not batch:
            return None

        logger.info(
            "Groq batch starting: %s audio chunk(s) in parallel across %s available API key(s); %s chunk(s) remain queued",
            len(batch), len(available), max(0, len(rows) - len(batch))
        )
        completed_in_batch = 0
        rate_limited_in_batch = 0
        with ThreadPoolExecutor(
            max_workers=len(batch), thread_name_prefix="groq-key"
        ) as executor:
            futures = {
                executor.submit(
                    _transcribe_groq_chunk,
                    row, key, key_index, len(keys), folder, db_fn, download_fn
                ): row[1]
                for row, key, key_index in batch
            }
            errors = []
            for future in as_completed(futures):
                chunk_index = futures[future]
                try:
                    _chunk_index, succeeded = future.result()
                    if succeeded:
                        completed_in_batch += 1
                    else:
                        rate_limited_in_batch += 1
                except Exception as exc:
                    errors.append((chunk_index, exc))
            if errors:
                chunk_index, exc = errors[0]
                raise RuntimeError(
                    f"Ошибка распознавания Groq в аудиофрагменте {chunk_index}: {exc}"
                ) from exc

        logger.info(
            "Groq batch finished: %s completed, %s rate-limited and queued for retry",
            completed_in_batch, rate_limited_in_batch
        )
        # The next loop immediately uses any keys that remain available.
        # If every key was rate-limited, the cooldown check schedules a safe resume.

    with db_fn() as conn:
        rows = conn.execute(
            """SELECT transcript FROM twitch_highlights.transcription_chunks
               WHERE job_id = %s ORDER BY chunk_index""",
            (job_id,)
        ).fetchall()
        pending = conn.execute(
            """SELECT count(*) FROM twitch_highlights.transcription_chunks
               WHERE job_id = %s AND status <> 'completed'""",
            (job_id,)
        ).fetchone()[0]
        conn.execute(
            "UPDATE twitch_highlights.jobs SET transcription_next_at = NULL, updated_at = now() WHERE id = %s",
            (job_id,)
        )
    if pending:
        return None

    merged = []
    seen = set()
    for row in rows:
        for segment in (row[0] or []):
            normalized = re.sub(r"\W+", "", segment["text"].lower())
            key = (normalized, round(float(segment["start"]) / 2))
            if not normalized or key in seen:
                continue
            seen.add(key)
            merged.append(segment)
    merged.sort(key=lambda item: item["start"])
    return merged
