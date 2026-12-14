import json
import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path

from google.genai import types
from gemini_video_pipeline import (
    _configured_clients, _is_quota_error, _is_transient_error,
    _make_video_chunk, _wait_for_file, MODEL,
)

logger = logging.getLogger("twitch-highlights-segmenter")
ANALYSIS_CHUNK_SECONDS = 10 * 60


def run(cmd):
    proc = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout or "FFmpeg failed")[-3000:])


def _analyze_boundaries(source: Path, duration: int, folder: Path):
    # Use the same configured Gemini key pool and rotation as highlight detection.
    clients = _configured_clients()
    logger.info("Gemini segment analysis configured with %s API key(s)", len(clients))
    candidates = []
    with tempfile.TemporaryDirectory(prefix="oriant-segment-analysis-") as tmp:
        tmpdir = Path(tmp)
        for index, start in enumerate(range(0, duration, ANALYSIS_CHUNK_SECONDS)):
            length = min(ANALYSIS_CHUNK_SECONDS, duration - start)
            proxy = tmpdir / f"segment-boundaries-{index}.mp4"
            _make_video_chunk(source, start, length, proxy)
            prompt = f"""
You are a professional long-form video editor. Inspect this complete video section
chronologically. Its global timeline starts at {start} seconds; section length is
{length} seconds. The source is a highlight montage made of meaningful moments.
Find ONLY natural edit points where one complete interesting moment has finished
and the next distinct moment is about to begin. Never suggest a cut during speech,
a reaction, a fight, a reveal, a joke, a payoff, or any ongoing action. Prefer a
short pause, a scene/game-state change, a completed reaction followed by a new
topic, or a clear transition. Return candidate boundary timestamps relative to
this section, ideally one or more options around each 4–6 minute interval from
the beginning of the full montage. Do not invent cuts just to hit an exact time.
Return JSON only:
{{"boundaries":[{{"time_seconds":240,"confidence":0.9,"reason":"The previous moment resolves and a new scene begins"}}]}}
Only include confidence >= 0.55. No boundary within the first or last 8 seconds.
"""
            last_error = None
            result = None
            uploaded = None
            for key_index, client in enumerate(clients, 1):
                try:
                    logger.info(
                        "Gemini segment-boundary chunk %s using API key slot %s/%s",
                        index + 1, key_index, len(clients)
                    )
                    uploaded = client.files.upload(
                        file=proxy,
                        config=types.UploadFileConfig(mime_type="video/mp4",
                            display_name=f"oriant-segment-boundaries-{index+1}")
                    )
                    uploaded = _wait_for_file(client, uploaded)
                    for attempt in range(3):
                        try:
                            response = client.models.generate_content(
                                model=MODEL, contents=[uploaded, prompt],
                                config=types.GenerateContentConfig(
                                    temperature=0.1, max_output_tokens=4096,
                                    response_mime_type="application/json")
                            )
                            raw = response.text or "{}"
                            raw = raw.strip().removeprefix("```json").removesuffix("```").strip()
                            result = json.loads(raw)
                            break
                        except Exception as exc:
                            last_error = exc
                            if _is_quota_error(exc):
                                break
                            if _is_transient_error(exc) and attempt < 2:
                                time.sleep(10 * (attempt + 1))
                                continue
                            if _is_transient_error(exc):
                                break
                            raise
                    if result is not None:
                        break
                except Exception as exc:
                    last_error = exc
                    if not (_is_quota_error(exc) or _is_transient_error(exc)):
                        raise
                finally:
                    if uploaded is not None:
                        try:
                            client.files.delete(name=uploaded.name)
                        except Exception:
                            logger.warning("Failed to delete temporary Gemini upload", exc_info=True)
                        uploaded = None
            if result is None:
                raise RuntimeError(f"All Gemini keys failed during boundary analysis: {last_error}")
            # Gemini may return either {"boundaries": [...]} or the
            # boundaries array itself. Normalize both formats before parsing.
            if isinstance(result, list):
                boundary_items = result
            elif isinstance(result, dict):
                boundary_items = result.get("boundaries", [])
            else:
                boundary_items = []

            if not isinstance(boundary_items, list):
                logger.warning(
                    "Gemini returned an unsupported boundary payload type: %s",
                    type(boundary_items).__name__,
                )
                boundary_items = []

            for item in boundary_items:
                if not isinstance(item, dict):
                    logger.debug("Skipping malformed Gemini boundary item: %r", item)
                    continue
                try:
                    local = float(item.get("time_seconds", item.get("time", -1)))
                    confidence = float(item.get("confidence", 0))
                    if 8 < local < length - 8 and confidence >= 0.55:
                        candidates.append({
                            "time": round(start + local, 2),
                            "confidence": min(1.0, confidence),
                            "reason": str(item.get("reason", "Natural transition"))[:300]
                        })
                except (TypeError, ValueError):
                    continue
    candidates.sort(key=lambda x: x["time"])
    deduped = []
    for item in candidates:
        if not deduped or item["time"] - deduped[-1]["time"] > 12:
            deduped.append(item)
        elif item["confidence"] > deduped[-1]["confidence"]:
            deduped[-1] = item
    return deduped


def choose_segments(duration: int, candidates):
    # Dynamic programming chooses a full-coverage sequence with 4–6 minute
    # segments, strongly preferring high-confidence semantic edit points.
    points = [0.0] + [x["time"] for x in candidates] + [float(duration)]
    by_time = {round(x["time"], 2): x for x in candidates}
    n = len(points)
    best = [None] * n
    best[0] = (0.0, [])
    for i in range(n):
        if best[i] is None:
            continue
        score, path = best[i]
        for j in range(i + 1, n):
            length = points[j] - points[i]
            if length > 360:
                break
            if length < 240 and j != n - 1:
                continue
            if j == n - 1 and length < 180:
                continue
            boundary = by_time.get(round(points[j], 2))
            quality = (boundary["confidence"] * 30 if boundary else 0) if j != n - 1 else 0
            length_penalty = abs(length - 300) / 18
            short_tail_penalty = 45 if j == n - 1 and length < 240 else 0
            new_score = score + quality - length_penalty - short_tail_penalty
            if best[j] is None or new_score > best[j][0]:
                best[j] = (new_score, path + [j])
    if best[-1] is None:
        # If the montage is too short or Gemini found too few natural transitions,
        # prefer a longer complete segment over cutting through an event.
        return [{"start": 0.0, "end": float(duration), "reason": "No safe 4–6 minute boundary sequence; kept the complete video intact."}]
    indexes = [0] + best[-1][1]
    result = []
    for a, b in zip(indexes, indexes[1:]):
        end = points[b]
        boundary = by_time.get(round(end, 2))
        result.append({
            "start": round(points[a], 2), "end": round(end, 2),
            "reason": boundary["reason"] if boundary else "End of source video",
            "boundary_confidence": boundary["confidence"] if boundary else 1.0
        })
    return result


def create_segments(source: Path, duration: int, folder: Path):
    candidates = _analyze_boundaries(source, duration, folder)
    segments = choose_segments(duration, candidates)
    outputs = []
    for index, segment in enumerate(segments, 1):
        output = folder / f"segment-{index:03d}.mp4"
        run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-ss", str(segment["start"]), "-i", str(source),
            "-t", str(segment["end"] - segment["start"]),
            "-map", "0:v:0", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "22", "-c:a", "aac", "-b:a", "160k",
            "-movflags", "+faststart", str(output)
        ])
        outputs.append({"path": output, **segment, "duration_seconds": round(segment["end"] - segment["start"], 2)})
    return outputs
