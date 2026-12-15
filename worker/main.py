import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import psycopg
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field, HttpUrl
from groq_pipeline import prepare_groq_chunks, transcribe_pending_chunks
from gemini_video_pipeline import analyze_video, GeminiKeysExhausted
from segment_pipeline import create_segments

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("twitch-highlights-worker")

app = FastAPI(title="Oriant Twitch Highlights Worker", version="0.2.1")
WORKER_API_SECRET = os.getenv("WORKER_API_SECRET", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")
HF_TOKEN = os.getenv("HF_TOKEN", "")
HF_BUCKET = os.getenv("HF_BUCKET", "oriant765/twitch-highlights-vods")
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "base")
MAX_DOWNLOAD_GB = float(os.getenv("MAX_DOWNLOAD_GB", "18"))
QUALITY_HEIGHTS = {"1080p": 1080, "720p": 720, "480p": 480}
HIGHLIGHT_WORDS = {
    "wow", "what", "no", "yes", "omg", "crazy", "insane", "amazing",
    "unbelievable", "lets go", "let's go", "nice", "clutch", "gg",
    "боже", "ого", "ничего", "жесть", "капец", "офигеть", "невероятно",
    "красиво", "изи", "победа", "ура", "ахах", "хаха", "лол", "нет",
    "да ладно", "что", "вот это", "погнали", "есть"
}

class JobRequest(BaseModel):
    vod_url: HttpUrl
    target_percent: int = Field(default=30, ge=30, le=30)
    quality: str = "1080p"

def db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg.connect(DATABASE_URL, connect_timeout=15)

def require_secret(value: str):
    if not WORKER_API_SECRET or value != WORKER_API_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")

def client_hash(value: str) -> str:
    if not value or len(value) != 36:
        raise HTTPException(status_code=401, detail="Client key required")
    return hashlib.sha256(value.encode()).hexdigest()

def twitch_video_id(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host not in {"twitch.tv", "www.twitch.tv", "m.twitch.tv"}:
        raise HTTPException(status_code=400, detail="Only Twitch VOD links are supported")
    match = re.search(r"/(?:videos/|[^/]+/video/)(\d+)", urlparse(url).path)
    if not match:
        raise HTTPException(status_code=400, detail="Invalid Twitch VOD URL")
    return match.group(1)

def run(cmd, **kwargs):
    proc = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout or "Command failed")[-4000:])
    return proc.stdout.strip()

def set_job(job_id, status, **fields):
    allowed = {
        "source_duration_seconds", "output_duration_seconds",
        "source_storage_uri", "output_storage_uri", "error_message"
    }
    fields = {k: v for k, v in fields.items() if k in allowed}
    assignments = ["status = %s", "updated_at = now()"]
    values = [status]
    for key, value in fields.items():
        assignments.append(f"{key} = %s")
        values.append(value)
    values.append(job_id)
    if status == "completed":
        assignments.append("completed_at = COALESCE(completed_at, now())")
    with db() as conn:
        conn.execute(f"UPDATE twitch_highlights.jobs SET {', '.join(assignments)} WHERE id = %s", values)


def schedule_gemini_retry(job_id: str, error: Exception):
    """Pause the job and let the existing scheduler retry it in one hour."""
    with db() as conn:
        conn.execute(
            """UPDATE twitch_highlights.jobs
               SET status = 'waiting_transcription',
                   transcription_next_at = now() + interval '1 hour',
                   error_message = %s,
                   updated_at = now()
               WHERE id = %s""",
            (f"Gemini temporarily unavailable; automatic retry scheduled in 1 hour. {str(error)[:3500]}", job_id)
        )
    logger.warning("Job %s paused; Gemini retry scheduled in 1 hour", job_id)

def store_asset(job_id, asset_type, uri, content_type=None, size_bytes=None):
    with db() as conn:
        conn.execute(
            """INSERT INTO twitch_highlights.assets
               (job_id, asset_type, storage_uri, content_type, size_bytes)
               VALUES (%s, %s, %s, %s, %s)""",
            (job_id, asset_type, uri, content_type, size_bytes)
        )

def upload_to_hf(local_path: Path, remote_uri: str):
    if not HF_TOKEN:
        raise RuntimeError("HF_TOKEN is not configured")
    env = os.environ.copy()
    env["HF_TOKEN"] = HF_TOKEN
    run(["hf", "buckets", "cp", str(local_path), remote_uri], env=env)

def download_from_hf(remote_uri: str, local_path: Path):
    if not HF_TOKEN:
        raise RuntimeError("HF_TOKEN is not configured")
    env = os.environ.copy()
    env["HF_TOKEN"] = HF_TOKEN
    run(["hf", "buckets", "cp", remote_uri, str(local_path)], env=env)
    if not local_path.exists() or local_path.stat().st_size == 0:
        raise RuntimeError("Не удалось скачать файл из Hugging Face Bucket")


def get_streamer_name(url: str):
    """Resolve the Twitch channel display name from public VOD metadata."""
    try:
        raw = run(["yt-dlp", "--no-playlist", "--no-warnings", "--dump-single-json", "--skip-download", url])
        info = json.loads(raw)
        name = info.get("uploader") or info.get("channel") or info.get("creator")
        return str(name).strip() if name else None
    except Exception as exc:
        logger.warning("Could not resolve Twitch streamer name: %s", exc)
        return None

def get_vod_title(url: str):
    """Resolve the actual Twitch VOD title, not the channel name."""
    try:
        raw = run(["yt-dlp", "--no-playlist", "--no-warnings", "--dump-single-json", "--skip-download", url])
        info = json.loads(raw)
        title = info.get("title")
        return str(title).strip() if title else None
    except Exception as exc:
        logger.warning("Could not resolve Twitch VOD title: %s", exc)
        return None


