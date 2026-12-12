# Twitch Highlights — Oriant

Initial web and worker scaffold for automated Twitch VOD highlights.

- React + Vite frontend in `src/`
- Vercel serverless API proxy in `api/jobs.js`
- FastAPI worker scaffold in `worker/`
- Neon branch: `twitch-highlights` in project `oriant`
- Supabase Edge Function: `twitch-highlights-api` in project `oriant`
- Railway project: `Twitch Highlights`, service scaffold created

## Local development
```bash
npm install
npm run dev
```

## Worker development
```bash
cd worker
pip install -r requirements.txt
uvicorn main:app --reload --port 8080
```

Copy `.env.example` and configure secrets only in provider dashboards. Never commit tokens.

## Status
The interface and API routing are scaffolded. The worker currently exposes a health endpoint and deliberately rejects job submission until authorized VOD acquisition, highlight analysis, FFmpeg rendering, persistence, and private Hugging Face bucket credentials are configured. The UI reports this as unavailable rather than pretending that processing started.

Only process VODs you are authorized to download and edit. Twitch VOD availability does not itself grant reuse rights.
