# Twitch Highlights — Oriant

Twitch VOD highlight pipeline.

## Components
- React + Vite frontend on Vercel.
- Vercel API proxy: `api/jobs.js`.
- Railway worker: public VOD acquisition, Groq Whisper transcription, clip ranking, FFmpeg rendering, and private Hugging Face Bucket uploads.
- Railway cron scheduler: checks Neon for delayed transcription jobs every five minutes and wakes the worker only when a job is due.
- Neon isolated branch: `twitch-highlights` in project `oriant`.

## Processing flow
1. Submit a Twitch VOD URL and submit a Twitch VOD and choose resolution; output duration is selected automatically at a 30% target (strictly above 25%).
2. Worker downloads the publicly accessible VOD and stores the original in the private HF Bucket.
3. Audio is converted to mono 16 kHz MP3 fragments. Each fragment is capped at 24 MB; boundaries are placed near detected silence where possible, with a short overlap to protect words when no silence is available.
4. Fragments are transcribed using Groq `whisper-large-v3-turbo` with timestamped segments.
5. A shared Neon-backed quota guard reserves no more than 6,600 audio seconds in a rolling hour and 27,000 seconds in 24 hours across all jobs. If the next fragment would exceed a limit, the job is persisted as `waiting_transcription`, its next eligible time is stored in Neon, and the worker exits so Railway Serverless can sleep.
6. A lightweight Railway cron service checks every five minutes. It queries Neon directly and calls the worker only when a transcription job is due; it does not wake the video worker during the wait.
7. After transcription, the test branch creates silent 1-fps visual proxies in 10-minute segments and sends the chronological video segments directly to Google Gemini 3.8 Flash through the Gemini Files API. Gemini returns timestamped candidate events; nearby transcript text from Groq is supplied as context. Temporary Gemini uploads are deleted after each segment, and the final visual analysis JSON is stored privately in the HF Bucket. The selector combines dialogue turns, questions, transcript-detected events, and Gemini visual events with pre/post context.
8. The worker renders the fixed automatic 30% output target with FFmpeg and uploads the final MP4 to the private HF Bucket.

## Important limits
- Groq Free Tier limits are organization-wide. The application uses conservative internal caps: 6,600 audio seconds per rolling hour and 27,000 audio seconds per rolling day. Actual Groq account limits may differ; verify the current limits in Groq Console.
- The 24 MB fragment limit is a ceiling, not a target. Fragments are normally much smaller so the 1h50m quota can be enforced accurately.
- Long VODs may wait for one or more quota windows. The waiting job and transcript progress persist in Neon; the main worker can sleep while waiting.
- The cron scheduler runs briefly every five minutes. It checks Neon itself and does not ping the worker unless a job is due.
- Only submit videos you own or are explicitly authorized to download and edit.
- This MVP downloads publicly accessible Twitch VODs without cookies. It does not bypass private/subscriber-only access, login controls, DRM, or Twitch restrictions.
- The test branch uses Gemini native video understanding rather than 24 still images. The worker encodes a silent 1-fps proxy and analyzes the full VOD in 10-minute chronological segments. This is substantially denser than sparse frame sampling, but the model may still internally subsample video frames and event timestamps should be reviewed. Gemini Files uploads are temporary and deleted after analysis. Gemini API rate limits and video processing time apply.
- Hugging Face Bucket stays private. Do not expose `HF_TOKEN`, `DATABASE_URL`, `WORKER_API_SECRET`, or `GROQ_API_KEY` to the browser.

## Environment variables (main Railway worker)
- `WORKER_API_SECRET`
- `DATABASE_URL` (Neon `twitch-highlights` branch only)
- `HF_TOKEN` (fine-grained token with bucket write access)
- `HF_BUCKET=oriant765/twitch-highlights-vods`
- `GROQ_API_KEY`
- Optional: `GROQ_MODEL=whisper-large-v3-turbo`, `GEMINI_API_KEY`, `GEMINI_VIDEO_MODEL=gemini-3.8-flash`, `MAX_DOWNLOAD_GB=18`

## Environment variables (Railway cron scheduler)
- `DATABASE_URL` — reference to the worker's Neon branch connection.
- `WORKER_API_SECRET` — reference to the worker's secret.
- `WORKER_URL=https://twitch-highlights-worker-production.up.railway.app`

## Local development
Install FFmpeg, then:
```bash
pip install -r worker/requirements.txt
cd worker && uvicorn main:app --reload --port 8080
```