def download_vod(url: str, folder: Path) -> Path:
    output = folder / "source.%(ext)s"
    run([
        "yt-dlp", "--no-playlist", "--no-warnings",
        "--format", "best[height<=1080]/best",
        "--merge-output-format", "mp4",
        "--output", str(output),
        url
    ])
    files = [p for p in folder.glob("source.*") if p.is_file() and p.suffix.lower() in {".mp4", ".mkv", ".webm"}]
    if not files:
        raise RuntimeError("Twitch did not provide a downloadable public VOD. Upload support will be added separately.")
    source = files[0]
    if source.stat().st_size > MAX_DOWNLOAD_GB * 1024**3:
        raise RuntimeError(f"VOD is larger than the configured {MAX_DOWNLOAD_GB:g} GB processing limit")
    return source

def probe_duration(path: Path) -> int:
    value = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path)
    ])
    return max(1, int(float(value)))

def select_highlights(transcript, duration: int, target_seconds: int, vision_events=None):
    """Select dialogue-led highlights enriched with visual event detection."""
    dialogue_markers = (
        "ты ", "тебя ", "тебе ", "твой ", "я ", "мы ", "вы ", "он ", "она ",
        "почему", "зачем", "как думаешь", "смотри", "слушай", "подожди",
        "давай", "помнишь", "серьёзно", "серьезно", "правда", "что ты",
        "what ", "why ", "how ", "you ", "i ", "we ", "do you", "did you",
        "are you", "wait", "look", "listen", "bro", "guys", "really",
        "i mean", "because", "tell me", "come on"
    )
    event_pattern = re.compile(
        r"\b(умер|умерла|умираю|смерть|погиб|погибла|убил|убили|убит|"
        r"сдох|килл|застрел|взорвал|взрыв|упал|падение|крипер|дракон|"
        r"death|died|dying|dead|kill|killed|killing|fell|falling|"
        r"explod\w*|creeper|ender dragon|boss fight|clutch|"
        r"last heart|one heart|final hit)\b",
        re.IGNORECASE
    )
    segments = sorted(
        [s for s in transcript if s.get("text") and float(s.get("end", 0)) > float(s.get("start", 0))],
        key=lambda s: float(s["start"])
    )
    vision_events = vision_events or []

    def metrics(start, end):
        parts = [s for s in segments if float(s["end"]) > start and float(s["start"]) < end]
        text = " ".join(str(s["text"]).lower() for s in parts)
        words = sum(len(str(s["text"]).split()) for s in parts)
        speech_density = words / max(1, end - start)
        marker_hits = sum(text.count(marker) for marker in dialogue_markers)
        questions = text.count("?") + sum(
            1 for s in parts if re.search(
                r"\b(почему|зачем|когда|где|кто|что|как|why|what|when|where|who|how)\b",
                str(s["text"]).lower()
            )
        )
        turns = 0
        previous_end = None
        for segment in parts:
            seg_start = float(segment["start"])
            if previous_end is not None and 0.15 <= seg_start - previous_end <= 2.8:
                turns += 1
            previous_end = max(float(segment["end"]), previous_end or 0)
        event_hits = len(list(event_pattern.finditer(text)))
        visual_hits = [
            event for event in vision_events
            if start <= float(event.get("timestamp", -1)) <= end
        ]
        visual_score = sum(
            max(0, min(10, int(event.get("interest", 0))))
            * max(0.0, min(1.0, float(event.get("confidence", 0))))
            for event in visual_hits
        )
        score = (
            speech_density * 2.0
            + min(marker_hits, 12) * 1.7
            + min(questions, 10) * 1.15
            + min(turns, 18) * 0.55
            + min(event_hits, 5) * 2.0
            + min(visual_score, 30) * 0.8
        )
        return score, speech_density, marker_hits, questions, turns, event_hits, visual_hits

    window = min(90, max(45, duration // 18))
    step = max(12, window // 4)
    candidates = []
    for start in range(0, max(1, duration - window + 1), step):
        end = min(duration, start + window)
        score, density, markers, questions, turns, events, visual = metrics(start, end)
        score += min(density, 2.0) * 1.8
        candidates.append({
            "start": float(start), "end": float(end), "score": round(score, 3),
            "reason": (
                f"dialogue-led: {markers} conversational cues, {questions} questions, "
                f"{turns} turns; {len(visual)} visual events"
            )
        })

    # Sudden spoken reactions/exclamations get a short, focused clip:
    # five seconds of lead-in plus enough aftermath to understand the reaction.
    reaction_pattern = re.compile(
        r"^(?:вау|ого|ах+|ой|ай|эй|боже|жесть|капец|офигеть|"
        r"ничего\s+себе|да\s+ладно|неет|нет|что|чего|ура|есть|"
        r"бля+|блядь|блять|бл\*+|а{2,}|"
        r"wow|whoa|oh+|ah+|what|no|yes|omg|holy|damn|insane|"
        r"lets\s+go|let's\s+go|no\s+way)(?:\b|[!?,.])",
        re.IGNORECASE
    )
    for segment in segments:
        text = re.sub(r"^[\W_]+|[\W_]+$", "", str(segment["text"]).lower()).strip()
        if not event_pattern.search(text) and not reaction_pattern.search(text):
            continue
        anchor = float(segment["start"])
        is_reaction = bool(reaction_pattern.search(text))
        pre_roll = 5.0 if is_reaction else 38.0
        post_roll = 14.0 if is_reaction else 30.0
        start = max(0.0, anchor - pre_roll)
        end = min(float(duration), max(anchor + post_roll, start + (19.0 if is_reaction else 65.0)))
        score, density, markers, questions, turns, events, visual = metrics(start, end)
        score += (24.0 if is_reaction else 12.0) + min(events, 4) * 2.5
        candidates.append({
            "start": start, "end": end, "score": round(score, 3),
            "reason": (
                f"short spoken reaction with 5s lead-in and aftermath; {len(visual)} visual cues"
                if is_reaction else
                f"spoken event with setup and aftermath; {len(visual)} visual cues"
            )
        })

    # Vision-only moments are also candidates: deaths, combat, victory, falls,
    # danger and other visible events can be found even if nobody says the keyword.
    for event in vision_events:
        confidence = max(0.0, min(1.0, float(event.get("confidence", 0))))
        interest = max(0, min(10, int(event.get("interest", 0))))
        if not event.get("event_detected") and (interest < 7 or confidence < 0.45):
            continue
        anchor = max(0.0, min(float(duration), float(event.get("timestamp", 0))))
        core_start = max(0.0, min(float(duration), float(event.get("core_start", anchor))))
        core_end = max(core_start + 1.0, min(float(duration), float(event.get("core_end", anchor + 8.0))))
        # Keep each detected event as its own clip. Context is added around the
        # actual event, then neighboring event clips are separated at their midpoint.
        start = max(0.0, core_start - 5.0)
        end = min(float(duration), core_end + 12.0)
        score, density, markers, questions, turns, events, visual = metrics(start, end)
        score += 30.0 + interest * 2.0 + confidence * 10.0
        description = str(event.get("description", "visual event"))[:110]
        category = str(event.get("category", "gameplay"))[:40]
        candidates.append({
            "start": start, "end": end, "core_start": core_start, "core_end": core_end,
            "is_vision_event": True, "score": round(score, 3),
            "reason": f"separate visual {category}: {description}; 5s lead-in and 12s aftermath where available"
        })

    # Never merge separate visual events just because they are close together.
    # If their context windows touch, divide the gap at its midpoint so each event
    # remains a separately rendered clip with its own lead-in and payoff.
    vision_candidates = sorted(
        [item for item in candidates if item.get("is_vision_event")],
        key=lambda item: item["core_start"]
    )
    for previous, following in zip(vision_candidates, vision_candidates[1:]):
        if previous["core_end"] <= following["core_start"]:
            boundary = (previous["core_end"] + following["core_start"]) / 2.0
            previous["end"] = min(previous["end"], boundary)
            following["start"] = max(following["start"], boundary)

    if not candidates:
        candidates = [{
            "start": 0.0, "end": float(duration), "score": 1.0,
            "reason": "coverage fallback"
        }]

    target_seconds = min(int(duration), max(1, int(target_seconds)))
    selected = []
    used = 0
    for item in sorted(candidates, key=lambda x: x["score"], reverse=True):
        if used >= target_seconds:
            break
        start, end = item["start"], item["end"]
        if any(not (end <= old["start"] or start >= old["end"]) for old in selected):
            continue
        remaining = target_seconds - used
        chosen = dict(item)
        chosen["end"] = min(end, start + remaining)
        if chosen["end"] - chosen["start"] < 12:
            continue
        selected.append(chosen)
        used += chosen["end"] - chosen["start"]

    # If strong candidates do not reach the requested duration, take the best
    # remaining transcript windows before falling back to uncovered timeline gaps.
    if used < target_seconds:
        for item in sorted(candidates, key=lambda x: x["score"], reverse=True):
            remaining = target_seconds - used
            if remaining <= 0:
                break
            start, end = item["start"], item["end"]
            if any(not (end <= old["start"] or start >= old["end"]) for old in selected):
                continue
            chosen = dict(item)
            chosen["end"] = min(end, start + remaining)
            if chosen["end"] - chosen["start"] < 8:
                continue
            selected.append(chosen)
            used += chosen["end"] - chosen["start"]

    if used < target_seconds:
        cursor = 0.0
        for old in sorted(selected, key=lambda x: x["start"]):
            if old["start"] > cursor and used < target_seconds:
                take = min(old["start"] - cursor, target_seconds - used)
                if take > 0:
                    selected.append({
                        "start": cursor, "end": cursor + take, "score": 0.1,
                        "reason": "timeline coverage fallback"
                    })
                    used += take
            cursor = max(cursor, old["end"])
        if cursor < duration and used < target_seconds:
            take = min(float(duration) - cursor, target_seconds - used)
            if take > 0:
                selected.append({
                    "start": cursor, "end": cursor + take, "score": 0.1,
                    "reason": "timeline coverage fallback"
                })
                used += take

    if not selected:
        raise RuntimeError("Could not select any highlight segments")
    return sorted(selected, key=lambda x: x["start"])
def render_video(source: Path, clips, quality: str, folder: Path) -> tuple[Path, int]:
    height = QUALITY_HEIGHTS[quality]
    parts = []
    for index, clip in enumerate(clips, 1):
        part = folder / f"clip_{index:04d}.mp4"
        run([
            "ffmpeg", "-y", "-ss", str(clip["start"]), "-i", str(source),
            "-t", str(clip["end"] - clip["start"]),
            "-vf", f"scale=-2:{height}:force_original_aspect_ratio=decrease",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
            str(part)
        ])
        parts.append(part)
    concat_file = folder / "concat.txt"
    concat_file.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
    output = folder / "highlights.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file),
         "-c", "copy", "-movflags", "+faststart", str(output)])
    return output, probe_duration(output)

def keep_worker_awake(stop_event: threading.Event):
    # Railway Serverless sleep is enabled; keep this process awake only while a
    # background render is active. A lightweight self-request resets idle time.
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "twitch-highlights-worker-production.up.railway.app")
    url = f"https://{domain}/internal/keepalive"
    while not stop_event.wait(60):
        if stop_event.is_set():
            break
        try:
            request = urllib.request.Request(url, headers={"x-worker-secret": WORKER_API_SECRET})
            with urllib.request.urlopen(request, timeout=5) as response:
                response.read(64)
        except Exception as exc:
            # A transient ping failure must not fail the video job.
            logger.warning("Keepalive request failed: %s", exc)
        if stop_event.is_set():
            break

