import base64
import json
import logging
import math
import os
import re
import subprocess
import time
from pathlib import Path

import httpx

logger = logging.getLogger("twitch-highlights-vision")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
VISION_MODEL = os.getenv("GROQ_VISION_MODEL", "qwen/qwen3.8-27b")
MAX_FRAMES = 24
IMAGES_PER_REQUEST = 3
MIN_SECONDS_BETWEEN_REQUESTS = 62

def _run(cmd):
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout or "FFmpeg frame extraction failed")[-2500:])

def _transcript_context(transcript, timestamp):
    relevant = [
        str(s.get("text", "")).strip()
        for s in transcript
        if float(s.get("end", 0)) >= timestamp - 18
        and float(s.get("start", 0)) <= timestamp + 18
        and s.get("text")
    ]
    return " ".join(relevant)[:700] or "No speech transcript near this frame."

def _sample_timestamps(duration, transcript):
    # Broad coverage catches silent visual events; targeted samples inspect the
    # most conversational / event-rich sections more closely.
    timestamps = {
        round((i + 0.5) * duration / 8, 2)
        for i in range(8)
    }
    window = 60
    step = 20
    candidates = []
    for start in range(0, max(1, duration - window + 1), step):
        end = min(duration, start + window)
        parts = [
            s for s in transcript
            if float(s.get("end", 0)) > start and float(s.get("start", 0)) < end
        ]
        if not parts:
            continue
        words = sum(len(str(s.get("text", "")).split()) for s in parts)
        text = " ".join(str(s.get("text", "")).lower() for s in parts)
        questions = text.count("?") + len(re.findall(
            r"\b(why|what|when|where|who|how|почему|зачем|когда|где|кто|как)\b", text
        ))
        event_words = len(re.findall(
            r"\b(death|died|dead|kill|killed|creeper|dragon|boss|умер|смерть|убил|крипер|дракон|побед)\w*\b",
            text
        ))
        score = words + questions * 12 + event_words * 18
        candidates.append((score, start, end))

    chosen_windows = []
    for score, start, end in sorted(candidates, reverse=True):
        if any(not (end <= a or start >= b) for a, b in chosen_windows):
            continue
        chosen_windows.append((start, end))
        if len(chosen_windows) >= 4:
            break

    for start, end in chosen_windows:
        for offset in (7, 22, 37, 52):
            point = min(float(duration - 0.5), start + offset)
            if point >= start and point < end:
                timestamps.add(round(point, 2))

    # Keep the request within the free-tier token budget, even for long VODs.
    ordered = sorted(t for t in timestamps if 0 <= t < duration)
    if len(ordered) > MAX_FRAMES:
        stride = (len(ordered) - 1) / (MAX_FRAMES - 1)
        ordered = [ordered[round(i * stride)] for i in range(MAX_FRAMES)]
    return ordered

def _extract_frame(source: Path, timestamp: float, frame_index: int, folder: Path):
    path = folder / f"vision_frame_{frame_index:03d}.jpg"
    _run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{timestamp:.2f}", "-i", str(source),
        "-frames:v", "1", "-vf", "scale=640:-2",
        "-q:v", "6", str(path)
    ])
    if not path.exists() or path.stat().st_size == 0:
        raise RuntimeError(f"Could not extract video frame at {timestamp:.1f}s")
    return path

