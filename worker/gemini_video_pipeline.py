import json
import logging
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from google import genai
from google.genai import types

logger = logging.getLogger("twitch-highlights-gemini")
MODEL = os.getenv("GEMINI_VIDEO_MODEL", "gemini-3.8-flash")
CHUNK_SECONDS = 10 * 60
VIDEO_FPS = 1
MAX_UPLOAD_WAIT_SECONDS = 20 * 60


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
    # A silent, 1-fps proxy keeps uploads small while giving Gemini a dense,
    # chronological visual stream instead of a handful of unrelated stills.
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
        raise RuntimeError(f"Could not prepare Gemini video chunk at {start}s")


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


def _analyze_chunk(clients, source: Path, chunk_start: int, chunk_duration: int,
                   transcript, temp_dir: Path, chunk_index: int):
    proxy = temp_dir / f"gemini_video_{chunk_index:04d}.mp4"
    _make_video_chunk(source, chunk_start, chunk_duration, proxy)
    transcript_context = _transcript_for_window(
        transcript, chunk_start, chunk_start + chunk_duration
    )
    prompt = f"""
You are an expert editor finding the best moments in a gaming livestream.
Analyze the ENTIRE attached video chronologically. The attached clip starts at
global VOD timestamp {chunk_start} seconds and is a silent visual proxy sampled
at 1 frame per second. Do not assume audio is present.

Use this transcript as supporting context, not as proof of what is visible:
<TRANSCRIPT>
{transcript_context}
</TRANSCRIPT>

Find concrete highlight-worthy events, including Minecraft deaths and near-deaths,
combat, kills, falls, explosions, creepers, rare discoveries, boss/dragon fights,
victories, failures, clutch plays, surprising game states, inventory/building
milestones, and meaningful streamer reactions if visible. Also find visually
interesting moments that are not mentioned in the transcript.

For each event, identify when the event begins and ends in seconds RELATIVE TO
THIS ATTACHED CLIP. Include enough lead-in and payoff to understand what happened.
Prefer distinct moments over many descriptions of the same event. Do not invent
events. If uncertain, lower confidence. Return only valid JSON:
{{
  "events": [
    {{
      "start_seconds": 0,
      "end_seconds": 45,
      "category": "death|combat|clutch|discovery|victory|failure|reaction|funny|other",
      "interest": 0,
      "confidence": 0.0,
      "description": "Specific explanation of what happens and why it matters",
      "visual_cues": ["visible cue"]
    }}
  ],
  "section_summary": "Brief summary of the section"
}}
Interest is an integer from 0 to 10. Only include real candidate moments; do not
fill the response with ordinary uneventful gameplay. Use precise timestamps.
"""
    last_error = None
    for key_index, client in enumerate(clients, 1):
        uploaded = None
        try:
            logger.info(
                "Gemini visual chunk %s using API key slot %s/%s",
                chunk_index + 1, key_index, len(clients)
            )
            uploaded = client.files.upload(
                file=proxy,
                config=types.UploadFileConfig(
                    mime_type="video/mp4",
                    display_name=f"oriant-twitch-highlights-{chunk_index + 1}"
                )
            )
            uploaded = _wait_for_file(client, uploaded)
            for attempt in range(3):
                try:
                    response = client.models.generate_content(
                        model=MODEL,
                        contents=[uploaded, prompt],
                        config=types.GenerateContentConfig(
                            temperature=0.2,
                            max_output_tokens=8192,
                            response_mime_type="application/json"
                        )
                    )
                    return _parse_response(response.text)
                except Exception as exc:
                    last_error = exc
                    if _is_quota_error(exc):
                        logger.warning("Gemini key slot %s reached its quota; switching key", key_index)
                        break
                    if _is_transient_error(exc):
                        if attempt < 2:
                            delay = 10 * (attempt + 1)
                            logger.warning(
                                "Gemini temporary server error on key slot %s; retrying in %ss: %s",
                                key_index, delay, exc
                            )
                            time.sleep(delay)
                            continue
                        logger.warning("Gemini key slot %s remains unavailable; switching key", key_index)
                        break
                    raise
        except Exception as exc:
            last_error = exc
            if _is_quota_error(exc):
                logger.warning("Gemini upload/key slot %s reached quota; switching key", key_index)
            elif _is_transient_error(exc):
                logger.warning("Gemini key slot %s temporarily unavailable: %s", key_index, exc)
            else:
                raise
        finally:
            if uploaded is not None:
                try:
                    client.files.delete(name=uploaded.name)
                except Exception:
                    logger.warning("Could not delete temporary Gemini file %s", uploaded.name, exc_info=True)
    try:
        proxy.unlink(missing_ok=True)
    except OSError:
        pass
    raise GeminiKeysExhausted(
        f"All {len(clients)} Gemini API keys are currently rate-limited or unavailable. "
        f"Last error: {str(last_error)[:1500]}"
    )


def _configured_client_for_slot(slot: int):
    """Create a client for one explicitly selected Gemini key slot."""
    if slot < 1 or slot > 20:
        raise ValueError("Gemini key slot must be between 1 and 20")
    name = "GEMINI_API_KEY" if slot == 1 else f"GEMINI_API_KEY_{slot}"
    key = os.getenv(name, "").strip()
    if not key:
        raise RuntimeError(f"{name} is not configured")
    logger.info("Using Gemini API key slot %s", slot)
    return genai.Client(api_key=key)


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

def analyze_video(source: Path, duration: int, transcript, folder: Path):
    clients = _configured_clients()
    events = []
    section_summaries = []
    chunk_count = (int(duration) + CHUNK_SECONDS - 1) // CHUNK_SECONDS

    with tempfile.TemporaryDirectory(prefix="gemini-video-") as temp:
        temp_dir = Path(temp)
        for index, chunk_start in enumerate(range(0, int(duration), CHUNK_SECONDS)):
            chunk_duration = min(CHUNK_SECONDS, int(duration) - chunk_start)
            logger.info(
                "Gemini video analysis %s/%s: %ss-%ss",
                index + 1, chunk_count, chunk_start, chunk_start + chunk_duration
            )
            chunk_events = _analyze_chunk(
                clients, source, chunk_start, chunk_duration,
                transcript, temp_dir, index
            )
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
            logger.info(
                "Gemini section %s/%s returned %s candidate events",
                index + 1, chunk_count, len(chunk_events)
            )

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
            "analysis_mode": "native_video",
            "source_video_processed": True,
            "proxy_fps": VIDEO_FPS,
            "chunk_seconds": CHUNK_SECONDS,
            "chunks_analyzed": chunk_count,
            "approx_visual_samples": int(duration) * VIDEO_FPS,
            "note": "Gemini received chronological video segments, not a small set of selected still images. Video ingestion/model sampling may internally subsample frames."
        },
        "events": deduplicated
    }