def calculate_auto_target_percent(duration: int, transcript, vision_events) -> int:
    """
    Conservative content-based duration estimate.
    Every distinct high-confidence, high-interest visual event contributes,
    even when moments occur seconds apart. Only near-identical detections are merged.
    """
    hours = max(0.25, float(duration) / 3600.0)

    # Count every genuinely separate high-quality event, regardless of spacing.
    # Only collapse near-identical detections (<=2s), which are likely model duplicates.
    strong_events = []
    for event in (vision_events or []):
        try:
            interest = max(0, min(10, int(event.get("interest", 0))))
            confidence = max(0.0, min(1.0, float(event.get("confidence", 0))))
            timestamp = float(event.get("timestamp", -1))
            if interest >= 8 and confidence >= 0.75 and timestamp >= 0:
                strong_events.append((timestamp, interest, confidence))
        except (TypeError, ValueError):
            continue

    strong_events.sort(key=lambda item: item[0])
    distinct_events = []
    for event in strong_events:
        if not distinct_events or event[0] - distinct_events[-1][0] > 2.0:
            distinct_events.append(event)
        elif event[1] * event[2] > distinct_events[-1][1] * distinct_events[-1][2]:
            distinct_events[-1] = event

    event_rate = len(distinct_events) / hours
    avg_quality = (
        sum((interest / 10.0) * confidence for _, interest, confidence in distinct_events)
        / len(distinct_events)
        if distinct_events else 0.0
    )

    # Ordinary speech volume alone is not a highlight. It adds only a small
    # amount when there is already strong visual evidence.
    words = sum(len(str(segment.get("text", "")).split()) for segment in transcript or [])
    words_per_minute = words / max(1.0, float(duration) / 60.0)
    dialogue_boost = min(5.0, max(0.0, (words_per_minute - 35.0) * 0.08))
    event_boost = min(50.0, event_rate * 3.2) * avg_quality

    # 30% is the guaranteed floor. 90% is reserved for unusually event-dense,
    # consistently strong streams; a noisy Gemini response cannot saturate it.
    target = int(round(30.0 + event_boost + (dialogue_boost if distinct_events else 0.0)))
    return max(30, min(90, target))