def _call_vision(batch, transcript, api_key):
    content = [{
        "type": "text",
        "text": (
            "You are analyzing chronological frames sampled from ONE continuous gaming livestream. "
            "For each frame, use its frame_index and timestamp shown below. Read the transcript snippet "
            "as context, but do not assume it describes what is visible. Identify concrete visual events "
            "and changes: Minecraft/player death screen, loss of hearts or imminent danger, combat, a kill, "
            "a fall, explosion, rare discovery, boss/dragon encounter, victory, failure, clutch, surprising "
            "game state, streamer facecam reaction, or a visually meaningful scene change. "
            "Also notice ordinary but contextually important moments in which the streamer is talking "
            "while gameplay continues. Do not label ordinary static gameplay as a highlight. "
            "Do not invent motion from a single still image. If the death has already happened, state that "
            "the frame shows the aftermath and lower confidence rather than claiming it shows the death itself. "
            "Return JSON only: {observations:[{frame_index:int,interest:int(0-10),event_detected:boolean,"
            "category:string,description:string,confidence:number(0-1),visual_cues:[string]}]}. "
            "Include one observation for every supplied frame. Interest 0-10 means how useful the moment "
            "would be in a highlights montage. Prioritize visible events with a clear setup or payoff."
        )
    }]
    for frame in batch:
        snippet = _transcript_context(transcript, frame["timestamp"])
        content.append({
            "type": "text",
            "text": (
                f"FRAME_INDEX={frame['index']} | TIMESTAMP_SECONDS={frame['timestamp']:.2f} | "
                f"NEARBY_TRANSCRIPT={snippet}"
            )
        })
        encoded = base64.b64encode(frame["path"].read_bytes()).decode("ascii")
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}
        })

    response = httpx.post(
        GROQ_URL,
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": VISION_MODEL,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0.2,
            "max_completion_tokens": 1400,
            "response_format": {"type": "json_object"}
        },
        timeout=300
    )
    if response.status_code == 429:
        retry_after = response.headers.get("retry-after", "60")
        try:
            delay = max(60, int(float(retry_after)))
        except ValueError:
            delay = 60
        raise RuntimeError(f"GROQ_VISION_RATE_LIMIT:{delay}")
    if response.status_code >= 400:
        raise RuntimeError(f"Groq vision API {response.status_code}: {response.text[:1200]}")
    data = response.json()
    text = data["choices"][0]["message"]["content"]
    parsed = json.loads(text)
    observations = parsed.get("observations", [])
    if not isinstance(observations, list):
        raise RuntimeError("Vision model returned an invalid observations list")
    return observations

def analyze_video(source: Path, duration: int, transcript, folder: Path):
    api_key = os.getenv("GROQ_API_KEY", "")
    if not api_key:
        raise RuntimeError("GROQ_API_KEY is required for visual analysis")

    timestamps = _sample_timestamps(duration, transcript)
    frames = []
    for index, timestamp in enumerate(timestamps):
        frames.append({
            "index": index,
            "timestamp": timestamp,
            "path": _extract_frame(source, timestamp, index, folder)
        })

    observations = []
    last_request_at = None
    for offset in range(0, len(frames), IMAGES_PER_REQUEST):
        batch = frames[offset:offset + IMAGES_PER_REQUEST]
        if last_request_at is not None:
            wait = MIN_SECONDS_BETWEEN_REQUESTS - (time.monotonic() - last_request_at)
            if wait > 0:
                time.sleep(wait)
        attempts = 0
        while True:
            attempts += 1
            last_request_at = time.monotonic()
            try:
                result = _call_vision(batch, transcript, api_key)
                break
            except RuntimeError as exc:
                message = str(exc)
                if message.startswith("GROQ_VISION_RATE_LIMIT:") and attempts < 5:
                    delay = int(message.split(":", 1)[1])
                    logger.warning("Vision model rate limited; waiting %s seconds", delay)
                    time.sleep(delay)
                    continue
                raise
        for item in result:
            try:
                frame_index = int(item.get("frame_index"))
                frame = frames[frame_index]
                interest = max(0, min(10, int(item.get("interest", 0))))
                confidence = max(0.0, min(1.0, float(item.get("confidence", 0))))
                observation = {
                    "timestamp": frame["timestamp"],
                    "interest": interest,
                    "event_detected": bool(item.get("event_detected", False)),
                    "category": str(item.get("category", "gameplay"))[:80],
                    "description": str(item.get("description", ""))[:500],
                    "confidence": confidence,
                    "visual_cues": [str(x)[:120] for x in item.get("visual_cues", [])[:8]]
                    if isinstance(item.get("visual_cues", []), list) else []
                }
                observations.append(observation)
            except (TypeError, ValueError, IndexError):
                logger.warning("Ignoring malformed vision observation: %r", item)

        logger.info(
            "Vision analysis batch %s/%s completed (%s frames)",
            min(offset + IMAGES_PER_REQUEST, len(frames)), len(frames), len(batch)
        )

    observations.sort(key=lambda x: x["timestamp"])
    events = [
        item for item in observations
        if item["event_detected"] or (item["interest"] >= 7 and item["confidence"] >= 0.45)
    ]
    return {
        "model": VISION_MODEL,
        "sampling": {
            "frames_analyzed": len(frames),
            "uniform_and_dialogue_targeted": True,
            "note": "Sparse frame sampling; not continuous video understanding."
        },
        "observations": observations,
        "events": events
    }
