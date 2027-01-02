import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from google import genai
from google.genai import types

logger = logging.getLogger("twitch-highlights-gemini")
MODEL = (os.getenv("GEMINI_VIDEO_MODEL") or "").strip() or "gemini-3.8-flash"
CHUNK_SECONDS = 10 * 60
FRAME_INTERVAL_SECONDS = 5
FRAMES_PER_REQUEST = 30


def _run(cmd):
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout or "FFmpeg video preparation failed")[-3000:])


def _transcript_for_window(transcript, start, end):
    rows = []
    for segment in transcript:
        seg_start = float(segment.get("start", 0))
        seg_end = float(segment.get("end", seg_start))
        if seg_end < start or seg_start > end:
            continue
        text = re.sub(r"\s+", " ", str(segment.get("text", ""))).strip()
        if text:
            rows.append(f"[{max(0, int(seg_start - start))}s] {text}")
    joined = "\n".join(rows)
    return joined[:16000] or "No transcript available for this section."


def _make_video_chunk(source: Path, start: int, duration: int, output: Path):
    """Legacy helper retained for the separate montage-boundary analyzer."""
    _run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-ss", str(start), "-i", str(source), "-t", str(duration),
        "-map", "0:v:0", "-an",
        "-vf", "fps=1,scale=960:-2:force_original_aspect_ratio=decrease",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
        "-pix_fmt", "yuv420p", "-threads", "2", "-movflags", "+faststart",
        str(output)
    ])
    if not output.exists() or output.stat().st_size == 0:
        raise RuntimeError(f"Could not prepare boundary-analysis proxy at {start}s")


def _extract_frame_images(source: Path, start: int, duration: int, output_dir: Path):
    """Extract timestamped JPEG stills; Gemini receives images, never an MP4."""
    output_dir.mkdir(parents=True, exist_ok=True)
    pattern = output_dir / "frame_%06d.jpg"
    _run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-ss", str(start), "-i", str(source), "-t", str(duration),
        "-map", "0:v:0", "-an",
        "-vf", f"fps=1/{FRAME_INTERVAL_SECONDS},scale=768:-2:force_original_aspect_ratio=decrease",
        "-q:v", "5", "-threads", "2", str(pattern)
    ])
    frames = sorted(output_dir.glob("frame_*.jpg"))
    if not frames:
        raise RuntimeError(f"Could not extract Gemini image frames at {start}s")
    return frames


def _wait_for_file(client, uploaded):
    deadline = time.monotonic() + MAX_UPLOAD_WAIT_SECONDS
    current = uploaded
    while getattr(current, "state", None) is None or str(current.state).upper().split(".")[-1] != "ACTIVE":
        state = str(getattr(current, "state", "UNKNOWN"))
        if state.upper().split(".")[-1] == "FAILED":
            raise RuntimeError(f"Gemini rejected uploaded video: {getattr(current, 'error', None)}")
        if time.monotonic() >= deadline:
            raise RuntimeError("Timed out waiting for Gemini to process the uploaded video")
        time.sleep(5)
        current = client.files.get(name=uploaded.name)
    return current


def _parse_response(text):
    if not text:
        raise RuntimeError("Gemini returned an empty video analysis")
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Gemini returned invalid JSON: {cleaned[:1000]}") from exc
    # Gemini may return either the documented object shape
    # {"events": [...]} or the event array directly.
    if isinstance(data, list):
        events = data
    elif isinstance(data, dict):
        events = data.get("events", [])
    else:
        raise RuntimeError("Gemini response must be a JSON object or an events array")
    if not isinstance(events, list):
        raise RuntimeError("Gemini response does not contain an events array")
    # Ignore malformed entries rather than failing the entire VOD analysis.
    valid_events = [item for item in events if isinstance(item, dict)]
    if len(valid_events) != len(events):
        logger.warning("Gemini returned %s non-object event item(s); skipping them", len(events) - len(valid_events))
    return valid_events


class GeminiKeysExhausted(RuntimeError):
    """All configured Gemini API keys are temporarily rate-limited or unavailable."""


def _is_quota_error(exc):
    status = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    message = str(exc).lower()
    return status == 429 or any(marker in message for marker in (
        "429", "resource_exhausted", "resource exhausted", "quota exceeded",
        "requests per day", "rate limit"
    ))


