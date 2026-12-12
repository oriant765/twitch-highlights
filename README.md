# Twitch Highlights — Oriant

Twitch VOD highlight pipeline.

## Components
- React + Vite frontend on Vercel.
- Vercel API proxy: `api/jobs.js`.
- Railway worker: public VOD acquisition, Groq Whisper transcription, clip ranking, FFmpeg rendering, and private Hugging Face Bucket uploads.
- Railway cron scheduler: checks Neon for delayed transcription jobs every five minutes and wakes the worker only when a job is due.
- Neon isolated branch: `twitch-highlights` in project `oriant`.

## Processing flow
1. Submit a Twitch VOD URL and choose 20–30% output duration and resolution.
2. Worker downloads the publicly accessible VOD and stores the original in the private HF Bucket.
3. Audio is converted to mono 16 kHz MP3 fragments. Each fragment is capped at 24 MB; boundaries are placed near detected silence where possible, with a short overlap to protect words when no silence is available.
4. Fragments are transcribed using Groq `whisper-large-v3-turbo` with timestamped segments.
5. A shared Neon-backed quota guard reserves no more than 6,600 audio seconds in a rolling hour and 27,000 seconds in 24 hours across all jobs. If the next fragment would exceed a limit, the job is persisted as `waiting_transcription`, its next eligible time is stored in Neon, and the worker exits so Railway Serverless can sleep.
6. A lightweight Railway cron service checks every five minutes. It queries Neon directly and calls the worker only when a transcription job is due; it does not wake the video worker during the wait.
7. Once transcription is complete, the worker selects non-overlapping moments, renders the final MP4 with FFmpeg, and uploads the result to the private HF Bucket.

## Important limits
- Groq Free Tier limits are organization-wide. The application uses conservative internal caps: 6,600 audio seconds per rolling hour and 27,000 audio seconds per rolling day. Actual Groq account limits may differ; verify the current limits in Groq Console.
- The 24 MB fragment limit is a ceiling, not a target. Fragments are normally much smaller so the 1h50m quota can be enforced accurately.
- Long VODs may wait for one or more quota windows. The waiting job and transcript progress persist in Neon; the main worker can sleep while waiting.
- The cron scheduler runs briefly every five minutes. It checks Neon itself and does not ping the worker unless a job is due.
- Only submit videos you own or are explicitly authorized to download and edit.
- This MVP downloads publicly accessible Twitch VODs without cookies. It does not bypass private/subscriber-only access, login controls, DRM, or Twitch restrictions.
- The test branch uses a conversation-first transcript selector: dialogue cues, questions, and turn-like segment patterns receive stronger weight than isolated exclamations. Game-event clips receive pre-roll (up to 36 seconds) and post-roll (at least 24 seconds where duration allows), so the lead-up and outcome are more likely to remain visible. It is still transcript-driven, not a visual game-event detector; review results before publishing.
- Hugging Face Bucket stays private. Do not expose `HF_TOKEN`, `DATABASE_URL`, `WORKER_API_SECRET`, or `GROQ_API_KEY` to the browser.

## Environment variables (main Railway worker)
- `WORKER_API_SECRET`
- `DATABASE_URL` (Neon `twitch-highlights` branch only)
- `HF_TOKEN` (fine-grained token with bucket write access)
- `HF_BUCKET=oriant765/twitch-highlights-vods`
- `GROQ_API_KEY`
- Optional: `GROQ_MODEL=whisper-large-v3-turbo`, `MAX_DOWNLOAD_GB=18`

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