def finish_job(job_id: str, source: Path, source_duration: int, target_seconds: int,
               quality: str, folder: Path, transcript):
    transcript_path = folder / "transcript.json"
    transcript_path.write_text(json.dumps({
        "language": "auto",
        "model": os.getenv("GROQ_MODEL", "whisper-large-v3-turbo"),
        "segments": transcript
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    transcript_uri = f"hf://buckets/{HF_BUCKET}/{job_id}/transcript.json"
    upload_to_hf(transcript_path, transcript_uri)
    store_asset(job_id, "transcript", transcript_uri, "application/json", transcript_path.stat().st_size)

    set_job(job_id, "analyzing")
    vision_analysis = analyze_video(source, source_duration, transcript, folder)
    vision_path = folder / "vision_analysis.json"
    vision_path.write_text(json.dumps(vision_analysis, ensure_ascii=False, indent=2), encoding="utf-8")
    vision_uri = f"hf://buckets/{HF_BUCKET}/{job_id}/vision_analysis.json"
    upload_to_hf(vision_path, vision_uri)
    store_asset(job_id, "vision_analysis", vision_uri, "application/json", vision_path.stat().st_size)

    target_percent = calculate_auto_target_percent(source_duration, transcript, vision_analysis.get("events", []))
    target_seconds = max(1, int(source_duration * target_percent / 100))
    with db() as conn:
        conn.execute(
            "UPDATE twitch_highlights.jobs SET target_percent = %s, updated_at = now() WHERE id = %s",
            (target_percent, job_id)
        )
    logger.info(
        "Automatically selected montage length: %s%% (%ss of %ss)",
        target_percent, target_seconds, source_duration
    )
    clips = select_highlights(transcript, source_duration, target_seconds, vision_analysis.get("events", []))
    with db() as conn:
        conn.execute("DELETE FROM twitch_highlights.clips WHERE job_id = %s", (job_id,))
        for position, clip in enumerate(clips, 1):
            conn.execute(
                """INSERT INTO twitch_highlights.clips
                   (job_id, start_seconds, end_seconds, score, reason, position)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (job_id, int(clip["start"]), int(clip["end"]), clip["score"], clip["reason"], position)
            )

    set_job(job_id, "rendering")
    output, output_duration = render_video(source, clips, quality, folder)
    set_job(job_id, "uploading")
    output_uri = f"hf://buckets/{HF_BUCKET}/{job_id}/highlights.mp4"
    upload_to_hf(output, output_uri)
    store_asset(job_id, "final_video", output_uri, "video/mp4", output.stat().st_size)
    set_job(job_id, "completed", output_duration_seconds=output_duration,
            output_storage_uri=output_uri, error_message=None)


def process_job(job_id: str, vod_url: str, target_percent: int, quality: str):
    job_id = str(job_id)
    stop_heartbeat = threading.Event()
    heartbeat = threading.Thread(target=keep_worker_awake, args=(stop_heartbeat,), daemon=True)
    heartbeat.start()
    try:
        if not DATABASE_URL or not HF_TOKEN:
            raise RuntimeError("DATABASE_URL and HF_TOKEN must be configured")
        if not os.getenv("GROQ_API_KEY"):
            raise RuntimeError("GROQ_API_KEY не настроен в Railway")
        if not any(os.getenv(name, "").strip() for name in (
            "GEMINI_API_KEY", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3",
            "GEMINI_API_KEY_4", "GEMINI_API_KEYS"
        )):
            raise RuntimeError("Ни один Gemini API key не настроен в Railway")
        if quality not in QUALITY_HEIGHTS:
            raise RuntimeError("Unsupported output quality")
        with tempfile.TemporaryDirectory(prefix=f"th-{job_id[:8]}-") as temp:
            folder = Path(temp)
            set_job(job_id, "downloading", error_message=None)
            source = download_vod(vod_url, folder)
            streamer_name = get_streamer_name(vod_url)
            stream_title = get_vod_title(vod_url)
            if streamer_name or stream_title:
                with db() as conn:
                    conn.execute(
                        "UPDATE twitch_highlights.jobs SET streamer_name = COALESCE(%s, streamer_name), stream_title = COALESCE(%s, stream_title) WHERE id = %s",
                        (streamer_name, stream_title, job_id)
                    )
            source_duration = probe_duration(source)
            target_seconds = max(1, int(source_duration * target_percent / 100))
            source_uri = f"hf://buckets/{HF_BUCKET}/{job_id}/source{source.suffix.lower()}"
            upload_to_hf(source, source_uri)
            set_job(job_id, "analyzing", source_duration_seconds=source_duration,
                    source_storage_uri=source_uri)
            store_asset(job_id, "source_vod", source_uri, "video/mp4", source.stat().st_size)

            prepare_groq_chunks(job_id, source, source_duration, folder, db, upload_to_hf)
            transcript = transcribe_pending_chunks(job_id, folder, db, download_from_hf)
            if transcript is None:
                logger.info("Job %s paused until its next Groq quota window", job_id)
                return
            finish_job(job_id, source, source_duration, target_seconds, quality, folder, transcript)
    except GeminiKeysExhausted as exc:
        logger.warning("Job %s paused because all Gemini keys are unavailable: %s", job_id, exc)
        try:
            schedule_gemini_retry(job_id, exc)
        except Exception:
            logger.exception("Could not schedule Gemini retry for job %s", job_id)
    except Exception as exc:
        logger.exception("Job %s failed; stopping keepalive and marking job failed", job_id)
        try:
            set_job(job_id, "failed", error_message=str(exc)[:4000])
        except Exception:
            logger.exception("Could not persist failed status for job %s", job_id)
    finally:
        stop_heartbeat.set()
        heartbeat.join(timeout=6)
        if heartbeat.is_alive():
            logger.warning("Keepalive thread for job %s did not stop within 6 seconds", job_id)


def resume_job(job_id: str):
    job_id = str(job_id)
    stop_heartbeat = threading.Event()
    heartbeat = threading.Thread(target=keep_worker_awake, args=(stop_heartbeat,), daemon=True)
    heartbeat.start()
    try:
        with db() as conn:
            row = conn.execute(
                """SELECT source_duration_seconds, target_percent, quality, source_storage_uri
                   FROM twitch_highlights.jobs WHERE id = %s""",
                (job_id,)
            ).fetchone()
        if not row or not row[0] or not row[3]:
            raise RuntimeError("Не найдены исходный VOD или длительность задачи")
        source_duration, target_percent, quality, source_uri = row
        target_seconds = max(1, int(source_duration * target_percent / 100))
        with tempfile.TemporaryDirectory(prefix=f"th-resume-{job_id[:8]}-") as temp:
            folder = Path(temp)
            transcript = transcribe_pending_chunks(job_id, folder, db, download_from_hf)
            if transcript is None:
                logger.info("Job %s remains paused for the next Groq quota window", job_id)
                return
            source = folder / "source.mp4"
            download_from_hf(source_uri, source)
            set_job(job_id, "analyzing")
            finish_job(job_id, source, source_duration, target_seconds, quality, folder, transcript)
    except GeminiKeysExhausted as exc:
        logger.warning("Resumed job %s paused because all Gemini keys are unavailable: %s", job_id, exc)
        try:
            schedule_gemini_retry(job_id, exc)
        except Exception:
            logger.exception("Could not schedule Gemini retry for resumed job %s", job_id)
    except Exception as exc:
        logger.exception("Resumed job %s failed", job_id)
        try:
            set_job(job_id, "failed", error_message=str(exc)[:4000])
        except Exception:
            logger.exception("Could not persist failed status for resumed job %s", job_id)
    finally:
        stop_heartbeat.set()
        heartbeat.join(timeout=6)
        if heartbeat.is_alive():
            logger.warning("Keepalive thread for resumed job %s did not stop within 6 seconds", job_id)





def process_segment_job(segment_job_id: str, source_job_id: str):
    stop = threading.Event()
    heartbeat = threading.Thread(target=keep_worker_awake, args=(stop,), daemon=True)
    heartbeat.start()
    try:
        with db() as conn:
            row = conn.execute(
                """SELECT output_storage_uri, output_duration_seconds, stream_title
                   FROM twitch_highlights.jobs WHERE id = %s AND status = 'completed'""",
                (source_job_id,)
            ).fetchone()
        if not row or not row[0]:
            raise RuntimeError("Исходное готовое видео не найдено или срок его хранения истёк")
        source_uri, duration, title = row
        with db() as conn:
            conn.execute(
                "UPDATE twitch_highlights.segment_jobs SET status='analyzing', updated_at=now() WHERE id=%s",
                (segment_job_id,)
            )
        with tempfile.TemporaryDirectory(prefix=f"th-segments-{segment_job_id[:8]}-") as tmp:
            folder = Path(tmp)
            source = folder / "highlights-source.mp4"
            download_from_hf(source_uri, source)
            segments = create_segments(source, int(duration), folder)
            results = []
            for index, segment in enumerate(segments, 1):
                uri = f"hf://buckets/{HF_BUCKET}/segments/{segment_job_id}/segment-{index:03d}.mp4"
                upload_to_hf(segment["path"], uri)
                results.append({
                    "index": index, "storage_uri": uri,
                    "start_seconds": segment["start"], "end_seconds": segment["end"],
                    "duration_seconds": segment["duration_seconds"],
                    "reason": segment["reason"],
                    "boundary_confidence": segment.get("boundary_confidence", 1.0)
                })
            with db() as conn:
                conn.execute(
                    """UPDATE twitch_highlights.segment_jobs
                       SET status='completed', segments=%s, error_message=NULL, updated_at=now()
                       WHERE id=%s""",
                    (json.dumps(results, ensure_ascii=False), segment_job_id)
                )
    except Exception as exc:
        logger.exception("Segment job %s failed", segment_job_id)
        try:
            with db() as conn:
                conn.execute(
                    """UPDATE twitch_highlights.segment_jobs
                       SET status='failed', error_message=%s, updated_at=now()
                       WHERE id=%s""",
                    (str(exc)[:4000], segment_job_id)
                )
        except Exception:
            logger.exception("Could not save segment job failure")
    finally:
        stop.set()
        heartbeat.join(timeout=6)


def make_segment_zip_url(segment_job_id: str) -> str:
    expires = int(time.time()) + 7200
    payload = f"{segment_job_id}:zip:{expires}"
    signature = hmac.new(WORKER_API_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "twitch-highlights-worker-production.up.railway.app")
    return f"https://{domain}/segment-zip/{segment_job_id}?expires={expires}&sig={signature}"


def make_segment_download_url(segment_job_id: str, index: int) -> str:
    expires = int(time.time()) + 7200
    payload = f"{segment_job_id}:{index}:{expires}"
    signature = hmac.new(WORKER_API_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "twitch-highlights-worker-production.up.railway.app")
    return f"https://{domain}/segment-download/{segment_job_id}/{index}?expires={expires}&sig={signature}"


@app.on_event("startup")
def ensure_schema():
    """Add retention and display metadata columns without touching other schemas."""
    with db() as conn:
        conn.execute("""ALTER TABLE twitch_highlights.jobs
            ADD COLUMN IF NOT EXISTS streamer_name text,
            ADD COLUMN IF NOT EXISTS stream_title text,
            ADD COLUMN IF NOT EXISTS completed_at timestamptz,
            ADD COLUMN IF NOT EXISTS source_deleted_at timestamptz,
            ADD COLUMN IF NOT EXISTS output_deleted_at timestamptz""")
        conn.execute("""UPDATE twitch_highlights.jobs
            SET completed_at = updated_at
            WHERE status = 'completed' AND completed_at IS NULL""")
        conn.execute("""CREATE TABLE IF NOT EXISTS twitch_highlights.segment_jobs (
            id uuid PRIMARY KEY,
            source_job_id uuid NOT NULL REFERENCES twitch_highlights.jobs(id) ON DELETE CASCADE,
            status text NOT NULL DEFAULT 'queued',
            segments jsonb NOT NULL DEFAULT '[]'::jsonb,
            error_message text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )""")


@app.get("/internal/keepalive")
def internal_keepalive(x_worker_secret: str = Header(default="")):
    require_secret(x_worker_secret)
    return {"ok": True}


@app.post("/internal/resume-due")
def resume_due(background: BackgroundTasks, x_worker_secret: str = Header(default="")):
    require_secret(x_worker_secret)
    with db() as conn:
        rows = conn.execute(
            """SELECT id FROM twitch_highlights.jobs
               WHERE status = 'waiting_transcription'
                 AND transcription_next_at IS NOT NULL
                 AND transcription_next_at <= now()
               ORDER BY transcription_next_at
               LIMIT 3
               FOR UPDATE SKIP LOCKED"""
        ).fetchall()
        job_ids = [str(row[0]) for row in rows]
        for job_id in job_ids:
            conn.execute(
                """UPDATE twitch_highlights.jobs
                   SET status = 'analyzing', transcription_next_at = NULL, updated_at = now()
                   WHERE id = %s""",
                (job_id,)
            )
    for job_id in job_ids:
        background.add_task(resume_job, job_id)
    return {"queued": len(job_ids)}

@app.get("/health")
def health():
    return {
        "ok": True,
        "service": "twitch-highlights-worker",
        "pipeline": "groq-whisper-gemini-native-video-ffmpeg-hf",
        "database_configured": bool(DATABASE_URL),
        "hf_configured": bool(HF_TOKEN),
        "groq_configured": bool(os.getenv("GROQ_API_KEY")),
        "gemini_configured": bool(os.getenv("GEMINI_API_KEY")),
    }

@app.post("/jobs", status_code=202)
def create_job(payload: JobRequest, background: BackgroundTasks,
               x_worker_secret: str = Header(default=""),
               x_client_key: str = Header(default="")):
    require_secret(x_worker_secret)
    owner_hash = client_hash(x_client_key)
    video_id = twitch_video_id(str(payload.vod_url))
    if payload.quality not in QUALITY_HEIGHTS:
        raise HTTPException(status_code=400, detail="quality must be 1080p, 720p or 480p")
    if not DATABASE_URL or not HF_TOKEN:
        raise HTTPException(status_code=503, detail="Worker storage/database credentials are missing")
    job_id = str(uuid.uuid4())
    try:
        with db() as conn:
            conn.execute(
                """INSERT INTO twitch_highlights.jobs
                   (id, vod_url, twitch_video_id, status, target_percent, quality, client_key_hash)
                   VALUES (%s, %s, %s, 'queued', %s, %s, %s)""",
                (job_id, str(payload.vod_url), video_id, payload.target_percent, payload.quality, owner_hash)
            )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Could not create job: {str(exc)[:300]}")
    background.add_task(process_job, job_id, str(payload.vod_url), payload.target_percent, payload.quality)
    return {"id": job_id, "status": "queued", "target_percent": payload.target_percent}

def make_download_url(job_id: str) -> str:
    expires = int(time.time()) + 7200
    signature = hmac.new(
        WORKER_API_SECRET.encode(),
        f"{job_id}:{expires}".encode(),
        hashlib.sha256
    ).hexdigest()
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "twitch-highlights-worker-production.up.railway.app")
    return f"https://{domain}/download/{job_id}?expires={expires}&sig={signature}"

@app.get("/jobs")
def list_jobs(x_worker_secret: str = Header(default="")):
    require_secret(x_worker_secret)
    try:
        with db() as conn:
            rows = conn.execute(
                """SELECT id, vod_url, status, target_percent, quality,
                          source_duration_seconds, output_duration_seconds,
                          output_storage_uri, error_message, created_at, updated_at,
                          streamer_name, source_deleted_at, output_deleted_at, stream_title
                   FROM twitch_highlights.jobs
                   ORDER BY created_at DESC LIMIT 100"""
            ).fetchall()
            refreshed_rows = []
            for row in rows:
                if not row[14]:
                    stream_title = get_vod_title(row[1])
                    if stream_title:
                        conn.execute(
                            "UPDATE twitch_highlights.jobs SET stream_title = %s WHERE id = %s",
                            (stream_title, row[0])
                        )
                        row = row[:14] + (stream_title,)
                if not row[11]:
                    streamer_name = get_streamer_name(row[1])
                    if streamer_name:
                        conn.execute(
                            "UPDATE twitch_highlights.jobs SET streamer_name = %s WHERE id = %s",
                            (streamer_name, row[0])
                        )
                        row = row[:11] + (streamer_name,) + row[12:]
                refreshed_rows.append(row)
            rows = refreshed_rows
        return {"jobs": [{
            "id": str(row[0]), "vod_url": row[1], "status": row[2],
            "target_percent": row[3], "quality": row[4],
            "source_duration_seconds": row[5], "output_duration_seconds": row[6],
            "output_storage_uri": row[7], "error": row[8],
            "download_url": make_download_url(str(row[0])) if row[2] == "completed" and row[7] else None,
            "created_at": row[9].isoformat(), "updated_at": row[10].isoformat(),
            "streamer_name": row[11], "stream_title": row[14],
            "source_deleted_at": row[12].isoformat() if row[12] else None,
            "output_deleted_at": row[13].isoformat() if row[13] else None
        } for row in rows]}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Could not list jobs: {str(exc)[:300]}")

@app.get("/jobs/{job_id}")
def get_job(job_id: str, x_worker_secret: str = Header(default="")):
    require_secret(x_worker_secret)
    try:
        with db() as conn:
            job = conn.execute(
                """SELECT id, vod_url, status, target_percent, quality,
                          source_duration_seconds, output_duration_seconds,
                          output_storage_uri, error_message, created_at, updated_at,
                          streamer_name, source_deleted_at, output_deleted_at, stream_title
                   FROM twitch_highlights.jobs WHERE id = %s""",
                (job_id,)
            ).fetchone()
            if not job:
                raise HTTPException(status_code=404, detail="Job not found")
            clips = conn.execute(
                """SELECT start_seconds, end_seconds, score, reason, position
                   FROM twitch_highlights.clips WHERE job_id = %s ORDER BY position""",
                (job_id,)
            ).fetchall()
        return {
            "id": str(job[0]), "vod_url": job[1], "status": job[2],
            "target_percent": job[3], "quality": job[4],
            "source_duration_seconds": job[5], "output_duration_seconds": job[6],
            "output_storage_uri": job[7], "error": job[8],
            "download_url": make_download_url(job_id) if job[2] == "completed" and job[7] else None,
            "created_at": job[9].isoformat(), "updated_at": job[10].isoformat(),
            "streamer_name": job[11], "stream_title": job[14],
            "source_deleted_at": job[12].isoformat() if job[12] else None,
            "output_deleted_at": job[13].isoformat() if job[13] else None,
            "clips": [{"start": c[0], "end": c[1], "score": float(c[2]) if c[2] is not None else None,
                       "reason": c[3], "position": c[4]} for c in clips]
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Could not read job: {str(exc)[:300]}")





@app.post("/segment-jobs", status_code=202)
def create_segment_job(payload: dict, background: BackgroundTasks,
                       x_worker_secret: str = Header(default=""),
                       x_client_key: str = Header(default="")):
    require_secret(x_worker_secret)
    owner_hash = client_hash(x_client_key)
    try:
        source_job_id = str(uuid.UUID(str(payload.get("source_job_id", ""))))
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Некорректный ID исходного проекта")
    with db() as conn:
        source = conn.execute(
            """SELECT status, output_storage_uri, output_duration_seconds
               FROM twitch_highlights.jobs WHERE id=%s AND client_key_hash=%s""",
            (source_job_id, owner_hash)
        ).fetchone()
        if not source or source[0] != "completed" or not source[1] or not source[2]:
            raise HTTPException(status_code=409, detail="Выбери проект с готовым видео, доступным в хранилище")
        segment_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO twitch_highlights.segment_jobs (id, source_job_id, status) VALUES (%s,%s,'queued')",
            (segment_id, source_job_id)
        )
    background.add_task(process_segment_job, segment_id, source_job_id)
    return {"id": segment_id, "status": "queued"}


@app.get("/segment-jobs")
def list_segment_jobs(x_worker_secret: str = Header(default=""), x_client_key: str = Header(default="")):
    require_secret(x_worker_secret)
    owner_hash = client_hash(x_client_key)
    with db() as conn:
        rows = conn.execute(
            """SELECT sj.id, sj.source_job_id, sj.status, sj.segments, sj.error_message,
                      sj.created_at, sj.updated_at, j.stream_title
               FROM twitch_highlights.segment_jobs sj
               JOIN twitch_highlights.jobs j ON j.id=sj.source_job_id
               WHERE j.client_key_hash=%s
               ORDER BY sj.created_at DESC LIMIT 100""",
            (owner_hash,)
        ).fetchall()
    return {"segment_jobs": [{
        "id": str(r[0]), "source_job_id": str(r[1]), "status": r[2],
        "segments": [
            {**item, "download_url": make_segment_download_url(str(r[0]), int(item["index"]))}
            for item in (r[3] or [])
        ],
        "error": r[4], "created_at": r[5].isoformat(), "updated_at": r[6].isoformat(),
        "stream_title": r[7],
        "zip_download_url": make_segment_zip_url(str(r[0])) if r[2] == "completed" and r[3] else None
    } for r in rows]}


@app.get("/segment-zip/{segment_job_id}")
def download_segment_zip(segment_job_id: str, expires: int, sig: str):
    now = int(time.time())
    payload = f"{segment_job_id}:zip:{expires}"
    expected = hmac.new(WORKER_API_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if expires < now or expires > now + 7200 or not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=403, detail="Invalid or expired download link")
    with db() as conn:
        row = conn.execute(
            "SELECT segments FROM twitch_highlights.segment_jobs WHERE id=%s AND status='completed'",
            (segment_job_id,)
        ).fetchone()
    if not row or not row[0]:
        raise HTTPException(status_code=404, detail="Segments not found")
    temp_dir = tempfile.mkdtemp(prefix="oriant-segment-zip-")
    archive_path = os.path.join(temp_dir, f"oriant-segments-{segment_job_id[:8]}.zip")
    try:
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_STORED) as archive:
            for item in sorted(row[0], key=lambda x: int(x.get("index", 0))):
                index = int(item.get("index", 0))
                if not index or not item.get("storage_uri"):
                    raise RuntimeError("В списке сегментов обнаружена неполная запись")
                local_path = os.path.join(temp_dir, f"segment-{index:03d}.mp4")
                download_from_hf(item["storage_uri"], Path(local_path))
                archive.write(local_path, arcname=f"segment-{index:03d}.mp4")
        return FileResponse(
            archive_path, media_type="application/zip",
            filename=f"oriant-segments-{segment_job_id[:8]}.zip",
            background=BackgroundTask(shutil.rmtree, temp_dir, ignore_errors=True)
        )
    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        logger.exception("Could not assemble segment ZIP for %s", segment_job_id)
        raise HTTPException(status_code=502, detail=f"Не удалось собрать ZIP-архив: {str(exc)[:300]}")


@app.get("/segment-download/{segment_job_id}/{index}")
def download_segment(segment_job_id: str, index: int, expires: int, sig: str):
    now = int(time.time())
    payload = f"{segment_job_id}:{index}:{expires}"
    expected = hmac.new(WORKER_API_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if expires < now or expires > now + 7200 or not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=403, detail="Invalid or expired download link")
    with db() as conn:
        row = conn.execute(
            "SELECT segments FROM twitch_highlights.segment_jobs WHERE id=%s AND status='completed'",
            (segment_job_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Segments not found")
    item = next((x for x in (row[0] or []) if int(x.get("index", -1)) == index), None)
    if not item:
        raise HTTPException(status_code=404, detail="Segment not found")
    fd, local_path = tempfile.mkstemp(prefix="oriant-segment-", suffix=".mp4")
    os.close(fd)
    os.unlink(local_path)
    try:
        download_from_hf(item["storage_uri"], Path(local_path))
        return FileResponse(local_path, media_type="video/mp4",
            filename=f"oriant-segment-{index:03d}.mp4",
            background=BackgroundTask(os.remove, local_path))
    except Exception as exc:
        try:
            os.remove(local_path)
        except OSError:
            pass
        raise HTTPException(status_code=502, detail=f"Could not retrieve segment: {str(exc)[:300]}")


@app.get("/download/{job_id}")
def download_job(job_id: str, expires: int, sig: str):
    now = int(time.time())
    if expires < now or expires > now + 7200:
        raise HTTPException(status_code=403, detail="Download link expired")
    expected = hmac.new(
        WORKER_API_SECRET.encode(),
        f"{job_id}:{expires}".encode(),
        hashlib.sha256
    ).hexdigest()
    if not WORKER_API_SECRET or not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=403, detail="Invalid download signature")
    with db() as conn:
        row = conn.execute(
            "SELECT status, output_storage_uri FROM twitch_highlights.jobs WHERE id = %s",
            (job_id,)
        ).fetchone()
    if not row or row[0] != "completed" or not row[1]:
        raise HTTPException(status_code=404, detail="Finished video not found")
    fd, local_path = tempfile.mkstemp(prefix="oriant-highlights-", suffix=".mp4")
    os.close(fd)
    os.unlink(local_path)
    try:
        env = os.environ.copy()
        env["HF_TOKEN"] = HF_TOKEN
        run(["hf", "buckets", "cp", row[1], local_path], env=env)
        return FileResponse(
            local_path,
            media_type="video/mp4",
            filename=f"oriant-highlights-{job_id}.mp4",
            background=BackgroundTask(os.remove, local_path)
        )
    except Exception as exc:
        try:
            os.remove(local_path)
        except OSError:
            pass
        raise HTTPException(status_code=502, detail=f"Could not retrieve output file: {str(exc)[:300]}")