def _is_transient_error(exc):
    status = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    message = str(exc).lower()
    return status in (500, 502, 503, 504) or any(marker in message for marker in (
        "500", "502", "503", "504", "temporarily unavailable",
        "internal server error", "service unavailable"
    ))

def _is_key_rejected(exc):
    """Whether the provider rejected this credential so the task should fail over."""
    status = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    message = str(exc).lower()
    return status in (401, 403) or any(marker in message for marker in (
        "api key not valid", "invalid api key", "api_key_invalid",
        "permission_denied", "permission denied", "unauthorized"
    ))


class GeminiKeyUnavailable(RuntimeError):
    """A key hit a temporary quota or service limit and needs a cooldown."""

    def __init__(self, key_index, reason, message):
        super().__init__(message)
        self.key_index = key_index
        self.reason = reason


def _analyze_chunk(client, key_index: int, key_count: int, source: Path,
                   chunk_start: int, chunk_duration: int, transcript,
                   temp_dir: Path, chunk_index: int):
    frame_dir = temp_dir / f"gemini_frames_{chunk_index:04d}"
    frames = _extract_frame_images(source, chunk_start, chunk_duration, frame_dir)
    transcript_context = _transcript_for_window(
        transcript, chunk_start, chunk_start + chunk_duration
    )
    all_events = []
    logger.info(
        "Gemini image chunk %s: extracted %s JPEG frames at %ss intervals; key slot %s/%s",
        chunk_index + 1, len(frames), FRAME_INTERVAL_SECONDS, key_index + 1, key_count
    )
    try:
        for batch_index in range(0, len(frames), FRAMES_PER_REQUEST):
            batch = frames[batch_index:batch_index + FRAMES_PER_REQUEST]
            timestamp_lines = []
            image_parts = []
            for frame_path in batch:
                frame_number = int(frame_path.stem.split("_")[-1]) - 1
                local_seconds = frame_number * FRAME_INTERVAL_SECONDS
                timestamp_lines.append(f"{frame_path.name}: {local_seconds}s")
                image_parts.append(types.Part.from_text(
                    text=f"Frame timestamp within this 10-minute section: {local_seconds} seconds."
                ))
                image_parts.append(types.Part.from_bytes(
                    data=frame_path.read_bytes(), mime_type="image/jpeg"
                ))
            prompt = f"""
You are an expert editor finding the best moments in a Minecraft gaming livestream.
You are receiving ONLY separate JPEG images, not a video. The images are in chronological
order. Each image is explicitly labelled with its timestamp relative to this 10-minute
section. The section begins at global VOD timestamp {chunk_start} seconds.

Frame timestamps in this request:
{chr(10).join(timestamp_lines)}

Use this transcript as supporting context, not as proof of what is visible:
<TRANSCRIPT>
{transcript_context}
</TRANSCRIPT>

Find concrete highlight-worthy events: Minecraft deaths and near-deaths, combat,
falls, explosions, creepers, rare discoveries, boss/dragon fights, victories,
failures, clutch plays, surprising game states, inventory/building milestones,
and meaningful streamer reactions if visible. Also find visually interesting
moments not mentioned in the transcript. Do not invent motion or events between
the supplied stills. Use the closest supplied frame timestamps to estimate when
each event begins and ends. Include enough lead-in and payoff to understand it.
Prefer distinct moments over duplicates. If uncertain, lower confidence.

Return only valid JSON:
{{
  "events": [
    {{
      "start_seconds": 0,
      "end_seconds": 45,
      "category": "death|combat|clutch|discovery|victory|failure|reaction|funny|other",
      "interest": 0,
      "confidence": 0.0,
      "description": "Specific explanation of what is visible and why it matters",
      "visual_cues": ["visible cue"]
    }}
  ]
}}
Interest is an integer from 0 to 10. Only include real candidate moments, not
ordinary uneventful gameplay. Timestamps must be relative to the full 10-minute
section, not to this smaller image batch.
"""
            for attempt in range(3):
                try:
                    response = client.models.generate_content(
                        model=MODEL,
                        contents=[prompt, *image_parts],
                        config=types.GenerateContentConfig(
                            temperature=0.2,
                            max_output_tokens=4096,
                            response_mime_type="application/json"
                        )
                    )
                    all_events.extend(_parse_response(response.text))
                    logger.info(
                        "Gemini image batch %s/%s for section %s completed (%s frames)",
                        batch_index // FRAMES_PER_REQUEST + 1,
                        (len(frames) + FRAMES_PER_REQUEST - 1) // FRAMES_PER_REQUEST,
                        chunk_index + 1, len(batch)
                    )
                    break
                except Exception as exc:
                    if _is_quota_error(exc):
                        raise GeminiKeyUnavailable(
                            key_index, "quota",
                            f"Gemini key slot {key_index + 1} reached its quota: {str(exc)[:1000]}"
                        ) from exc
                    if _is_key_rejected(exc):
                        raise GeminiKeyUnavailable(
                            key_index, "invalid_key",
                            f"Gemini key slot {key_index + 1} was rejected: {str(exc)[:1000]}"
                        ) from exc
                    if _is_transient_error(exc):
                        if attempt < 2:
                            delay = 10 * (attempt + 1)
                            logger.warning(
                                "Gemini temporary server error on image batch; retrying in %ss: %s",
                                delay, exc
                            )
                            time.sleep(delay)
                            continue
                        raise GeminiKeyUnavailable(
                            key_index, "transient",
                            f"Gemini key slot {key_index + 1} remains temporarily unavailable: {str(exc)[:1000]}"
                        ) from exc
                    raise
    finally:
        shutil.rmtree(frame_dir, ignore_errors=True)
    return all_events

