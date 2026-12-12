# Twitch Highlights — Oriant

Twitch VOD highlight pipeline (first working MVP).

## Components
- React + Vite frontend on Vercel.
- Vercel API proxy: `api/jobs.js`.
- Railway FastAPI worker: public VOD acquisition with yt-dlp, speech transcription with faster-whisper, clip ranking, FFmpeg rendering, and private Hugging Face Bucket uploads.
- Neon isolated branch: `twitch-highlights` in project `oriant`.

## Processing flow
1. Submit a Twitch VOD URL and choose 20–30% output duration and resolution.
2. Worker creates a job in Neon and downloads the publicly accessible VOD.
3. faster-whisper creates a transcript; the first-pass ranker scores speech density and expressive phrases.
4. The worker selects non-overlapping moments up to the requested duration, renders them with FFmpeg, and uploads source, transcript, and final MP4 to the private HF Bucket.
5. Job state and selected clips are stored in the dedicated `twitch_highlights` schema. Completed jobs return a signed, two-hour download link that streams the MP4 from the private bucket.

## Important limits
- Only submit videos you own or are explicitly authorized to download and edit.
- This MVP downloads publicly accessible Twitch VODs without cookies. It does not bypass private/subscriber-only access, login controls, DRM, or Twitch restrictions. If Twitch does not expose a downloadable stream, the job fails safely; manual file upload is a follow-up feature.
- Highlight selection is an initial transcript-based heuristic (speech density and expressive words), not a multimodal game-event classifier. Review results before publishing.
- Long streams can take a long time on CPU. Worker disk/RAM/CPU quotas and model download time constrain practical source size.
- Hugging Face Bucket stays private. Do not expose `HF_TOKEN`, `DATABASE_URL`, or `WORKER_API_SECRET` to the browser.

## Environment variables (Railway)
- `WORKER_API_SECRET`
- `DATABASE_URL` (Neon `twitch-highlights` branch only)
- `HF_TOKEN` (fine-grained token with bucket write access)
- `HF_BUCKET=oriant765/twitch-highlights-vods`
- Optional: `WHISPER_MODEL=base`, `MAX_DOWNLOAD_GB=18`

## Local development
Install FFmpeg, then:
```bash
pip install -r worker/requirements.txt
cd worker && uvicorn main:app --reload --port 8080
```
