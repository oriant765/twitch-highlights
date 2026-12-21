import json
import logging
import os
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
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


def _detect_media_boundaries(source: Path):
    """Find visual edit points and meaningful quiet gaps using FFmpeg."""
    found = []
    with tempfile.TemporaryDirectory(prefix="oriant-media-boundaries-") as tmp:
        scene_log = Path(tmp) / "scenes.txt"
        scene_cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "info", "-i", str(source),
            "-vf", "fps=2,select='gt(scene,0.28)',metadata=print:file=" + str(scene_log),
            "-an", "-f", "null", "-"
        ]
        subprocess.run(scene_cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if scene_log.exists():
            import re
            content = scene_log.read_text(errors="ignore")
            for match in re.finditer(r"pts_time:([0-9.]+)", content):
                found.append({
                    "time": float(match.group(1)), "confidence": 0.72,
                    "reason": "Обнаружена склейка или заметная смена кадра."
                })
        silence = subprocess.run([
            "ffmpeg", "-hide_banner", "-nostats", "-i", str(source),
            "-vn", "-af", "silencedetect=noise=-32dB:d=1.4",
            "-f", "null", "-"
        ], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        import re
        starts = [float(x) for x in re.findall(r"silence_start: ([0-9.]+)", silence.stderr)]
        ends = [float(x) for x in re.findall(r"silence_end: ([0-9.]+)", silence.stderr)]
        for start, end in zip(starts, ends):
            quiet_length = end - start
            if quiet_length >= 1.4:
                found.append({
                    "time": (start + end) / 2, "confidence": min(0.9, 0.62 + quiet_length * 0.05),
                    "reason": "Длинная пауза без речи/звука (" + str(round(quiet_length, 1)) + " с)."
                })
    return found


def _analyze_boundary_chunk(source: Path, index: int, start: int, length: int,
                             tmpdir: Path, clients):
    """Analyze one timeline chunk; run concurrently and fail over across API keys."""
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
this section, ideally one or more options {interval_guidance} from the beginning of the full montage.
Do not invent cuts just to hit an exact time.
Return JSON only:
{{"boundaries":[{{"time_seconds":240,"confidence":0.9,"reason":"The previous moment resolves and a new scene begins"}}]}}
Only include confidence >= 0.55. No boundary within the first or last 8 seconds.
For every candidate state whether it is a visual cut, silence, or semantic transition.
"""
    last_error = None
    # Different chunks start on different keys. If a key fails, this exact chunk
    # is immediately reassigned to the next key; no duplicate fan-out requests.
    first_key = index % len(clients)
    for offset in range(len(clients)):
        key_index = (first_key + offset) % len(clients)
        client = clients[key_index]
        uploaded = None
        try:
            logger.info(
                "Gemini boundary chunk %s assigned to key slot %s/%s",
                index + 1, key_index + 1, len(clients)
            )
            uploaded = client.files.upload(
                file=proxy,
                config=types.UploadFileConfig(
                    mime_type="video/mp4",
                    display_name=f"oriant-segment-boundaries-{index+1}"
                )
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
                    if isinstance(result, list):
                        boundary_items = result
                    elif isinstance(result, dict):
                        boundary_items = result.get("boundaries", [])
                    else:
                        boundary_items = []
                    if not isinstance(boundary_items, list):
                        logger.warning("Unsupported boundary payload in chunk %s", index + 1)
                        boundary_items = []
                    candidates = []
                    for item in boundary_items:
                        if not isinstance(item, dict):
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
                    logger.info(
                        "Gemini boundary chunk %s completed on key slot %s with %s candidate(s)",
                        index + 1, key_index + 1, len(candidates)
                    )
                    return candidates
                except Exception as exc:
                    last_error = exc
                    if _is_quota_error(exc):
                        break
                    if _is_transient_error(exc) and attempt < 2:
                        delay = 8 * (attempt + 1)
                        logger.warning(
                            "Gemini key slot %s transient boundary error; retrying in %ss: %s",
                            key_index + 1, delay, exc
                        )
                        time.sleep(delay)
                        continue
                    break
        except Exception as exc:
            last_error = exc
        finally:
            if uploaded is not None:
                try:
                    client.files.delete(name=uploaded.name)
                except Exception:
                    logger.warning("Failed to delete temporary Gemini upload", exc_info=True)
        logger.warning(
            "Gemini key slot %s/%s failed for boundary chunk %s; handing it to the next key: %s",
            key_index + 1, len(clients), index + 1, last_error
        )
    raise RuntimeError(
        f"All {len(clients)} Gemini keys failed during boundary chunk {index + 1}: {last_error}"
    )


def _analyze_boundaries(source: Path, duration: int, folder: Path, segment_mode: str = "long"):
    clients = _configured_clients()
    logger.info("Gemini segment analysis configured with %s API key(s)", len(clients))
    candidates = []
    interval_guidance = "around each 2–2:55 interval" if segment_mode == "short" else "around each 4–6 minute interval"
    chunks = [
        (index, start, min(ANALYSIS_CHUNK_SECONDS, duration - start))
        for index, start in enumerate(range(0, duration, ANALYSIS_CHUNK_SECONDS))
    ]
    with tempfile.TemporaryDirectory(prefix="oriant-segment-analysis-") as tmp:
        tmpdir = Path(tmp)
        # One independent video chunk per available key, all in flight together.
        with ThreadPoolExecutor(
            max_workers=min(len(clients), max(1, len(chunks))),
            thread_name_prefix="gemini-segment"
        ) as executor:
            futures = {
                executor.submit(
                    _analyze_boundary_chunk, source, index, start, length, tmpdir, clients
                ): index
                for index, start, length in chunks
            }
            for future in as_completed(futures):
                chunk_index = futures[future]
                try:
                    candidates.extend(future.result())
                except Exception:
                    logger.exception("Gemini boundary chunk %s failed after key fallback", chunk_index + 1)
                    raise

    try:
        media_candidates = _detect_media_boundaries(source)
        logger.info("Detected %s additional visual-cut/silence candidates", len(media_candidates))
        candidates.extend(media_candidates)
    except Exception:
        logger.warning("FFmpeg visual/silence boundary detection failed; Gemini candidates remain available", exc_info=True)
    candidates.sort(key=lambda x: x["time"])
    deduped = []
    for item in candidates:
        if not deduped or item["time"] - deduped[-1]["time"] > 12:
            deduped.append(item)
        elif item["confidence"] > deduped[-1]["confidence"]:
            deduped[-1] = item
    return deduped


def choose_segments(duration: int, candidates, segment_mode: str = "long"):
    """Partition the full timeline according to the selected segment duration."""
    duration = float(duration)
    if duration <= 0:
        raise RuntimeError("Некорректная длительность исходного видео")

    if segment_mode == "short":
        min_length, max_length, target_length = 60.0, 175.0, 150.0
        if duration <= max_length:
            return [{"start": 0.0, "end": round(duration, 2),
                     "reason": "Исходное видео не длиннее 2:55 — сохранено целиком.",
                     "boundary_confidence": 1.0}]
    else:
        min_length, max_length, target_length = 240.0, 360.0, 300.0
        # A source shorter than four minutes cannot be split into 4-minute pieces.
        if duration < min_length:
            return [{"start": 0.0, "end": round(duration, 2),
                     "reason": "Исходное видео короче 4 минут — сохранено целиком.",
                     "boundary_confidence": 1.0}]

    min_parts = max(1, int((duration + max_length - 0.001) // max_length))
    max_parts = max(1, int(duration // min_length))
    if min_parts > max_parts:
        if segment_mode == "long":
            raise RuntimeError(
                "Исходное видео длится от 6 до 8 минут: математически невозможно "
                "разделить его на сегменты по 4–6 минут без нарушения диапазона."
            )
        raise RuntimeError("Не удалось подобрать допустимую длительность сегментов.")
    preferred_parts = max(min_parts, min(max_parts, round(duration / target_length)))
    fallback_points = {
        round(duration * index / preferred_parts, 2)
        for index in range(1, preferred_parts)
    }
    by_time = {}
    for item in candidates:
        try:
            t = round(float(item["time"]), 2)
            if 0 < t < duration:
                by_time[t] = {
                    "confidence": max(0.0, min(1.0, float(item.get("confidence", 0)))),
                    "reason": str(item.get("reason", "Natural transition"))[:300],
                    "synthetic": False
                }
        except (KeyError, TypeError, ValueError):
            continue
    for t in fallback_points:
        by_time.setdefault(t, {
            "confidence": 0.0,
            "reason": "Автоматическая граница: рядом не найден безопасный переход.",
            "synthetic": True
        })

    points = [0.0] + sorted(by_time) + [duration]
    n = len(points)
    best = [None] * n
    best[0] = (0.0, [])
    for i in range(n):
        if best[i] is None:
            continue
        score, path = best[i]
        # Bound the scan to the maximum allowed segment duration.
        for j in range(i + 1, n):
            length = points[j] - points[i]
            if length > max_length:
                break
            if length < min_length:
                continue
            boundary = by_time.get(points[j])
            quality = (boundary["confidence"] * 40 if boundary else 0.0) if j != n - 1 else 0.0
            length_penalty = abs(length - target_length) / max(1.0, (max_length - min_length) / 4)
            synthetic_penalty = 2.0 if boundary and boundary.get("synthetic") else 0.0
            new_score = score + quality - length_penalty - synthetic_penalty
            if best[j] is None or new_score > best[j][0]:
                best[j] = (new_score, path + [j])

    if best[-1] is None:
        # Guaranteed full-coverage fallback: equal-sized pieces within [240, 360].
        count = preferred_parts
        edges = [round(duration * i / count, 2) for i in range(count + 1)]
        return [{
            "start": edges[i], "end": edges[i + 1],
            "reason": f"Равномерное деление для соблюдения диапазона {int(min_length)}–{int(max_length)} секунд.",
            "boundary_confidence": 0.0
        } for i in range(count)]

    indexes = [0] + best[-1][1]
    result = []
    for a, b in zip(indexes, indexes[1:]):
        boundary = by_time.get(points[b])
        result.append({
            "start": round(points[a], 2), "end": round(points[b], 2),
            "reason": boundary["reason"] if boundary else "Конец исходного видео",
            "boundary_confidence": boundary["confidence"] if boundary else 1.0
        })
    # Defensive invariant: no holes, overlaps, or out-of-range segment lengths.
    if (abs(result[0]["start"]) > 0.02 or
        abs(result[-1]["end"] - duration) > 0.02 or
        any(abs(result[i]["end"] - result[i + 1]["start"]) > 0.02
            for i in range(len(result) - 1)) or
        any(not min_length <= item["end"] - item["start"] <= max_length
            for item in result)):
        count = preferred_parts
        edges = [round(duration * i / count, 2) for i in range(count + 1)]
        result = [{
            "start": edges[i], "end": edges[i + 1],
            "reason": f"Равномерное деление для соблюдения диапазона {int(min_length)}–{int(max_length)} секунд.",
            "boundary_confidence": 0.0
        } for i in range(count)]
    return result



def _describe_segment(path: Path, index: int, clients):
    """Create a short Russian content summary, falling back across keys."""
    if not clients:
        return "Описание недоступно."
    prompt = """
Ты анализируешь отдельный видеосегмент из игрового Twitch-стрима.
Опиши, ЧТО ПРОИСХОДИТ В ЭТОМ ФРАГМЕНТЕ, а не почему его обрезали.
Укажи игру/ситуацию, основные действия игрока, заметные события и реакции,
если они действительно видны или слышны. Не выдумывай имена, события и детали.
Напиши по-русски 1–2 коротких предложения (примерно 15–35 слов).
Не упоминай монтаж, границы, склейки, тишину или длительность.
Верни только описание, без заголовка и кавычек.
"""
    last_error = None
    first_key = (index - 1) % len(clients)
    for offset in range(len(clients)):
        key_index = (first_key + offset) % len(clients)
        client = clients[key_index]
        uploaded = None
        try:
            uploaded = client.files.upload(
                file=path,
                config=types.UploadFileConfig(
                    mime_type="video/mp4",
                    display_name=f"oriant-segment-summary-{index}"
                )
            )
            uploaded = _wait_for_file(client, uploaded)
            for attempt in range(3):
                try:
                    response = client.models.generate_content(
                        model=MODEL, contents=[uploaded, prompt],
                        config=types.GenerateContentConfig(
                            temperature=0.2, max_output_tokens=180
                        )
                    )
                    description = " ".join((response.text or "").split()).strip()
                    if description:
                        return description[:500]
                    last_error = RuntimeError("Gemini вернул пустое описание")
                    break
                except Exception as exc:
                    last_error = exc
                    if _is_quota_error(exc):
                        break
                    if _is_transient_error(exc) and attempt < 2:
                        time.sleep(8 * (attempt + 1))
                        continue
                    break
        except Exception as exc:
            last_error = exc
        finally:
            if uploaded is not None:
                try:
                    client.files.delete(name=uploaded.name)
                except Exception:
                    logger.warning("Failed to delete temporary segment-summary upload", exc_info=True)
        logger.warning(
            "Gemini key slot %s/%s failed for segment description %s; trying next key: %s",
            key_index + 1, len(clients), index, last_error
        )
    logger.warning("No Gemini description generated for segment %s: %s", index, last_error)
    return "Не удалось автоматически описать содержание этого сегмента."



def create_segments(source: Path, duration: int, folder: Path, segment_mode: str = "long"):
    # Read the actual media duration with sub-second precision instead of the
    # integer duration stored in the jobs table, so the final fraction is kept.
    precise = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(source)],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    if precise.returncode:
        raise RuntimeError((precise.stderr or "Could not read source duration")[-2000:])
    exact_duration = float(precise.stdout.strip())
    if exact_duration <= 0:
        raise RuntimeError("Некорректная длительность исходного видео")
    if segment_mode not in ("short", "long"):
        raise RuntimeError("Некорректный режим длительности сегментов")
    candidates = _analyze_boundaries(source, int(exact_duration), folder, segment_mode)
    segments = choose_segments(exact_duration, candidates, segment_mode)
    outputs = []
    # Render each output locally, then ask Gemini for all descriptions concurrently.
    for index, segment in enumerate(segments, 1):
        output = folder / f"segment-{index:03d}.mp4"
        run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-ss", str(segment["start"]), "-i", str(source),
            "-t", str(segment["end"] - segment["start"]),
            "-map", "0:v:0", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "18", "-c:a", "aac", "-b:a", "160k",
            "-movflags", "+faststart", str(output)
        ])
        outputs.append({
            "path": output, **segment,
            "duration_seconds": round(segment["end"] - segment["start"], 2)
        })

    clients = _configured_clients()
    with ThreadPoolExecutor(
        max_workers=min(len(clients), max(1, len(outputs))),
        thread_name_prefix="gemini-segment-summary"
    ) as executor:
        futures = {
            executor.submit(_describe_segment, item["path"], index, clients): index
            for index, item in enumerate(outputs, 1)
        }
        for future in as_completed(futures):
            index = futures[future]
            outputs[index - 1]["description"] = future.result()
    return outputs


def _detect_silence_points(source: Path):
    """Return midpoints of quiet audio intervals in the montage timeline."""
    proc = subprocess.run([
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(source),
        "-vn", "-af", "silencedetect=noise=-32dB:d=1.0",
        "-f", "null", "-"
    ], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    import re
    starts = [float(x) for x in re.findall(r"silence_start: ([0-9.]+)", proc.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([0-9.]+)", proc.stderr)]
    points = []
    for start, end in zip(starts, ends):
        if end - start >= 1.0:
            points.append((start + end) / 2.0)
    return points


def create_segments_from_clips(source: Path, source_clips, folder: Path,
                               segment_mode: str = "long", progress_callback=None):
    """Group highlight clips; when a whole next clip would exceed the limit,
    use a quiet point inside that clip as the segment boundary.
    """
    if segment_mode == "short":
        min_length, max_length, target_length = 60.0, 175.0, 150.0
    elif segment_mode == "long":
        min_length, max_length, target_length = 240.0, 360.0, 300.0
    else:
        raise RuntimeError("Некорректный режим длительности сегментов")

    normalized = []
    for item in source_clips or []:
        try:
            clip_start = float(item["start_seconds"])
            clip_end = float(item["end_seconds"])
            position = int(item["position"])
        except (KeyError, TypeError, ValueError):
            continue
        length = clip_end - clip_start
        if length > 0:
            normalized.append({
                "position": position, "duration": length,
                "reason": str(item.get("reason") or "Фрагмент из большого видео лучших моментов")[:300]
            })
    normalized.sort(key=lambda item: item["position"])
    if not normalized:
        raise RuntimeError("Для этого проекта не найдены исходные клипы лучших моментов")

    # The montage is a concatenation of the stored clips in position order.
    edges = [0.0]
    for item in normalized:
        edges.append(edges[-1] + item["duration"])
    total = edges[-1]
    if total <= max_length:
        groups = [(0.0, total)]
    else:
        quiet_points = _detect_silence_points(source)
        # Clip ends are preferred; silence points let us safely trim the next
        # clip when its full duration would push a segment past the hard limit.
        candidates = {round(point, 2): ("quiet", 1.0) for point in quiet_points
                      if 0 < point < total}
        for point in edges[1:-1]:
            candidates.setdefault(round(point, 2), ("clip_end", 0.0))
        candidates[round(total, 2)] = ("end", 1.0)
        points = sorted(candidates)
        best = [None] * (len(points) + 1)
        best[0] = (0.0, [])
        positions = [0.0] + points
        for i in range(len(positions) - 1):
            if best[i] is None:
                continue
            score, path = best[i]
            for j in range(i + 1, len(positions)):
                length = positions[j] - positions[i]
                if length > max_length:
                    break
                if length < min_length and positions[j] < total - 0.02:
                    continue
                kind, confidence = candidates.get(round(positions[j], 2), ("end", 1.0))
                # Prefer a quiet point close to target; clip ends remain viable.
                penalty = abs(length - target_length) + (0.0 if kind == "quiet" else 7.0)
                new_score = score + penalty
                if best[j] is None or new_score < best[j][0]:
                    best[j] = (new_score, path + [j])
        if best[-1] is None:
            # Fallback still respects the hard maximum. If no quiet point exists,
            # cut at the maximum rather than fail the entire task or exceed the cap.
            groups = []
            cursor = 0.0
            while total - cursor > max_length:
                cut = cursor + max_length
                eligible = [p for p in quiet_points
                            if cursor + min_length <= p <= cut and p > cursor + 1]
                if eligible:
                    cut = min(eligible, key=lambda p: abs(p - (cursor + target_length)))
                groups.append((cursor, cut))
                cursor = cut
            if total > cursor:
                groups.append((cursor, total))
        else:
            indexes = [0] + best[-1][1]
            groups = [(positions[a], positions[b]) for a, b in zip(indexes, indexes[1:])]

    outputs = []
    if progress_callback:
        progress_callback(len(groups), [])
    for index, (start, end) in enumerate(groups, 1):
        if end - start > max_length + 0.02:
            raise RuntimeError("Внутренняя ошибка: длительность сегмента превышает установленный лимит")
        output = folder / f"segment-{index:03d}.mp4"
        run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{start:.3f}", "-i", str(source),
            "-t", f"{end - start:.3f}",
            "-map", "0:v:0", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
            "-c:a", "aac", "-b:a", "160k",
            "-movflags", "+faststart", str(output)
        ])
        included = [clip for clip_index, clip in enumerate(normalized)
                    if edges[clip_index] < end and edges[clip_index + 1] > start]
        reasons = []
        for clip in included:
            if clip["reason"] not in reasons:
                reasons.append(clip["reason"])
        boundary_is_quiet = any(abs(point - end) <= 0.6 for point in quiet_points) if total > max_length else False
        outputs.append({
            "path": output,
            "start": round(start, 2),
            "end": round(end, 2),
            "duration_seconds": round(end - start, 2),
            "reason": ("Обрезано на тихом участке; " if boundary_is_quiet else "") +
                      "Собрано из клипов: " + "; ".join(reasons[:3]),
            "boundary_confidence": 0.95 if boundary_is_quiet else 1.0
        })
        logger.info("Rendered segment %s/%s (%.1fs); quiet boundary=%s",
                    index, len(groups), end - start, boundary_is_quiet)
        if progress_callback:
            progress_callback(len(groups), [
                {
                    "index": i, "start": item["start"], "end": item["end"],
                    "duration_seconds": item["duration_seconds"], "reason": item["reason"]
                }
                for i, item in enumerate(outputs, 1)
            ])
    return outputs