def _configured_clients():
    keys = []
    raw_list = os.getenv("GEMINI_API_KEYS", "")
    for value in re.split(r"[,;\s]+", raw_list):
        value = value.strip()
        if value and value not in keys:
            keys.append(value)
    for name in ("GEMINI_API_KEY",) + tuple(f"GEMINI_API_KEY_{i}" for i in range(2, 21)):
        value = os.getenv(name, "").strip()
        if value and value not in keys:
            keys.append(value)
    if not keys:
        raise RuntimeError("At least one Gemini API key is required")
    logger.info("Configured %s Gemini API key(s) for automatic rotation", len(keys))
    return [genai.Client(api_key=key) for key in keys]

def analyze_video(source: Path, duration: int, transcript, folder: Path, progress_callback=None):
    clients = _configured_clients()
    events = []
    chunks = [
        (index, chunk_start, min(CHUNK_SECONDS, int(duration) - chunk_start))
        for index, chunk_start in enumerate(range(0, int(duration), CHUNK_SECONDS))
    ]
    chunk_count = len(chunks)
    if progress_callback:
        progress_callback(0, chunk_count)

    # Each key receives one video package per round. Wait for the whole
    # round to finish before assigning the next packages.
    pending = list(chunks)
    completed = 0
    cooldown_until = [0.0] * len(clients)
    cooldown_seconds = [60.0] * len(clients)

    with tempfile.TemporaryDirectory(prefix="gemini-video-") as temp:
        temp_dir = Path(temp)
        while pending:
            now = time.monotonic()
            available = [
                index for index, ready_at in enumerate(cooldown_until)
                if ready_at <= now
            ]

            if not available:
                wait_seconds = max(1.0, max(cooldown_until) - now)
                logger.warning(
                    "All %s Gemini API keys are cooling down; waiting %.0fs before retrying pending chunks",
                    len(clients), wait_seconds
                )
                if progress_callback:
                    progress_callback(completed, chunk_count)
                time.sleep(min(wait_seconds, 20.0))
                continue

            batch = []
            for key_index in available:
                if not pending:
                    break
                batch.append((pending.pop(0), key_index))

            logger.info(
                "Gemini batch starting: %s chunk(s) queued, %s key(s) currently available, %s chunk(s) waiting",
                len(batch), len(available), len(pending)
            )
            max_parallel = max(1, min(len(clients), int(os.getenv("GEMINI_MAX_PARALLEL", "3"))))
            with ThreadPoolExecutor(max_workers=min(len(batch), max_parallel), thread_name_prefix="gemini-key") as executor:
                futures = {
                    executor.submit(
                        _analyze_chunk,
                        clients[key_index], key_index, len(clients),
                        source, chunk_start, chunk_duration,
                        transcript, temp_dir, chunk_index
                    ): (chunk_index, chunk_start, chunk_duration, key_index)
                    for (chunk_index, chunk_start, chunk_duration), key_index in batch
                }
                for future in as_completed(futures):
                    chunk_index, chunk_start, chunk_duration, key_index = futures[future]
                    try:
                        chunk_events = future.result()
                    except GeminiKeyUnavailable as exc:
                        delay = cooldown_seconds[key_index]
                        cooldown_until[key_index] = time.monotonic() + delay
                        cooldown_seconds[key_index] = min(delay * 2.0, 3600.0)
                        pending.append((chunk_index, chunk_start, chunk_duration))
                        pending.sort(key=lambda item: item[0])
                        logger.warning(
                            "Gemini key slot %s/%s temporarily unavailable (%s); "
                            "its chunk is queued again and the key will be retried in %.0fs: %s",
                            key_index + 1, len(clients), exc.reason, delay, exc
                        )
                        continue

                    for item in chunk_events:
                        try:
                            local_start = max(0.0, float(item.get("start_seconds", 0)))
                            local_end = max(local_start + 1.0, float(item.get("end_seconds", local_start + 30)))
                            local_start = min(local_start, float(chunk_duration))
                            local_end = min(local_end, float(chunk_duration))
                            if local_end <= local_start:
                                continue
                            interest = max(0, min(10, int(item.get("interest", 0))))
                            confidence = max(0.0, min(1.0, float(item.get("confidence", 0.0))))
                            if interest < 4 or confidence < 0.25:
                                continue
                            events.append({
                                "timestamp": round(chunk_start + (local_start + local_end) / 2.0, 2),
                                "core_start": round(chunk_start + local_start, 2),
                                "core_end": round(min(duration, chunk_start + local_end), 2),
                                "start": round(chunk_start + max(0.0, local_start - 5), 2),
                                "end": round(min(duration, chunk_start + local_end + 12), 2),
                                "interest": interest,
                                "event_detected": True,
                                "category": str(item.get("category", "gameplay"))[:80],
                                "description": str(item.get("description", ""))[:500],
                                "confidence": confidence,
                                "visual_cues": [str(x)[:120] for x in item.get("visual_cues", [])[:8]]
                                if isinstance(item.get("visual_cues", []), list) else []
                            })
                        except (TypeError, ValueError):
                            logger.warning("Ignoring malformed Gemini event: %r", item)
                    completed += 1
                    cooldown_until[key_index] = 0.0
                    cooldown_seconds[key_index] = 60.0
                    logger.info(
                        "Gemini chunk %s/%s completed; %s/%s chunks finished",
                        chunk_index + 1, chunk_count, completed, chunk_count
                    )
                    if progress_callback:
                        progress_callback(completed, chunk_count)

    events.sort(key=lambda x: (x["timestamp"], -x["interest"]))
    deduplicated = []
    for event in events:
        # Keep separate moments even when they are only seconds apart.
        # This tiny tolerance is only for duplicate detections of the same instant.
        previous = next(
            (old for old in reversed(deduplicated)
             if abs(old["timestamp"] - event["timestamp"]) <= 2.0),
            None
        )
        if previous is None:
            deduplicated.append(event)
        elif event["interest"] * event["confidence"] > previous["interest"] * previous["confidence"]:
            deduplicated[deduplicated.index(previous)] = event

    return {
        "model": MODEL,
        "provider": "Google Gemini API",
        "sampling": {
            "analysis_mode": "timestamped_image_frames",
            "source_video_processed": True,
            "frame_interval_seconds": FRAME_INTERVAL_SECONDS,
            "frames_per_request": FRAMES_PER_REQUEST,
            "chunk_seconds": CHUNK_SECONDS,
            "chunks_analyzed": chunk_count,
            "approx_visual_samples": (int(duration) + FRAME_INTERVAL_SECONDS - 1) // FRAME_INTERVAL_SECONDS,
            "note": "Gemini received timestamped JPEG image frames in small batches; no MP4 was uploaded to Gemini."
        },
        "events": deduplicated
    }
